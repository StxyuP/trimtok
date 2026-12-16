use pyo3::prelude::*;
use regex::Regex;
use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;

static EXEMPT_RE: OnceLock<Regex> = OnceLock::new();
static VALUE_LINE_RE: OnceLock<Regex> = OnceLock::new();
static SLOT_NODIGIT_RE: OnceLock<Regex> = OnceLock::new();
static SLOT_NOTIME_RE: OnceLock<Regex> = OnceLock::new();
static SLOT_TIME_RE: OnceLock<Regex> = OnceLock::new();
static PY_WORD_RE: OnceLock<Regex> = OnceLock::new();
static DIGIT_RUN_RE: OnceLock<Regex> = OnceLock::new();
static TS_PREFIX_RE: OnceLock<Regex> = OnceLock::new();
static PID_PREFIX_RE: OnceLock<Regex> = OnceLock::new();
static SESSION_ID_RE: OnceLock<Regex> = OnceLock::new();
static ERROR_RE: OnceLock<Regex> = OnceLock::new();
static BENIGN_RE: OnceLock<Regex> = OnceLock::new();
static PASS_VERDICT_RE: OnceLock<Regex> = OnceLock::new();
static HARD_FAIL_RE: OnceLock<Regex> = OnceLock::new();

fn exempt_re() -> &'static Regex {
    // Rust regex has no look-around. Python (?<!\d):\d{2,5}\b -> (?:^|[^\d]):\d{2,5}\b
    // Boolean-equivalent for is_match: preceding char consumed does not change verdict.
    EXEMPT_RE.get_or_init(|| {
        Regex::new(r"(?i)port\s+\d{2,5}|(?:^|[^\d]):\d{2,5}\b|[0-9a-f]{7,40}|\b\d{3,}\s+(errors|lines|files|rows|tests|passed|failed)\b")
            .expect("EXEMPT_RE must compile")
    })
}

fn value_line_re() -> &'static Regex {
    // signals._VALUE_LINE_RE: r"(?i)port\s+\d{2,5}|^\s*[A-Za-z_][\w.]*\s*=\s*\d+\s*$"
    // No lookaround here — direct transliteration. Note: Python $ matches before
    // trailing \n; Rust regex $ does not by default (multi-line off). Lines passed
    // here come from .split("\n") so they never end in \n. Use (?s:$)... with
    // explicit end anchor \z-equivalence: append (?m:$) would also match mid-string
    // after \n which cannot occur line-wise. Keep $ and document line-wise contract.
    VALUE_LINE_RE.get_or_init(|| {
        Regex::new(r"(?i)port\s+\d{2,5}|^\s*[A-Za-z_][\w.]*\s*=\s*\d+\s*$")
            .expect("VALUE_LINE_RE must compile")
    })
}

fn slot_nodigit_re() -> &'static Regex {
    // signals.SLOT_RE branches 1-3 (UUID | tags | HH:MM:SS). Branch 4 (?<!\d)\d+
    // is handled by the merge scanner, NOT this regex — see slot_sub.
    SLOT_NODIGIT_RE.get_or_init(|| {
        Regex::new(r"(?i)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|<TAG>|<UUID>|<SESS>|<TS>|\b\d{1,2}:\d{2}:\d{2}\b")
            .expect("SLOT_NODIGIT_RE must compile")
    })
}

fn slot_notime_re() -> &'static Regex {
    // SLOT_RE branches 1-2 only (UUID | tags); time branch handled separately.
    SLOT_NOTIME_RE.get_or_init(|| {
        Regex::new(r"(?i)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|<TAG>|<UUID>|<SESS>|<TS>")
            .expect("SLOT_NOTIME_RE must compile")
    })
}

fn slot_time_re() -> &'static Regex {
    // SLOT_RE time branch without \b anchors: boundary is checked manually
    // against Python \w semantics (see py_word_before / py_word_after) because
    // Rust regex \b counts combining marks (e.g. Thai vowels, category Mn)
    // as word chars while Python \w does not — the two diverge exactly on
    // timestamps glued to such marks.
    SLOT_TIME_RE.get_or_init(|| {
        Regex::new(r"\d{1,2}:\d{2}:\d{2}").expect("SLOT_TIME_RE must compile")
    })
}

fn py_word_re() -> &'static Regex {
    // Python str \w = str.isalnum() + "_": categories L* and N* plus underscore.
    // NOT Rust regex [^\W]: the regex crate's \w includes \p{M} (marks), so Thai
    // vowel signs (Mn, e.g. U+0E35) count as word there but NOT in Python.
    // Measured on CPython 3.14 (t14 selftest3): marks pyword=False, Lo/Nd=True;
    // grid equivalence "boundary iff both sides non-word" held on all combos.
    PY_WORD_RE.get_or_init(|| Regex::new(r"[\p{L}\p{N}_]").expect("PY_WORD_RE must compile"))
}

/// True when ch is a Unicode word char (Python \w semantics).
fn py_word(ch: char) -> bool {
    let mut buf = [0u8; 4];
    py_word_re().is_match(ch.encode_utf8(&mut buf))
}

fn py_word_before(line: &str, byte_idx: usize) -> bool {
    line[..byte_idx].chars().next_back().is_some_and(py_word)
}

fn py_word_after(line: &str, byte_idx: usize) -> bool {
    line[byte_idx..].chars().next().is_some_and(py_word)
}

