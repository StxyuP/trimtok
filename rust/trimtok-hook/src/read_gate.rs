//! Fast-path Rust PreToolUse read gate (`trimtok-hook read-gate`).
//!
//! Handles kill switches, media/binary bypass, small whole-file bypass, and
//! contiguous-union/sub-slice duplicate read dedupe in pure Rust (~12-15 ms).
//! Delegates lockfile gates, >20 KB single-line spill guards, and whole-file
//! Auto-Skeleton (>=32 KB code/structured) to `agy_pre_read_gate.py` so CPython
//! `ast` ordering and SQLite CCR persistence stay 100% authoritative.

use crate::common::{
    conv_state_path, env_bool, env_int, is_disabled, load_json_dict, log_agy_event,
    normcase_abspath, parse_conv_state, path_str, py_basename, py_int_value, py_strip,
    resolve_step_index, resolve_tool_path, save_conv_state, unix_secs, AgyEvent, FileLock,
    MAX_TRACKED_READS,
};
use crate::pre_tool_use::resolve_python;
use serde_json::{json, Map, Value};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Instant, UNIX_EPOCH};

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

/// Scan up to 800 lines from `start_line..=req_end` and return `(eff_end, max_line_bytes, slice_bytes)`.
fn inspect_slice_metrics(path: &Path, start_line: i64, req_end: Option<i64>) -> (i64, usize, usize) {
    let hard_end = req_end.unwrap_or(start_line + 799);
    let mut eff_end = start_line - 1;
    let mut max_line_bytes: usize = 0;
    let mut slice_bytes: usize = 0;
    let Ok(file) = File::open(path) else {
        return (start_line, 0, 0);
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
        if n > max_line_bytes {
            max_line_bytes = n;
        }
        if idx >= hard_end {
            break;
        }
    }
    (eff_end.max(start_line), max_line_bytes, slice_bytes)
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
        intervals.push((s, e, k.clone(), Value::Object(prev.clone())));
    }
    if intervals.len() < 2 {
        return None;
    }
    intervals.sort_by_key(|t| (t.0, t.1));
    let (mut cur_s, mut cur_e) = (intervals[0].0, intervals[0].1);
    let mut last_hit = (intervals[0].2.clone(), intervals[0].3.clone());
    for (s, e, k, v) in intervals.into_iter().skip(1) {
        if s <= cur_e + 1 {
            if e > cur_e {
                cur_e = e;
            }
            last_hit = (k, v);
            if cur_s <= start_line && cur_e >= eff_end {
                return Some(last_hit);
            }
        } else {
            if cur_s <= start_line && cur_e >= eff_end {
                return Some(last_hit);
            }
            cur_s = s;
            cur_e = e;
            last_hit = (k, v);
        }
    }
    if cur_s <= start_line && cur_e >= eff_end {
        return Some(last_hit);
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

    let Ok(meta) = fs::metadata(&path) else {
        return allow;
    };
    let file_size = meta.len() as i64;
    let file_mtime_ns = mtime_ns(&meta);

    // 1. Lockfiles & minified bundles (>= 4 KB) require CCR + preview in Python.
    if is_high_noise_file(&path) && file_size >= 4096 {
        return delegate_python(raw_stdin);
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
    let (eff_end, max_line_bytes, slice_bytes) = inspect_slice_metrics(&path, start_line, end_opt);

    // 2. Giant single-line spill guard (>20 KB) requires CCR in Python.
    if max_line_bytes > single_line_limit {
        return delegate_python(raw_stdin);
    }

    // 3. Whole-file skeleton candidate (>=32 KB code/structured) delegates to Python for AST/CCR.
    if !is_bounded
        && file_size >= min_bytes
        && (CODE_EXTS.contains(&ext.as_str()) || STRUCTURED_EXTS.contains(&ext.as_str()))
    {
        return delegate_python(raw_stdin);
    }

    // 4. Fast Rust path: bounded slices + small whole files with duplicate read dedupe.
    let started = Instant::now();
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
    let mut dup_reason: Option<String> = None;
    let mut followup_bytes: Option<i64> = None;
    let now_s = unix_secs();

    {
        let _lock = FileLock::acquire(&lock_path);
        let mut state = parse_conv_state(&load_json_dict(&cpath));
        let step_idx = resolve_step_index(&mut state, payload.get("stepIdx"));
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
                    }
                } else {
                    let subwarn_key = format!("subwarn:{}|{}|{}", norm_path, start_line, eff_end);
                    let already = seen
                        .get(&subwarn_key)
                        .and_then(|v| v.as_object())
                        .is_some_and(|p| {
                            p.get("mtime_ns").and_then(|x| x.as_i64()) == Some(file_mtime_ns)
                                && p.get("warned").and_then(|x| x.as_bool()).unwrap_or(false)
                                && (0..=dup_window).contains(&(step_idx - py_int_value(p.get("step"))))
                        });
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
                    }
                }
            }
            if dup_reason.is_none() && is_bounded {
                if is_recent_skeleton_followup(&seen, &norm_path, file_mtime_ns, now_s, 300) {
                    followup_bytes = Some(slice_bytes as i64);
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
            after: reason.len() as i64,
            ms,
            kind: Some("read_dedupe"),
            shape: "dedupe",
            reason: None,
        });
        return json!({"decision": "deny", "reason": reason});
    }
    if let Some(bytes) = followup_bytes {
        let ms = started.elapsed().as_secs_f64() * 1000.0;
        let shape = if CODE_EXTS.contains(&ext.as_str()) {
            "code"
        } else {
            "structured"
        };
        log_agy_event(&AgyEvent {
            hook: "retrieve_out",
            cmd: "read_file_followup",
            gate: "followup",
            before: bytes,
            after: bytes,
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
    fn classifies_high_noise_files() {
        assert!(is_high_noise_file(Path::new("package-lock.json")));
        assert!(is_high_noise_file(Path::new("bundle.min.js")));
        assert!(!is_high_noise_file(Path::new("src/main.rs")));
    }
}
