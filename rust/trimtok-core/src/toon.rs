//! Lossless TOON cell splitting and string-cell quoting helpers.

use crate::TtError;
use regex::Regex;
use std::sync::OnceLock;

const MAX_RAW_CELL: usize = 160;
const ALIAS: &str = "~/";

fn num_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"^-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$").expect("NUM_RE")
    })
}

fn bad_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"["|\r\n]|^\s|\s$"#).expect("BAD_RE"))
}

/// Split a TOON row on `|` outside quoted cells, honoring backslash escapes.
pub fn split_cells_impl(line: &str) -> Result<Vec<String>, TtError> {
    let mut cells: Vec<String> = Vec::new();
    let mut buf = String::new();
    let mut in_q = false;
    let mut esc = false;
    for c in line.chars() {
        if in_q {
            buf.push(c);
            if esc {
                esc = false;
            } else if c == '\\' {
                esc = true;
            } else if c == '"' {
                in_q = false;
            }
            continue;
        }
        if c == '"' {
            in_q = true;
            buf.push(c);
            continue;
        }
        if c == '|' {
            cells.push(std::mem::take(&mut buf));
            continue;
        }
        buf.push(c);
    }
    if in_q {
        return Err(TtError::BadInput("unterminated quoted cell"));
    }
    cells.push(buf);
    Ok(cells)
}

/// Split many TOON rows in one FFI crossing.
pub fn split_cells_batch_impl(lines: &[String]) -> Result<Vec<Vec<String>>, TtError> {
    let mut out = Vec::with_capacity(lines.len());
    for ln in lines {
        out.push(split_cells_impl(ln)?);
    }
    Ok(out)
}

/// JSON-quote a string matching `json.dumps(v, ensure_ascii=False)`.
fn json_quote_str(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// Encode one string cell for TOON with optional prefix aliasing and safe JSON fallback.
pub fn encode_str_cell_impl(v: &str, prefix: &str) -> String {
    let (r, substituted) = if !prefix.is_empty() && v.starts_with(prefix) {
        (format!("{}{}", ALIAS, &v[prefix.len()..]), true)
    } else {
        (v.to_string(), false)
    };
    let first = r.chars().next();
    let r_len = r.chars().count();
    let needs_quote = r.is_empty()
        || r_len > MAX_RAW_CELL
        || bad_re().is_match(&r)
        || ((r_len == 4 || r_len == 5) && matches!(r.as_str(), "null" | "true" | "false"))
        || (first.is_some_and(|c| matches!(c, '-' | '.' | '0'..='9')) && num_re().is_match(&r))
        || (!substituted && first == Some('~'))
        || first.is_some_and(|c| c == '[' || c == '{' || c == '=');
    if needs_quote {
        json_quote_str(v)
    } else {
        r
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splits_quoted_pipes_and_rejects_unterminated() {
        let cells = split_cells_impl(r#"1|"a|b"|"x\"y"|ok"#).unwrap();
        assert_eq!(cells, vec!["1", r#""a|b""#, r#""x\"y""#, "ok"]);
        assert!(split_cells_impl(r#"1|"open"#).is_err());
    }

    #[test]
    fn encodes_alias_and_quotes_ambiguous_strings() {
        assert_eq!(encode_str_cell_impl("C:\\src\\a.py", "C:\\src\\"), "~/a.py");
        assert_eq!(encode_str_cell_impl("true", ""), "\"true\"");
        assert_eq!(encode_str_cell_impl("a|b", ""), "\"a|b\"");
        assert_eq!(encode_str_cell_impl("42", ""), "\"42\"");
        assert_eq!(encode_str_cell_impl("ไทย", ""), "ไทย");
    }
}