fn digit_run_re() -> &'static Regex {
    DIGIT_RUN_RE.get_or_init(|| Regex::new(r"\d+").expect("DIGIT_RUN_RE must compile"))
}

fn ts_prefix_re() -> &'static Regex {
    // core._TS_PREFIX_RE — anchored prefix only, no lookaround.
    TS_PREFIX_RE.get_or_init(|| {
        Regex::new(r"^\[?\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,9})?(?:Z|[+-]\d{2}:?\d{2})?\]?\s*")
            .expect("TS_PREFIX_RE must compile")
    })
}

fn pid_prefix_re() -> &'static Regex {
    // core._PID_PREFIX_RE — anchored prefix only, no lookaround.
    PID_PREFIX_RE.get_or_init(|| {
        Regex::new(r"(?i)^(?:\[\d+\]\s*|pid[=:]\s*\d+\s*)").expect("PID_PREFIX_RE must compile")
    })
}

fn session_id_re() -> &'static Regex {
    // core._SESSION_ID_RE — case-insensitive bracket replace.
    SESSION_ID_RE.get_or_init(|| {
        Regex::new(r"(?i)\[local-[0-9a-f]{16,}\]").expect("SESSION_ID_RE must compile")
    })
}

fn error_re() -> &'static Regex {
    // signals._ERROR_RE (t13 fault port). Rust regex has no look-around:
    // every (?<![A-Za-z0-9_]) lead becomes (?:^|[^A-Za-z0-9_]) and every
    // (?![A-Za-z0-9_]) tail becomes (?:[^A-Za-z0-9_]|$) — consuming the guard
    // char does not change the boolean verdict (same trick as t11 EXEMPT_RE).
    // EXCEPTION: the status/http sub-branches carry BOTH (?![0-9]) and the
    // outer (?![A-Za-z0-9_]) at the same position; merged here as
    // (?:[^0-9A-Za-z_]|$) with NO outer tail on those branches.
    // Proven verdict-equivalent vs Python on 6,114 lines (golden + adversarial
    // + fuzz) in t13_fault_proof2.py.
    ERROR_RE.get_or_init(|| {
        Regex::new(concat!(
            r#"(?i)(?:^|[^A-Za-z0-9_])(?:error(?:s)?|exception|traceback|fail(?:ed|ures?|s)?|panic(?:ked)?|fatal|critical|warn(?:ing|ings)?|denied|refused|timeout|seg(?:fault|mentation\s+fault)|sig(?:segv|abrt|bus|kill|term)|undefined\s+reference|killed|assert(?:ion)?(?:error|ion|\s+failed)?|oom(?:killed)?|npm\s+err!|epipe|exit\s+(?:code|status)\s+[1-9]\d*|out\s+of\s+memory|bad\s+gateway|ข้อผิดพลาด|ผิดพลาด|ล้มเหลว|ขัดข้อง)(?:[^A-Za-z0-9_]|$)"#,
            r#"|(?:^|[^A-Za-z0-9_])(?:status(?:_code)?[=:\s]+5\d{2}(?:[^0-9A-Za-z_]|$)|http[/\d.\s]*5\d{2}(?:[^0-9A-Za-z_]|$))"#,
            r"|\b[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)\b",
            r"|\b[A-Za-z_][A-Za-z0-9_]*(?:Fault|Panic|Alert):",
            r"|(?:^|[^A-Za-z0-9_])(?:CRITICAL|FATAL|ERROR|FAIL|FAILED|FAULT|PANIC)_[A-Za-z0-9_]{2,}:",
            r"|\[(?:CRITICAL|FATAL|ERROR|FAIL|FAILED|FAULT|PANIC)_[A-Za-z0-9_]+\]",
            r"|no such file|cannot stat|unable to locate|cannot (?:open|access)",
            r"|(?:^|[^A-Za-z0-9_])err_[a-z0-9_]{2,}",
            r#"|\b(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+\S+(?:\s+HTTP/[\d.]+)?"?\s+5\d{2}(?:[^0-9]|$)"#,
            r"|^\s*(?:File |  at |Caused by:|\d+:\s+0x[0-9a-fA-F]+)",
        ))
        .expect("ERROR_RE must compile")
    })
}

fn benign_re() -> &'static Regex {
    // signals._BENIGN_RE: leading (?<![A-Za-z0-9_]) -> capture guard char so
    // fault_line can restore it ("$1 "). Python's lookbehind consumes nothing,
    // so the char before a benign phrase (Thai mark, letter, digit...) must
    // survive the strip — deleting it swallowed real fault words glued to the
    // phrase (e.g. "ผิดพลาดerror-handling").
    BENIGN_RE.get_or_init(|| {
        Regex::new(
            r"(?i)(^|[^A-Za-z0-9_])(?:no\s+(?:error|errors|warning|warnings|warn|warns|failure|failures|fail|fails|exception|exceptions|fault|faults|panic|panics|assertion|assertions|issue|issues|problem|problems)|(?:0|zero)\s+(?:error|errors|warning|warnings|warn|warns|failure|failures|exception|exceptions|issue|issues|problem|problems)|without\s+(?:error|errors|warning|warnings|warn|warns|failure|failures)|error[- ](?:handling|policy|recovery|detection|reporting|checking|tracking|summary|count|counts|free|bound|bounds|tolerant|correction))",
        )
        .expect("BENIGN_RE must compile")
    })
}

