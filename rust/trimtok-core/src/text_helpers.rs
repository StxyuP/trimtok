//! Pure-text helpers ported from `trimtok/{core,signals,dedup}.py` (Slice A3).
//!
//! All character lengths and slices operate on Unicode scalar values (`char_len`),
//! matching CPython `len(str)` and `str[:N]`, while regexes follow `dialect.rs`.

use crate::dialect::{CI_I, CI_S, WORD, WS};
use crate::error::TtError;
use crate::{
    char_len, deadline_tick, fault_line, fault_sig, is_exempt_str, py_is_space, py_split_whitespace,
    py_word_after, py_word_before, template_scan_batch2_lines,
};
use regex::Regex;
use std::borrow::Cow;
use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;

/// Slice up to `n` Unicode scalar values from the start of `s`.
fn take_chars(s: &str, n: usize) -> &str {
    if n == 0 {
        return "";
    }
    match s.char_indices().nth(n) {
        Some((idx, _)) => &s[..idx],
        None => s,
    }
}

/// Slice up to `n` Unicode scalar values from the end of `s`.
fn take_tail_chars(s: &str, n: usize) -> &str {
    if n == 0 {
        return "";
    }
    match s.char_indices().rev().nth(n - 1) {
        Some((idx, _)) => &s[idx..],
        None => s,
    }
}

// ---------------------------------------------------------------------------
// 1. signals.py pure-text helpers
// ---------------------------------------------------------------------------

fn sentinel_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        let pat = format!(
            r"\[(?:@#[0-9A-Za-z]+(?:x\p{{Nd}}+)?\]|tt:(?:legend\]|[a-z_]+[^{WORD}\]][^\]]*(?:retrieve:[0-9a-f]+|#[0-9A-Za-z]+)))"
        );
        Regex::new(&pat).expect("SENTINEL_RE")
    })
}

/// True when `text` starts with a Trimtok marker on its first line.
pub fn has_marker_head_impl(text: &str) -> bool {
    if text.is_empty() {
        return false;
    }
    let trimmed = text.trim_start_matches(py_is_space);
    let head = take_chars(trimmed, 200).split('\n').next().unwrap_or("");
    sentinel_re().is_match(head)
}

fn ansi_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][AB0]")
            .expect("ANSI_RE")
    })
}

/// Strip ANSI escape sequences when ESC/CSI bytes are present.
pub fn strip_ansi_impl(text: &str) -> Cow<'_, str> {
    if !text.contains('\x1b') && !text.contains('\u{9b}') {
        return Cow::Borrowed(text);
    }
    ansi_re().replace_all(text, "")
}

fn anchor_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        let pat = format!(
            r"([{WORD}\-\./]+\.[a-zA-Z0-9_]+:\p{{Nd}}+)|([A-Za-z]+(?:Error|Exception))|(FAILED|PASSED)|(ERROR:)|(test_[a-zA-Z0-9_]+)"
        );
        Regex::new(&pat).expect("ANCHOR_RE")
    })
}

/// Collect unique navigation anchors (file:line, errors, test names) matching Python `_ANCHOR_RE`.
fn collect_anchors<'a>(text: &'a str) -> HashSet<&'a str> {
    let mut set = HashSet::new();
    for caps in anchor_re().captures_iter(text) {
        let Some(m) = caps.get(0) else { continue };
        let valid = if caps.get(1).is_some() {
            true
        } else if caps.get(4).is_some() {
            // `ERROR:` has a non-word `:` at the end, so Python `\b` after `:` holds iff followed by a word char.
            !py_word_before(text, m.start()) && py_word_after(text, m.end())
        } else {
            !py_word_before(text, m.start()) && !py_word_after(text, m.end())
        };
        if valid {
            set.insert(m.as_str());
        }
    }
    set
}

/// Fraction of navigation anchors in `original` preserved in `candidate` (1.0 when none exist).
pub fn score_anchor_preservation_impl(original: &str, candidate: &str) -> f64 {
    if !original.contains(':')
        && !["Error", "Exception", "FAILED", "PASSED", "ERROR:", "test_"]
            .iter()
            .any(|h| original.contains(h))
    {
        return 1.0;
    }
    let orig_anchors = collect_anchors(original);
    if orig_anchors.is_empty() {
        return 1.0;
    }
    let cand_anchors = collect_anchors(candidate);
    let kept = orig_anchors.intersection(&cand_anchors).count();
    (kept as f64) / (orig_anchors.len() as f64)
}

