//! Fast-path Rust PreToolUse read gate (`trimtok-hook read-gate`).
//!
//! Handles kill switches, media/binary bypass, small whole-file bypass, and
//! contiguous-union/sub-slice duplicate read dedupe in pure Rust (~12-15 ms).
//! Delegates lockfile gates, >20 KB single-line spill guards, and whole-file
//! Auto-Skeleton (>=32 KB code/structured) to `agy_pre_read_gate.py` so CPython
//! `ast` ordering and SQLite CCR persistence stay 100% authoritative.

use crate::ccr;
use crate::common::{
    char_len, conv_state_path, env_bool, env_int, is_disabled, load_json_dict, log_agy_event,
    normcase_abspath, parse_conv_state, path_str, py_basename, py_int_value, py_splitlines,
    py_strip, resolve_step_index, resolve_tool_path, save_conv_state, unix_secs, AgyEvent,
    FileLock, MAX_TRACKED_READS,
};
use crate::pre_tool_use::resolve_python;
use regex::Regex;
use serde_json::{json, Map, Value};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

const SKIP_MEDIA_BINARY_EXTS: &[&str] = &[
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".tif", ".tiff", ".avif",
    ".heic", ".heif", ".psd", ".ai", ".eps", ".raw", ".cr2", ".nef", ".dng", ".pdf", ".mp4",
    ".mov", ".webm", ".avi", ".mkv", ".mp3", ".wav", ".flac", ".ogg", ".glb", ".gltf", ".fbx",
    ".blend", ".obj", ".stl", ".woff", ".woff2", ".ttf", ".otf", ".zip", ".7z", ".rar", ".tar",
    ".gz", ".xz", ".bz2", ".zst", ".exe", ".dll", ".pyd", ".so", ".dylib", ".wasm", ".bin",
    ".pdb", ".sqlite", ".sqlite3", ".db", ".pb", ".parquet", ".arrow", ".npy", ".npz", ".pt",
    ".pth", ".onnx", ".safetensors", ".gguf",
];

const HIGH_NOISE_FILENAMES: &[&str] = &[
    "package-lock.json",
    "cargo.lock",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "poetry.lock",
    "composer.lock",
    "gemfile.lock",
];

const HIGH_NOISE_SUFFIXES: &[&str] = &[".min.js", ".min.css", ".map"];

const CODE_EXTS: &[&str] = &[
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".cs",
    ".cpp", ".cc", ".cxx", ".c", ".h", ".hpp", ".rb", ".php", ".swift", ".ps1", ".sh", ".bash",
    ".zsh", ".sql",
];

const STRUCTURED_EXTS: &[&str] = &[".json", ".yaml", ".yml", ".toml", ".md", ".markdown"];

/// Return true if filename matches a lockfile or minified bundle pattern.
fn is_high_noise_file(path: &Path) -> bool {
    let name = py_basename(&path_str(path)).to_ascii_lowercase();
    HIGH_NOISE_FILENAMES.contains(&name.as_str())
        || HIGH_NOISE_SUFFIXES.iter().any(|suf| name.ends_with(suf))
}

/// Extract lowercase file extension including leading dot, matching `Path.suffix.lower()`.
fn file_ext_lower(path: &Path) -> String {
    path.extension()
        .and_then(|e| e.to_str())
        .map(|s| format!(".{}", s.to_ascii_lowercase()))
        .unwrap_or_default()
}

/// Return file modification time in nanoseconds since UNIX epoch, matching `st_mtime_ns`.
fn mtime_ns(meta: &fs::Metadata) -> i64 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos() as i64)
        .unwrap_or(0)
}

/// Current UNIX timestamp in seconds with sub-second precision.
fn unix_secs_f64() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// Count lines in `path` up to `limit` using newline-delimited `splitlines()` semantics.
fn count_lines_up_to(path: &Path, limit: i64) -> i64 {
    let Ok(file) = File::open(path) else {
        return 0;
    };
    let mut reader = BufReader::with_capacity(64 * 1024, file);
    let mut buf: Vec<u8> = Vec::new();
    let mut count: i64 = 0;
    while count < limit {
        buf.clear();
        let Ok(n) = reader.read_until(b'\n', &mut buf) else {
            break;
        };
        if n == 0 {
            break;
        }
        count += 1;
    }
    count
}

/// Slice up to `max_chars` Unicode scalar values from `s`.
fn take_chars(s: &str, max_chars: usize) -> &str {
    if max_chars == 0 {
        return "";
    }
    match s.char_indices().nth(max_chars) {
        Some((idx, _)) => &s[..idx],
        None => s,
    }
}

/// Format an unsigned integer with comma thousands separators (`1,234`).
fn format_commas(n: usize) -> String {
    let s = n.to_string();
    let mut out = String::with_capacity(s.len() + s.len() / 3);
    for (i, ch) in s.chars().rev().enumerate() {
        if i > 0 && i % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    out.chars().rev().collect()
}

/// Compute indentation width with 4-column tab expansion (`str.expandtabs(4)`).
fn expandtabs4_len(s: &str) -> usize {
    let mut col = 0usize;
    for ch in s.chars() {
        if ch == '\t' {
            col += 4 - (col % 4);
        } else {
            col += 1;
        }
    }
    col
}

/// Read file as UTF-8 (lossy) with universal newline normalization matching Python `read_text`.
fn read_text_universal(path: &Path) -> Option<String> {
    let bytes = fs::read(path).ok()?;
    let decoded = String::from_utf8_lossy(&bytes);
    if decoded.contains('\r') {
        Some(decoded.replace("\r\n", "\n").replace('\r', "\n"))
    } else {
        Some(decoded.into_owned())
    }
}

fn generic_sym_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"^(?P<indent>[ \t]*)(?:export\s+(?:default\s+)?)?(?:pub(?:\([^)]*\))?\s+)?(?:public|private|protected|internal|static|async|abstract|final|override|virtual|inline|extern|const)?\s*(?:class|interface|struct|enum|trait|impl|type|func|fn|function|def|module|namespace)\s+[A-Za-z_][A-Za-z0-9_<>,\s:.()*&\[\]-]{0,90}",
        )
        .expect("GENERIC_SYM_RE")
    })
}