fn pass_verdict_re() -> &'static Regex {
    // signals._PASS_VERDICT_RE — no lookaround; direct transliteration.
    PASS_VERDICT_RE.get_or_init(|| {
        Regex::new(
            r"^\s*(?:(?:PASS|PASSED)\b|\[OK\]|\[PASS\]|[✓✔](?:\s|$))|^\s*(?:OK|ok)\s*$|^\s*ok\s+\S+\s+[\d.]+\s*s\s*$|\.\.\.\s+(?:ok|PASSED|skipped|SKIPPED)\s*$",
        )
        .expect("PASS_VERDICT_RE must compile")
    })
}

fn hard_fail_re() -> &'static Regex {
    // signals._HARD_FAIL_RE — literal alternation, direct transliteration.
    HARD_FAIL_RE.get_or_init(|| {
        Regex::new(r"(?:FAILED|FAIL:|ERROR:|Traceback|panic:|AssertionError)")
            .expect("HARD_FAIL_RE must compile")
    })
}

/// Faithful port of signals._compute_fault verdict (t13). The Python pipeline
/// (lower -> ws-collapse -> hint prefilter -> PASS/HARD guard -> BENIGN strip
/// -> ERROR search) is verdict-equivalent to the direct form below on 8,041
/// corpus lines incl. tab/double-space fuzz (t13_fault_proof3.py), so the
/// batch path skips lower/hint/ws-collapse entirely. Line-wise contract:
/// lines come from split-on-newline and never contain a newline, so $ is end-of-line.
fn fault_line(line: &str) -> bool {
    if pass_verdict_re().is_match(line) && !hard_fail_re().is_match(line) {
        return false;
    }
    // "$1 " restores the captured guard char ("" at line start) then a space,
    // mirroring Python's zero-width lookbehind strip.
    let probe = benign_re().replace_all(line, "$1 ");
    error_re().is_match(&probe)
}

/// Batch verdicts for a whole payload (t13). One FFI crossing.
#[pyfunction]
fn fault_batch(lines: Vec<String>) -> Vec<bool> {
    lines.iter().map(|l| fault_line(l)).collect()
}

/// Faithful port of core._normalize_line (strip ts/pid prefix, then trim).
/// Python str.strip() trims Unicode whitespace; Rust trim trims
/// char::is_whitespace, equivalent for the log lines this serves.
fn normalize_line(line: &str) -> String {
    let after_ts = ts_prefix_re().replacen(line, 1, "");
    let after_pid = pid_prefix_re().replacen(&after_ts, 1, "");
    after_pid.trim().to_string()
}

/// Faithful port of core._fault_sig (normalize, session-id replace, len>=20).
/// Python len() counts code points; Rust .len() counts bytes — Thai text
/// (3 bytes/char) would falsely pass the gate, so count chars explicitly.
fn fault_sig(line: &str) -> String {
    let norm = normalize_line(line);
    let key = session_id_re().replace_all(&norm, "[SESSION]");
    if key.chars().count() >= 20 {
        key.into_owned()
    } else {
        String::new()
    }
}

/// Levenshtein distance over Unicode scalar values (RapidFuzz operates on
/// Unicode code points too). Classic DP with two rolling rows.
fn levenshtein(a: &[char], b: &[char]) -> usize {
    if a.is_empty() {
        return b.len();
    }
    if b.is_empty() {
        return a.len();
    }
    if a.len() < b.len() {
        return levenshtein(b, a);
    }
    let mut prev: Vec<usize> = (0..=b.len()).collect();
    let mut cur: Vec<usize> = vec![0; b.len() + 1];
    for i in 1..=a.len() {
        cur[0] = i;
        for j in 1..=b.len() {
            let cost = if a[i - 1] == b[j - 1] { 0 } else { 1 };
            cur[j] = (prev[j] + 1).min(cur[j - 1] + 1).min(prev[j - 1] + cost);
        }
        std::mem::swap(&mut prev, &mut cur);
    }
    prev[b.len()]
}

/// RapidFuzz Levenshtein.normalized_similarity: 1 - dist/max(len(a),len(b)).
/// Returns f64; callers only compare against the 0.85 fold threshold.
fn lev_normalized_similarity(a: &str, b: &str) -> f64 {
    let av: Vec<char> = a.chars().collect();
    let bv: Vec<char> = b.chars().collect();
    let m = av.len().max(bv.len());
    if m == 0 {
        return 1.0;
    }
    let d = levenshtein(&av, &bv);
    1.0 - (d as f64) / (m as f64)
}

/// Faithful port of signals.is_exempt: TRIMTOK_KEEP prefix OR exempt regex.
#[pyfunction]
fn is_exempt(line: &str) -> bool {
    if line.starts_with("TRIMTOK_KEEP:") {
        return true;
    }
    exempt_re().is_match(line)
}

#[pyfunction]
fn is_exempt_batch(lines: Vec<String>) -> Vec<bool> {
    let re = exempt_re();
    lines
        .iter()
        .map(|line| line.starts_with("TRIMTOK_KEEP:") || re.is_match(line))
        .collect()
}

/// Port of signals._VALUE_LINE_RE.search (line-wise contract: no trailing \n).
#[pyfunction]
fn is_value_line(line: &str) -> bool {
    value_line_re().is_match(line)
}

#[pyfunction]
fn is_value_line_batch(lines: Vec<String>) -> Vec<bool> {
    let re = value_line_re();
    lines.iter().map(|l| re.is_match(l)).collect()
}