const SOURCE_CODE_EXTS: &[&str] = &[
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".rs", ".go", ".c", ".h", ".cpp",
    ".cc", ".cxx", ".hpp", ".java", ".kt", ".swift", ".cs", ".rb", ".php", ".scala",
];

fn hotspot_py_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"File "([^"]+)", line (\p{Nd}+)"#).expect("HOTSPOT_PY_RE"))
}

fn hotspot_generic_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        let pat = format!(
            r#"(?:^|[{WS}\(\[\x27"])((?:[a-zA-Z]:[\\/]|/|[a-zA-Z0-9_\-\.]+)[a-zA-Z0-9_\-\./\\]+\.([a-zA-Z0-9_]+)):(\p{{Nd}}+)(?::\p{{Nd}}+)?"#
        );
        Regex::new(&pat).expect("HOTSPOT_GENERIC_RE")
    })
}

fn is_source_ext(ext: &str) -> bool {
    let lower = ext.to_ascii_lowercase();
    SOURCE_CODE_EXTS.contains(&lower.as_str())
}

/// Extract raw `(file_path, line_no)` hotspot candidates from traceback/compiler output.
pub fn extract_traceback_hotspot_hits_impl(text: &str) -> Vec<(String, i64)> {
    if text.is_empty() || (!text.contains("line ") && !text.contains(':')) {
        return Vec::new();
    }
    let mut hits = Vec::new();
    for caps in hotspot_py_re().captures_iter(text) {
        let (Some(pm), Some(lm)) = (caps.get(1), caps.get(2)) else {
            continue;
        };
        let p = pm.as_str().trim_matches(py_is_space);
        if let Some(dot) = p.rfind('.') {
            if is_source_ext(&p[dot..]) {
                if let Ok(ln) = lm.as_str().parse::<i64>() {
                    hits.push((p.to_string(), ln));
                }
            }
        }
    }
    for caps in hotspot_generic_re().captures_iter(text) {
        let (Some(pm), Some(em), Some(lm)) = (caps.get(1), caps.get(2), caps.get(3)) else {
            continue;
        };
        let ext = format!(".{}", em.as_str().to_ascii_lowercase());
        if SOURCE_CODE_EXTS.contains(&ext.as_str()) {
            let p = pm.as_str().trim_matches(py_is_space);
            if let Ok(ln) = lm.as_str().parse::<i64>() {
                hits.push((p.to_string(), ln));
            }
        }
    }
    hits
}

// ---------------------------------------------------------------------------
// 2. core.py pure-text helpers
// ---------------------------------------------------------------------------

fn progress_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        let pat = format!(
            r"^(?:[⠁⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏◐◓◑◒]|[-/\\|][{WS}]*(?:$|\p{{Nd}}+%)|(?:\p{{Nd}}{{1,3}}%|\[\s*\p{{Nd}}+/\p{{Nd}}+\]))",
            WS = WS
        )
        .replace(r"\s*", &format!("[{WS}]*"));
        Regex::new(&pat).expect("PROGRESS_RE")
    })
}

fn noise_head_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        let pat = format!(
            r"(?i)^(?:(npm[{WS}]+not{i}ce)|(?:collect{i}ng|download{i}ng|u{s}{i}ng[{WS}]+cached)[{WS}]+)",
            WS = WS,
            i = CI_I,
            s = CI_S
        );
        Regex::new(&pat).expect("NOISE_HEAD_RE")
    })
}

fn noise_deprecated_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)deprecated").expect("NOISE_DEPRECATED_RE"))
}

fn noise_up_to_date_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        let pat = format!(r"(?i)up[{WS}]+to[{WS}]+date", WS = WS);
        Regex::new(&pat).expect("NOISE_UP_TO_DATE_RE")
    })
}

fn noise_already_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        let pat = format!(
            r"(?i)already[{WS}]+(?:{s}at{i}{s}f{i}ed|{i}n{s}talled)",
            WS = WS,
            i = CI_I,
            s = CI_S
        );
        Regex::new(&pat).expect("NOISE_ALREADY_RE")
    })
}

fn noise_audit_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(&format!(r"(?i)aud{CI_I}t")).expect("NOISE_AUDIT_RE"))
}

