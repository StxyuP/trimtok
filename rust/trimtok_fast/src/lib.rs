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

// The four fault regexes below are machine-translated from CPython's patterns:
// lookaround -> guard classes,  -> Python-\w guards, \s/\S spelled out,
// (?i) i-folds (U+0130/U+0131) added by hand, and $ -> optional newline + $.
const ERROR_RE_PATTERN: &str = r#"(?i)(^|[^A-Za-z0-9_\u{130}\u{131}])(?:(?:error(?:s)?|except[Ii\u{130}\u{131}]on|traceback|fa[Ii\u{130}\u{131}]l(?:ed|ures?|s)?|pan[Ii\u{130}\u{131}]c(?:ked)?|fatal|cr[Ii\u{130}\u{131}]t[Ii\u{130}\u{131}]cal|warn(?:[Ii\u{130}\u{131}]ng|[Ii\u{130}\u{131}]ngs)?|den[Ii\u{130}\u{131}]ed|refused|t[Ii\u{130}\u{131}]meout|seg(?:fault|mentat[Ii\u{130}\u{131}]on[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+fault)|s[Ii\u{130}\u{131}]g(?:segv|abrt|bus|k[Ii\u{130}\u{131}]ll|term)|undef[Ii\u{130}\u{131}]ned[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+reference|k[Ii\u{130}\u{131}]lled|assert(?:[Ii\u{130}\u{131}]on)?(?:error|[Ii\u{130}\u{131}]on|[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+fa[Ii\u{130}\u{131}]led)?|oom(?:k[Ii\u{130}\u{131}]lled)?|npm[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+err!|ep[Ii\u{130}\u{131}]pe|ex[Ii\u{130}\u{131}]t[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+(?:code|status)[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+[1-9]\d*|out[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+of[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+memory|bad[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+gateway|ข้อผิดพลาด|ผิดพลาด|ล้มเหลว|ขัดข้อง)(?:[^A-Za-z0-9_\u{130}\u{131}]|$)|status(?:_code)?[=:\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+5\d{2}(?:[^0-9A-Za-z_\u{130}\u{131}]|$)|http[/\d.\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]*5\d{2}(?:[^0-9A-Za-z_\u{130}\u{131}]|$))|(?:^|[^\p{L}\p{N}_])[A-Za-z_\u{130}\u{131}][A-Za-z0-9_\u{130}\u{131}]*(?:Error|Except[Ii\u{130}\u{131}]on)(?:[^\p{L}\p{N}_]|$)|(?:^|[^\p{L}\p{N}_])[A-Za-z_\u{130}\u{131}][A-Za-z0-9_\u{130}\u{131}]*(?:Fault|Pan[Ii\u{130}\u{131}]c|Alert):|(?:^|[^A-Za-z0-9_\u{130}\u{131}])(?:CR[Ii\u{130}\u{131}]T[Ii\u{130}\u{131}]CAL|FATAL|ERROR|FA[Ii\u{130}\u{131}]L|FA[Ii\u{130}\u{131}]LED|FAULT|PAN[Ii\u{130}\u{131}]C)_[A-Za-z0-9_\u{130}\u{131}]{2,}:|\[(?:CR[Ii\u{130}\u{131}]T[Ii\u{130}\u{131}]CAL|FATAL|ERROR|FA[Ii\u{130}\u{131}]L|FA[Ii\u{130}\u{131}]LED|FAULT|PAN[Ii\u{130}\u{131}]C)_[A-Za-z0-9_\u{130}\u{131}]+\]|no such f[Ii\u{130}\u{131}]le|cannot stat|unable to locate|cannot (?:open|access)|(?:^|[^A-Za-z0-9_\u{130}\u{131}])err_[a-z0-9_\u{130}\u{131}]{2,}|(?:^|[^\p{L}\p{N}_])(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPT[Ii\u{130}\u{131}]ONS)[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+[^\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+(?:[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+HTTP/[\d.]+)?\"?[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+5\d{2}(?:[^0-9]|$)|^[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]*(?:F[Ii\u{130}\u{131}]le |  at |Caused by:|\d+:[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+0x[0-9a-fA-F]+)"#;
const BENIGN_RE_PATTERN: &str = r#"(?i)(^|[^A-Za-z0-9_\u{130}\u{131}])(?:no[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+(?:error|errors|warn[Ii\u{130}\u{131}]ng|warn[Ii\u{130}\u{131}]ngs|warn|warns|fa[Ii\u{130}\u{131}]lure|fa[Ii\u{130}\u{131}]lures|fa[Ii\u{130}\u{131}]l|fa[Ii\u{130}\u{131}]ls|except[Ii\u{130}\u{131}]on|except[Ii\u{130}\u{131}]ons|fault|faults|pan[Ii\u{130}\u{131}]c|pan[Ii\u{130}\u{131}]cs|assert[Ii\u{130}\u{131}]on|assert[Ii\u{130}\u{131}]ons|[Ii\u{130}\u{131}]ssue|[Ii\u{130}\u{131}]ssues|problem|problems|crash|crashes)|(?:0|zero)[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+(?:error|errors|warn[Ii\u{130}\u{131}]ng|warn[Ii\u{130}\u{131}]ngs|warn|warns|fa[Ii\u{130}\u{131}]lure|fa[Ii\u{130}\u{131}]lures|except[Ii\u{130}\u{131}]on|except[Ii\u{130}\u{131}]ons|[Ii\u{130}\u{131}]ssue|[Ii\u{130}\u{131}]ssues|problem|problems)|w[Ii\u{130}\u{131}]thout[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+(?:error|errors|warn[Ii\u{130}\u{131}]ng|warn[Ii\u{130}\u{131}]ngs|warn|warns|fa[Ii\u{130}\u{131}]lure|fa[Ii\u{130}\u{131}]lures)|error[- ](?:handl[Ii\u{130}\u{131}]ng|pol[Ii\u{130}\u{131}]cy|recovery|detect[Ii\u{130}\u{131}]on|report[Ii\u{130}\u{131}]ng|check[Ii\u{130}\u{131}]ng|track[Ii\u{130}\u{131}]ng|summary|count|counts|free|bound|bounds|tolerant|correct[Ii\u{130}\u{131}]on))"#;
const PASS_VERDICT_RE_PATTERN: &str = r#"^[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]*(?:(?:PASS|PASSED)(?:[^\p{L}\p{N}_]|$)|\[OK\]|\[PASS\]|[✓✔](?:[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]|(?:\n)?$))|^[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]*(?:OK|ok)[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]*(?:\n)?$|^ok[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+[^\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+[\d.]+s[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]*(?:\n)?$|\.\.\.[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+(?:ok|PASSED|skipped|SKIPPED)[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]*(?:\n)?$"#;
const HARD_FAIL_RE_PATTERN: &str = r#"(?:FAILED|FAIL:|ERROR:|Traceback|panic:|AssertionError)"#;

fn error_re() -> &'static Regex {
    ERROR_RE.get_or_init(|| Regex::new(ERROR_RE_PATTERN).expect("ERROR_RE must compile"))
}

/// CPython `_BENIGN_RE` with its lookbehind as capture group 1: `fault_line`
/// re-inserts the guard char with "$1 " (a zero-width strip in Python).
fn benign_re() -> &'static Regex {
    BENIGN_RE.get_or_init(|| Regex::new(BENIGN_RE_PATTERN).expect("BENIGN_RE must compile"))
}

fn pass_verdict_re() -> &'static Regex {
    PASS_VERDICT_RE.get_or_init(|| {
        Regex::new(PASS_VERDICT_RE_PATTERN).expect("PASS_VERDICT_RE must compile")
    })
}

fn hard_fail_re() -> &'static Regex {
    HARD_FAIL_RE.get_or_init(|| Regex::new(HARD_FAIL_RE_PATTERN).expect("HARD_FAIL_RE must compile"))
}

const WS_COLLAPSE_PATTERN: &str = r#"[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+"#;
const STATUS5_PATTERN: &str = r#"(?i)status(?:_code)?[=:\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+5\d{2}(?:[^0-9]|$)"#;
const HTTP5_PATTERN: &str = r#"(?i)http[/\d.\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]*5\d{2}(?:[^0-9]|$)"#;
const HTTPREQ5_PATTERN: &str = r#"(?:^|[^\p{L}\p{N}_])(?:get|post|put|delete|patch|head|options)[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+[^\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+(?:[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+http/[\d.]+)?\"?[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+5\d{2}(?:[^0-9]|$)"#;
const HEXFRAME_PATTERN: &str = r#"\d+:[\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]+0x[0-9a-fA-F]+"#;

const ERROR_HINTS: [&str; 43] = [
    r#"error"#,
    r#"exception"#,
    r#"traceback"#,
    r#"fail"#,
    r#"panic"#,
    r#"fatal"#,
    r#"critical"#,
    r#"warn"#,
    r#"denied"#,
    r#"refused"#,
    r#"timeout"#,
    r#"segfault"#,
    r#"segmentation"#,
    r#"fault"#,
    r#"assert"#,
    r#"oom"#,
    r#"epipe"#,
    r#"exit code"#,
    r#"exit status"#,
    r#"out of memory"#,
    r#"oomkilled"#,
    r#"npm err!"#,
    r#"bad gateway"#,
    r#"undefined reference"#,
    r#"killed"#,
    r#"sigsegv"#,
    r#"sigabrt"#,
    r#"sigbus"#,
    r#"sigkill"#,
    r#"sigterm"#,
    r#"alert"#,
    r#"no such file"#,
    r#"cannot stat"#,
    r#"unable to locate"#,
    r#"cannot open"#,
    r#"cannot access"#,
    r#"err_"#,
    r#"ผิดพลาด"#,
    r#"ล้มเหลว"#,
    r#"ขัดข้อง"#,
    r#"ข้อผิดพลาด"#,
    r#"file "#,
    r#"caused by:"#,
];

fn ws_collapse_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(WS_COLLAPSE_PATTERN).expect("WS_COLLAPSE_RE must compile"))
}

fn status5_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(STATUS5_PATTERN).expect("STATUS5_RE must compile"))
}

fn http5_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(HTTP5_PATTERN).expect("HTTP5_RE must compile"))
}

fn http_req5_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(HTTPREQ5_PATTERN).expect("HTTP_REQ5_RE must compile"))
}

fn hex_frame_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(HEXFRAME_PATTERN).expect("HEX_FRAME_RE must compile"))
}