/// Merge-scanner port of SLOT_RE.sub("{}"): earliest start wins, tie -> nodigit
/// (Python alternation order); a chosen match blocks overlapping events whole.
/// Time matches use Python \w boundary semantics (py_word_*); the old version
/// inherited Rust regex \b, which splits glued Thai-mark timestamps wrongly.
/// Proven 20,035/20,035 identical vs Python in prove_merge.py (seed 42 corpus).
fn slot_sub(line: &str) -> String {
    let has_non_ascii = !line.is_ascii();
    let nd: Vec<(usize, usize)> = if has_non_ascii {
        slot_notime_re()
            .find_iter(line)
            .map(|m| (m.start(), m.end()))
            .collect()
    } else {
        slot_nodigit_re()
            .find_iter(line)
            .map(|m| (m.start(), m.end()))
            .collect()
    };
    let tm: Vec<(usize, usize)> = if has_non_ascii {
        slot_time_re()
            .find_iter(line)
            .filter(|m| {
                !py_word_before(line, m.start()) && !py_word_after(line, m.end())
            })
            .map(|m| (m.start(), m.end()))
            .collect()
    } else {
        Vec::new()
    };
    let dg: Vec<(usize, usize)> = digit_run_re()
        .find_iter(line)
        .map(|m| (m.start(), m.end()))
        .collect();
    let mut out = String::with_capacity(line.len());
    let mut cursor = 0usize;
    let (mut i, mut j, mut k) = (0usize, 0usize, 0usize);
    while i < nd.len() || j < tm.len() || k < dg.len() {
        let ns = if i < nd.len() { Some(nd[i].0) } else { None };
        let ts = if j < tm.len() { Some(tm[j].0) } else { None };
        let ds = if k < dg.len() { Some(dg[k].0) } else { None };
        // Priority: earliest start; tie -> nodigit (nd), then time (tm), then digit.
        let take_nd = ns.is_some()
            && (ds.is_none() || ns.unwrap() <= ds.unwrap())
            && (ts.is_none() || ns.unwrap() <= ts.unwrap());
        let take_tm = !take_nd
            && ts.is_some()
            && (ds.is_none() || ts.unwrap() <= ds.unwrap());
        if take_nd {
            let (a, b) = nd[i];
            i += 1;
            if a < cursor {
                continue;
            }
            out.push_str(&line[cursor..a]);
            out.push_str("{}");
            cursor = b;
            while j < tm.len() && tm[j].0 < b {
                j += 1;
            }
            while k < dg.len() && dg[k].0 < b {
                k += 1;
            }
        } else if take_tm {
            let (a, b) = tm[j];
            j += 1;
            if a < cursor {
                continue;
            }
            out.push_str(&line[cursor..a]);
            out.push_str("{}");
            cursor = b;
            while k < dg.len() && dg[k].0 < b {
                k += 1;
            }
        } else {
            let (a, b) = dg[k];
            k += 1;
            if a < cursor {
                continue;
            }
            out.push_str(&line[cursor..a]);
            out.push_str("{}");
            cursor = b;
            while i < nd.len() && nd[i].0 < b {
                i += 1;
            }
            while j < tm.len() && tm[j].0 < b {
                j += 1;
            }
        }
    }
    out.push_str(&line[cursor..]);
    out
}

#[pyfunction]
fn slot_sub_batch(lines: Vec<String>) -> Vec<String> {
    lines.iter().map(|l| slot_sub(l)).collect()
}

/// Combined batch: one FFI crossing per payload computing exempt flags,
/// value-line flags, and slot-substituted text for template keys.
/// This is the t10 design boundary — callers in core/dedup use ONE call
/// per payload instead of per-line Python-side regex.
#[pyfunction]
fn template_scan_batch(lines: Vec<String>) -> (Vec<bool>, Vec<bool>, Vec<String>) {
    let ex = exempt_re();
    let vl = value_line_re();
    let mut exempt = Vec::with_capacity(lines.len());
    let mut value = Vec::with_capacity(lines.len());
    let mut slots = Vec::with_capacity(lines.len());
    for line in &lines {
        exempt.push(line.starts_with("TRIMTOK_KEEP:") || ex.is_match(line));
        value.push(vl.is_match(line));
        slots.push(slot_sub(line));
    }
    (exempt, value, slots)
}

/// Two-input batch: exempt/value verdicts on the raw lines, slot substitution
/// on the normalized lines. Callers (core._template_key, dedup._intra_template_key)
/// check the value pattern on the ORIGINAL line but substitute slots on the
/// normalized line, so a single-input batch cannot express both. Contract:
/// raw_lines.len() == norm_lines.len() (enforced by zipping; callers build
/// both lists from the same payload).
#[pyfunction]
fn template_scan_batch2(
    raw_lines: Vec<String>,
    norm_lines: Vec<String>,
) -> (Vec<bool>, Vec<bool>, Vec<String>) {
    let ex = exempt_re();
    let vl = value_line_re();
    let n = raw_lines.len().min(norm_lines.len());
    let mut exempt = Vec::with_capacity(n);
    let mut value = Vec::with_capacity(n);
    let mut slots = Vec::with_capacity(n);
    for (raw, norm) in raw_lines.iter().zip(norm_lines.iter()) {
        exempt.push(raw.starts_with("TRIMTOK_KEEP:") || ex.is_match(raw));
        value.push(vl.is_match(raw));
        slots.push(slot_sub(norm));
    }
    (exempt, value, slots)
}