fn noise_vuln_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        let pat = format!(
            r"(?i)(vulnerab{i}l{i}t{i}e{s}?)[{WS}]*\([^\n]{{0,80}}\)",
            WS = WS,
            i = CI_I,
            s = CI_S
        );
        Regex::new(&pat).expect("NOISE_VULN_RE")
    })
}

fn has_bounded_word_match(s: &str, first_line_bytes: usize, max_prefix_chars: usize, re: &Regex) -> bool {
    for m in re.find_iter(s) {
        if m.start() > first_line_bytes {
            break;
        }
        if char_len(&s[..m.start()]) <= max_prefix_chars
            && !py_word_before(s, m.start())
            && !py_word_after(s, m.end())
        {
            return true;
        }
    }
    false
}

fn matches_noise_line(s: &str) -> bool {
    if let Some(caps) = noise_head_re().captures(s) {
        if let Some(npm_m) = caps.get(1) {
            if !py_word_after(s, npm_m.end()) {
                return true;
            }
        } else {
            return true;
        }
    }
    let first_line_bytes = s.find('\n').unwrap_or(s.len());
    if has_bounded_word_match(s, first_line_bytes, 200, noise_deprecated_re()) {
        return true;
    }
    if has_bounded_word_match(s, first_line_bytes, 120, noise_up_to_date_re()) {
        return true;
    }
    if has_bounded_word_match(s, first_line_bytes, 120, noise_already_re()) {
        return true;
    }
    for m in noise_audit_re().find_iter(s) {
        if m.start() > first_line_bytes {
            break;
        }
        if char_len(&s[..m.start()]) > 120 || py_word_before(s, m.start()) || py_word_after(s, m.end()) {
            continue;
        }
        let after_audit = &s[m.end()..];
        let same_line_after = after_audit.find('\n').unwrap_or(after_audit.len());
        for vc in noise_vuln_re().captures_iter(after_audit) {
            let (Some(whole), Some(word)) = (vc.get(0), vc.get(1)) else {
                continue;
            };
            if word.start() > same_line_after {
                break;
            }
            if char_len(&after_audit[..word.start()]) <= 80
                && !py_word_before(after_audit, word.start())
                && !py_word_after(after_audit, word.end())
            {
                let _ = whole;
                return true;
            }
        }
    }
    false
}

const NOISE_NEEDLES: &[&str] = &[
    "deprecated",
    "audit",
    "up to date",
    "already ",
    "npm notice",
    "collecting",
    "downloading",
    "using cached",
];

fn is_progress_first_char(c: char) -> bool {
    matches!(
        c,
        '⠁' | '⠋'
            | '⠙'
            | '⠹'
            | '⠸'
            | '⠼'
            | '⠴'
            | '⠦'
            | '⠧'
            | '⠇'
            | '⠏'
            | '◐'
            | '◓'
            | '◑'
            | '◒'
            | '-'
            | '/'
            | '\\'
            | '|'
            | '0'..='9'
            | '['
    )
}

/// Fast-prefiltered progress-spinner / package-manager noise detector (`core._is_progress_or_noise`).
pub fn is_progress_or_noise_impl(line: &str) -> bool {
    let s = line.trim_start_matches(py_is_space);
    let Some(first) = s.chars().next() else {
        return false;
    };
    if is_progress_first_char(first) && progress_re().is_match(s) {
        return true;
    }
    let low = take_chars(s, 260).to_lowercase();
    if NOISE_NEEDLES.iter().any(|n| low.contains(n)) && matches_noise_line(s) {
        return true;
    }
    false
}

fn diff_hunk_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?m)^@@ -\p{Nd}+").expect("DIFF_HUNK_RE"))
}

fn log_sample_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?m)^(?:FAIL|ERROR|ok|PASSED|FAILED|Traceback|  File |panic:|thread '[^\n]*' panicked)")
            .expect("LOG_SAMPLE_RE")
    })
}

fn search_line_colon_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[^:\n]{1,120}:\p{Nd}+:").expect("SEARCH_LINE_COLON_RE"))
}

fn hms_prefix_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\p{Nd}{1,2}:\p{Nd}{2}:\p{Nd}{2}").expect("HMS_PREFIX_RE"))
}

fn is_search_line(line: &str) -> bool {
    let bytes = line.as_bytes();
    let after_drive = if bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && (bytes[2] == b'/' || bytes[2] == b'\\')
    {
        Some(&line[3..])
    } else {
        None
    };
    if let Some(rest) = after_drive {
        if !hms_prefix_re().is_match(rest) && search_line_colon_re().is_match(rest) {
            return true;
        }
    }
    !hms_prefix_re().is_match(line) && search_line_colon_re().is_match(line)
}