/// Port of signals.looks_suspicious. The prefilter is load-bearing, not an
/// optimisation to drop: CPython lowercases with the full Unicode mapping
/// ("\u{130}" -> "i\u{307}"), so a line can be rejected by the hint scan
/// where the case-insensitive error regex alone would match.
fn looks_suspicious(low: &str) -> bool {
    if low.contains("  at ") || low.contains("\tat ") {
        return true;
    }
    let collapsed;
    let low = if low.contains('\t') || low.contains("  ") {
        collapsed = ws_collapse_re().replace_all(low, " ").into_owned();
        collapsed.as_str()
    } else {
        low
    };
    if ERROR_HINTS.iter().any(|h| low.contains(h)) {
        return true;
    }
    if low.contains("status") && status5_re().is_match(low) {
        return true;
    }
    if low.contains("http") && http5_re().is_match(low) {
        return true;
    }
    if low.contains(" 5") && http_req5_re().is_match(low) {
        return true;
    }
    if low.contains("0x") && hex_frame_re().is_match(low) {
        return true;
    }
    false
}

/// Port of signals._compute_fault (Phase 2b). Line-wise contract: lines come
/// from split-on-newline and never contain a newline.
fn fault_line(line: &str) -> bool {
    if line.is_empty() {
        return false;
    }
    if !looks_suspicious(&line.to_lowercase()) {
        return false;
    }
    if pass_verdict_re().is_match(line) && !hard_fail_re().is_match(line) {
        return false;
    }
    // "$1 " restores the captured guard char ("" at line start) then a space,
    // mirroring Python's zero-width lookbehind strip.
    let probe = benign_re().replace_all(line, "$1 ");
    error_re().is_match(&probe)
}

/// Collect a Python list of str into Rust strings. Lone surrogates cannot cross
/// as `&str`; each becomes `?` exactly like the CPython `encode("utf-8",
/// "replace")` that `signals._surrogate_safe` used to run in Python.
fn py_lines(lines: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let mut out = Vec::with_capacity(lines.len().unwrap_or(0));
    for item in lines.try_iter()? {
        let item = item?;
        let s = item
            .cast::<pyo3::types::PyString>()
            .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected str"))?;
        out.push(match s.to_str() {
            Ok(v) => v.to_owned(),
            Err(_) => wtf8_lossy_1to1(s, '?'),
        });
    }
    Ok(out)
}

fn fault_batch_lines(lines: &[String]) -> Vec<bool> {
    lines.iter().map(|l| fault_line(l)).collect()
}

/// Batch verdicts for a whole payload (t13). One FFI crossing.
#[pyfunction]
fn fault_batch(lines: &Bound<'_, PyAny>) -> PyResult<Vec<bool>> {
    let lines = py_lines(lines)?;
    Ok(fault_batch_lines(&lines))
}

/// Port of signals.is_fault_line (Phase 2b): single-line fault verdict.
#[pyfunction]
#[pyo3(signature = (text))]
fn is_fault_line(text: &Bound<'_, pyo3::types::PyString>) -> bool {
    match text.to_str() {
        Ok(s) => !s.is_empty() && fault_line(s),
        Err(_) => {
            let owned = wtf8_lossy_1to1(text, '\u{FFFD}');
            !owned.is_empty() && fault_line(&owned)
        }
    }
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
fn is_exempt(text: &Bound<'_, pyo3::types::PyString>) -> bool {
    match text.to_str() {
        Ok(line) => is_exempt_str(line),
        Err(_) => is_exempt_str(&wtf8_lossy_1to1(text, '?')),
    }
}

fn is_exempt_str(line: &str) -> bool {
    if line.starts_with("TRIMTOK_KEEP:") {
        return true;
    }
    exempt_re().is_match(line)
}

/// Port of signals._VALUE_LINE_RE.search (line-wise contract: no trailing \n).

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

/// Combined batch: one FFI crossing per payload computing exempt flags,
/// value-line flags, and slot-substituted text for template keys.
/// Two-input: exempt/value verdicts on the raw lines, slot substitution on the
/// normalized lines, because callers check the value pattern on the original
/// line but build template keys from the normalized one. Contract:
/// raw_lines.len() == norm_lines.len() (enforced by zipping).
#[pyfunction]
fn template_scan_batch2(
    raw_lines: &Bound<'_, PyAny>,
    norm_lines: &Bound<'_, PyAny>,
) -> PyResult<(Vec<bool>, Vec<bool>, Vec<String>)> {
    let raw_lines = py_lines(raw_lines)?;
    let norm_lines = py_lines(norm_lines)?;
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
    Ok((exempt, value, slots))
}

/// Port of core._normalize_line for a whole payload (t12). One FFI crossing.
#[pyfunction]
fn normalize_batch(lines: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let lines = py_lines(lines)?;
    Ok(lines.iter().map(|l| normalize_line(l)).collect())
}

/// Port of core._fault_sig for a whole payload (t12). One FFI crossing.
#[pyfunction]
fn fault_sig_batch(lines: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let lines = py_lines(lines)?;
    Ok(lines.iter().map(|l| fault_sig(l)).collect())
}

/// RapidFuzz Levenshtein.normalized_similarity for requested pairs (t12).
/// pairs: index pairs into `strings`; callers compare against the 0.85 fold
/// threshold, so the raw ratio as f64 is enough.
#[pyfunction]
fn fuzzy_batch(strings: &Bound<'_, PyAny>, pairs: Vec<(usize, usize)>) -> PyResult<Vec<f64>> {
    let strings = py_lines(strings)?;
    let n = strings.len();
    Ok(pairs
        .iter()
        .map(|&(a, b)| {
            if a >= n || b >= n {
                0.0
            } else {
                lev_normalized_similarity(&strings[a], &strings[b])
            }
        })
        .collect())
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


// ---------------------------------------------------------------------------
// Phase 1f: pruners.fold.fold_sections / fold_text_structure
// ---------------------------------------------------------------------------
//
// Depends on `fault_line` (the t13 port of signals._compute_fault) already
// present in this crate; everything else below is self-contained. Every name is
// `fold_`/`FOLD_`-prefixed so this block can be pasted into lib.rs without
// colliding with the earlier phases.

const FOLD_MIN_TEXT_FOLD_RUN: usize = 4;
const FOLD_MIN_TEXT_FOLD_RATIO: f64 = 0.12;
const FOLD_MIN_TEXT_KEEP_RATIO: f64 = 0.15;
const FOLD_MAX_SHAPE_SAMPLES: usize = 25;

const FOLD_SECTION_MIN_LINES: i64 = 10;
const FOLD_SECTION_HEAD_KEEP: i64 = 8;
const FOLD_SECTION_TAIL_KEEP: i64 = 4;
const FOLD_SECTION_KEEP_RATIO: f64 = 0.20;
const FOLD_SECTION_HEAD_MAX_CHARS: usize = 120;
const FOLD_MIN_TOTAL_LINES: usize = 40;
const FOLD_MIN_SAVED: i64 = 200;

const FOLD_KEEP_PREFIX: &str = "TRIMTOK_KEEP:";

/// Python `\s` for str patterns is `Py_UNICODE_ISSPACE` — exactly these 29 code
/// points. Rust's `char::is_whitespace` (and the regex crate's `\s`) excludes
/// U+001C..U+001F, so the class is spelled out.
const FOLD_SPACE_CLASS: &str = r"[\t\n\x0b\x0c\r \x{1c}-\x{1f}\x{85}\x{a0}\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]";
const FOLD_NONSPACE_CLASS: &str = r"[^\t\n\x0b\x0c\r \x{1c}-\x{1f}\x{85}\x{a0}\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]";
/// Python `\w` is `str.isalnum()` + `_` (categories L* and N*), NOT the regex
/// crate's `\w`, which additionally counts marks (\p{M}) — e.g. Thai vowel signs.
const FOLD_WORD_CLASS: &str = r"[\p{L}\p{N}_]";

static FOLD_TEXT_STRUCT_RE: OnceLock<Regex> = OnceLock::new();
static FOLD_SECTION_HEAD_RE: OnceLock<Regex> = OnceLock::new();

fn fold_text_struct_re() -> &'static Regex {
    // pruners.fold._TEXT_STRUCT_RE, applied with re.match (anchored at 0) to a
    // line that never contains "\n", so Python's `$` is Rust's end-of-haystack.
    FOLD_TEXT_STRUCT_RE.get_or_init(|| {
        Regex::new(&format!(
            concat!(
                r"^ {{0,3}}(?:#{{1,6}}{sp}|```|~~~|\|.*\||[-*_]{{3,}}{sp}*$)",
                r"|^(?: {{0,2}})?[A-Za-z_$][{w}.$/-]*:[ \t]*(?:{nsp}|$)",
                r"|^{sp}{{0,3}}[A-Za-z][{w}.-]*::",
            ),
            sp = FOLD_SPACE_CLASS,
            w = FOLD_WORD_CLASS,
            nsp = FOLD_NONSPACE_CLASS,
        ))
        .expect("FOLD_TEXT_STRUCT_RE must compile")
    })
}

fn fold_section_head_re() -> &'static Regex {
    // pruners.fold._SECTION_HEAD_RE — matched against `ln.strip()`.
    FOLD_SECTION_HEAD_RE.get_or_init(|| {
        Regex::new(&format!(
            r"^(?:={{3,}}|-{{3,}}|#{{2,4}}){sp}*{nsp}.{{0,110}}$",
            sp = FOLD_SPACE_CLASS,
            nsp = FOLD_NONSPACE_CLASS,
        ))
        .expect("FOLD_SECTION_HEAD_RE must compile")
    })
}

/// Python `len()` on a str counts characters; Rust `str::len()` counts bytes.
fn fold_char_len(s: &str) -> usize {
    s.chars().count()
}

/// Python `str.isspace()` / `\s` predicate.
fn fold_is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

fn fold_strip(s: &str) -> &str {
    s.trim_matches(fold_is_space)
}

fn fold_lstrip(s: &str) -> &str {
    s.trim_start_matches(fold_is_space)
}

/// Port of signals.is_important: the KEEP marker wins, else the fault verdict.
fn fold_is_important(line: &str) -> bool {
    if line.is_empty() {
        return false;
    }
    if line.starts_with(FOLD_KEEP_PREFIX) {
        return true;
    }
    fault_line(line)
}

// --- minimal JSON shape parser ---------------------------------------------
//
// pruners.fold._json_shape calls `json.loads` and keeps only the *shape* of a
// record, but it must still reject exactly what Python's decoder rejects — a
// malformed line that parsed would be sampled as a shape instead of ignored.

/// A decoded JSON key, held as code points rather than a `String`: Python's
/// decoder keeps lone surrogates produced by `\uD800` escapes, which Rust
/// strings cannot represent, and key identity plus sort order must match.
type FoldKey = Vec<u32>;

#[derive(Clone, PartialEq, Eq, Hash)]
enum FoldHead {
    Keys(Vec<FoldKey>),
    Type(&'static str),
    Empty,
}

#[derive(Clone, PartialEq, Eq, Hash)]
enum FoldShape {
    Obj(Vec<FoldKey>),
    Arr(usize, FoldHead),
}

/// Python's decoder recurses and dies with RecursionError somewhere between
/// 15k and 20k nesting levels (stack dependent). This parser is iterative, so
/// it needs an explicit cap; 16,000 sits inside Python's accepted range.
const FOLD_JSON_MAX_DEPTH: usize = 16_000;
/// CPython refuses to build an int from more than 4300 digits (ValueError),
/// which `_json_shape` swallows into `None`.
const FOLD_JSON_MAX_INT_DIGITS: usize = 4300;

struct FoldJson<'a> {
    b: &'a [u8],
    i: usize,
}