/// Port of core._normalize_line for a whole payload (t12). One FFI crossing.
#[pyfunction]
fn normalize_batch(lines: Vec<String>) -> Vec<String> {
    lines.iter().map(|l| normalize_line(l)).collect()
}

/// Port of core._fault_sig for a whole payload (t12). One FFI crossing.
#[pyfunction]
fn fault_sig_batch(lines: Vec<String>) -> Vec<String> {
    lines.iter().map(|l| fault_sig(l)).collect()
}

/// RapidFuzz Levenshtein.normalized_similarity for requested pairs (t12).
/// pairs: Vec<(usize, usize)> index pairs into `strings`. Verdicts only:
/// callers compare against the 0.85 fold threshold, so returning the raw
/// ratio rounded to f64 is enough — difflib remains the no-Rust path.
#[pyfunction]
fn fuzzy_batch(strings: Vec<String>, pairs: Vec<(usize, usize)>) -> Vec<f64> {
    let n = strings.len();
    pairs
        .iter()
        .map(|&(a, b)| {
            if a >= n || b >= n {
                0.0
            } else {
                lev_normalized_similarity(&strings[a], &strings[b])
            }
        })
        .collect()
}

/// Python `str.split()` whitespace: Unicode White_Space **plus** U+001C..U+001F,
/// which Rust's `char::is_whitespace` excludes. Keeping this exact is what makes
/// the port byte-identical on lines carrying ASCII file/group/record/unit
/// separators.
fn py_is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// `s.split()` in Python: runs of whitespace separate, empty fields are dropped.
fn py_split_whitespace(s: &str) -> Vec<&str> {
    s.split(py_is_space).filter(|t| !t.is_empty()).collect()
}

/// Port of `pruners.listing.group_directory_siblings` (Phase 1a).
///
/// A directory holding at least `threshold` entries collapses into a single
/// `dir (N files modified) [tt:grouped]` line at its first entry; every other
/// line passes through unchanged. Returns the input unchanged when no
/// directory reaches the threshold.
#[pyfunction]
#[pyo3(signature = (lines, threshold=5))]
fn group_directory_siblings(lines: Vec<String>, threshold: i64) -> Vec<String> {
    struct Parsed {
        pfx: String,
        pdir: String,
        orig: String,
    }

    let mut parsed: Vec<Parsed> = Vec::with_capacity(lines.len());
    let mut dir_counts: HashMap<String, i64> = HashMap::new();

    for l in &lines {
        let parts = py_split_whitespace(l);
        let mut handled = false;
        if parts.len() >= 2 {
            let fpath = parts[parts.len() - 1];
            if fpath.contains('/') {
                if let Some(idx) = l.rfind(fpath) {
                    let slash = fpath.rfind('/').unwrap_or(0);
                    let pdir = &fpath[..slash + 1];
                    *dir_counts.entry(pdir.to_string()).or_insert(0) += 1;
                    parsed.push(Parsed {
                        pfx: l[..idx].to_string(),
                        pdir: pdir.to_string(),
                        orig: l.clone(),
                    });
                    handled = true;
                }
            }
        }
        if !handled {
            parsed.push(Parsed {
                pfx: String::new(),
                pdir: String::new(),
                orig: l.clone(),
            });
        }
    }

    if !dir_counts.values().any(|&c| c >= threshold) {
        return lines;
    }

    let mut emitted: HashSet<String> = HashSet::new();
    let mut result: Vec<String> = Vec::with_capacity(lines.len());
    for p in &parsed {
        let count = dir_counts.get(&p.pdir).copied().unwrap_or(0);
        if !p.pdir.is_empty() && count >= threshold {
            if emitted.insert(p.pdir.clone()) {
                result.push(format!(
                    "{}{} ({} files modified) [tt:grouped]",
                    p.pfx, p.pdir, count
                ));
            }
        } else {
            result.push(p.orig.clone());
        }
    }
    result
}

// ---------------------------------------------------------------------------
// Phase 1b: pruners.diff.prune_unified_diff
// ---------------------------------------------------------------------------

const MIN_UNCHANGED_RUN: usize = 6;
const KEEP_CONTEXT: usize = 2;
const FILE_HDR_PREFIXES: [&str; 8] = [
    "--- ",
    "+++ ",
    "index ",
    "new file mode",
    "deleted file mode",
    "similarity index",
    "rename from",
    "rename to",
];

static DIFF_GIT_RE: OnceLock<Regex> = OnceLock::new();
static HUNK_HDR_RE: OnceLock<Regex> = OnceLock::new();

fn diff_git_re() -> &'static Regex {
    DIFF_GIT_RE.get_or_init(|| Regex::new(r"^diff --git a/.* b/.*").unwrap())
}

fn hunk_hdr_re() -> &'static Regex {
    // Python compiles this with re.M and uses it both on the whole text
    // (.search) and per line (.match); `(?m)` gives the same line-start `^`,
    // and `.` excludes `\n` in both engines.
    HUNK_HDR_RE
        .get_or_init(|| Regex::new(r"(?m)^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@.*").unwrap())
}

/// Python `len()` counts characters; Rust `str::len()` counts bytes. Every
/// length comparison in this port goes through here, otherwise a multibyte
/// context line changes both the budget truncation and the "did it shrink?"
/// verdict.
fn char_len(s: &str) -> usize {
    s.chars().count()
}