/// Pure-text stage of `core.detect_kind`; returns `"diff"`, `"log"`, `"search"`, `"maybe_json"`, or `"text"`.
pub fn detect_kind_text_impl(text: &str) -> &'static str {
    let sample: Cow<'_, str> = if char_len(text) <= 8000 {
        Cow::Borrowed(text)
    } else {
        Cow::Owned(format!(
            "{}\n{}",
            take_chars(text, 4000),
            take_tail_chars(text, 4000)
        ))
    };
    if sample.contains("diff --git") || diff_hunk_re().is_match(&sample) {
        return "diff";
    }
    if log_sample_re().is_match(&sample) {
        return "log";
    }
    let head = take_chars(text, 4000);
    if head.split('\n').any(is_search_line) {
        return "search";
    }
    let stripped = text.trim_matches(py_is_space);
    if char_len(stripped) >= 2
        && ((stripped.starts_with('{') && stripped.ends_with('}'))
            || (stripped.starts_with('[') && stripped.ends_with(']')))
    {
        return "maybe_json";
    }
    "text"
}

const CMD_BUDGETS: &[(&str, i64)] = &[
    ("diff", 200),
    ("log", 200),
    ("test", 200),
    ("pytest", 200),
    ("grep", 80),
    ("rg", 80),
    ("ls", 60),
    ("git log", 60),
    ("git status", 40),
];

/// Port of `core._budget_for`: choose line budget by command verb or payload kind.
pub fn budget_for_impl(command: &str, kind: &str, default: i64) -> i64 {
    let cmd = command.to_lowercase();
    let words: HashSet<&str> = cmd
        .split(|c: char| !c.is_ascii_lowercase() && !c.is_ascii_digit())
        .filter(|t| !t.is_empty())
        .collect();
    for &(verb, budget) in CMD_BUDGETS {
        if let Some((a, b)) = verb.split_once(' ') {
            if words.contains(a) && words.contains(b) {
                return budget;
            }
        }
    }
    for &(verb, budget) in CMD_BUDGETS {
        if !verb.contains(' ') && words.contains(verb) {
            return budget;
        }
    }
    if kind == "diff" || kind == "log" {
        return 200;
    }
    default
}

/// Port of `core._fold_fault_sigs`: collapse repeated fault lines sharing timestamp/session-stripped signature.
pub fn fold_fault_sigs_impl(
    flagged: &[(String, bool)],
    deadline: Option<&dyn Fn() -> Result<(), TtError>>,
    min_group: usize,
) -> Result<(Vec<(String, bool)>, i64), TtError> {
    let mut groups: HashMap<String, Vec<usize>> = HashMap::new();
    for (idx, (line, important)) in flagged.iter().enumerate() {
        if (idx & 511) == 0 {
            deadline_tick(deadline)?;
        }
        if !*important || line.trim_matches(py_is_space).is_empty() {
            continue;
        }
        let key = fault_sig(line);
        if !key.is_empty() {
            groups.entry(key).or_default().push(idx);
        }
    }
    let mut hide: HashSet<usize> = HashSet::new();
    let mut marker_at: HashMap<usize, usize> = HashMap::new();
    for members in groups.values() {
        if members.len() >= min_group {
            for &m in &members[1..members.len() - 1] {
                hide.insert(m);
            }
            if let Some(&last) = members.last() {
                marker_at.insert(last, members.len() - 2);
            }
        }
    }
    if hide.is_empty() && marker_at.is_empty() {
        return Ok((flagged.to_vec(), 0));
    }
    let mut out = Vec::with_capacity(flagged.len());
    let mut hidden: i64 = 0;
    for (idx, item) in flagged.iter().enumerate() {
        if hide.contains(&idx) {
            hidden += 1;
            continue;
        }
        out.push(item.clone());
        if let Some(&count) = marker_at.get(&idx) {
            out.push((format!("[template \u{00d7}{count}]"), false));
        }
    }
    Ok((out, hidden))
}

const WIDE_LINE_MIN: usize = 500;
const WIDE_LINE_HEAD: usize = 220;
const WIDE_LINE_TAIL: usize = 100;
const WIDE_LINE_MIN_OMIT: usize = 160;
const KEEP_PREFIX: &str = "TRIMTOK_KEEP:";