impl<'a> FoldJson<'a> {
    fn peek(&self) -> Option<u8> {
        self.b.get(self.i).copied()
    }

    /// json's own whitespace set is only these four — NOT Python's `\s`.
    fn ws(&mut self) {
        while let Some(c) = self.peek() {
            if c == b' ' || c == b'\t' || c == b'\n' || c == b'\r' {
                self.i += 1;
            } else {
                break;
            }
        }
    }

    fn starts_with(&self, w: &[u8]) -> bool {
        self.b.len() >= self.i + w.len() && &self.b[self.i..self.i + w.len()] == w
    }

    fn hex4(&mut self) -> Option<u32> {
        let mut v: u32 = 0;
        for _ in 0..4 {
            let c = self.peek()?;
            let d = match c {
                b'0'..=b'9' => (c - b'0') as u32,
                b'a'..=b'f' => (c - b'a') as u32 + 10,
                b'A'..=b'F' => (c - b'A') as u32 + 10,
                _ => return None,
            };
            v = v * 16 + d;
            self.i += 1;
        }
        Some(v)
    }

    /// Parse a string literal at `self.i`; returns its decoded code points.
    fn string(&mut self) -> Option<Vec<u32>> {
        if self.peek()? != b'"' {
            return None;
        }
        self.i += 1;
        let mut out: Vec<u32> = Vec::new();
        loop {
            let c = self.peek()?;
            if c == b'"' {
                self.i += 1;
                return Some(out);
            }
            if c == b'\\' {
                self.i += 1;
                let e = self.peek()?;
                self.i += 1;
                match e {
                    b'"' => out.push(0x22),
                    b'\\' => out.push(0x5c),
                    b'/' => out.push(0x2f),
                    b'b' => out.push(0x08),
                    b'f' => out.push(0x0c),
                    b'n' => out.push(0x0a),
                    b'r' => out.push(0x0d),
                    b't' => out.push(0x09),
                    b'u' => {
                        let hi = self.hex4()?;
                        if (0xd800..=0xdbff).contains(&hi)
                            && self.b.get(self.i) == Some(&b'\\')
                            && self.b.get(self.i + 1) == Some(&b'u')
                        {
                            let save = self.i;
                            self.i += 2;
                            match self.hex4() {
                                Some(lo) if (0xdc00..=0xdfff).contains(&lo) => {
                                    out.push(0x10000 + ((hi - 0xd800) << 10) + (lo - 0xdc00));
                                }
                                _ => {
                                    self.i = save;
                                    out.push(hi);
                                }
                            }
                        } else {
                            out.push(hi);
                        }
                    }
                    _ => return None,
                }
            } else if c < 0x20 {
                // strict mode: raw control characters are rejected
                return None;
            } else {
                let len = if c < 0x80 {
                    1
                } else if c < 0xe0 {
                    2
                } else if c < 0xf0 {
                    3
                } else {
                    4
                };
                if self.i + len > self.b.len() {
                    return None;
                }
                let s = std::str::from_utf8(&self.b[self.i..self.i + len]).ok()?;
                let ch = s.chars().next()?;
                out.push(ch as u32);
                self.i += len;
            }
        }
    }

    /// Parse a number (or NaN/Infinity); returns the Python type name.
    fn number(&mut self) -> Option<&'static str> {
        if self.peek()? == b'-' {
            self.i += 1;
            if self.starts_with(b"NaN") {
                return None; // "-NaN" is rejected by Python's decoder
            }
        }
        if self.starts_with(b"NaN") {
            self.i += 3;
            return Some("float");
        }
        if self.starts_with(b"Infinity") {
            self.i += 8;
            return Some("float");
        }
        let int_start = self.i;
        match self.peek()? {
            b'0' => self.i += 1,
            b'1'..=b'9' => {
                self.i += 1;
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.i += 1;
                }
            }
            _ => return None,
        }
        let int_digits = self.i - int_start;
        let mut is_float = false;
        if self.peek() == Some(b'.') {
            self.i += 1;
            let fs = self.i;
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.i += 1;
            }
            if self.i == fs {
                return None;
            }
            is_float = true;
        }
        if matches!(self.peek(), Some(b'e') | Some(b'E')) {
            let save = self.i;
            self.i += 1;
            if matches!(self.peek(), Some(b'+') | Some(b'-')) {
                self.i += 1;
            }
            let es = self.i;
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.i += 1;
            }
            if self.i == es {
                self.i = save;
                return None;
            }
            is_float = true;
        }
        if is_float {
            Some("float")
        } else {
            if int_digits > FOLD_JSON_MAX_INT_DIGITS {
                return None; // CPython: ValueError on >4300-digit ints
            }
            Some("int")
        }
    }

    fn literal(&mut self, w: &[u8]) -> Option<&'static str> {
        if self.starts_with(w) {
            self.i += w.len();
            Some("literal")
        } else {
            None
        }
    }

    /// Parse one scalar token; returns its Python type name.
    fn scalar(&mut self) -> Option<&'static str> {
        match self.peek()? {
            b'"' => {
                self.string()?;
                Some("str")
            }
            b't' => self.literal(b"true").map(|_| "bool"),
            b'f' => self.literal(b"false").map(|_| "bool"),
            b'n' => self.literal(b"null").map(|_| "NoneType"),
            _ => self.number(),
        }
    }
}

struct FoldFrame {
    is_obj: bool,
    count: usize,
    keys: Vec<FoldKey>,
    capture: bool,
}

struct FoldOut {
    head: Option<FoldHead>,
    shape: Option<FoldShape>,
}

fn fold_sorted_keys(mut keys: Vec<FoldKey>) -> Vec<FoldKey> {
    keys.sort();
    keys.dedup();
    keys
}

/// Bookkeeping for a value that just finished parsing.
fn fold_complete(
    stack: &mut Vec<FoldFrame>,
    out: &mut FoldOut,
    top_obj: bool,
    is_obj: bool,
    keys: Vec<FoldKey>,
    count: usize,
    scalar: Option<&'static str>,
) {
    let depth = stack.len();
    match stack.last_mut() {
        Some(parent) => {
            parent.count += 1;
            if depth == 1 && !top_obj && parent.count == 1 {
                out.head = Some(if is_obj {
                    FoldHead::Keys(fold_sorted_keys(keys))
                } else {
                    match scalar {
                        Some(t) => FoldHead::Type(t),
                        None => FoldHead::Type("list"),
                    }
                });
            }
        }
        None => {
            out.shape = Some(if is_obj {
                FoldShape::Obj(fold_sorted_keys(keys))
            } else {
                FoldShape::Arr(count, out.head.take().unwrap_or(FoldHead::Empty))
            });
        }
    }
}

/// Port of `pruners.fold._json_shape`. `stripped` is the already-stripped line;
/// `None` means "not a JSON record" (the Python original returns None too).
fn fold_json_shape(stripped: &str) -> Option<FoldShape> {
    let b = stripped.as_bytes();
    let mut p = FoldJson { b, i: 0 };
    p.ws();
    let top_obj = match p.peek()? {
        b'{' => true,
        b'[' => false,
        _ => return None,
    };

    let mut stack: Vec<FoldFrame> = Vec::new();
    let mut out = FoldOut {
        head: None,
        shape: None,
    };
    // 0 = expect a value, 1 = after a value, 2 = expect an object key,
    // 3 = expect the ':' that follows a key.
    let mut state: u8 = 0;
    let mut pending_key: FoldKey = Vec::new();

    while out.shape.is_none() {
        match state {
            0 => {
                p.ws();
                let c = p.peek()?;
                if c == b'{' || c == b'[' {
                    if stack.len() >= FOLD_JSON_MAX_DEPTH {
                        return None;
                    }
                    let is_obj = c == b'{';
                    let capture =
                        stack.is_empty() || (stack.len() == 1 && !top_obj && stack[0].count == 0);
                    stack.push(FoldFrame {
                        is_obj,
                        count: 0,
                        keys: Vec::new(),
                        capture,
                    });
                    p.i += 1;
                    p.ws();
                    if is_obj {
                        if p.peek()? == b'}' {
                            p.i += 1;
                            let f = stack.pop()?;
                            fold_complete(&mut stack, &mut out, top_obj, true, f.keys, f.count, None);
                            state = 1;
                        } else {
                            state = 2;
                        }
                    } else if p.peek()? == b']' {
                        p.i += 1;
                        let f = stack.pop()?;
                        fold_complete(&mut stack, &mut out, top_obj, false, f.keys, f.count, None);
                        state = 1;
                    }
                } else {
                    let t = p.scalar()?;
                    fold_complete(&mut stack, &mut out, top_obj, false, Vec::new(), 0, Some(t));
                    state = 1;
                }
            }
            2 => {
                p.ws();
                if p.peek()? != b'"' {
                    return None;
                }
                pending_key = p.string()?;
                state = 3;
            }
            3 => {
                p.ws();
                if p.peek()? != b':' {
                    return None;
                }
                p.i += 1;
                if let Some(f) = stack.last_mut() {
                    if f.capture {
                        f.keys.push(std::mem::take(&mut pending_key));
                    }
                }
                state = 0;
            }
            _ => {
                if stack.is_empty() {
                    return None; // unreachable: shape is set when the stack empties
                }
                p.ws();
                let is_obj = stack.last()?.is_obj;
                let c = p.peek()?;
                if is_obj {
                    match c {
                        b',' => {
                            p.i += 1;
                            state = 2;
                        }
                        b'}' => {
                            p.i += 1;
                            let f = stack.pop()?;
                            fold_complete(&mut stack, &mut out, top_obj, true, f.keys, f.count, None);
                            state = 1;
                        }
                        _ => return None,
                    }
                } else {
                    match c {
                        b',' => {
                            p.i += 1;
                            state = 0;
                        }
                        b']' => {
                            p.i += 1;
                            let f = stack.pop()?;
                            fold_complete(&mut stack, &mut out, top_obj, false, f.keys, f.count, None);
                            state = 1;
                        }
                        _ => return None,
                    }
                }
            }
        }
    }

    p.ws();
    if p.i != b.len() {
        return None; // "Extra data"
    }
    out.shape
}

// --- the two ports ----------------------------------------------------------