fn md_heading_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^(#{1,4})\s+(.+?)\s*$").expect("MD_HEADING_RE"))
}

fn yaml_top_key_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^([A-Za-z0-9_.-]+)\s*:(?:\s|$)").expect("YAML_TOP_KEY_RE"))
}

fn toml_section_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s*(\[\[?[^\[\]]+\]\]?)\s*$").expect("TOML_SECTION_RE"))
}

fn json_key_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"^([ \t]*)"((?:\\.|[^"\\])+)"\s*:"#).expect("JSON_KEY_RE"))
}

/// Find closing brace line for a block opened on or shortly after `start_line` (1-indexed).
fn find_brace_end(lines: &[String], start_line: usize, max_lookahead: usize) -> Option<usize> {
    let n = lines.len();
    let mut depth = 0usize;
    let mut opened = false;
    let mut in_quote: Option<char> = None;
    let mut in_block_comment = false;
    for (idx, line) in lines.iter().enumerate().skip(start_line - 1).take(n - (start_line - 1)) {
        if !opened && idx >= start_line - 1 + max_lookahead {
            return None;
        }
        let chars: Vec<char> = line.chars().collect();
        let mut i = 0usize;
        while i < chars.len() {
            let ch = chars[i];
            let nxt = chars.get(i + 1).copied();
            if in_block_comment {
                if ch == '*' && nxt == Some('/') {
                    in_block_comment = false;
                    i += 2;
                    continue;
                }
                i += 1;
                continue;
            }
            if let Some(q) = in_quote {
                if ch == '\\' {
                    i += 2;
                    continue;
                }
                if ch == q {
                    in_quote = None;
                }
                i += 1;
                continue;
            }
            if ch == '/' && nxt == Some('/') {
                break;
            }
            if ch == '/' && nxt == Some('*') {
                in_block_comment = true;
                i += 2;
                continue;
            }
            if ch == '"' || ch == '\'' || ch == '`' {
                in_quote = Some(ch);
                i += 1;
                continue;
            }
            if ch == '{' {
                depth += 1;
                opened = true;
            } else if ch == '}' && opened {
                depth -= 1;
                if depth == 0 {
                    return Some(idx + 1);
                }
            } else if ch == ';' && !opened {
                return None;
            }
            i += 1;
        }
    }
    None
}

/// Extract language-agnostic symbol headers with `L{start}-{end} ({n}L)` spans.
fn generic_outline(lines: &[String]) -> Vec<String> {
    let mut syms: Vec<(usize, usize, String)> = Vec::new();
    let re = generic_sym_re();
    for (idx, line) in lines.iter().enumerate() {
        if let Some(caps) = re.captures(line) {
            let ind_width = expandtabs4_len(caps.name("indent").map(|m| m.as_str()).unwrap_or(""));
            let mut sig = py_strip(line);
            if char_len(&sig) > 100 {
                sig = format!("{}...", take_chars(&sig, 97));
            }
            syms.push((idx + 1, ind_width, sig));
        }
    }
    let eof = lines.len();
    let mut out = Vec::with_capacity(syms.len());
    for (i, &(start, ind_width, ref sig)) in syms.iter().enumerate() {
        let mut end = match find_brace_end(lines, start, 5) {
            Some(e) => e.min(eof).max(start),
            None => {
                let mut e = eof;
                for &(next_start, next_ind, _) in &syms[i + 1..] {
                    if next_ind <= ind_width {
                        e = next_start.saturating_sub(1).max(start);
                        break;
                    }
                }
                e
            }
        };
        if end < start {
            end = start;
        }
        let prefix = if ind_width >= 2 { "  " } else { "" };
        let span = end - start + 1;
        out.push(format!("{prefix}L{start}-{end} ({span}L): {sig}"));
    }
    out
}

fn json_py_type_extra(v: &Value) -> (&'static str, String) {
    match v {
        Value::Object(m) => ("dict", format!("({})", m.len())),
        Value::Array(a) => ("list", format!("({})", a.len())),
        Value::String(s) => ("str", format!("({})", char_len(s))),
        Value::Bool(_) => ("bool", String::new()),
        Value::Null => ("NoneType", String::new()),
        Value::Number(n) => {
            if n.is_i64() || n.is_u64() {
                ("int", String::new())
            } else {
                ("float", String::new())
            }
        }
    }
}

/// Extract compact structural outline with `L{start}-{end}` spans for Markdown, JSON, YAML, or TOML.
fn structured_outline(ext: &str, text: &str, lines: &[String]) -> Vec<String> {
    let eof = lines.len();
    let mut out = Vec::new();
    if ext == ".md" || ext == ".markdown" {
        let re = md_heading_re();
        let mut headings: Vec<(usize, usize, String)> = Vec::new();
        let mut in_fence = false;
        for (idx, line) in lines.iter().enumerate() {
            let trimmed = line.trim_start_matches(crate::common::is_py_space);
            if trimmed.starts_with("```") || trimmed.starts_with("~~~") {
                in_fence = !in_fence;
                continue;
            }
            if in_fence {
                continue;
            }
            if let Some(caps) = re.captures(line) {
                let level = caps.get(1).map(|m| m.as_str().len()).unwrap_or(1);
                let title = caps.get(2).map(|m| take_chars(m.as_str(), 90)).unwrap_or("");
                headings.push((idx + 1, level, title.to_string()));
            }
        }
        for (i, &(s, level, ref title)) in headings.iter().enumerate() {
            let mut e = eof;
            for &(next_s, next_level, _) in &headings[i + 1..] {
                if next_level <= level {
                    e = next_s.saturating_sub(1).max(s);
                    break;
                }
            }
            out.push(format!("L{s}-{e}: {} {title}", "#".repeat(level)));
        }
        return out;
    }
    if ext == ".json" {
        let parsed_val = serde_json::from_str::<Value>(text).ok();
        if let Some(Value::Array(ref arr)) = parsed_val {
            out.push(format!("Array[{}]", arr.len()));
            if let Some(Value::Object(first)) = arr.first() {
                let keys: Vec<&str> = first.keys().take(20).map(|s| s.as_str()).collect();
                out.push(format!("  item[0] keys: {}", keys.join(", ")));
            }
            return out;
        }
        let first_non_ws = text.trim_start_matches(crate::common::is_py_space).chars().next();
        if first_non_ws == Some('{') {
            let re = json_key_re();
            let mut raw_keys: Vec<(usize, usize, String)> = Vec::new();
            for (idx, line) in lines.iter().enumerate() {
                if let Some(caps) = re.captures(line) {
                    let ind_len = expandtabs4_len(caps.get(1).map(|m| m.as_str()).unwrap_or(""));
                    let key = caps.get(2).map(|m| m.as_str()).unwrap_or("").to_string();
                    raw_keys.push((idx + 1, ind_len, key));
                }
            }
            if !raw_keys.is_empty() {
                let target_ind = raw_keys
                    .iter()
                    .filter(|(_, ind, _)| *ind > 0)
                    .map(|(_, ind, _)| *ind)
                    .min()
                    .unwrap_or(0);
                let top_keys: Vec<(usize, &str)> = raw_keys
                    .iter()
                    .filter(|(_, ind, _)| *ind == target_ind)
                    .map(|(idx, _, k)| (*idx, k.as_str()))
                    .collect();
                for (i, &(s, k)) in top_keys.iter().take(80).enumerate() {
                    let e = if i + 1 < top_keys.len() {
                        top_keys[i + 1].0.saturating_sub(1).max(s)
                    } else {
                        eof
                    };
                    if let Some(Value::Object(ref obj)) = parsed_val {
                        if let Some(v) = obj.get(k) {
                            let (vtype, extra) = json_py_type_extra(v);
                            out.push(format!("L{s}-{e}: \"{k}\": {vtype}{extra}"));
                            continue;
                        }
                    }
                    out.push(format!("L{s}-{e}: \"{k}\""));
                }
                if top_keys.len() > 80 {
                    out.push(format!("  ... (+{} more keys)", top_keys.len() - 80));
                }
                return out;
            }
        }
        if let Some(Value::Object(ref obj)) = parsed_val {
            for (k, v) in obj.iter().take(80) {
                let (vtype, extra) = json_py_type_extra(v);
                out.push(format!("  \"{k}\": {vtype}{extra}"));
            }
            if obj.len() > 80 {
                out.push(format!("  ... (+{} more keys)", obj.len() - 80));
            }
        }
        return out;
    }
    if ext == ".yaml" || ext == ".yml" {
        let re = yaml_top_key_re();
        let mut entries: Vec<(usize, String)> = Vec::new();
        for (idx, line) in lines.iter().enumerate() {
            if let Some(caps) = re.captures(line) {
                if let Some(m) = caps.get(1) {
                    entries.push((idx + 1, m.as_str().to_string()));
                }
            }
        }
        for (i, &(s, ref key)) in entries.iter().enumerate() {
            let e = if i + 1 < entries.len() {
                entries[i + 1].0.saturating_sub(1).max(s)
            } else {
                eof
            };
            out.push(format!("L{s}-{e}: {key}:"));
        }
        return out;
    }
    if ext == ".toml" {
        let re = toml_section_re();
        let mut sections: Vec<(usize, String)> = Vec::new();
        for (idx, line) in lines.iter().enumerate() {
            if let Some(caps) = re.captures(line) {
                if let Some(m) = caps.get(1) {
                    sections.push((idx + 1, m.as_str().to_string()));
                }
            }
        }
        for (i, &(s, ref sec)) in sections.iter().enumerate() {
            let e = if i + 1 < sections.len() {
                sections[i + 1].0.saturating_sub(1).max(s)
            } else {
                eof
            };
            out.push(format!("L{s}-{e}: {sec}"));
        }
        return out;
    }
    out
}

/// Build a compact skeleton denial reason backed by native `ccr::put`, returning `(reason, ccr_ref)`.
fn build_outline_skeleton_reason(
    file_name: &str,
    text: &str,
    lines: &[String],
    outline: &[String],
    max_reason_chars: usize,
) -> Option<(String, String)> {
    if outline.len() < 3 {
        return None;
    }
    let mut body = outline.join("\n");
    let ccr_ref = ccr::put(text).unwrap_or_default();
    let text_chars = char_len(text);
    let approx_tokens = format_commas(text_chars / 4);
    let header = format!(
        "[trimtok auto-skeleton] {file_name} ({} lines, {:.1} KB, ~{approx_tokens} tokens)\nWhole-file read intercepted to save context. Request targeted <=150L slices via read_file(StartLine=..., EndLine=...), or repeat the same read_file call once to read raw.",
        lines.len(),
        (text_chars as f64) / 1024.0,
    );
    let footer = if ccr_ref.is_empty() {
        String::new()
    } else {
        format!("\nCCR ref: {ccr_ref}")
    };
    let budget = max_reason_chars
        .saturating_sub(char_len(&header) + char_len(&footer) + 64)
        .max(800);
    if char_len(&body) > budget {
        let truncated = take_chars(&body, budget).trim_end_matches(crate::common::is_py_space);
        body = format!(
            "{truncated}\n... [outline truncated; use StartLine/EndLine to inspect]"
        );
    }
    let reason = format!("{header}\n\n{body}{footer}");
    if (char_len(&reason) as f64) >= (text_chars as f64) * 0.65 {
        return None;
    }
    Some((reason, ccr_ref))
}

/// Scan up to 800 lines from `start_line..=req_end` and return
/// `(eff_end, max_line_bytes, max_line_no, slice_bytes, slice_chars)`.
fn inspect_slice_metrics(
    path: &Path,
    start_line: i64,
    req_end: Option<i64>,
) -> (i64, usize, i64, usize, usize) {
    let hard_end = req_end.unwrap_or(start_line + 799);
    let mut eff_end = start_line - 1;
    let mut max_line_bytes: usize = 0;
    let mut max_line_no: i64 = start_line;
    let mut slice_bytes: usize = 0;
    let mut slice_chars: usize = 0;
    let Ok(file) = File::open(path) else {
        return (start_line, 0, start_line, 0, 0);
    };
    let mut reader = BufReader::with_capacity(64 * 1024, file);
    let mut buf: Vec<u8> = Vec::new();
    let mut idx: i64 = 0;
    loop {
        buf.clear();
        let Ok(n) = reader.read_until(b'\n', &mut buf) else {
            break;
        };
        if n == 0 {
            break;
        }
        idx += 1;
        if idx < start_line {
            continue;
        }
        eff_end = idx;
        slice_bytes += n;
        slice_chars += if buf.is_ascii() {
            n
        } else {
            String::from_utf8_lossy(&buf).chars().count()
        };
        if n > max_line_bytes {
            max_line_bytes = n;
            max_line_no = idx;
        }
        if idx >= hard_end {
            break;
        }
    }
    (
        eff_end.max(start_line),
        max_line_bytes,
        max_line_no,
        slice_bytes,
        slice_chars,
    )
}

/// Return true when `key` carries a valid `warned=true` retry override within `dup_window`.
fn is_valid_warned_retry(
    seen: &Map<String, Value>,
    key: &str,
    file_mtime_ns: i64,
    step_idx: i64,
    dup_window: i64,
) -> bool {
    seen.get(key)
        .and_then(|v| v.as_object())
        .is_some_and(|prev| {
            prev.get("mtime_ns").and_then(|x| x.as_i64()) == Some(file_mtime_ns)
                && prev.get("warned").and_then(|x| x.as_bool()).unwrap_or(false)
                && (0..=dup_window).contains(&(step_idx - py_int_value(prev.get("step"))))
        })
}

/// Return true when a recent skeleton denial for `norm_path` matches `mtime_ns` within `window_s`.
fn is_recent_skeleton_followup(
    seen: &Map<String, Value>,
    norm_path: &str,
    file_mtime_ns: i64,
    now_secs: i64,
    window_s: i64,
) -> bool {
    let skel_key = format!("skel:{}", norm_path);
    seen.get(&skel_key)
        .and_then(|v| v.as_object())
        .is_some_and(|sk| {
            sk.get("mtime_ns").and_then(|x| x.as_i64()) == Some(file_mtime_ns)
                && sk
                    .get("ts")
                    .and_then(|x| x.as_f64())
                    .is_some_and(|ts| (0..=window_s).contains(&(now_secs - ts as i64)))
        })
}

/// Find an exact, strictly-containing, or contiguous-union recent read covering `[start, end]`.
fn find_covering_read(
    seen: &Map<String, Value>,
    norm_path: &str,
    start_line: i64,
    eff_end: i64,
    file_mtime_ns: i64,
    step_idx: i64,
    dup_window: i64,
) -> Option<(String, Value)> {
    let exact_key = format!("{}|{}|{}", norm_path, start_line, eff_end);
    if let Some(prev) = seen.get(&exact_key).and_then(|v| v.as_object()) {
        let pm = prev.get("mtime_ns").and_then(|v| v.as_i64()).unwrap_or(-1);
        let ps = py_int_value(prev.get("step"));
        if pm == file_mtime_ns && (0..=dup_window).contains(&(step_idx - ps)) {
            return Some((exact_key, Value::Object(prev.clone())));
        }
    }
    let prefix = format!("{}|", norm_path);
    let mut intervals: Vec<(i64, i64, String, Value)> = Vec::new();
    for (k, v) in seen {
        if !k.starts_with(&prefix) {
            continue;
        }
        let Some(prev) = v.as_object() else {
            continue;
        };
        let pm = prev.get("mtime_ns").and_then(|x| x.as_i64()).unwrap_or(-1);
        let ps = py_int_value(prev.get("step"));
        if pm != file_mtime_ns || !(0..=dup_window).contains(&(step_idx - ps)) {
            continue;
        }
        let mut parts = k[prefix.len()..].split('|');
        let (Some(s_str), Some(e_str), None) = (parts.next(), parts.next(), parts.next()) else {
            continue;
        };
        let (Ok(s), Ok(e)) = (s_str.parse::<i64>(), e_str.parse::<i64>()) else {
            continue;
        };
        if s <= start_line && e >= eff_end {
            return Some((k.clone(), Value::Object(prev.clone())));
        }
        if e >= start_line - 1 && s <= eff_end + 1 {
            intervals.push((s, e, k.clone(), Value::Object(prev.clone())));
        }
    }
    if intervals.len() < 2 {
        return None;
    }
    intervals.sort_by_key(|t| (t.0, std::cmp::Reverse(t.1)));
    let (mut cur_s, mut cur_e) = (intervals[0].0, intervals[0].1);
    let mut covering: Vec<(String, Value)> =
        vec![(intervals[0].2.clone(), intervals[0].3.clone())];
    for (s, e, k, v) in intervals.into_iter().skip(1) {
        if s <= cur_e + 1 {
            if e > cur_e {
                cur_e = e;
                covering.push((k, v));
            }
        } else {
            if cur_s <= start_line && cur_e >= eff_end {
                break;
            }
            cur_s = s;
            cur_e = e;
            covering.clear();
            covering.push((k, v));
        }
    }
    if cur_s <= start_line && cur_e >= eff_end {
        let any_warned = covering.iter().any(|(_, ent)| {
            ent.get("warned")
                .and_then(|x| x.as_bool())
                .unwrap_or(false)
        });
        let (anchor_k, mut anchor_v) = covering.into_iter().next()?;
        if any_warned {
            if let Some(obj) = anchor_v.as_object_mut() {
                obj.insert("warned".to_string(), json!(true));
            }
        }
        return Some((anchor_k, anchor_v));
    }
    None
}

/// Resolve `scripts/agy_pre_read_gate.py` relative to the running hook binary.
fn resolve_python_read_gate() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    let cand = exe.parent()?.parent()?.join("scripts").join("agy_pre_read_gate.py");
    cand.is_file().then_some(cand)
}

/// Delegate lockfile, giant-line spill, or whole-file skeleton reads to Python
/// with a hard fail-open deadline so stalled Python startups never block PreToolUse.
fn delegate_python(raw_stdin: &str) -> Value {
    use std::io::Read;
    use std::thread;
    use std::time::Duration;

    let allow = json!({"decision": "allow"});
    let Some(script) = resolve_python_read_gate() else {
        return allow;
    };
    let timeout_ms = env_int("TRIMTOK_AGY_READ_GATE_TIMEOUT_MS", 1500, 100) as u64;
    let deadline = Instant::now() + Duration::from_millis(timeout_ms);
    let python = resolve_python();
    let Ok(mut child) = Command::new(python)
        .arg(script)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
    else {
        return allow;
    };
    let stdin_writer = child.stdin.take().map(|mut stdin| {
        let buf = raw_stdin.as_bytes().to_vec();
        thread::spawn(move || {
            let _ = stdin.write_all(&buf);
        })
    });
    let stdout_reader = child.stdout.take().map(|mut stdout| {
        thread::spawn(move || {
            let mut out = Vec::new();
            let _ = stdout.read_to_end(&mut out);
            out
        })
    });
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return allow;
                }
                thread::sleep(Duration::from_millis(10));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return allow;
            }
        }
    };
    if let Some(h) = stdin_writer {
        let _ = h.join();
    }
    let out_bytes = stdout_reader
        .and_then(|h| h.join().ok())
        .unwrap_or_default();
    if !status.success() {
        return allow;
    }
    serde_json::from_slice::<Value>(&out_bytes).unwrap_or(allow)
}