fn flush_unchanged(out: &mut Vec<String>, buf: &mut Vec<&str>) {
    if buf.is_empty() {
        return;
    }
    let n = buf.len();
    if n <= MIN_UNCHANGED_RUN {
        out.extend(buf.iter().map(|s| (*s).to_string()));
    } else {
        out.extend(buf[..KEEP_CONTEXT].iter().map(|s| (*s).to_string()));
        out.push(format!(
            "  [... {} unchanged lines ...]",
            n - KEEP_CONTEXT * 2
        ));
        out.extend(buf[n - KEEP_CONTEXT..].iter().map(|s| (*s).to_string()));
    }
    buf.clear();
}

/// Port of `pruners.diff.prune_unified_diff` (Phase 1b).
///
/// The Python original wraps everything in `try/except Exception: return text`,
/// so this port stays panic-free instead of catching: every slice below is
/// guarded by the same inequalities the Python code relies on.
#[pyfunction]
#[pyo3(signature = (text, budget=200))]
fn prune_unified_diff(text: String, budget: i64) -> String {
    if text.is_empty() || (!text.contains("diff --git") && !hunk_hdr_re().is_match(&text)) {
        return text;
    }

    let git = diff_git_re();
    let hunk = hunk_hdr_re();
    let mut out: Vec<String> = Vec::new();
    {
        let mut unchanged: Vec<&str> = Vec::new();
        for line in text.split('\n') {
            if git.is_match(line) || FILE_HDR_PREFIXES.iter().any(|p| line.starts_with(p)) {
                flush_unchanged(&mut out, &mut unchanged);
                out.push(line.to_string());
            } else if hunk.is_match(line) {
                flush_unchanged(&mut out, &mut unchanged);
                out.push(line.to_string());
            } else if line.starts_with('+') || line.starts_with('-') {
                flush_unchanged(&mut out, &mut unchanged);
                out.push(line.to_string());
            } else if line.starts_with(' ') || line.is_empty() {
                unchanged.push(line);
            } else {
                flush_unchanged(&mut out, &mut unchanged);
                out.push(line.to_string());
            }
        }
        flush_unchanged(&mut out, &mut unchanged);
    }

    if budget > 0 && (out.len() as i64) > budget {
        let b = budget as usize;
        let head_keep = std::cmp::max(1, b.saturating_sub(std::cmp::max(2, b / 5)));
        let tail_keep = std::cmp::max(1, b.saturating_sub(head_keep));
        let omitted_lines = out.len() as i64 - (head_keep + tail_keep) as i64;
        if omitted_lines > 0 {
            let tail = out[out.len() - tail_keep..].to_vec();
            out.truncate(head_keep);
            out.push(format!("  [... {} diff lines omitted ...]", omitted_lines));
            out.extend(tail);
        }
    }

    let res = out.join("\n");
    if char_len(&res) < char_len(&text) {
        res
    } else {
        text
    }
}

// ---------------------------------------------------------------------------
// Phase 1d: pruners.traceback
// ---------------------------------------------------------------------------

const MIN_FRAMEWORK_RUN: usize = 2;

/// Python `re`'s `\s`, spelled out. The `regex` crate's `\s` is
/// `\p{White_Space}`, which does NOT contain U+001C..U+001F (Python treats them
/// as whitespace); every other codepoint coincides. Spelled out so both the
/// positive and the negated (`[^\s(]`) uses stay byte-identical to CPython.
const PY_SPACE: &str = r"\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}";

/// `pruners.traceback._FRAMEWORK_PATH_RE` with `(?i)` expanded by hand.
///
/// The `regex` crate folds case with Unicode simple case folding; CPython's
/// `re` compares `getlower()` on both sides, which only lowercases uppercase
/// codepoints. The two disagree on exactly three letters here: `s` also
/// matches U+017F, `i` also matches U+0130/U+0131, `k` also matches U+212A
/// (verified exhaustively over all 0x110000 codepoints). Expanding the classes
/// keeps the port byte-identical without relying on `(?i)`.
const FRAMEWORK_PATH_PATTERN: &str = r"(?:[Ss\u{17f}][Ii\u{130}\u{131}][Tt][Ee]-[Pp][Aa][Cc][Kk\u{212a}][Aa][Gg][Ee][Ss\u{17f}]|[Dd][Ii\u{130}\u{131}][Ss\u{17f}][Tt]-[Pp][Aa][Cc][Kk\u{212a}][Aa][Gg][Ee][Ss\u{17f}]|[Nn][Oo][Dd][Ee]_[Mm][Oo][Dd][Uu][Ll][Ee][Ss\u{17f}]|<[Ff][Rr][Oo][Zz][Ee][Nn]|[Ll][Ii\u{130}\u{131}][Bb][/\\][Pp][Yy][Tt][Hh][Oo][Nn]\d|[Uu][Nn][Ii\u{130}\u{131}][Tt][Tt][Ee][Ss\u{17f}][Tt][/\\][Cc][Aa][Ss\u{17f}][Ee]\.[Pp][Yy]|_[Pp][Yy][Tt][Ee][Ss\u{17f}][Tt][/\\]|[Pp][Ll][Uu][Gg][Gg][Yy][/\\]|[Ss\u{17f}][Tt][Aa][Rr][Ll][Ee][Tt][Tt][Ee][/\\]|[Ff][Aa][Ss\u{17f}][Tt][Aa][Pp][Ii\u{130}\u{131}][/\\]|[Cc][Ll][Ii\u{130}\u{131}][Cc][Kk\u{212a}][/\\]|[Tt][Oo][Rr][Nn][Aa][Dd][Oo][/\\]|[Ff][Ll][Aa][Ss\u{17f}][Kk\u{212a}][/\\]|[Uu][Rr][Ll][Ll][Ii\u{130}\u{131}][Bb]3[/\\]|[Rr][Ee][Qq][Uu][Ee][Ss\u{17f}][Tt][Ss\u{17f}][/\\])";

