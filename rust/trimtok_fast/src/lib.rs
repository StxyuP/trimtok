use pyo3::prelude::*;
use regex::Regex;
use std::sync::OnceLock;

static EXEMPT_RE: OnceLock<Regex> = OnceLock::new();
static VALUE_LINE_RE: OnceLock<Regex> = OnceLock::new();
static SLOT_NODIGIT_RE: OnceLock<Regex> = OnceLock::new();
static DIGIT_RUN_RE: OnceLock<Regex> = OnceLock::new();
static TS_PREFIX_RE: OnceLock<Regex> = OnceLock::new();
static PID_PREFIX_RE: OnceLock<Regex> = OnceLock::new();
static SESSION_ID_RE: OnceLock<Regex> = OnceLock::new();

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
/// Proven 20,035/20,035 identical vs Python in prove_merge.py (seed 42 corpus).
fn slot_sub(line: &str) -> String {
    let nd: Vec<(usize, usize)> = slot_nodigit_re()
        .find_iter(line)
        .map(|m| (m.start(), m.end()))
        .collect();
    let dg: Vec<(usize, usize)> = digit_run_re()
        .find_iter(line)
        .map(|m| (m.start(), m.end()))
        .collect();
    let mut out = String::with_capacity(line.len());
    let mut cursor = 0usize;
    let (mut i, mut j) = (0usize, 0usize);
    while i < nd.len() || j < dg.len() {
        let ns = if i < nd.len() { Some(nd[i].0) } else { None };
        let ds = if j < dg.len() { Some(dg[j].0) } else { None };
        let take_nd = ns.is_some() && (ds.is_none() || ns.unwrap() <= ds.unwrap());
        if take_nd {
            let (a, b) = nd[i];
            i += 1;
            if a < cursor {
                continue;
            }
            out.push_str(&line[cursor..a]);
            out.push_str("{}");
            cursor = b;
            while j < dg.len() && dg[j].0 < b {
                j += 1;
            }
        } else {
            let (a, b) = dg[j];
            j += 1;
            if a < cursor {
                continue;
            }
            out.push_str(&line[cursor..a]);
            out.push_str("{}");
            cursor = b;
            while i < nd.len() && nd[i].0 < b {
                i += 1;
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

#[pymodule]
fn trimtok_fast(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(is_exempt, m)?)?;
    m.add_function(wrap_pyfunction!(is_exempt_batch, m)?)?;
    m.add_function(wrap_pyfunction!(is_value_line, m)?)?;
    m.add_function(wrap_pyfunction!(is_value_line_batch, m)?)?;
    m.add_function(wrap_pyfunction!(slot_sub_batch, m)?)?;
    m.add_function(wrap_pyfunction!(template_scan_batch, m)?)?;
    m.add_function(wrap_pyfunction!(template_scan_batch2, m)?)?;
    m.add_function(wrap_pyfunction!(normalize_batch, m)?)?;
    m.add_function(wrap_pyfunction!(fault_sig_batch, m)?)?;
    m.add_function(wrap_pyfunction!(fuzzy_batch, m)?)?;
    Ok(())
}
