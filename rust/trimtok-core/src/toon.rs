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

fn name_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[A-Za-z_][A-Za-z0-9_.]*$").expect("NAME_RE"))
}

fn hdr_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"^@([A-Za-z_][A-Za-z0-9_.]*)\[([0-9]+)\]\{(.*)\}:$").expect("HDR_RE")
    })
}

fn prefix_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^@prefix\((.+?)\)=(.*)$").expect("PREFIX_RE"))
}

/// Match Python `re.match(r"^...$", s)` which permits a single trailing newline.
fn strip_trailing_lf(s: &str) -> &str {
    s.strip_suffix('\n').unwrap_or(s)
}

/// Return true when `name` matches TOON identifier syntax (`[A-Za-z_][A-Za-z0-9_.]*`).
pub fn is_toon_name_impl(name: &str) -> bool {
    name_re().is_match(strip_trailing_lf(name))
}

/// Return true when `token` matches ASCII-only TOON numeric syntax.
pub fn is_toon_num_impl(token: &str) -> bool {
    num_re().is_match(strip_trailing_lf(token))
}

/// Parse `@name[N]{f1,f2}:` into `(name, count, fields_csv)` or `None`.
pub fn parse_toon_header_impl(line: &str) -> Option<(String, usize, String)> {
    let caps = hdr_re().captures(strip_trailing_lf(line))?;
    let name = caps.get(1)?.as_str().to_string();
    let count = caps.get(2)?.as_str().parse::<usize>().ok()?;
    let fields = caps.get(3)?.as_str().to_string();
    Some((name, count, fields))
}

/// Parse `@prefix(alias)=value` into `value` or `None`.
pub fn parse_toon_prefix_impl(line: &str) -> Option<String> {
    let caps = prefix_re().captures(strip_trailing_lf(line))?;
    Some(caps.get(2)?.as_str().to_string())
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

    #[test]
    fn validates_names_nums_headers_and_prefixes() {
        assert!(is_toon_name_impl("data.web_1"));
        assert!(!is_toon_name_impl("1bad"));
        assert!(is_toon_name_impl("ok\n"));
        assert!(is_toon_num_impl("-1.5e+2"));
        assert!(!is_toon_num_impl("1²"));
        assert_eq!(
            parse_toon_header_impl("@rows[3]{a,b,c}:"),
            Some(("rows".to_string(), 3, "a,b,c".to_string()))
        );
        assert_eq!(parse_toon_header_impl("not a header"), None);
        assert_eq!(
            parse_toon_prefix_impl("@prefix(~/)=C:\\src\\"),
            Some("C:\\src\\".to_string())
        );
        assert_eq!(parse_toon_prefix_impl("@prefix()=x"), None);
    }
}