static PY_TB_START_RE: OnceLock<Regex> = OnceLock::new();
static PY_FRAME_RE: OnceLock<Regex> = OnceLock::new();
static JS_FRAME_RE: OnceLock<Regex> = OnceLock::new();
static FRAMEWORK_PATH_RE: OnceLock<Regex> = OnceLock::new();

fn py_tb_start_re() -> &'static Regex {
    // `_PY_TB_START` is used with re.match: the leading `^` (no `(?m)`) is the
    // same position-0 anchor in the regex crate.
    PY_TB_START_RE.get_or_init(|| {
        Regex::new(&format!(
            r"^[{}]*Traceback \(most recent call last\):",
            PY_SPACE
        ))
        .expect("PY_TB_START_RE must compile")
    })
}

fn py_frame_re() -> &'static Regex {
    // Python `$` also matches immediately before a single trailing newline; the
    // regex crate's `$` matches only at end-of-haystack, so `(?:\n)?$` restores
    // it. A line list may legitimately hold embedded newlines.
    PY_FRAME_RE.get_or_init(|| {
        Regex::new(r#"^  File "([^"]+)", line (\d+), in (.*)(?:\n)?$"#)
            .expect("PY_FRAME_RE must compile")
    })
}

fn js_frame_re() -> &'static Regex {
    JS_FRAME_RE.get_or_init(|| {
        Regex::new(&format!(
            r"^[{}]+at[{}]+(?:(?:new[{}]+)?([^{}(]+)[{}]+\()?(.*?)(?::(\d+):(\d+))?\)?(?:\n)?$",
            PY_SPACE, PY_SPACE, PY_SPACE, PY_SPACE, PY_SPACE
        ))
        .expect("JS_FRAME_RE must compile")
    })
}

fn framework_path_re() -> &'static Regex {
    FRAMEWORK_PATH_RE
        .get_or_init(|| Regex::new(FRAMEWORK_PATH_PATTERN).expect("FRAMEWORK_PATH_RE must compile"))
}

/// Port of `pruners.traceback._is_framework_path` (unanchored `re.search`).
fn is_framework_path(path: &str) -> bool {
    framework_path_re().is_match(path)
}

struct PyFrame {
    hdr: String,
    extra: Vec<String>,
    is_fw: bool,
}

enum KeptBlock {
    Frame(usize),
    Marker(String),
}

fn prune_python_lines(lines: &[String]) -> Vec<String> {
    let tb_re = py_tb_start_re();
    let frame_re = py_frame_re();
    let mut out: Vec<String> = Vec::with_capacity(lines.len());
    let n = lines.len();
    let mut i = 0usize;

    while i < n {
        let line = &lines[i];
        if !tb_re.is_match(line) {
            out.push(line.clone());
            i += 1;
            continue;
        }

        let tb_head = line.clone();
        i += 1;

        let mut frames: Vec<PyFrame> = Vec::new();
        while i < n {
            let path = match frame_re.captures(&lines[i]) {
                Some(c) => c
                    .get(1)
                    .map(|g| g.as_str().to_string())
                    .unwrap_or_default(),
                None => break,
            };
            let hdr = lines[i].clone();
            let mut extra: Vec<String> = Vec::new();
            i += 1;
            // Consume the code line plus optional Python 3.11+ caret lines.
            while i < n
                && extra.len() < 3
                && (lines[i].starts_with("    ") || lines[i].starts_with('\t'))
            {
                if frame_re.is_match(&lines[i]) {
                    break;
                }
                extra.push(lines[i].clone());
                i += 1;
            }
            let is_fw = is_framework_path(&path);
            frames.push(PyFrame { hdr, extra, is_fw });
        }

        if frames.len() <= 3 {
            out.push(tb_head);
            for f in &frames {
                out.push(f.hdr.clone());
                out.extend(f.extra.iter().cloned());
            }
            continue;
        }

        let mut kept: Vec<KeptBlock> = Vec::new();
        kept.push(KeptBlock::Frame(0));

        let mut fw_run = 0usize;
        let mut j = 1usize;
        let m_frames = frames.len() - 1;
        while j < m_frames {
            if frames[j].is_fw {
                fw_run += 1;
                j += 1;
                continue;
            }
            if fw_run > 0 {
                if fw_run >= MIN_FRAMEWORK_RUN {
                    kept.push(KeptBlock::Marker(format!(
                        "  [... {} framework frames omitted ...]",
                        fw_run
                    )));
                } else {
                    for k in j.saturating_sub(fw_run)..j {
                        kept.push(KeptBlock::Frame(k));
                    }
                }
                fw_run = 0;
            }
            kept.push(KeptBlock::Frame(j));
            j += 1;
        }

        if fw_run > 0 {
            if fw_run >= MIN_FRAMEWORK_RUN {
                kept.push(KeptBlock::Marker(format!(
                    "  [... {} framework frames omitted ...]",
                    fw_run
                )));
            } else {
                for k in m_frames.saturating_sub(fw_run)..m_frames {
                    kept.push(KeptBlock::Frame(k));
                }
            }
        }

        kept.push(KeptBlock::Frame(frames.len() - 1));

        out.push(tb_head);
        for item in kept {
            match item {
                KeptBlock::Marker(s) => out.push(s),
                KeptBlock::Frame(idx) => {
                    if let Some(f) = frames.get(idx) {
                        out.push(f.hdr.clone());
                        out.extend(f.extra.iter().cloned());
                    }
                }
            }
        }
    }

    out
}