/// Port of `core._fold_wide_lines`: fold huge non-fault lines in 5+ line non-diff/json outputs.
pub fn fold_wide_lines_impl(
    text: &str,
    kind: &str,
    digest: &str,
    deadline: Option<&dyn Fn() -> Result<(), TtError>>,
) -> Result<(String, i64), TtError> {
    if digest.is_empty() || kind == "diff" || kind == "json" || char_len(text) < 2048 {
        return Ok((text.to_string(), 0));
    }
    let lines: Vec<&str> = text.split('\n').collect();
    if lines.len() <= 4 && char_len(text) >= 8192 {
        return Ok((text.to_string(), 0));
    }
    let mut out: Vec<Cow<'_, str>> = lines.iter().map(|&s| Cow::Borrowed(s)).collect();
    let mut folded_chars: i64 = 0;
    for (idx, &ln) in lines.iter().enumerate() {
        if (idx & 255) == 0 {
            deadline_tick(deadline)?;
        }
        let ln_chars = char_len(ln);
        if ln_chars < WIDE_LINE_MIN
            || ln.starts_with("[tt:")
            || ln.starts_with("[@#")
            || ln.starts_with(KEEP_PREFIX)
        {
            continue;
        }
        let head = take_chars(ln, WIDE_LINE_HEAD);
        let tail = take_tail_chars(ln, WIDE_LINE_TAIL);
        let mid_chars = ln_chars.saturating_sub(WIDE_LINE_HEAD + WIDE_LINE_TAIL);
        if mid_chars < WIDE_LINE_MIN_OMIT {
            continue;
        }
        let mid = &ln[head.len()..ln.len() - tail.len()];
        if fault_line(ln) && (fault_line(mid) || mid.starts_with(KEEP_PREFIX)) {
            continue;
        }
        let stub = format!("{head} [... {mid_chars} chars in #{digest} ...] {tail}");
        let stub_chars = char_len(&stub);
        if stub_chars < ln_chars {
            folded_chars += (ln_chars - stub_chars) as i64;
            out[idx] = Cow::Owned(stub);
        }
    }
    if folded_chars <= 0 {
        return Ok((text.to_string(), 0));
    }
    Ok((out.join("\n"), folded_chars))
}

/// Port of `core._window`: balanced HEAD/TAIL window keeping all important lines within `budget`.
pub fn window_lines_impl(flagged: &[(String, bool)], budget: usize) -> (Vec<String>, i64) {
    let n = flagged.len();
    if n <= budget {
        return (flagged.iter().map(|(l, _)| l.clone()).collect(), 0);
    }
    let mut forced = vec![false; n];
    let mut forced_indices = Vec::new();
    for (i, (_, imp)) in flagged.iter().enumerate() {
        if *imp {
            forced[i] = true;
            forced_indices.push(i);
        }
    }
    let head_count = (budget / 4).min(30).max(2);
    let tail_count = (budget / 3).min(40).max(2);
    let head_limit = head_count.min(n);
    let tail_start = n.saturating_sub(tail_count);

    let mut keep = vec![false; n];
    let mut keep_count = 0usize;
    for i in 0..n {
        if forced[i] || i < head_limit || i >= tail_start {
            keep[i] = true;
            keep_count += 1;
        }
    }
    if keep_count > budget {
        keep.fill(false);
        let mut essential_count = 0usize;
        for i in 0..n {
            if forced[i] || i == 0 || i == n.saturating_sub(1) {
                keep[i] = true;
                essential_count += 1;
            }
        }
        if essential_count <= budget {
            let mut rem = budget - essential_count;
            for i in (tail_start..n).rev() {
                if rem == 0 {
                    break;
                }
                if !keep[i] {
                    keep[i] = true;
                    rem -= 1;
                }
            }
            for i in 0..head_limit {
                if rem == 0 {
                    break;
                }
                if !keep[i] {
                    keep[i] = true;
                    rem -= 1;
                }
            }
        } else {
            keep.fill(false);
            let tail_n = (budget / 4).max(2).min(forced_indices.len());
            let head_n = budget.saturating_sub(tail_n).max(1);
            let step = (forced_indices.len() / head_n).max(1);
            for &idx in forced_indices.iter().step_by(step).take(head_n) {
                keep[idx] = true;
            }
            if tail_n > 0 {
                for &idx in &forced_indices[forced_indices.len() - tail_n..] {
                    keep[idx] = true;
                }
            }
            if n > 0 {
                keep[0] = true;
                keep[n - 1] = true;
            }
        }
    } else if keep_count < budget {
        let mut rem = budget - keep_count;
        for flag in &mut keep {
            if rem == 0 {
                break;
            }
            if !*flag {
                *flag = true;
                rem -= 1;
            }
        }
    }

    let mut out = Vec::new();
    let mut dropped: i64 = 0;
    let mut prev: isize = -1;
    for (idx, kept) in keep.iter().enumerate() {
        if !*kept {
            continue;
        }
        let gap = (idx as isize) - prev - 1;
        if gap > 0 {
            out.push(format!("[... {gap} lines omitted ...]"));
            dropped += gap as i64;
        }
        out.push(flagged[idx].0.clone());
        prev = idx as isize;
    }
    (out, dropped)
}