/// Port of `pruners.fold.fold_sections` (Phase 1f).
///
/// The Python original wraps everything in `try/except Exception: return None`,
/// so this port is panic-free instead of catching: every slice is guarded by
/// the same inequalities the Python code relies on, and the head/tail ranges
/// use saturating arithmetic so an absurd `head_keep`/`tail_keep` cannot
/// overflow.
#[pyfunction]
#[pyo3(signature = (text, *, head_keep = FOLD_SECTION_HEAD_KEEP, tail_keep = FOLD_SECTION_TAIL_KEEP, min_lines = FOLD_SECTION_MIN_LINES))]
fn fold_sections(
    text: String,
    head_keep: i64,
    tail_keep: i64,
    min_lines: i64,
) -> Option<(Vec<String>, i64, i64)> {
    let lines: Vec<&str> = text.split('\n').collect();
    let total = lines.len();
    if total < FOLD_MIN_TOTAL_LINES {
        return None;
    }

    let head_re = fold_section_head_re();
    let mut heads: Vec<usize> = Vec::new();
    for (i, ln) in lines.iter().enumerate() {
        if fold_char_len(ln) <= FOLD_SECTION_HEAD_MAX_CHARS && head_re.is_match(fold_strip(ln)) {
            heads.push(i);
        }
    }
    if heads.len() < 2 {
        return None;
    }

    let mut out: Vec<String> = Vec::new();
    let mut omitted: i64 = 0;

    for b in 0..heads.len() {
        let start = heads[b];
        let end = if b + 1 < heads.len() {
            heads[b + 1]
        } else {
            total
        };
        out.push(lines[start].to_string());
        let body_start = start + 1;
        if body_start > end {
            continue;
        }
        let n = (end - body_start) as i64;
        if n <= min_lines {
            for k in body_start..end {
                out.push(lines[k].to_string());
            }
            continue;
        }

        let bs = body_start as i64;
        let e = end as i64;
        let mut keep: HashSet<i64> = HashSet::new();
        // range(body_start, min(end, body_start + head_keep))
        let hi = std::cmp::min(e, bs.saturating_add(head_keep));
        let mut k = bs;
        while k < hi {
            keep.insert(k);
            k += 1;
        }
        // range(max(body_start, end - tail_keep), end)
        let lo = std::cmp::max(bs, e.saturating_sub(tail_keep));
        let mut k = lo;
        while k < e {
            keep.insert(k);
            k += 1;
        }
        for k in body_start..end {
            if fold_is_important(lines[k]) {
                keep.insert(k as i64);
            }
        }

        let mut k = bs;
        while k < e {
            if keep.contains(&k) {
                out.push(lines[k as usize].to_string());
                k += 1;
                continue;
            }
            let mut m = k;
            while m < e && !keep.contains(&m) {
                m += 1;
            }
            out.push(format!("[... {} lines omitted ...]", m - k));
            omitted += m - k;
            k = m;
        }
    }

    if omitted <= 0 {
        return None;
    }
    let new_text = out.join("\n");
    let text_chars = fold_char_len(&text) as i64;
    let new_chars = fold_char_len(&new_text) as i64;
    let saved = text_chars - new_chars;
    let keep_floor = (FOLD_SECTION_KEEP_RATIO * text_chars as f64).trunc() as i64;
    if saved < FOLD_MIN_SAVED || new_chars < keep_floor {
        return None;
    }
    Some((out, 0, omitted))
}

/// Emit a run of lines, collapsing every maximal gap not in `keep`.
#[allow(clippy::too_many_arguments)]
fn fold_emit_kept(
    out: &mut Vec<String>,
    lines: &[&str],
    keep: &HashSet<usize>,
    start: usize,
    end: usize,
    prefixes: Option<&Vec<String>>,
    nos: Option<&Vec<i64>>,
    use_p: bool,
    ref_tag: &str,
    allow_hint: bool,
) {
    let mut k = start;
    while k < end {
        if keep.contains(&k) {
            let pfx = match prefixes {
                Some(p) if use_p => p[k].as_str(),
                _ => "",
            };
            out.push(format!("{}{}", pfx, lines[k]));
            k += 1;
            continue;
        }
        let mut m = k;
        while m < end && !keep.contains(&m) {
            m += 1;
        }
        let s: i64 = match nos {
            Some(n) if use_p => n[k],
            _ => k as i64 + 1,
        };
        let e: i64 = match nos {
            Some(n) if use_p => n[m - 1],
            _ => m as i64,
        };
        let span: i128 = e as i128 - s as i128 + 1;
        let hint = if allow_hint {
            format!(
                "read_file(offset={}, limit={}) or trimtok_retrieve",
                s, span
            )
        } else {
            "trimtok_retrieve".to_string()
        };
        let pfx = match prefixes {
            Some(p) if use_p => p[k].as_str(),
            _ => "",
        };
        out.push(format!(
            "{}[tt:prose L{}-L{} ({}L){} -> {}]",
            pfx,
            s,
            e,
            span,
            ref_tag,
            hint
        ));
        k = m;
    }
}

/// Port of `pruners.fold.fold_text_structure` (Phase 1f).
///
/// The Python original wraps everything in `try/except Exception: return text, 0`
/// so this port is panic-free instead of catching: `use_p` is only true when
/// both prefix/line-number lists are exactly `total` long, so every index below
/// is in range by construction.
#[pyfunction]
#[pyo3(signature = (text, r#ref = String::new(), *, line_prefixes = None, line_nos = None, allow_read_file_hint = true))]
fn fold_text_structure(
    text: String,
    r#ref: String,
    line_prefixes: Option<Vec<String>>,
    line_nos: Option<Vec<i64>>,
    allow_read_file_hint: bool,
) -> (String, i64) {
    let lines: Vec<&str> = text.split('\n').collect();
    let total = lines.len();
    if total < FOLD_MIN_TOTAL_LINES {
        return (text, 0);
    }

    let use_p = match (&line_prefixes, &line_nos) {
        (Some(p), Some(n)) => p.len() == total && n.len() == total,
        _ => false,
    };

    // Fenced code blocks are structural, including their interiors.
    let struct_re = fold_text_struct_re();
    let mut structf: Vec<bool> = Vec::with_capacity(total);
    let mut fence_char: Option<char> = None;
    for ln in &lines {
        let stripped = fold_lstrip(ln);
        match fence_char {
            Some(fc) => {
                structf.push(true);
                let marker = if fc == '`' { "```" } else { "~~~" };
                if stripped.starts_with(marker) {
                    fence_char = None;
                }
            }
            None => {
                if stripped.starts_with("```") {
                    structf.push(true);
                    fence_char = Some('`');
                } else if stripped.starts_with("~~~") {
                    structf.push(true);
                    fence_char = Some('~');
                } else {
                    structf.push(struct_re.is_match(ln));
                }
            }
        }
    }

    let mut out: Vec<String> = Vec::new();
    let ref_tag = if r#ref.is_empty() {
        String::new()
    } else {
        format!(" {}", r#ref)
    };

    let mut i = 0usize;
    while i < total {
        if structf[i] {
            let pfx = match &line_prefixes {
                Some(p) if use_p => p[i].as_str(),
                _ => "",
            };
            out.push(format!("{}{}", pfx, lines[i]));
            i += 1;
            continue;
        }
        let mut j = i;
        while j < total && !structf[j] {
            j += 1;
        }
        if j - i <= FOLD_MIN_TEXT_FOLD_RUN {
            let keep: HashSet<usize> = (i..j).collect();
            fold_emit_kept(
                &mut out,
                &lines,
                &keep,
                i,
                j,
                line_prefixes.as_ref(),
                line_nos.as_ref(),
                use_p,
                &ref_tag,
                allow_read_file_hint,
            );
        } else {
            let mut keep: HashSet<usize> = HashSet::new();
            keep.insert(i);
            keep.insert(j - 1);
            for k in [i + 1, i + 2] {
                if k < j - 1 {
                    keep.insert(k);
                }
            }
            // First record of each key shape survives (dict insertion order,
            // capped at _MAX_SHAPE_SAMPLES).
            let mut seen: HashMap<FoldShape, ()> = HashMap::new();
            let mut order: Vec<usize> = Vec::new();
            for k in i..j {
                let stripped = fold_strip(lines[k]);
                if stripped.is_empty() {
                    continue;
                }
                let first = stripped.as_bytes()[0];
                if first != b'{' && first != b'[' {
                    continue;
                }
                if let Some(sh) = fold_json_shape(stripped) {
                    if seen.insert(sh, ()).is_none() {
                        order.push(k);
                    }
                }
            }
            for k in order.iter().take(FOLD_MAX_SHAPE_SAMPLES) {
                keep.insert(*k);
            }
            fold_emit_kept(
                &mut out,
                &lines,
                &keep,
                i,
                j,
                line_prefixes.as_ref(),
                line_nos.as_ref(),
                use_p,
                &ref_tag,
                allow_read_file_hint,
            );
        }
        i = j;
    }

    let new_text = out.join("\n");
    let orig_len: i64 = if use_p {
        let mut s: i64 = 0;
        if let Some(p) = &line_prefixes {
            for i in 0..total {
                s += fold_char_len(&p[i]) as i64 + fold_char_len(lines[i]) as i64 + 1;
            }
        }
        s - 1
    } else {
        fold_char_len(&text) as i64
    };
    let new_chars = fold_char_len(&new_text) as i64;
    let saved = orig_len - new_chars;
    let ratio_floor = (FOLD_MIN_TEXT_FOLD_RATIO * orig_len as f64).trunc() as i64;
    if saved < FOLD_MIN_SAVED || saved < ratio_floor {
        return (text, 0);
    }

    let mut data_like: i64 = 0;
    for ln in &lines {
        let a = fold_lstrip(ln);
        let b = a.trim_start_matches(|c: char| c.is_ascii_digit() || c == '|');
        let c = fold_lstrip(b);
        if c.starts_with('{') || c.starts_with('[') {
            data_like += 1;
        }
    }
    let keep_floor = (FOLD_MIN_TEXT_KEEP_RATIO * orig_len as f64).trunc() as i64;
    if new_chars < keep_floor && (data_like as f64) < 0.3 * total as f64 {
        return (text, 0);
    }
    (new_text, saved)
}


// ---------------------------------------------------------------------------
// Phase 1c: pruners.test_runner.prune_test_runner
// ---------------------------------------------------------------------------

/// Python `re` `\s` on a str pattern = Unicode White_Space **plus**
/// U+001C..U+001F. The `regex` crate's `\s` is plain White_Space and omits
/// those four separators, so a test line padded with an ASCII record/group
/// separator would classify differently. Spelled out once, reused for every
/// `\s` / `[^\s]` in this port.
const PY_SPACE_CLASS: &str = concat!(
    r"[\t\n\x0b\x0c\r\x1c-\x1f ",
    r"\x{85}\x{a0}\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]"
);
const PY_NON_SPACE_CLASS: &str = concat!(
    r"[^\t\n\x0b\x0c\r\x1c-\x1f ",
    r"\x{85}\x{a0}\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]"
);

/// Fewer than this many pass lines and the payload is handed back untouched.
const MIN_PASS_LINES: usize = 8;

