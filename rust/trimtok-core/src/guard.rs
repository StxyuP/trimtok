//! Stub-corruption marker scanner shared by `trimtok_fast` and `trimtok-hook`.

use regex::Regex;
use std::sync::OnceLock;

/// One concrete stub marker match with 1-indexed line number and kind label.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StubHit {
    pub line: usize,
    pub kind: &'static str,
    pub marker: String,
}

const STUB_PATTERNS: [(&str, &str); 9] = [
    (
        "tt_prose_stub",
        r"\[tt:prose\s+L\d+-L\d+\s+\(\d+L\)(?:\s+#[0-9A-Za-z]+)?[^\]]*\]",
    ),
    (
        "tt_body_stub",
        r"\[tt:body\s+L\d+-L\d+\s+\(\d+L\s+of\s+[^)\]]+\)(?:\s+#[0-9A-Za-z]+)?[^\]]*\]",
    ),
    (
        "tt_folded_stub",
        r"\[tt:folded\s+(?:L\d+-L\d+\s+\(\d+L\)|\d+\s+chars\s+#[0-9A-Za-z]+)[^\]]*\]",
    ),
    (
        "tt_file_stub",
        r"\[tt:(?:file_delta|file_large|file_unchanged|lockfile)\b[^\]]*(?:#[0-9A-Za-z]+|path=)[^\]]*\]",
    ),
    (
        "tt_bounded_stub",
        r"\[tt:(?:pointer_large|timeout_bounded)\b[^\]]*#[0-9A-Za-z]+[^\]]*\]",
    ),
    (
        "tt_stashed_stub",
        r"\[tt:stashed\s+(?:\d+\s+chars|[^\]]*trimtok_retrieve\s+'#c?[0-9A-Za-z]+')[^\]]*\]",
    ),
    (
        "tt_context_stub",
        r"\[tt:(?:checkpoint|skill_cached|masked|headtail)\b[^\]]*#[0-9A-Za-z]+[^\]]*\]",
    ),
    (
        "tt_ellipsis_stub",
        r"\[\.\.\.\s*(?:implementation body folded|L\d+-L\d+\s+\(\d+\s+unchanged lines in #[\w]+\)|[\d,]+\s+lines in CCR)[^\]]*\]",
    ),
    ("tt_alias_marker", r"\[@#c[0-9A-Za-z]+(?:x\d+)?\]"),
];

fn stub_regexes() -> &'static Vec<(&'static str, Regex)> {
    static RE: OnceLock<Vec<(&'static str, Regex)>> = OnceLock::new();
    RE.get_or_init(|| {
        STUB_PATTERNS
            .iter()
            .map(|(k, p)| (*k, Regex::new(p).expect("stub pattern")))
            .collect()
    })
}

fn inline_backtick_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"`[^`\n]+`").expect("backtick regex"))
}

fn fence_line_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s*(`{3,}|~{3,})").expect("fence regex"))
}

/// Truncate a string to at most `n` Unicode scalar values.
fn char_prefix(s: &str, n: usize) -> String {
    match s.char_indices().nth(n) {
        Some((idx, _)) => s[..idx].to_string(),
        None => s.to_string(),
    }
}

/// Return true if a line contains any character sequence capable of matching a stub.
#[inline]
fn has_candidate_prefix(s: &str) -> bool {
    s.contains("[tt:") || s.contains("[@#") || s.contains("[...")
}

/// Split text matching Python `str.splitlines()` on `\r\n`, `\n`, `\r`, and Unicode breaks.
fn py_splitlines(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let bytes = text.as_bytes();
    let mut start = 0usize;
    let mut i = 0usize;
    while i < bytes.len() {
        let ch = text[i..].chars().next().unwrap();
        let w = ch.len_utf8();
        if ch == '\r' {
            lines.push(&text[start..i]);
            if i + 1 < bytes.len() && bytes[i + 1] == b'\n' {
                i += 2;
            } else {
                i += 1;
            }
            start = i;
            continue;
        }
        if matches!(
            ch,
            '\n' | '\x0b' | '\x0c' | '\x1c' | '\x1d' | '\x1e' | '\u{0085}' | '\u{2028}' | '\u{2029}'
        ) {
            lines.push(&text[start..i]);
            i += w;
            start = i;
            continue;
        }
        i += w;
    }
    if start < text.len() {
        lines.push(&text[start..]);
    }
    lines
}

/// Find all concrete Trimtok stub markers outside inline backticks and fenced code blocks.
pub fn find_stub_markers_impl(text: &str) -> Vec<StubHit> {
    if text.is_empty() {
        return Vec::new();
    }
    if char_prefix(text, 600).contains("trimtok-guard:emit") {
        return Vec::new();
    }
    if !has_candidate_prefix(text) {
        return Vec::new();
    }
    let mut findings = Vec::new();
    let mut in_fence = false;
    let mut fence_char = '\0';
    let mut fence_len = 0usize;
    for (idx, line) in py_splitlines(text).into_iter().enumerate() {
        if let Some(cap) = fence_line_re().captures(line) {
            let marker = cap.get(1).map(|m| m.as_str()).unwrap_or("");
            if let Some(first) = marker.chars().next() {
                let mlen = marker.chars().count();
                if !in_fence {
                    in_fence = true;
                    fence_char = first;
                    fence_len = mlen;
                } else if first == fence_char && mlen >= fence_len {
                    in_fence = false;
                    fence_char = '\0';
                    fence_len = 0;
                }
            }
            continue;
        }
        if in_fence || !has_candidate_prefix(line) {
            continue;
        }
        let cleaned = inline_backtick_re().replace_all(line, "");
        for (kind, rx) in stub_regexes() {
            if let Some(m) = rx.find(&cleaned) {
                findings.push(StubHit {
                    line: idx + 1,
                    kind,
                    marker: char_prefix(m.as_str(), 140),
                });
                break;
            }
        }
    }
    findings
}

/// Return the first concrete stub marker truncated to 140 characters, if any.
pub fn find_first_stub_marker_impl(text: &str) -> Option<String> {
    find_stub_markers_impl(text)
        .into_iter()
        .next()
        .map(|h| h.marker)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ignores_backticks_fences_and_emit_sentinel() {
        let doc = "ok `[tt:folded L1-L5 (5L) #c1]`\n```md\n[tt:prose L1-L9 (9L) #c2]\n```\n";
        assert!(find_stub_markers_impl(doc).is_empty());
        assert!(find_stub_markers_impl("trimtok-guard:emit\n[tt:folded L1-L9 (9L)]").is_empty());
    }

    #[test]
    fn detects_concrete_stub_markers() {
        let text = "clean\n[tt:folded L10-L20 (10L) #cAb]\n[@#c9x2]\n";
        let hits = find_stub_markers_impl(text);
        assert_eq!(hits.len(), 2);
        assert_eq!(hits[0].line, 2);
        assert_eq!(hits[0].kind, "tt_folded_stub");
        assert_eq!(hits[1].line, 3);
        assert_eq!(hits[1].kind, "tt_alias_marker");
    }
}