// ---------------------------------------------------------------------------
// 3. dedup.py pure-text helpers
// ---------------------------------------------------------------------------

fn blank_run_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\n{3,}").expect("BLANK_RUN_RE"))
}

/// Port of `dedup.hygiene`: strip trailing spaces/tabs before `\n`/EOF and collapse `\n{3,}` to `\n\n`.
pub fn hygiene_impl(text: &str) -> (String, usize) {
    let has_ws_trail = text.ends_with([' ', '\t']) || text.contains(" \n") || text.contains("\t\n");
    let has_blank_run = text.contains("\n\n\n");
    if !has_ws_trail && !has_blank_run {
        return (text.to_string(), 0);
    }
    let step1: Cow<'_, str> = if has_ws_trail {
        let parts: Vec<&str> = text
            .split('\n')
            .map(|seg| seg.trim_end_matches([' ', '\t']))
            .collect();
        Cow::Owned(parts.join("\n"))
    } else {
        Cow::Borrowed(text)
    };
    let step2: Cow<'_, str> = if step1.contains("\n\n\n") {
        blank_run_re().replace_all(&step1, "\n\n")
    } else {
        step1
    };
    let saved = char_len(text).saturating_sub(char_len(&step2));
    (step2.into_owned(), saved)
}

/// Port of `dedup._fold_intra_repeats`: collapse >=3 identical adjacent lines (trimmed >=40 chars).
pub fn fold_intra_repeats_impl(
    text: &str,
    deadline: Option<&dyn Fn() -> Result<(), TtError>>,
) -> Result<(String, usize), TtError> {
    let lines: Vec<&str> = text.split('\n').collect();
    let n = lines.len();
    if n < 4 {
        return Ok((text.to_string(), 0));
    }
    let mut out: Vec<String> = Vec::with_capacity(n);
    let mut saved: usize = 0;
    let mut i = 0usize;
    while i < n {
        if (i & 511) == 0 {
            deadline_tick(deadline)?;
        }
        let line = lines[i];
        let key = line.trim_matches(py_is_space);
        if key.is_empty()
            || char_len(key) < 40
            || line.starts_with("[tt:")
            || line.starts_with(KEEP_PREFIX)
        {
            out.push(line.to_string());
            i += 1;
            continue;
        }
        let mut j = i + 1;
        while j < n && lines[j].trim_matches(py_is_space) == key {
            j += 1;
        }
        let run = j - i;
        if run >= 3 {
            out.push(line.to_string());
            let marker = format!("[repeated {}x]", run - 1);
            let omitted_chars: usize = lines[i + 1..j].iter().map(|s| char_len(s)).sum();
            saved += omitted_chars.saturating_sub(char_len(&marker));
            out.push(marker);
        } else {
            for &ln in &lines[i..j] {
                out.push(ln.to_string());
            }
        }
        i = j;
    }
    if saved == 0 {
        return Ok((text.to_string(), 0));
    }
    Ok((out.join("\n"), saved))
}

const MAX_TEMPLATE_LINE: usize = 4096;