/// Subset prefilter: every `_TEST_SUMMARY_RE` branch needs one of these
/// literals, so absence proves no match (all are case-sensitive).
const TEST_SUMMARY_HINTS: [&str; 5] = ["Ran ", "passed", "FAILED", "FAIL:", "ERROR:"];

const PASSED_LITERAL: &str = "passed";

/// `_TEST_SUMMARY_RE` line-anchored probes, in Python's tuple order.
const SUMMARY_PROBE_LITERALS: [&str; 4] = ["Ran ", "FAILED", "FAIL:", "ERROR:"];

static PASS_TEST_RE: OnceLock<Regex> = OnceLock::new();
static RAN_PROBE_RE: OnceLock<Regex> = OnceLock::new();
static PY_DIGIT_RE: OnceLock<Regex> = OnceLock::new();

fn pass_test_re() -> &'static Regex {
    // Python: r"^(?:[^\n]+\([^)\n]+\)\s+\.\.\.\s+ok"
    //         r"|[^\n]+::[^\s]+\s+PASSED(?:\s+\[\s*\d+%\])?)\s*$"
    // Used via `.match(line.rstrip("\r"))` on a line that came out of
    // text.split("\n"), so it never contains a newline: Python's `$` (end, or
    // before a trailing \n) and Rust's `$` (end of haystack) coincide, and no
    // `(?m)` is wanted on either side.
    PASS_TEST_RE.get_or_init(|| {
        let s = PY_SPACE_CLASS;
        let ns = PY_NON_SPACE_CLASS;
        Regex::new(&format!(
            r"^(?:[^\n]+\([^)\n]+\){s}+\.\.\.{s}+ok|[^\n]+::{ns}+{s}+PASSED(?:{s}+\[{s}*\d+%\])?){s}*$"
        ))
        .expect("PASS_TEST_RE must compile")
    })
}

fn ran_probe_re() -> &'static Regex {
    // Python probe: r"^Ran \d+ tests? in " with re.M, applied as
    // `probe.match(text, i)`. The MULTILINE `^` is re-checked by hand in
    // summary_probe_at, so this copy is anchored to the sliced remainder.
    RAN_PROBE_RE
        .get_or_init(|| Regex::new(r"^Ran \d+ tests? in ").expect("RAN_PROBE_RE must compile"))
}

fn py_digit_re() -> &'static Regex {
    // Python str `\d` is exactly Unicode Nd (verified over all code points),
    // which is also what the regex crate's `\d` matches.
    PY_DIGIT_RE.get_or_init(|| Regex::new(r"\d").expect("PY_DIGIT_RE must compile"))
}

/// True when `ch` is a Unicode decimal digit (Python `\d`).
fn py_digit(ch: char) -> bool {
    let mut buf = [0u8; 4];
    py_digit_re().is_match(ch.encode_utf8(&mut buf))
}

/// Port of `signals.is_important`: empty is never important, a
/// `TRIMTOK_KEEP:` prefix always is, otherwise the fault verdict decides.
fn important_line(line: &str) -> bool {
    if line.is_empty() {
        return false;
    }
    if line.starts_with("TRIMTOK_KEEP:") {
        return true;
    }
    fault_line(line)
}

/// Port of `test_runner._passed_summary_at`: true when `\b\d+ passed\b`
/// matches with its literal starting at byte offset `i`.
///
/// The Python original walks *character* indices; every offset used here is a
/// byte offset produced by searching an ASCII literal, so it always lands on a
/// char boundary and `chars().rev()` steps back one code point at a time —
/// exactly what `text[j]` does in Python.
fn passed_summary_at(text: &str, i: usize) -> bool {
    let before = match text.get(..i) {
        Some(b) => b,
        None => return false,
    };
    let mut it = before.chars().rev();
    // j = i - 1: the single space the pattern requires before the literal.
    if it.next() != Some(' ') {
        return false;
    }
    let mut digits = 0usize;
    let mut prev: Option<char> = None;
    for c in it {
        if py_digit(c) {
            digits += 1;
        } else {
            prev = Some(c);
            break;
        }
    }
    // digits == 0 -> no `\d+`; a word char before the run -> no `\b`.
    if digits == 0 || prev.is_some_and(py_word) {
        return false;
    }
    // `\b` after the literal: end of text counts as a boundary.
    match text.get(i + PASSED_LITERAL.len()..).and_then(|t| t.chars().next()) {
        None => true,
        Some(c) => !py_word(c),
    }
}

/// One `_SUMMARY_LINE_PROBES` entry evaluated at byte offset `i`, where
/// `text[i..]` is known to start with `literal`.
///
/// Python calls `probe.match(text, i)` on a `re.M` pattern, so the `^` still
/// has to hold at `i`: `i == 0` or the preceding character is a newline.
/// U+000A never occurs inside a multibyte UTF-8 sequence, so comparing the raw
/// preceding byte is exact.
fn summary_probe_at(text: &str, i: usize, literal: &str) -> bool {
    if i != 0 && text.as_bytes()[i - 1] != b'\n' {
        return false;
    }
    let rest = match text.get(i..) {
        Some(r) => r,
        None => return false,
    };
    match literal {
        "Ran " => ran_probe_re().is_match(rest),
        // `^FAILED\b`: 'D' is a word char, so the boundary needs a non-word
        // char (or end of text) next. Rust's `\b` would use the crate's `\w`,
        // which counts marks as word chars; Python's does not.
        "FAILED" => match rest.get(literal.len()..).and_then(|t| t.chars().next()) {
            None => true,
            Some(c) => !py_word(c),
        },
        // `^FAIL:` / `^ERROR:` — the literal already satisfies the pattern.
        _ => true,
    }
}

/// Port of `test_runner._has_test_summary`: true when `_TEST_SUMMARY_RE`
/// matches `text`, probing hint occurrences instead of sweeping the whole
/// string. Python's `text.find(literal, i + 1)` advances by one *character*;
/// `i` is the start of an ASCII literal, so `i + 1` is again a char boundary.
fn has_test_summary_str(text: &str) -> bool {
    for literal in SUMMARY_PROBE_LITERALS {
        let mut start = 0usize;
        while let Some(p) = text.get(start..).and_then(|t| t.find(literal)) {
            let i = start + p;
            if summary_probe_at(text, i, literal) {
                return true;
            }
            start = i + 1;
        }
    }
    let mut start = 0usize;
    while let Some(p) = text.get(start..).and_then(|t| t.find(PASSED_LITERAL)) {
        let i = start + p;
        if passed_summary_at(text, i) {
            return true;
        }
        start = i + PASSED_LITERAL.len();
    }
    false
}

/// Port of `pruners.test_runner.prune_test_runner` (Phase 1c).
///
/// The Python original wraps everything in `try/except Exception: return text, 0`,
/// so this port stays panic-free instead of catching: every slice is taken
/// through `str::get`, and a payload that cannot be decoded as UTF-8 (lone
/// surrogates) is handed straight back, matching the source function's
/// fail-open return behavior for payloads that cannot cross the UTF-8 boundary.
#[pyfunction]
#[pyo3(signature = (text))]
fn prune_test_runner(
    text: &Bound<'_, pyo3::types::PyString>,
) -> PyResult<(Py<pyo3::types::PyString>, usize)> {
    let py = text.py();
    let src = match text.to_str() {
        Ok(s) => s,
        Err(_) => return Ok((text.clone().unbind(), 0)),
    };

    if src.is_empty() || !TEST_SUMMARY_HINTS.iter().any(|h| src.contains(h)) {
        return Ok((text.clone().unbind(), 0));
    }
    if !has_test_summary_str(src) {
        return Ok((text.clone().unbind(), 0));
    }

    let lines: Vec<&str> = src.split('\n').collect();
    let n = lines.len();
    let mut is_pass: Vec<bool> = vec![false; n];
    let mut pass_count = 0usize;
    for (idx, ln) in lines.iter().enumerate() {
        // The regex sees the CR-stripped line; is_important sees the raw one.
        let stripped = ln.trim_end_matches('\r');
        if pass_test_re().is_match(stripped) && !important_line(ln) {
            is_pass[idx] = true;
            pass_count += 1;
        }
    }
    if pass_count < MIN_PASS_LINES {
        return Ok((text.clone().unbind(), 0));
    }

    let mut out: Vec<String> = Vec::with_capacity(n);
    let mut i = 0usize;
    while i < n {
        if !is_pass[i] {
            out.push(lines[i].to_string());
            i += 1;
            continue;
        }
        let mut j = i;
        while j < n && is_pass[j] {
            j += 1;
        }
        out.push(format!("[tt:tests {} passed folded]", j - i));
        i = j;
    }

    let res = out.join("\n");
    if char_len(&res) >= char_len(src) {
        return Ok((text.clone().unbind(), 0));
    }
    Ok((pyo3::types::PyString::new(py, &res).unbind(), pass_count))
}


// ---------------------------------------------------------------------------
// Phase 1e: pruners.search (looks_search_shaped / group_search_hits)
// ---------------------------------------------------------------------------

const SEARCH_MIN_LINES: usize = 12;
const SEARCH_MIN_HITS: usize = 10;
const SEARCH_MIN_PATHS: usize = 2;
const SEARCH_HIT_FRACTION: f64 = 0.6;
const SEARCH_KEEP_ALL: usize = 3;
const SEARCH_MIN_RUN: usize = 2;
const SEARCH_MAX_DEFS: usize = 2;

/// Python `\s`: Unicode White_Space plus U+001C..U+001F (the `regex` crate's
/// `\s` omits those four separators).
const SEARCH_PY_SPACE_INNER: &str = r"\t\n\x0b\x0c\r \x{1c}-\x{1f}\x{85}\x{a0}\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}";

static SEARCH_HIT_RE: OnceLock<Regex> = OnceLock::new();
static SEARCH_PATH_LINE_RE: OnceLock<Regex> = OnceLock::new();
static SEARCH_INDENT_HIT_RE: OnceLock<Regex> = OnceLock::new();
static SEARCH_DEF_RE: OnceLock<Regex> = OnceLock::new();

fn search_hit_re() -> &'static Regex {
    // Python `\w` is str.isalnum() + "_" (L*, N*, underscore) — NOT the regex
    // crate's `\w`, which also counts marks (Mn/Mc/Me) as word chars.
    SEARCH_HIT_RE
        .get_or_init(|| {
            Regex::new(r"^([\p{L}\p{N}_./\\~$@+:-]+?):(\d+):(.*)$")
                .expect("SEARCH_HIT_RE must compile")
        })
}

fn search_path_line_re() -> &'static Regex {
    SEARCH_PATH_LINE_RE
        .get_or_init(|| {
            Regex::new(&format!(
                r#"^(?:[A-Za-z]:[/\\]|/|[a-zA-Z0-9_.-]+[/\\])[^{}:*?"<>|]+\.[a-zA-Z0-9_]+$"#,
                SEARCH_PY_SPACE_INNER
            ))
            .expect("SEARCH_PATH_LINE_RE must compile")
        })
}