fn prune_js_lines(lines: &[String]) -> Vec<String> {
    let frame_re = js_frame_re();
    let mut out: Vec<String> = Vec::with_capacity(lines.len());
    let n = lines.len();
    let mut i = 0usize;

    while i < n {
        if !frame_re.is_match(&lines[i]) {
            out.push(lines[i].clone());
            i += 1;
            continue;
        }

        let mut frames: Vec<(String, bool)> = Vec::new();
        while i < n && frame_re.is_match(&lines[i]) {
            let hdr = lines[i].clone();
            let is_fw = is_framework_path(&hdr);
            frames.push((hdr, is_fw));
            i += 1;
        }

        if frames.len() <= 3 {
            for (hdr, _) in &frames {
                out.push(hdr.clone());
            }
            continue;
        }

        out.push(frames[0].0.clone());
        let mut fw_run = 0usize;
        let mut j = 1usize;
        let m_frames = frames.len() - 1;
        while j < m_frames {
            if frames[j].1 {
                fw_run += 1;
                j += 1;
                continue;
            }
            if fw_run > 0 {
                if fw_run >= MIN_FRAMEWORK_RUN {
                    out.push(format!("    [... {} framework frames omitted ...]", fw_run));
                } else {
                    for k in j.saturating_sub(fw_run)..j {
                        out.push(frames[k].0.clone());
                    }
                }
                fw_run = 0;
            }
            out.push(frames[j].0.clone());
            j += 1;
        }
        if fw_run > 0 {
            if fw_run >= MIN_FRAMEWORK_RUN {
                out.push(format!("    [... {} framework frames omitted ...]", fw_run));
            } else {
                for k in m_frames.saturating_sub(fw_run)..m_frames {
                    out.push(frames[k].0.clone());
                }
            }
        }
        if let Some(last) = frames.last() {
            out.push(last.0.clone());
        }
    }

    out
}

/// Port of `pruners.traceback.prune_python_traceback` (Phase 1d).
///
/// Python wraps nothing in try/except here, so this port is a straight
/// transliteration; every index is guarded by the same bounds the Python loop
/// conditions imply, so it cannot panic on user data.
#[pyfunction]
#[pyo3(signature = (lines))]
fn prune_python_traceback(lines: Vec<String>) -> Vec<String> {
    prune_python_lines(&lines)
}

/// Port of `pruners.traceback.prune_js_traceback` (Phase 1d).
#[pyfunction]
#[pyo3(signature = (lines))]
fn prune_js_traceback(lines: Vec<String>) -> Vec<String> {
    prune_js_lines(&lines)
}

/// Port of `pruners.traceback.prune_traceback` (Phase 1d).
///
/// The Python original swallows every exception and returns `text`; this port
/// has no fallible step (no `unwrap`/`expect` on user data, no unchecked
/// indexing) and reproduces the same early returns instead.
#[pyfunction]
#[pyo3(signature = (text))]
fn prune_traceback(text: String) -> String {
    if text.is_empty() {
        return text;
    }
    let has_py = text.contains("Traceback (most recent call last):");
    let has_js = text.contains("\n    at ")
        || text.contains("\n  at ")
        || text.starts_with("    at ")
        || text.starts_with("  at ");
    if !has_py && !has_js {
        return text;
    }

    let mut lines: Vec<String> = text.split('\n').map(|s| s.to_string()).collect();
    if has_py {
        lines = prune_python_lines(&lines);
    }
    if has_js {
        lines = prune_js_lines(&lines);
    }

    let res = lines.join("\n");
    // Python `len()` counts characters, not bytes.
    if char_len(&res) < char_len(&text) {
        res
    } else {
        text
    }
}


#[pymodule]
fn trimtok_fast(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(is_exempt, m)?)?;
    m.add_function(wrap_pyfunction!(group_directory_siblings, m)?)?;
    m.add_function(wrap_pyfunction!(prune_unified_diff, m)?)?;
    m.add_function(wrap_pyfunction!(is_exempt_batch, m)?)?;
    m.add_function(wrap_pyfunction!(is_value_line, m)?)?;
    m.add_function(wrap_pyfunction!(is_value_line_batch, m)?)?;
    m.add_function(wrap_pyfunction!(slot_sub_batch, m)?)?;
    m.add_function(wrap_pyfunction!(template_scan_batch, m)?)?;
    m.add_function(wrap_pyfunction!(template_scan_batch2, m)?)?;
    m.add_function(wrap_pyfunction!(normalize_batch, m)?)?;
    m.add_function(wrap_pyfunction!(fault_sig_batch, m)?)?;
    m.add_function(wrap_pyfunction!(fuzzy_batch, m)?)?;
    m.add_function(wrap_pyfunction!(fault_batch, m)?)?;
    m.add_function(wrap_pyfunction!(prune_python_traceback, m)?)?;
    m.add_function(wrap_pyfunction!(prune_js_traceback, m)?)?;
    m.add_function(wrap_pyfunction!(prune_traceback, m)?)?;
    Ok(())
}