/// Port of `dedup._fold_intra_templates`: collapse >=3 lines sharing a slot-substituted template.
pub fn fold_intra_templates_impl(
    text: &str,
    owner: Option<&str>,
    deadline: Option<&dyn Fn() -> Result<(), TtError>>,
) -> Result<(String, i64), TtError> {
    let lines: Vec<&str> = text.split('\n').collect();
    let mut groups: HashMap<String, Vec<usize>> = HashMap::new();
    for (chunk_idx, chunk) in lines.chunks(512).enumerate() {
        deadline_tick(deadline)?;
        let base = chunk_idx * 512;
        let mut cand_idx: Vec<usize> = Vec::new();
        let mut raw_lines: Vec<String> = Vec::new();
        let mut norms: Vec<String> = Vec::new();
        for (offset, &line) in chunk.iter().enumerate() {
            let trimmed = line.trim_matches(py_is_space);
            if trimmed.is_empty()
                || char_len(line) > MAX_TEMPLATE_LINE
                || line.starts_with("[tt:")
                || line.starts_with(KEEP_PREFIX)
                || fault_line(line)
                || char_len(trimmed) < 20
            {
                continue;
            }
            cand_idx.push(base + offset);
            raw_lines.push(line.to_string());
            norms.push(trimmed.to_string());
        }
        if cand_idx.is_empty() {
            continue;
        }
        let (exempts, values, keys) = template_scan_batch2_lines(&raw_lines, &norms);
        for (j, &idx) in cand_idx.iter().enumerate() {
            if exempts[j] || values[j] {
                continue;
            }
            let key = &keys[j];
            if char_len(key) >= 20 && key.contains("{}") {
                groups.entry(key.clone()).or_default().push(idx);
            }
        }
    }

    let mut first_of: HashMap<usize, usize> = HashMap::new();
    let mut in_big: HashSet<usize> = HashSet::new();
    for members in groups.values() {
        if members.len() >= 3 {
            first_of.insert(members[0], members.len());
            for &m in &members[1..] {
                in_big.insert(m);
            }
        }
    }
    if first_of.is_empty() {
        return Ok((text.to_string(), 0));
    }
    let owner_str = owner.unwrap_or("");
    let mut out: Vec<String> = Vec::with_capacity(lines.len());
    let mut saved: i64 = 0;
    for (idx, &line) in lines.iter().enumerate() {
        if in_big.contains(&idx) {
            saved += char_len(line) as i64;
            continue;
        }
        out.push(line.to_string());
        if let Some(&count) = first_of.get(&idx) {
            let marker = format!("[tt:template lines={} #{owner_str}]", count - 1);
            saved -= char_len(&marker) as i64;
            out.push(marker);
        }
    }
    if saved <= 0 {
        return Ok((text.to_string(), 0));
    }
    Ok((out.join("\n"), saved))
}

/// Port of `dedup._fold_headtail`: fold large non-repetitive payloads at `limit` chars.
pub fn fold_headtail_impl(text: &str, limit: usize) -> (String, usize) {
    let orig_chars = char_len(text);
    if orig_chars < limit || take_chars(text, 2000).contains("[tt:") {
        return (text.to_string(), 0);
    }
    let lines: Vec<&str> = text.split('\n').collect();
    if lines.len() <= 70 {
        return (text.to_string(), 0);
    }
    let omitted = lines.len() - 60;
    let stub = format!("[... {omitted} lines in CCR ...]");
    let mut out = Vec::with_capacity(61);
    out.extend_from_slice(&lines[..30]);
    out.push(&stub);
    out.extend_from_slice(&lines[lines.len() - 30..]);
    let new_text = out.join("\n");
    let new_chars = char_len(&new_text);
    if new_chars >= orig_chars {
        return (text.to_string(), 0);
    }
    (new_text, orig_chars - new_chars)
}

fn shingles_for<'a>(line: &'a str) -> HashSet<(&'a str, &'a str, &'a str)> {
    let words = py_split_whitespace(line.trim_matches(py_is_space));
    if words.len() < 4 {
        return HashSet::new();
    }
    words.windows(3).map(|w| (w[0], w[1], w[2])).collect()
}

fn jaccard(
    a: &HashSet<(&str, &str, &str)>,
    b: &HashSet<(&str, &str, &str)>,
) -> f64 {
    if a.is_empty() || b.is_empty() {
        return 0.0;
    }
    let inter = a.intersection(b).count();
    if inter == 0 {
        return 0.0;
    }
    let union = a.len() + b.len() - inter;
    (inter as f64) / (union as f64)
}