fn search_indent_hit_re() -> &'static Regex {
    SEARCH_INDENT_HIT_RE
        .get_or_init(|| {
            Regex::new(&format!(
                r"^[{}]*(\d+):[{}]*(.*)$",
                SEARCH_PY_SPACE_INNER, SEARCH_PY_SPACE_INNER
            ))
            .expect("SEARCH_INDENT_HIT_RE must compile")
        })
}

fn search_def_re() -> &'static Regex {
    SEARCH_DEF_RE
        .get_or_init(|| {
            Regex::new(&format!(
                r"^[{}]*(?:async[{}]+)?(?:def|class|func(?:tion)?|fn)[{}]+([A-Za-z_$][\p{{L}}\p{{N}}_$]*)",
                SEARCH_PY_SPACE_INNER, SEARCH_PY_SPACE_INNER, SEARCH_PY_SPACE_INNER
            ))
            .expect("SEARCH_DEF_RE must compile")
        })
}

/// Python `int(s)` rendered back as a decimal string: leading zeros dropped.
fn search_norm_int(s: &str) -> String {
    let t = s.trim_start_matches('0');
    if t.is_empty() {
        "0".to_string()
    } else {
        t.to_string()
    }
}

fn looks_search_shaped_str(text: &str) -> bool {
    let lines: Vec<&str> = text
        .split('\n')
        .filter(|ln| !ln.trim_matches(py_is_space).is_empty())
        .collect();
    if lines.len() < SEARCH_MIN_LINES {
        return false;
    }
    let hit_re = search_hit_re();
    let path_re = search_path_line_re();
    let indent_re = search_indent_hit_re();
    let mut hits = 0usize;
    let mut paths: HashSet<&str> = HashSet::new();
    let mut active_path: Option<&str> = None;
    for ln in &lines {
        if let Some(c) = hit_re.captures(ln) {
            hits += 1;
            if let Some(g) = c.get(1) {
                paths.insert(g.as_str());
            }
            active_path = None;
            continue;
        }
        if path_re.is_match(ln) {
            active_path = Some(ln);
            continue;
        }
        if active_path.is_some() && indent_re.is_match(ln) {
            hits += 1;
            if let Some(p) = active_path {
                paths.insert(p);
            }
            continue;
        }
        active_path = None;
    }
    if hits < SEARCH_MIN_HITS || (paths.len() < SEARCH_MIN_PATHS && hits < 15) {
        return false;
    }
    (hits as f64) / (lines.len() as f64) >= SEARCH_HIT_FRACTION
}

struct SearchHit {
    lineno: String,
    text: String,
    raw: String,
}

#[allow(clippy::too_many_arguments)]
fn search_flush_seg(
    out: &mut Vec<String>,
    seg_path: &mut Option<String>,
    seg_had_header: &mut bool,
    seg_hits: &mut Vec<SearchHit>,
    owner: &str,
    deadline: Option<&Bound<'_, pyo3::types::PyAny>>,
) -> PyResult<()> {
    if let Some(p) = seg_path.take() {
        let rendered = search_render_segment(&p, seg_hits, owner, deadline, *seg_had_header)?;
        out.extend(rendered);
    }
    *seg_had_header = false;
    seg_hits.clear();
    Ok(())
}

fn search_flush_run(
    out: &mut Vec<String>,
    raw: &[String],
    run: &mut Vec<usize>,
    owner: &str,
    folded_any: &mut bool,
) {
    if run.is_empty() {
        return;
    }
    if run.len() >= SEARCH_MIN_RUN {
        out.push(format!("[@#{}x{}]", owner, run.len()));
        *folded_any = true;
    } else {
        for k in run.iter() {
            out.push(raw[*k].clone());
        }
    }
    run.clear();
}

fn search_render_segment(
    path: &str,
    hits: &[SearchHit],
    owner: &str,
    deadline: Option<&Bound<'_, pyo3::types::PyAny>>,
    had_header: bool,
) -> PyResult<Vec<String>> {
    let raw: Vec<String> = hits.iter().map(|h| h.raw.clone()).collect();
    let n = hits.len();
    if n <= SEARCH_KEEP_ALL {
        let mut o: Vec<String> = Vec::new();
        if had_header {
            o.push(path.to_string());
        }
        o.extend(raw);
        return Ok(o);
    }
    let mut keep: HashSet<usize> = HashSet::new();
    keep.insert(0);
    if n > 0 {
        keep.insert(n - 1);
    }
    let fault_flags = fault_batch_lines(&raw);
    for (i, line) in raw.iter().enumerate() {
        if line.starts_with("TRIMTOK_KEEP:") || fault_flags.get(i).copied().unwrap_or(false) {
            keep.insert(i);
        }
    }
    let mut defs: Vec<String> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let mut total_defs = 0usize;
    let def_re = search_def_re();
    for h in hits {
        if let Some(c) = def_re.captures(&h.text) {
            total_defs += 1;
            if let Some(g) = c.get(1) {
                let name = g.as_str().to_string();
                if !seen.contains(&name) && defs.len() < SEARCH_MAX_DEFS {
                    seen.insert(name.clone());
                    defs.push(format!("{}@L{}", name, h.lineno));
                }
            }
        }
    }
    let mut header = format!("=== {} ({} hits)", path, n);
    if !defs.is_empty() {
        let extra = total_defs - defs.len();
        header.push_str(" [defs: ");
        header.push_str(&defs.join(" "));
        if extra > 0 {
            header.push_str(&format!(" \u{2026}+{}", extra));
        }
        header.push(']');
    }
    header.push_str(" ===");

    let mut out: Vec<String> = Vec::new();
    let mut run: Vec<usize> = Vec::new();
    let mut folded_any = false;

    for i in 0..n {
        if let Some(d) = deadline {
            if (i & 255) == 0 {
                d.call_method0("check")?;
            }
        }
        if keep.contains(&i) {
            search_flush_run(&mut out, &raw, &mut run, owner, &mut folded_any);
            out.push(raw[i].clone());
        } else {
            run.push(i);
        }
    }
    search_flush_run(&mut out, &raw, &mut run, owner, &mut folded_any);

    if !folded_any {
        let mut o: Vec<String> = Vec::new();
        if had_header {
            o.push(path.to_string());
        }
        o.extend(raw);
        return Ok(o);
    }
    let mut res: Vec<String> = vec![header];
    res.extend(out);
    Ok(res)
}

fn group_search_hits_impl(
    text: &str,
    owner: Option<&str>,
    deadline: Option<&Bound<'_, pyo3::types::PyAny>>,
) -> PyResult<Option<(String, i64)>> {
    if !looks_search_shaped_str(text) {
        return Ok(None);
    }
    let owner_s = owner.unwrap_or("");
    let lines: Vec<&str> = text.split('\n').collect();
    let hit_re = search_hit_re();
    let path_re = search_path_line_re();
    let indent_re = search_indent_hit_re();
    let mut out: Vec<String> = Vec::new();
    let mut seg_path: Option<String> = None;
    let mut seg_had_header = false;
    let mut seg_hits: Vec<SearchHit> = Vec::new();

    for ln in lines {
        if let Some(c) = hit_re.captures(ln) {
            let path = c.get(1).map(|g| g.as_str().to_string()).unwrap_or_default();
            if let Some(sp) = &seg_path {
                if sp != &path {
                    search_flush_seg(
                        &mut out,
                        &mut seg_path,
                        &mut seg_had_header,
                        &mut seg_hits,
                        owner_s,
                        deadline,
                    )?;
                }
            }
            seg_path = Some(path);
            let lineno = c.get(2).map(|g| search_norm_int(g.as_str())).unwrap_or_default();
            let textpart = c.get(3).map(|g| g.as_str().to_string()).unwrap_or_default();
            seg_hits.push(SearchHit {
                lineno,
                text: textpart,
                raw: ln.to_string(),
            });
            continue;
        }
        if path_re.is_match(ln) {
            search_flush_seg(
                &mut out,
                &mut seg_path,
                &mut seg_had_header,
                &mut seg_hits,
                owner_s,
                deadline,
            )?;
            seg_path = Some(ln.to_string());
            seg_had_header = true;
            continue;
        }
        if seg_path.is_some() {
            if let Some(c) = indent_re.captures(ln) {
                let lineno = c.get(1).map(|g| search_norm_int(g.as_str())).unwrap_or_default();
                let textpart = c.get(2).map(|g| g.as_str().to_string()).unwrap_or_default();
                seg_hits.push(SearchHit {
                    lineno,
                    text: textpart,
                    raw: ln.to_string(),
                });
                continue;
            }
        }
        search_flush_seg(
            &mut out,
            &mut seg_path,
            &mut seg_had_header,
            &mut seg_hits,
            owner_s,
            deadline,
        )?;
        out.push(ln.to_string());
    }
    search_flush_seg(
        &mut out,
        &mut seg_path,
        &mut seg_had_header,
        &mut seg_hits,
        owner_s,
        deadline,
    )?;

    let new_text = out.join("\n");
    let saved = char_len(text) as i64 - char_len(&new_text) as i64;
    if saved <= 0 {
        return Ok(None);
    }
    Ok(Some((new_text, saved)))
}

/// Port of `pruners.search.looks_search_shaped` (Phase 1e).
#[pyfunction]
#[pyo3(signature = (text))]
fn looks_search_shaped(text: &Bound<'_, pyo3::types::PyString>) -> bool {
    match text.to_str() {
        Ok(s) => looks_search_shaped_str(s),
        // Lone surrogates cannot cross into Rust; Python's `except: return False`.
        Err(_) => false,
    }
}

/// Port of `pruners.search.group_search_hits` (Phase 1e).
#[pyfunction]
#[pyo3(signature = (text, owner = None, deadline = None))]
fn group_search_hits(
    py: Python<'_>,
    text: &Bound<'_, pyo3::types::PyString>,
    owner: Option<String>,
    deadline: Option<&Bound<'_, pyo3::types::PyAny>>,
) -> PyResult<(Py<pyo3::types::PyString>, i64)> {
    let src = match text.to_str() {
        Ok(s) => s,
        Err(_) => return Ok((text.clone().unbind(), 0)),
    };
    match group_search_hits_impl(src, owner.as_deref(), deadline) {
        Ok(Some((new_text, saved))) => {
            Ok((pyo3::types::PyString::new(py, &new_text).unbind(), saved))
        }
        Ok(None) => Ok((text.clone().unbind(), 0)),
        // Python wraps the whole body in `except Exception: return text, 0` —
        // a deadline TimeoutError lands here too.
        Err(_) => Ok((text.clone().unbind(), 0)),
    }
}


// ---------------------------------------------------------------------------
// Phase 2: policy.looks_secret
// ---------------------------------------------------------------------------