/// Parse an optional integer tool argument, matching Python's `int(val)` handling.
fn opt_i64(args: &Map<String, Value>, primary: &str, fallback: &str) -> Option<i64> {
    let v = args.get(primary).or_else(|| args.get(fallback))?;
    if v.is_null() {
        return None;
    }
    if let Some(n) = v.as_i64() {
        return Some(n);
    }
    if let Some(s) = v.as_str() {
        return s.trim().parse::<i64>().ok();
    }
    None
}

/// Handle a `read_file`/`view_file` PreToolUse payload in Rust, delegating CCR/AST paths to Python.
pub fn handle(payload: &Map<String, Value>, raw_stdin: &str) -> Value {
    let allow = json!({"decision": "allow"});
    if is_disabled(Some("TRIMTOK_AGY_READ_GATE")) {
        return allow;
    }
    let Some(call) = payload.get("toolCall").and_then(|v| v.as_object()) else {
        return allow;
    };
    let name = py_strip(call.get("name").and_then(|v| v.as_str()).unwrap_or(""));
    if name != "read_file" && name != "view_file" {
        return allow;
    }
    let Some(args) = call.get("args").and_then(|v| v.as_object()) else {
        return allow;
    };
    if args.get("ByteOffset").is_some_and(|v| !v.is_null())
        || args.get("ContentOffset").is_some_and(|v| !v.is_null())
    {
        return allow;
    }
    let raw_path = ["Path", "AbsolutePath", "path"]
        .iter()
        .find_map(|k| args.get(*k).and_then(|v| v.as_str()).map(py_strip))
        .unwrap_or_default();
    if raw_path.is_empty() {
        return allow;
    }
    let resolved = resolve_tool_path(&raw_path, payload);
    let path = PathBuf::from(&resolved);
    if !path.is_file() {
        return allow;
    }
    let ext = file_ext_lower(&path);
    if SKIP_MEDIA_BINARY_EXTS.contains(&ext.as_str()) {
        return allow;
    }

    let started = Instant::now();
    let Ok(meta) = fs::metadata(&path) else {
        return allow;
    };
    let file_size = meta.len() as i64;
    let file_mtime_ns = mtime_ns(&meta);
    let conv_id = payload
        .get("conversationId")
        .and_then(|v| v.as_str())
        .map(py_strip)
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "__default__".to_string());
    let norm_path = normcase_abspath(&resolved);
    let cpath = conv_state_path(&conv_id);
    let lock_path = PathBuf::from(format!("{}.lock", path_str(&cpath)));
    let dup_window = env_int("TRIMTOK_AGY_DUP_WINDOW", 15, 1);
    let dedupe_enabled = env_bool("TRIMTOK_AGY_DEDUPE", true);
    let file_name = py_basename(&resolved);
    let now_s = unix_secs();
    let now_f = unix_secs_f64();
    let mut resolved_step: Option<i64> = None;

    // 1. Lockfiles & minified bundles (>= 4 KB): handled natively in Rust with ccr::put.
    let mut noise_retry = false;
    if is_high_noise_file(&path) && file_size >= 4096 {
        let noise_key = format!("noise:{}", norm_path);
        let consumed = {
            let _lock = FileLock::acquire(&lock_path);
            let mut state = parse_conv_state(&load_json_dict(&cpath));
            let step_idx = resolve_step_index(&mut state, payload.get("stepIdx"));
            let mut seen = state
                .get("seen_reads")
                .and_then(|v| v.as_object())
                .cloned()
                .unwrap_or_default();
            let is_retry =
                is_valid_warned_retry(&seen, &noise_key, file_mtime_ns, step_idx, dup_window);
            if is_retry {
                seen.remove(&noise_key);
            } else {
                seen.insert(
                    noise_key,
                    json!({"mtime_ns": file_mtime_ns, "step": step_idx, "warned": true}),
                );
            }
            state.insert("seen_reads".to_string(), Value::Object(seen));
            save_conv_state(&cpath, &state);
            resolved_step = Some(step_idx);
            is_retry
        };
        if !consumed {
            let Some(text) = read_text_universal(&path) else {
                return allow;
            };
            let lines = py_splitlines(&text);
            let ccr_ref = ccr::put(&text).unwrap_or_default();
            let head = lines
                .iter()
                .take(8)
                .map(|ln| take_chars(ln, 160))
                .collect::<Vec<_>>()
                .join("\n");
            let tail = if lines.len() > 12 {
                lines[lines.len() - 4..]
                    .iter()
                    .map(|ln| take_chars(ln, 160))
                    .collect::<Vec<_>>()
                    .join("\n")
            } else {
                String::new()
            };
            let omitted = lines.len().saturating_sub(12);
            let preview = if !tail.is_empty() {
                format!("{head}\n... [{} lines omitted] ...\n{tail}", format_commas(omitted))
            } else {
                head
            };
            let footer = if !ccr_ref.is_empty() {
                format!("\nCCR ref: {ccr_ref}")
            } else {
                String::new()
            };
            let text_chars = char_len(&text);
            let reason = format!(
                "[trimtok lockfile gate] {} ({} lines, {:.1} KB) is a high-noise lockfile or minified bundle.\nUse targeted grep_search or trimtok_retrieve instead, or retry once to read raw.\n\n{}{}",
                file_name,
                format_commas(lines.len()),
                (text_chars as f64) / 1024.0,
                preview,
                footer
            );
            let ms = started.elapsed().as_secs_f64() * 1000.0;
            ccr::log_agy_event_with_hash(
                "tool",
                "read_file",
                "ok",
                text_chars as i64,
                char_len(&reason) as i64,
                ms,
                Some("lockfile_gate"),
                "lockfile",
                None,
                &ccr_ref,
            );
            return json!({"decision": "deny", "reason": reason});
        }
        noise_retry = true;
    }

    let start_opt = opt_i64(args, "StartLine", "start_line");
    let end_opt = opt_i64(args, "EndLine", "end_line");
    let is_bounded = start_opt.is_some() || end_opt.is_some();
    let start_line = start_opt.unwrap_or(1).max(1);
    if let Some(req_end) = end_opt {
        if req_end < start_line {
            return allow;
        }
    }

    let single_line_limit = env_int("TRIMTOK_AGY_SINGLE_LINE_BYTES", 20_480, 2048) as usize;
    let min_bytes = env_int("TRIMTOK_AGY_READ_MIN_BYTES", 32_768, 1024);
    let min_lines = env_int("TRIMTOK_AGY_READ_MIN_LINES", 800, 50);
    let max_reason_chars = env_int("TRIMTOK_AGY_READ_MAX_CHARS", 5500, 800) as usize;
    let (eff_end, max_line_bytes, max_line_no, slice_bytes, slice_chars) =
        inspect_slice_metrics(&path, start_line, end_opt);

    // 2. Giant single-line spill guard (>20 KB): handled natively in Rust with ccr::put.
    let mut single_line_retry = false;
    if max_line_bytes > single_line_limit && !noise_retry {
        let sl_key = format!("single_line:{}|{}", norm_path, start_line);
        let consumed = {
            let _lock = FileLock::acquire(&lock_path);
            let mut state = parse_conv_state(&load_json_dict(&cpath));
            let step_idx = match resolved_step {
                Some(s) => s,
                None => resolve_step_index(&mut state, payload.get("stepIdx")),
            };
            let mut seen = state
                .get("seen_reads")
                .and_then(|v| v.as_object())
                .cloned()
                .unwrap_or_default();
            let is_retry =
                is_valid_warned_retry(&seen, &sl_key, file_mtime_ns, step_idx, dup_window);
            if is_retry {
                seen.remove(&sl_key);
            } else {
                seen.insert(
                    sl_key,
                    json!({"mtime_ns": file_mtime_ns, "step": step_idx, "warned": true}),
                );
            }
            state.insert("seen_reads".to_string(), Value::Object(seen));
            save_conv_state(&cpath, &state);
            resolved_step = Some(step_idx);
            is_retry
        };
        if !consumed {
            let kb = (max_line_bytes as f64) / 1024.0;
            let ccr_ref = if file_size <= 2_000_000 {
                read_text_universal(&path)
                    .and_then(|t| ccr::put(&t))
                    .unwrap_or_default()
            } else {
                String::new()
            };
            let footer = if !ccr_ref.is_empty() {
                format!(" CCR ref: {ccr_ref}")
            } else {
                String::new()
            };
            let reason = format!(
                "[trimtok spill guard] Line {} of {} is a single {:.1} KB line (minified file or spilled tool output). Use ByteOffset, filter with Python/grep_search, or retry once to read raw.{}",
                max_line_no, file_name, kb, footer
            );
            let ms = started.elapsed().as_secs_f64() * 1000.0;
            ccr::log_agy_event_with_hash(
                "tool",
                "read_file",
                "ok",
                (max_line_bytes as i64).min(46_080),
                char_len(&reason) as i64,
                ms,
                Some("single_line_guard"),
                "dense",
                None,
                &ccr_ref,
            );
            return json!({"decision": "deny", "reason": reason});
        }
        single_line_retry = true;
    }

    // 3. Whole-file skeleton candidate (>=32 KB code/structured, skipped after lockfile/spill retry).
    let is_code = CODE_EXTS.contains(&ext.as_str());
    let is_structured = STRUCTURED_EXTS.contains(&ext.as_str());
    if !is_bounded
        && !noise_retry
        && !single_line_retry
        && file_size >= min_bytes
        && (is_code || is_structured)
    {
        let skel_key = format!("skel:{}", norm_path);
        let skel_retry = {
            let _lock = FileLock::acquire(&lock_path);
            let mut state = parse_conv_state(&load_json_dict(&cpath));
            let mut seen = state
                .get("seen_reads")
                .and_then(|v| v.as_object())
                .cloned()
                .unwrap_or_default();
            let hit = seen
                .get(&skel_key)
                .and_then(|v| v.as_object())
                .is_some_and(|sk| {
                    sk.get("mtime_ns").and_then(|x| x.as_i64()) == Some(file_mtime_ns)
                        && (now_f - sk.get("ts").and_then(|x| x.as_f64()).unwrap_or(0.0)) <= 60.0
                });
            if hit {
                seen.remove(&skel_key);
                let step_idx = match resolved_step {
                    Some(s) => s,
                    None => resolve_step_index(&mut state, payload.get("stepIdx")),
                };
                state.insert("seen_reads".to_string(), Value::Object(seen));
                save_conv_state(&cpath, &state);
                resolved_step = Some(step_idx);
                true
            } else {
                false
            }
        };
        if skel_retry {
            let ms = started.elapsed().as_secs_f64() * 1000.0;
            log_agy_event(&AgyEvent {
                hook: "tool",
                cmd: "read_file",
                gate: "override_repeat",
                before: file_size,
                after: file_size,
                ms,
                kind: None,
                shape: "code",
                reason: Some("repeat_within_60s"),
            });
        } else if is_structured || count_lines_up_to(&path, min_lines) >= min_lines {
            if ext == ".py" {
                return delegate_python(raw_stdin);
            }
            if let Some(text) = read_text_universal(&path) {
                let lines = py_splitlines(&text);
                let outline = if is_structured {
                    structured_outline(&ext, &text, &lines)
                } else {
                    generic_outline(&lines)
                };
                if outline.len() >= 3 {
                    if let Some((reason, ccr_ref)) =
                        build_outline_skeleton_reason(&file_name, &text, &lines, &outline, max_reason_chars)
                    {
                        {
                            let _lock = FileLock::acquire(&lock_path);
                            let mut state = parse_conv_state(&load_json_dict(&cpath));
                            let step_idx = match resolved_step {
                                Some(s) => s,
                                None => resolve_step_index(&mut state, payload.get("stepIdx")),
                            };
                            let mut seen = state
                                .get("seen_reads")
                                .and_then(|v| v.as_object())
                                .cloned()
                                .unwrap_or_default();
                            seen.insert(
                                skel_key,
                                json!({
                                    "mtime_ns": file_mtime_ns,
                                    "step": step_idx,
                                    "ts": unix_secs_f64(),
                                }),
                            );
                            state.insert("seen_reads".to_string(), Value::Object(seen));
                            save_conv_state(&cpath, &state);
                        }
                        let ms = started.elapsed().as_secs_f64() * 1000.0;
                        ccr::log_agy_event_with_hash(
                            "tool",
                            "read_file",
                            "ok",
                            char_len(&text) as i64,
                            char_len(&reason) as i64,
                            ms,
                            Some("file_skeleton"),
                            if is_code { "code" } else { "structured" },
                            None,
                            &ccr_ref,
                        );
                        return json!({"decision": "deny", "reason": reason});
                    }
                } else if is_code {
                    return delegate_python(raw_stdin);
                }
            }
        }
    }

    // 4. Fast Rust path: bounded slices + small/short whole files with duplicate read dedupe.
    let mut dup_reason: Option<String> = None;
    let mut dedupe_override = false;
    let mut followup_chars: Option<i64> = None;

    {
        let _lock = FileLock::acquire(&lock_path);
        let mut state = parse_conv_state(&load_json_dict(&cpath));
        let step_idx = match resolved_step {
            Some(s) => s,
            None => resolve_step_index(&mut state, payload.get("stepIdx")),
        };
        if dedupe_enabled {
            let read_key = format!("{}|{}|{}", norm_path, start_line, eff_end);
            let mut seen = state
                .get("seen_reads")
                .and_then(|v| v.as_object())
                .cloned()
                .unwrap_or_default();
            if let Some((matched_key, prev_val)) = find_covering_read(
                &seen,
                &norm_path,
                start_line,
                eff_end,
                file_mtime_ns,
                step_idx,
                dup_window,
            ) {
                if matched_key == read_key {
                    let warned = prev_val
                        .get("warned")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false);
                    if !warned {
                        let mut updated = prev_val.as_object().cloned().unwrap_or_default();
                        updated.insert("warned".to_string(), json!(true));
                        seen.insert(matched_key, Value::Object(updated));
                        dup_reason = Some(format!(
                            "[trimtok read dedupe] Unchanged lines {}-{} of {} were just read recently and are already in active context. Reuse them, read a different range, or retry once if needed.",
                            start_line, eff_end, file_name
                        ));
                    } else {
                        dedupe_override = true;
                    }
                } else {
                    let subwarn_key = format!("subwarn:{}|{}|{}", norm_path, start_line, eff_end);
                    let already =
                        is_valid_warned_retry(&seen, &subwarn_key, file_mtime_ns, step_idx, dup_window);
                    if !already {
                        seen.insert(
                            subwarn_key,
                            json!({"mtime_ns": file_mtime_ns, "step": step_idx, "warned": true}),
                        );
                        dup_reason = Some(format!(
                            "[trimtok read dedupe] Unchanged lines {}-{} of {} are already covered by recent reads in active context. Reuse them, read a different range, or retry once if needed.",
                            start_line, eff_end, file_name
                        ));
                    } else {
                        seen.remove(&subwarn_key);
                        dedupe_override = true;
                    }
                }
            }
            if dup_reason.is_none() {
                if is_bounded
                    && is_recent_skeleton_followup(&seen, &norm_path, file_mtime_ns, now_s, 300)
                {
                    followup_chars = Some(slice_chars as i64);
                }
                seen.insert(
                    read_key,
                    json!({"mtime_ns": file_mtime_ns, "step": step_idx, "warned": false}),
                );
                if seen.len() > MAX_TRACKED_READS {
                    let mut entries: Vec<(String, i64)> = seen
                        .iter()
                        .map(|(k, v)| (k.clone(), py_int_value(v.get("step"))))
                        .collect();
                    entries.sort_by_key(|t| t.1);
                    let drop_n = seen.len() - MAX_TRACKED_READS;
                    for (old_k, _) in entries.into_iter().take(drop_n) {
                        seen.remove(&old_k);
                    }
                }
            }
            state.insert("seen_reads".to_string(), Value::Object(seen));
        }
        save_conv_state(&cpath, &state);
    }

    if let Some(reason) = dup_reason {
        let ms = started.elapsed().as_secs_f64() * 1000.0;
        log_agy_event(&AgyEvent {
            hook: "tool",
            cmd: "read_file",
            gate: "ok",
            before: (slice_bytes as i64).max(1),
            after: char_len(&reason) as i64,
            ms,
            kind: Some("read_dedupe"),
            shape: "dedupe",
            reason: None,
        });
        return json!({"decision": "deny", "reason": reason});
    }
    if dedupe_override {
        let ms = started.elapsed().as_secs_f64() * 1000.0;
        log_agy_event(&AgyEvent {
            hook: "tool",
            cmd: "read_file",
            gate: "override_repeat",
            before: (slice_bytes as i64).max(1),
            after: (slice_bytes as i64).max(1),
            ms,
            kind: Some("read_dedupe_override"),
            shape: "dedupe",
            reason: None,
        });
    }
    if let Some(chars) = followup_chars {
        let ms = started.elapsed().as_secs_f64() * 1000.0;
        let shape = if is_code { "code" } else { "structured" };
        log_agy_event(&AgyEvent {
            hook: "retrieve_out",
            cmd: "read_file_followup",
            gate: "followup",
            before: chars,
            after: chars,
            ms,
            kind: Some("skeleton_followup"),
            shape,
            reason: None,
        });
    }
    allow
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn detects_skeleton_followup_window() {
        let mut seen = Map::new();
        seen.insert(
            "skel:a.py".to_string(),
            json!({"mtime_ns": 9, "step": 1, "ts": 1000.0}),
        );
        assert!(is_recent_skeleton_followup(&seen, "a.py", 9, 1200, 300));
        assert!(!is_recent_skeleton_followup(&seen, "a.py", 9, 1400, 300));
        assert!(!is_recent_skeleton_followup(&seen, "a.py", 10, 1100, 300));
    }

    #[test]
    fn detects_contiguous_union_cover() {
        let mut seen = Map::new();
        seen.insert(
            "a.py|1|100".to_string(),
            json!({"mtime_ns": 9, "step": 1, "warned": false}),
        );
        seen.insert(
            "a.py|101|200".to_string(),
            json!({"mtime_ns": 9, "step": 2, "warned": false}),
        );
        assert!(find_covering_read(&seen, "a.py", 50, 150, 9, 3, 15).is_some());
        assert!(find_covering_read(&seen, "a.py", 150, 220, 9, 3, 15).is_none());
    }

    #[test]
    fn propagates_warned_across_contiguous_union() {
        let mut seen = Map::new();
        seen.insert(
            "a.py|1|100".to_string(),
            json!({"mtime_ns": 9, "step": 1, "warned": false}),
        );
        seen.insert(
            "a.py|101|200".to_string(),
            json!({"mtime_ns": 9, "step": 2, "warned": true}),
        );
        let (_, val) = find_covering_read(&seen, "a.py", 50, 150, 9, 3, 15).unwrap();
        assert_eq!(val.get("warned").and_then(|v| v.as_bool()), Some(true));
    }

    #[test]
    fn inspects_utf8_chars_separately_from_bytes() {
        let dir = std::env::temp_dir();
        let path = dir.join(format!("tt_rg_utf8_{}.txt", std::process::id()));
        let content = "\u{0e2a}\u{0e27}\u{0e31}\u{0e2a}\u{0e14}\u{0e35}\n";
        let _ = fs::write(&path, content.as_bytes());
        let (eff_end, _max_b, _max_no, bytes, chars) = inspect_slice_metrics(&path, 1, None);
        let _ = fs::remove_file(&path);
        assert_eq!(eff_end, 1);
        assert_eq!(bytes, content.len());
        assert_eq!(chars, content.chars().count());
        assert!(bytes > chars);
    }

    #[test]
    fn classifies_high_noise_files() {
        assert!(is_high_noise_file(Path::new("package-lock.json")));
        assert!(is_high_noise_file(Path::new("bundle.min.js")));
        assert!(!is_high_noise_file(Path::new("src/main.rs")));
    }
}