/// Port of `dedup._fold_shingles`: fold near-duplicate lines (`Jaccard >= 0.8`) against `corpus_lines`.
pub fn fold_shingles_impl(
    lines: &[String],
    corpus_lines: &[String],
    owner: Option<&str>,
    deadline: Option<&dyn Fn() -> Result<(), TtError>>,
) -> Result<(Vec<String>, usize), TtError> {
    if corpus_lines.is_empty() {
        return Ok((lines.to_vec(), 0));
    }
    let prints: Vec<(&str, HashSet<(&str, &str, &str)>)> = corpus_lines
        .iter()
        .filter(|cl| py_split_whitespace(cl).len() >= 6 && !cl.starts_with("[tt:"))
        .map(|cl| (cl.as_str(), shingles_for(cl)))
        .collect();
    if prints.is_empty() {
        return Ok((lines.to_vec(), 0));
    }
    let min_len = 13 + 12 + 1;
    let marker = format!("[tt:shingle #{}]", owner.unwrap_or(""));
    let marker_chars = char_len(&marker);
    let mut out = Vec::with_capacity(lines.len());
    let mut saved = 0usize;
    for (li, line) in lines.iter().enumerate() {
        if (li & 255) == 0 {
            deadline_tick(deadline)?;
        }
        let line_chars = char_len(line);
        if line_chars <= min_len
            || line.starts_with("[tt:")
            || line.starts_with(KEEP_PREFIX)
            || is_exempt_str(line)
            || fault_line(line)
        {
            out.push(line.clone());
            continue;
        }
        let fp = shingles_for(line);
        let mut hit = false;
        for (cl, cfp) in &prints {
            if *cl == line.as_str() {
                continue;
            }
            if jaccard(&fp, cfp) >= 0.8 {
                saved += line_chars.saturating_sub(marker_chars);
                out.push(marker.clone());
                hit = true;
                break;
            }
        }
        if !hit {
            out.push(line.clone());
        }
    }
    Ok((out, saved))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn marker_head_matches_first_line_only() {
        let m1 = concat!("  \n[tt:", "terminal kind=log hidden=5 #c1]\nbody");
        let m2 = concat!("[", "@#c12x3]\nrest");
        let m3 = concat!("docs\n[tt:", "terminal kind=log hidden=5 #c1]");
        assert!(has_marker_head_impl(m1));
        assert!(has_marker_head_impl(m2));
        assert!(!has_marker_head_impl(m3));
        assert!(!has_marker_head_impl("[tt:note just text]"));
    }

    #[test]
    fn anchor_preservation_respects_python_boundaries() {
        let orig = "src/main.rs:42 error\nERROR: failed in test_auth\nValueError";
        let cand = "src/main.rs:42\nERROR: failed\ntest_auth\nValueError";
        assert!((score_anchor_preservation_impl(orig, cand) - 1.0).abs() < 1e-9);
        assert!(score_anchor_preservation_impl(orig, "nothing") < 0.1);
        assert_eq!(
            score_anchor_preservation_impl("ERROR: something", "none"),
            1.0
        );
    }

    #[test]
    fn hygiene_and_intra_repeats_handle_unicode() {
        let (clean, saved) = hygiene_impl("กขค   \n\n\n\nงจ\t\n");
        assert_eq!(clean, "กขค\n\nงจ\n");
        assert_eq!(saved, 6);

        let long = "สวัสดีครับผมทดสอบบรรทัดซ้ำความยาวเกินสี่สิบตัวอักษรแน่นอน";
        let input = format!("{long}\n{long}\n{long}\n{long}");
        let (folded, fsaved) = fold_intra_repeats_impl(&input, None).unwrap();
        assert!(folded.contains("[repeated 3x]"));
        assert!(fsaved > 0);
    }

    #[test]
    fn detect_kind_identifies_diff_log_search_json() {
        assert_eq!(detect_kind_text_impl("diff --git a/x b/x\n@@ -1 +1 @@"), "diff");
        assert_eq!(detect_kind_text_impl("Traceback (most recent call last):"), "log");
        assert_eq!(detect_kind_text_impl("src/lib.rs:42: fn foo()"), "search");
        assert_eq!(detect_kind_text_impl("12:34:56: INFO log"), "text");
        assert_eq!(detect_kind_text_impl("  {\"a\": 1}  "), "maybe_json");
    }

    #[test]
    fn window_preserves_faults_and_omission_markers() {
        let mut flagged: Vec<(String, bool)> = (0..30)
            .map(|i| (format!("line {i}"), i == 15))
            .collect();
        flagged[29].1 = true;
        let (win, dropped) = window_lines_impl(&flagged, 10);
        assert!(win.iter().any(|l| l == "line 15"));
        assert!(win.iter().any(|l| l.contains("lines omitted")));
        assert!(dropped > 0);
    }
}