/// `policy._SECRET_VALUE_RES` — the seven inline secret shapes in the exact
/// Python order. These strings are also what `looks_secret` returns on a hit
/// (`rx.pattern[:24]`), so they are kept verbatim.
const SECRET_PATTERNS: [&str; 7] = [
    r"\bAKIA[0-9A-Z]{16}\b",
    r"\bgh[pousr]_[A-Za-z0-9]{20,}\b",
    r"\bsk-[A-Za-z0-9_-]{20,}\b",
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.",
    r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token)\s*[:=]\s*\S{8,}",
];

/// One compiled shape plus the `\b` facts the plain `regex` crate cannot
/// express. The regex crate has no look-around and its `\b` counts `\p{M}` as
/// a word char while CPython's `\w` does not, so boundaries are checked by
/// hand (`py_boundary_at`) exactly like the `slot_sub` scanner.
struct SecretShape {
    re: Regex,
    lb: bool,
    rb: bool,
    /// Shortest char length of a valid match (for a trailing `\b`, CPython's
    /// greedy class run backtracks to a shorter end until the boundary holds).
    min_chars: usize,
}

/// The last pattern's `(?i)` expanded by hand. CPython compares `getlower()`
/// on both sides, which disagrees with the regex crate's Unicode simple case
/// folding on exactly three letters — verified exhaustively over 0x110000
/// codepoints for every letter in this alternation: `s` also matches U+017F,
/// `i` also matches U+0130/U+0131, `k` also matches U+212A.
const SECRET_PASSWORD_ALT: &str = concat!(
    r"(?:[Pp][Aa][Ss\u{17f}][Ss\u{17f}][Ww][Oo][Rr][Dd]",
    r"|[Pp][Aa][Ss\u{17f}][Ss\u{17f}][Ww][Dd]",
    r"|[Ss\u{17f}][Ee][Cc][Rr][Ee][Tt]",
    r"|[Aa][Pp][Ii\u{130}\u{131}][_-]?[Kk\u{212a}][Ee][Yy]",
    r"|[Aa][Cc][Cc][Ee][Ss\u{17f}][Ss\u{17f}][_-]?[Tt][Oo][Kk\u{212a}][Ee][Nn])",
);

fn secret_shapes() -> &'static [SecretShape] {
    static SHAPES: OnceLock<Vec<SecretShape>> = OnceLock::new();
    SHAPES.get_or_init(|| {
        // CPython `\s`/`\S` spelled out: the regex crate's `\s` is
        // `\p{White_Space}`, which drops U+001C..U+001F (Python keeps them).
        let pw = format!(
            r"{alt}[{sp}]*[:=][{sp}]*[^{sp}]{{8,}}",
            alt = SECRET_PASSWORD_ALT,
            sp = PY_SPACE
        );
        let cores: [String; 7] = [
            r"AKIA[0-9A-Z]{16}".to_string(),
            r"gh[pousr]_[A-Za-z0-9]{20,}".to_string(),
            r"sk-[A-Za-z0-9_-]{20,}".to_string(),
            r"xox[baprs]-[A-Za-z0-9-]{10,}".to_string(),
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----".to_string(),
            r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.".to_string(),
            pw,
        ];
        // (leading \b, trailing \b, shortest valid match length in chars)
        let flags: [(bool, bool, usize); 7] = [
            (true, true, 20),  // AKIA + 16
            (true, true, 24),  // gh[pousr]_ + 20
            (true, true, 23),  // sk- + 20
            (true, true, 15),  // xox[baprs]- (5) + 10
            (false, false, 0),
            (true, false, 0),
            (true, false, 0),
        ];
        cores
            .iter()
            .zip(flags)
            .map(|(core, (lb, rb, min_chars))| SecretShape {
                re: Regex::new(core).expect("SECRET shape must compile"),
                lb,
                rb,
                min_chars,
            })
            .collect()
    })
}

/// CPython `\b` at a byte offset: word/non-word transition using Python `\w`.
fn py_boundary_at(hay: &str, byte_idx: usize) -> bool {
    py_word_before(hay, byte_idx) != py_word_after(hay, byte_idx)
}

fn secret_shape_hit(sh: &SecretShape, hay: &str) -> bool {
    if !sh.lb && !sh.rb {
        return sh.re.is_match(hay);
    }
    let mut pos = 0usize;
    while pos <= hay.len() {
        let Some(m) = sh.re.find_at(hay, pos) else {
            return false;
        };
        let s = m.start();
        if !sh.lb || py_boundary_at(hay, s) {
            if !sh.rb {
                return true;
            }
            // Trailing \b: a greedy class run may end on a non-word char
            // ('-' or '_' in sk-/xox- shapes) and still need the boundary, so
            // try the ends longest-first, exactly like CPython's backtracking.
            let e = m.end();
            let mut ends: Vec<usize> = hay[s..e].char_indices().map(|(i, _)| s + i).collect();
            ends.push(e);
            for k in (0..ends.len()).rev() {
                if k < sh.min_chars {
                    break;
                }
                if py_boundary_at(hay, ends[k]) {
                    return true;
                }
            }
        }
        // CPython retries at the next char after a failed start position.
        let Some(ch) = hay[s..].chars().next() else {
            return false;
        };
        pos = s + ch.len_utf8();
    }
    false
}

/// Byte offsets of the requested char positions in `text` (len = targets.len()).
fn char_byte_offsets(text: &str, targets: &[usize]) -> Vec<usize> {
    let mut out = vec![usize::MAX; targets.len()];
    let mut ci = 0usize;
    for (bi, _) in text.char_indices() {
        for (k, &t) in targets.iter().enumerate() {
            if t == ci && out[k] == usize::MAX {
                out[k] = bi;
            }
        }
        ci += 1;
    }
    for (k, &t) in targets.iter().enumerate() {
        if out[k] == usize::MAX && t == ci {
            out[k] = text.len();
        }
    }
    out
}

/// `policy.looks_secret`'s scan window: whole text up to `4 * head_chars`,
/// otherwise head + "\n" + middle + "\n" + tail (all in code points).
fn secret_window(text: &str, head_chars: usize) -> std::borrow::Cow<'_, str> {
    let n = text.chars().count();
    if n <= head_chars.saturating_mul(4) {
        return std::borrow::Cow::Borrowed(text);
    }
    let mid = n / 2;
    let half = head_chars / 2;
    let tail_start = if head_chars == 0 { 0 } else { n - head_chars };
    let offs = char_byte_offsets(text, &[head_chars, mid - half, mid + half, tail_start]);
    std::borrow::Cow::Owned(format!(
        "{}\n{}\n{}",
        &text[..offs[0]],
        &text[offs[1]..offs[2]],
        &text[offs[3]..]
    ))
}

fn looks_secret_str(text: &str, head_chars: usize) -> String {
    if text.is_empty() {
        return String::new();
    }
    let window = secret_window(text, head_chars);
    for (i, sh) in secret_shapes().iter().enumerate() {
        if secret_shape_hit(sh, &window) {
            let p = SECRET_PATTERNS[i];
            return p[..p.len().min(24)].to_string();
        }
    }
    String::new()
}

/// WTF-8 (`encode("utf-8", "surrogatepass")`) decoded 1:1: each unpaired
/// surrogate becomes one `repl` char, so code-point indices and `\w`/`\s`
/// classes stay identical to CPython. PyO3's `to_string_lossy` cannot be used
/// here: it turns one surrogate into three U+FFFD, which shifts every index.
/// `repl` is U+FFFD where CPython keeps the raw code point, and `?` where the
/// Python side called `encode("utf-8", "replace")`.
fn wtf8_lossy_1to1(text: &Bound<'_, pyo3::types::PyString>, repl: char) -> String {
    let Ok(enc) = text.call_method1("encode", ("utf-8", "surrogatepass")) else {
        return String::new();
    };
    let Ok(b) = enc.extract::<Vec<u8>>() else {
        return String::new();
    };
    let mut out = String::with_capacity(b.len());
    let mut i = 0usize;
    while i < b.len() {
        if b[i] == 0xED
            && i + 2 < b.len()
            && (0xA0..=0xBF).contains(&b[i + 1])
            && (0x80..=0xBF).contains(&b[i + 2])
        {
            out.push(repl);
            i += 3;
            continue;
        }
        match std::str::from_utf8(&b[i..]) {
            Ok(rest) => {
                out.push_str(rest);
                break;
            }
            Err(e) => {
                let valid = e.valid_up_to();
                if valid > 0 {
                    out.push_str(std::str::from_utf8(&b[i..i + valid]).expect("validated"));
                    i += valid;
                } else {
                    out.push(repl);
                    i += 1;
                }
            }
        }
    }
    out
}

/// Port of `policy.looks_secret` (Phase 2): matching shape name or "".
#[pyfunction]
#[pyo3(signature = (text, head_chars = 4096))]
fn looks_secret(text: &Bound<'_, pyo3::types::PyString>, head_chars: usize) -> String {
    match text.to_str() {
        Ok(s) => looks_secret_str(s, head_chars),
        Err(_) => looks_secret_str(&wtf8_lossy_1to1(text, '\u{FFFD}'), head_chars),
    }
}


// ---------------------------------------------------------------------------
// Phase 2d: dedup_file_lane._unwrap_numbered_lines
// ---------------------------------------------------------------------------

/// `dedup_file_lane._NUMBERED_LINE_RE` = `r"^(\s*(\d+)\|)(.*)$"` with Python
/// `\s` spelled out (the regex crate drops U+001C..U+001F); `\d` is Unicode Nd
/// in both engines.
fn numbered_line_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(&format!(r"^([{}]*(\d+)\|)(.*)$", PY_SPACE))
            .expect("NUMBERED_LINE_RE must compile")
    })
}

/// Python `bool(s.strip())` with Python whitespace.
fn py_strip_nonempty(s: &str) -> bool {
    s.chars().any(|c| !py_is_space(c))
}

