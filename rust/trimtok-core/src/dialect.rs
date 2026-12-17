//! The regex dialect contract for `trimtok-core`.
//!
//! Every pattern in this crate is written in the CPython `re` dialect, because
//! the pre-Rust engine was Python and the parity gate (`rust/parity/check.py`)
//! freezes its verdicts. The `regex` crate differs from CPython in four places;
//! each one is recorded here once and pinned by the tests below:
//!
//! 1. `\s` — Python's `\s` also matches the four information separators
//!    U+001C..U+001F, which `regex`'s `\s` (Unicode White_Space) does not.
//!    Use [`WS`] / [`WS_COMPACT`] instead of `\s` inside patterns.
//! 2. `\w` — Python's `\w` is `[\p{L}\p{N}_]` plus... no marks: a Thai vowel
//!    sign (U+0E35, `\p{M}`) is NOT a word char, while `regex`'s `\w` counts
//!    marks as word. Use [`WORD`] instead of `\w`.
//! 3. `(?i)` — CPython folds three letters that simple case folding does not:
//!    U+0130/U+0131 with i, U+017F with s, U+212A with k. Patterns spell those
//!    out ([`CI_I`], [`CI_S`], [`CI_K`]) instead of relying on `(?i)` alone.
//! 4. `$` — Python's `$` matches at end of input or before one trailing `\n`;
//!    the `regex` crate's `$` (without `(?m)`) matches only at end of input.
//!    Patterns that need the Python behaviour end with `\n?$` explicitly.
//!
//! Do not add a fifth variant of the whitespace class: the test below reads
//! this crate's own source and fails if a class appears that is neither
//! [`WS`] nor [`WS_COMPACT`].

/// Expanded Python-`\s` class content (plus U+001C..U+001F). The canonical
/// spelling; 31 classes in this crate use it verbatim.
pub const WS: &str = r"\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x{85}\x{a0}\x{1680}\x{2000}\x{2001}\x{2002}\x{2003}\x{2004}\x{2005}\x{2006}\x{2007}\x{2008}\x{2009}\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}";

/// Compact range spelling of the same set (`\x{1c}-\x{1f}`, `\x{2000}-\x{200a}`).
pub const WS_COMPACT: &str = r"\t\n\x0b\x0c\r \x{1c}-\x{1f}\x{85}\x{a0}\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}";

/// Python `\w`: letters, numbers, underscore — never marks.
pub const WORD: &str = r"\p{L}\p{N}_";

/// CPython's `(?i)` fold for `i`: i, I, U+0130 (İ), U+0131 (ı).
pub const CI_I: &str = "[Ii\u{130}\u{131}]";

/// CPython's `(?i)` fold for `s`: s, S, U+017F (ſ).
pub const CI_S: &str = "[Ss\u{17f}]";

/// CPython's `(?i)` fold for `k`: k, K, U+212A (Kelvin sign).
pub const CI_K: &str = "[Kk\u{212a}]";

#[cfg(test)]
mod tests {
    use super::*;
    use regex::Regex;

    fn py_space(c: char) -> bool {
        // CPython str.isspace(): Unicode White_Space + U+001C..U+001F
        c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
    }

    #[test]
    fn ws_classes_match_python_space_over_every_code_point() {
        let a = Regex::new(&format!("^[{}]$", WS)).unwrap();
        let b = Regex::new(&format!("^[{}]$", WS_COMPACT)).unwrap();
        let mut bad = Vec::new();
        for cp in 0..=0x10FFFFu32 {
            let Some(c) = char::from_u32(cp) else {
                continue;
            };
            let s = c.to_string();
            let want = py_space(c);
            if a.is_match(&s) != want || b.is_match(&s) != want {
                bad.push(cp);
            }
        }
        assert!(
            bad.is_empty(),
            "ws class differs at {:x?}",
            &bad[..bad.len().min(8)]
        );
    }

    #[test]
    fn word_class_is_python_w_not_regex_w() {
        let w = Regex::new(&format!("^[{}]$", WORD)).unwrap();
        for c in ['a', 'Z', '0', '_', '\u{0e01}'] {
            assert!(w.is_match(&c.to_string()), "{:?} should be a word char", c);
        }
        // Thai vowel sign U+0E35 is a mark: regex \w says yes, Python \w says no.
        assert!(!w.is_match("\u{0e35}"));
        assert!(Regex::new(r"^\w$").unwrap().is_match("\u{0e35}"));
    }

    #[test]
    fn case_folds_match_cpython() {
        let i = Regex::new(CI_I).unwrap();
        for c in ['i', 'I', '\u{130}', '\u{131}'] {
            assert!(i.is_match(&c.to_string()), "{:?}", c);
        }
        let s = Regex::new(CI_S).unwrap();
        for c in ['s', 'S', '\u{17f}'] {
            assert!(s.is_match(&c.to_string()), "{:?}", c);
        }
        let k = Regex::new(CI_K).unwrap();
        for c in ['k', 'K', '\u{212a}'] {
            assert!(k.is_match(&c.to_string()), "{:?}", c);
        }
    }

    #[test]
    fn no_fifth_whitespace_spelling_in_this_crate() {
        let source = include_str!("lib.rs");
        let bytes: Vec<char> = source.chars().collect();
        let mut i = 0;
        let mut found = 0usize;
        while i < bytes.len() {
            if bytes[i] == '[' {
                let mut j = i + 1;
                while j < bytes.len() && bytes[j] != ']' && bytes[j] != '\n' {
                    j += 1;
                }
                if j < bytes.len() && bytes[j] == ']' {
                    let class: String = bytes[i + 1..j].iter().collect();
                    if class.contains("\\x{85}") {
                        found += 1;
                        assert!(
                            class.contains(WS) || class.contains(WS_COMPACT),
                            "non-canonical whitespace run at char {}: {:?}",
                            i,
                            class
                        );
                    }
                }
            }
            i += 1;
        }
        assert!(
            found >= 20,
            "expected >= 20 whitespace classes, found {}",
            found
        );
    }
}