/// Port of `dedup_file_lane._unwrap_numbered_lines` (Phase 2d). `line_nos` are
/// returned as digit strings: CPython `int()` takes Unicode Nd digits and
/// arbitrary length, so the wrapper converts them.
fn unwrap_numbered_lines_impl(
    text: &str,
) -> (
    String,
    Option<Vec<String>>,
    Option<Vec<String>>,
    Vec<String>,
    Vec<String>,
) {
    let lines: Vec<&str> = text.split('\n').collect();
    if lines.len() < 4 {
        return (text.to_string(), None, None, Vec::new(), Vec::new());
    }
    let re = numbered_line_re();
    let sample: Vec<&str> = lines
        .iter()
        .take(12)
        .copied()
        .filter(|l| py_strip_nonempty(l))
        .collect();
    let matches = sample.iter().filter(|l| re.is_match(l)).count();
    if matches < std::cmp::max(2, sample.len() / 2) {
        return (text.to_string(), None, None, Vec::new(), Vec::new());
    }
    let mut first_idx: Option<usize> = None;
    let mut last_idx: Option<usize> = None;
    for (i, ln) in lines.iter().enumerate() {
        if re.is_match(ln) {
            if first_idx.is_none() {
                first_idx = Some(i);
            }
            last_idx = Some(i);
        }
    }
    let (Some(first), Some(last)) = (first_idx, last_idx) else {
        return (text.to_string(), None, None, Vec::new(), Vec::new());
    };
    if last - first < 3 {
        return (text.to_string(), None, None, Vec::new(), Vec::new());
    }
    let headers: Vec<String> = lines[..first].iter().map(|s| s.to_string()).collect();
    let footers: Vec<String> = lines[last + 1..].iter().map(|s| s.to_string()).collect();
    let mut prefixes: Vec<String> = Vec::new();
    let mut line_nos: Vec<String> = Vec::new();
    let mut raw_lines: Vec<String> = Vec::new();
    for ln in &lines[first..=last] {
        if let Some(m) = re.captures(ln) {
            prefixes.push(m.get(1).map(|x| x.as_str().to_string()).unwrap_or_default());
            line_nos.push(m.get(2).map(|x| x.as_str().to_string()).unwrap_or_default());
            raw_lines.push(m.get(3).map(|x| x.as_str().to_string()).unwrap_or_default());
        } else {
            let prev = line_nos.last().cloned().unwrap_or_else(|| "1".to_string());
            prefixes.push(String::new());
            line_nos.push(prev);
            raw_lines.push(ln.to_string());
        }
    }
    (raw_lines.join("\n"), Some(prefixes), Some(line_nos), headers, footers)
}

/// Port of `dedup_file_lane._unwrap_numbered_lines` (Phase 2d).
#[pyfunction]
fn unwrap_numbered_lines(
    text: &Bound<'_, pyo3::types::PyString>,
) -> (
    String,
    Option<Vec<String>>,
    Option<Vec<String>>,
    Vec<String>,
    Vec<String>,
) {
    match text.to_str() {
        Ok(s) => unwrap_numbered_lines_impl(s),
        Err(_) => unwrap_numbered_lines_impl(&wtf8_lossy_1to1(text, '?')),
    }
}


// ---------------------------------------------------------------------------
// Phase 2c: core._fold_templates / core._fold_repeats
// ---------------------------------------------------------------------------

/// Extract a Python list of (str, bool) pairs; lone surrogates decode to `?`.
fn py_flagged(flagged: &Bound<'_, PyAny>) -> PyResult<Vec<(String, bool)>> {
    let mut out = Vec::new();
    for item in flagged.try_iter()? {
        let item = item?;
        let tup = item
            .cast::<pyo3::types::PyTuple>()
            .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected (str, bool)"))?;
        let s_obj = tup
            .get_item(0)?
            .cast::<pyo3::types::PyString>()
            .map_err(|_| pyo3::exceptions::PyTypeError::new_err("expected str"))?
            .clone();
        let important: bool = tup.get_item(1)?.extract()?;
        let s = match s_obj.to_str() {
            Ok(v) => v.to_owned(),
            Err(_) => wtf8_lossy_1to1(&s_obj, '?'),
        };
        out.push((s, important));
    }
    Ok(out)
}

fn check_deadline(deadline: Option<&Bound<'_, PyAny>>) -> PyResult<()> {
    if let Some(dl) = deadline {
        dl.call_method0("check")?;
    }
    Ok(())
}

/// Port of core._fold_templates (Phase 2c).
fn fold_templates_impl(
    flagged: &[(String, bool)],
    deadline: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Vec<(String, bool)>, i64, i64)> {
    let mut group_index: HashMap<String, usize> = HashMap::new();
    let mut groups: Vec<Vec<usize>> = Vec::new();
    let ex = exempt_re();
    let vl = value_line_re();
    let mut start = 0usize;
    while start < flagged.len() {
        check_deadline(deadline)?;
        let end = (start + 512).min(flagged.len());
        let mut cand_idx: Vec<usize> = Vec::new();
        let mut raw_lines: Vec<&str> = Vec::new();
        for (offset, (line, important)) in flagged[start..end].iter().enumerate() {
            if *important {
                continue;
            }
            cand_idx.push(start + offset);
            raw_lines.push(line.as_str());
        }
        if !cand_idx.is_empty() {
            let norms: Vec<String> = raw_lines.iter().map(|l| normalize_line(l)).collect();
            let keep: Vec<usize> = (0..norms.len())
                .filter(|&k| char_len(&norms[k]) >= 20)
                .collect();
            let f_idx: Vec<usize> = keep.iter().map(|&k| cand_idx[k]).collect();
            let f_raw: Vec<&str> = keep.iter().map(|&k| raw_lines[k]).collect();
            let f_norm: Vec<&String> = keep.iter().map(|&k| &norms[k]).collect();
            for j in 0..f_idx.len() {
                let raw = f_raw[j];
                if raw.starts_with("TRIMTOK_KEEP:") || ex.is_match(raw) || vl.is_match(raw) {
                    continue;
                }
                let key = slot_sub(f_norm[j]);
                if char_len(&key) >= 20 {
                    match group_index.get(&key) {
                        Some(&gi) => groups[gi].push(f_idx[j]),
                        None => {
                            group_index.insert(key, groups.len());
                            groups.push(vec![f_idx[j]]);
                        }
                    }
                }
            }
        }
        start += 512;
    }
    let big: Vec<&Vec<usize>> = groups.iter().filter(|m| m.len() >= 3).collect();
    if big.is_empty() {
        return Ok((flagged.to_vec(), 0, 0));
    }
    let mut first_count: HashMap<usize, usize> = HashMap::new();
    let mut in_big: HashSet<usize> = HashSet::new();
    for members in &big {
        first_count.insert(members[0], members.len());
        for &m in &members[1..] {
            in_big.insert(m);
        }
    }
    let mut out: Vec<(String, bool)> = Vec::with_capacity(flagged.len());
    let mut hidden = 0i64;
    for (idx, (line, important)) in flagged.iter().enumerate() {
        if in_big.contains(&idx) {
            hidden += 1;
            continue;
        }
        out.push((line.clone(), *important));
        if let Some(&count) = first_count.get(&idx) {
            out.push((format!("[template ×{}]", count - 1), false));
        }
    }
    Ok((out, hidden, big.len() as i64))
}

/// Port of core._fold_templates (Phase 2c).
#[pyfunction]
#[pyo3(signature = (flagged, deadline = None))]
fn fold_templates(
    flagged: &Bound<'_, PyAny>,
    deadline: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Vec<(String, bool)>, i64, i64)> {
    let flagged = py_flagged(flagged)?;
    fold_templates_impl(&flagged, deadline)
}

/// Port of core._fold_repeats (Phase 2c).
fn fold_repeats_impl(
    flagged: &[(String, bool)],
    deadline: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Vec<(String, bool)>, i64)> {
    let n = flagged.len();
    let mut norms_all: Vec<String> = Vec::new();
    if n > 0 {
        check_deadline(deadline)?;
        norms_all = flagged.iter().map(|(l, _)| normalize_line(l)).collect();
    }
    let mut out: Vec<(String, bool)> = Vec::with_capacity(n);
    let mut hidden = 0i64;
    let mut exempt_cache: HashMap<String, bool> = HashMap::new();
    let mut i = 0usize;
    while i < n {
        if (i & 511) == 0 {
            check_deadline(deadline)?;
        }
        let (line, important) = &flagged[i];
        if *important {
            out.push((line.clone(), *important));
            i += 1;
            continue;
        }
        let ex = match exempt_cache.get(line) {
            Some(&v) => v,
            None => {
                let v = is_exempt_str(line);
                exempt_cache.insert(line.clone(), v);
                v
            }
        };
        if ex {
            out.push((line.clone(), *important));
            i += 1;
            continue;
        }
        let norm = &norms_all[i];
        let mut j = i + 1;
        let short_norm = char_len(norm) < 200;
        while j < n && !flagged[j].1 {
            if (j & 511) == 0 {
                check_deadline(deadline)?;
            }
            let other = &flagged[j].0;
            let oex = match exempt_cache.get(other) {
                Some(&v) => v,
                None => {
                    let v = is_exempt_str(other);
                    exempt_cache.insert(other.clone(), v);
                    v
                }
            };
            if oex {
                break;
            }
            let other_norm = &norms_all[j];
            if other_norm == norm {
                j += 1;
                continue;
            }
            if !short_norm || char_len(other_norm) >= 200 {
                break;
            }
            let sim = lev_normalized_similarity(norm, other_norm);
            if sim < 0.85 {
                break;
            }
            j += 1;
        }
        let run = j - i;
        if run >= 3 {
            out.push((flagged[i].0.clone(), false));
            out.push((format!("[repeated {}x]", run - 1), false));
            hidden += (run - 1) as i64;
        } else {
            for k in i..j {
                out.push((flagged[k].0.clone(), false));
            }
        }
        i = j;
    }
    Ok((out, hidden))
}

/// Port of core._fold_repeats (Phase 2c).
#[pyfunction]
#[pyo3(signature = (flagged, deadline = None))]
fn fold_repeats(
    flagged: &Bound<'_, PyAny>,
    deadline: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Vec<(String, bool)>, i64)> {
    let flagged = py_flagged(flagged)?;
    fold_repeats_impl(&flagged, deadline)
}


#[pymodule]
fn trimtok_fast(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(is_exempt, m)?)?;
    m.add_function(wrap_pyfunction!(group_directory_siblings, m)?)?;
    m.add_function(wrap_pyfunction!(prune_unified_diff, m)?)?;
    m.add_function(wrap_pyfunction!(template_scan_batch2, m)?)?;
    m.add_function(wrap_pyfunction!(normalize_batch, m)?)?;
    m.add_function(wrap_pyfunction!(fault_sig_batch, m)?)?;
    m.add_function(wrap_pyfunction!(fuzzy_batch, m)?)?;
    m.add_function(wrap_pyfunction!(fault_batch, m)?)?;
    m.add_function(wrap_pyfunction!(is_fault_line, m)?)?;
    m.add_function(wrap_pyfunction!(prune_python_traceback, m)?)?;
    m.add_function(wrap_pyfunction!(prune_js_traceback, m)?)?;
    m.add_function(wrap_pyfunction!(prune_traceback, m)?)?;
    m.add_function(wrap_pyfunction!(fold_sections, m)?)?;
    m.add_function(wrap_pyfunction!(fold_text_structure, m)?)?;
    m.add_function(wrap_pyfunction!(prune_test_runner, m)?)?;
    m.add_function(wrap_pyfunction!(looks_search_shaped, m)?)?;
    m.add_function(wrap_pyfunction!(group_search_hits, m)?)?;
    m.add_function(wrap_pyfunction!(looks_secret, m)?)?;
    m.add_function(wrap_pyfunction!(unwrap_numbered_lines, m)?)?;
    m.add_function(wrap_pyfunction!(fold_templates, m)?)?;
    m.add_function(wrap_pyfunction!(fold_repeats, m)?)?;
    Ok(())
}
