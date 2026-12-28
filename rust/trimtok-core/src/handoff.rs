//! Deterministic zero-LLM handoff extraction helpers (secrets, refs, paths, errors, constraints, anchors).

use regex::Regex;
use std::sync::OnceLock;

/// Python `\w`: letters, numbers, or underscore (excludes combining marks).
fn py_is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn user_req_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?s)<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>").expect("USER_REQ_RE"))
}

fn md_link_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\[([^\]]+)\]\((?:file:///|https?://)[^)]+\)").expect("MD_LINK_RE"))
}

fn secret_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?s)(sk-[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{20,}|xox[baprs]-[A-Za-z0-9\-]{16,}|Bearer\s+[A-Za-z0-9\-._~+/=]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----)",
        )
        .expect("SECRET_RE")
    })
}

fn path_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?:[A-Za-z]:[\\/][\w.\-\\/]+|[\w.\-]+(?:[\\/][\w.\-]+)+|[\w.\-]+)\.(?:py|rs|toml|jsonl|json|yaml|yml|md|ts|tsx|js|jsx|mjs|cjs|sh|ps1|svg|png|gif|html|css|sql|txt|cfg|ini|lock)\b",
        )
        .expect("PATH_RE")
    })
}

fn ref_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"#(c[A-Za-z0-9]{1,8})\b").expect("REF_RE"))
}

fn exit_code_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"Command exited with code (-?[0-9]+)\.").expect("EXIT_CODE_RE"))
}

fn task_id_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r#"(?i)task id[:\s]+"?([0-9a-f\-]+/task-[0-9]+)"?"#).expect("TASK_ID_RE")
    })
}

fn filler_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^(?:กำลัง|รอ|เดี๋ยว|ทวนก่อน|\*\(ทวน|running |building |checking |waiting )")
            .expect("FILLER_RE")
    })
}

fn list_prefix_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s*(?:[-*•]+|[0-9]+[.)])\s+").expect("LIST_PREFIX_RE"))
}

fn high_signal_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)([0-9a-f]{7,}\.\.[0-9a-f]{7,}|`[0-9a-f]{7}`|\b(?:GO|ITERATE|RETHINK|KILL|BLOCKER|CONFLICT|DRIFT|PASSED|PASS|FAIL|FAILED)\b|->|→|commit|push|built)",
        )
        .expect("HIGH_SIGNAL_RE")
    })
}

fn constraint_kw_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(?:ห้าม|อย่า|เลิก(?:ใช้|ทำ)?|ตัดทิ้ง|ห้ามแตะ|\b(?:never|do\s+not|don't|must\s+not|avoid|stop\s+using|no\s+longer)\b)",
        )
        .expect("CONSTRAINT_KW_RE")
    })
}

fn constraint_noise_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)(?:\b(?:if|whether)\b|ไหม\?|มั้ย\?|ป่ะ\?|หรือเปล่า)")
            .expect("CONSTRAINT_NOISE_RE")
    })
}

fn pass_line_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(\b[0-9]+\s+passed\b|\b[0-9]+/[0-9]+\s+identical\b|hook parity PASSED|Validation passed|^\[[\w\-/]+\s+[0-9a-f]{7}\]|\b[0-9a-f]{7}\.\.[0-9a-f]{7}\b)",
        )
        .expect("PASS_LINE_RE")
    })
}

fn pass_noise_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)^(?:DECISIONS:|Key Facts|##\s|-\s+)").expect("PASS_NOISE_RE"))
}

fn fail_in_pass_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)\b[1-9][0-9]*\s+(?:failed|errors?)\b").expect("FAIL_IN_PASS_RE"))
}

fn err_core_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(syntaxerror|typeerror|nameerror|valueerror|keyerror|attributeerror|importerror|modulenotfounderror|assertionerror|filenotfounderror|permissionerror|indexerror|runtimeerror|traceback|fatal:|panic:|error|exception|failed|unterminated|parsererror|namedparameternotfound|terminatorexpected|unexpectedtoken|commandnotfound)",
        )
        .expect("ERR_CORE_RE")
    })
}

fn ps_noise_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^(?:\+\s*FullyQualifiedErrorId|\+\s*CategoryInfo|\+\s*~+|At line:|At [A-Za-z]:\\|Created At:|Completed At:|Command exited|A pre-tool hook|\+\s*\.\.\.)",
        )
        .expect("PS_NOISE_RE")
    })
}

fn echo_prefix_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\+\s*(?:\.\.\.|[A-Za-z_]\w*\s*=|\$)").expect("ECHO_PREFIX_RE"))
}

fn symbol_def_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?m)^\s*(?:async\s+)?(?:def|class|function|export\s+(?:async\s+)?function|pub\s+(?:async\s+)?fn|fn|struct|impl)\s+([A-Za-z_][A-Za-z0-9_]*)",
        )
        .expect("SYMBOL_DEF_RE")
    })
}

fn next_goal_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"## Next Goal\s*\n-\s*(.+)").expect("NEXT_GOAL_RE"))
}

fn prev_char(s: &str, byte_idx: usize) -> Option<char> {
    s[..byte_idx].chars().next_back()
}

fn is_thai_combining(c: char) -> bool {
    matches!(c, '\u{0e30}'..='\u{0e3a}' | '\u{0e47}'..='\u{0e4e}')
}

fn is_url_noise(raw: &str) -> bool {
    let low = raw.to_ascii_lowercase();
    low.contains("http://")
        || low.contains("https://")
        || low.contains("file://")
        || low.contains("img.shields")
        || low.contains("shields.io")
        || low.contains("github.com")
}

/// Replace credential-shaped substrings with `[REDACTED_SECRET]` and return hit count.
pub fn redact_secrets_impl(text: &str) -> (String, usize) {
    let mut hits = 0usize;
    let out = secret_re()
        .replace_all(text, |_caps: &regex::Captures<'_>| {
            hits += 1;
            "[REDACTED_SECRET]"
        })
        .into_owned();
    (out, hits)
}

/// Collapse text to one line using word and Thai combining-mark-safe truncation.
pub fn handoff_one_line_impl(text: &str, limit: usize) -> String {
    let cleaned = md_link_re().replace_all(text, "$1");
    let collapsed = cleaned.split_whitespace().collect::<Vec<_>>().join(" ");
    let chars: Vec<char> = collapsed.chars().collect();
    if chars.len() <= limit || limit == 0 {
        return collapsed;
    }
    let keep = limit.saturating_sub(1);
    let mut end = keep;
    if let Some(sp) = chars[..keep].iter().rposition(|&c| c == ' ') {
        if sp >= (limit * 65) / 100 {
            end = sp;
        }
    }
    if end == keep {
        while end > 0 && matches!(chars[end - 1], '\u{0e31}'..='\u{0e3a}' | '\u{0e47}'..='\u{0e4e}')
        {
            end -= 1;
        }
    }
    let mut s: String = chars[..end].iter().collect();
    while s.ends_with([' ', ',', ';', ':', '.']) {
        s.pop();
    }
    s.push('…');
    s
}

/// Strip dangling bold or inline-code markers from a compacted bullet line.
pub fn strip_unbalanced_md_impl(line: &str) -> String {
    let mut s = line.to_string();
    if s.matches("**").count() % 2 == 1 {
        s = s.replace("**", "");
    }
    if s.matches('`').count() % 2 == 1 {
        s = s.replace('`', "");
    }
    s.trim().to_string()
}

/// Extract inner `<USER_REQUEST>` body when present, else trimmed content.
pub fn extract_user_req_impl(content: &str) -> String {
    if let Some(caps) = user_req_re().captures(content) {
        if let Some(m) = caps.get(1) {
            return m.as_str().trim().to_string();
        }
    }
    content.trim().to_string()
}

/// Extract `Command exited with code N.` exit status from AGY text output.
pub fn extract_exit_code_impl(content: &str) -> Option<i32> {
    exit_code_re()
        .captures(content)
        .and_then(|c| c.get(1))
        .and_then(|m| m.as_str().parse::<i32>().ok())
}

/// Extract background task id from AGY task notifications.
pub fn extract_task_id_impl(content: &str) -> Option<String> {
    task_id_re()
        .captures(content)
        .and_then(|c| c.get(1))
        .map(|m| m.as_str().to_string())
}

/// Extract file paths matching `_PATH_RE` with guard-char lookbehind `(?<![:/\w])`.
pub fn extract_handoff_paths_impl(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    for m in path_re().find_iter(text) {
        if let Some(pc) = prev_char(text, m.start()) {
            if pc == ':' || pc == '/' || py_is_word(pc) {
                continue;
            }
        }
        let raw = m.as_str();
        if is_url_noise(raw) || raw.starts_with("//") || raw.starts_with("s://") {
            continue;
        }
        let cleaned = raw
            .trim_matches(|c: char| matches!(c, '`' | '\'' | '"' | '(' | ')' | ',' | ';' | ':' | '[' | ']'));
        if !cleaned.is_empty() {
            out.push(cleaned.to_string());
        }
    }
    out
}

/// Extract `#c...` CCR aliases matching `_REF_RE` with ASCII-word lookbehind guard.
pub fn extract_handoff_refs_impl(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    for caps in ref_re().captures_iter(text) {
        let Some(full) = caps.get(0) else { continue };
        let Some(alias) = caps.get(1) else { continue };
        if let Some(pc) = prev_char(text, full.start()) {
            if pc.is_ascii_alphanumeric() || pc == '_' {
                continue;
            }
        }
        out.push(alias.as_str().to_string());
    }
    out
}

/// Return true if a line mentions a constraint without the `ไม่ต้องรอ` false positive.
fn matches_constraint_rule(s: &str) -> bool {
    if constraint_kw_re().is_match(s) {
        return true;
    }
    let mut start = 0usize;
    while let Some(pos) = s[start..].find("ไม่ต้อง") {
        let abs = start + pos;
        let after = &s[abs + "ไม่ต้อง".len()..];
        if !after.starts_with("รอ") {
            return true;
        }
        start = abs + "ไม่ต้อง".len();
    }
    false
}

/// Split text on newlines or sentence punctuation followed by whitespace (guard rewrite).
fn split_constraint_sentences(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let chars: Vec<(usize, char)> = text.char_indices().collect();
    let mut seg_start = 0usize;
    let mut i = 0usize;
    while i < chars.len() {
        let (bi, ch) = chars[i];
        if ch == '\n' {
            out.push(&text[seg_start..bi]);
            let mut j = i + 1;
            while j < chars.len() && chars[j].1 == '\n' {
                j += 1;
            }
            seg_start = if j < chars.len() { chars[j].0 } else { text.len() };
            i = j;
            continue;
        }
        if matches!(ch, '.' | '!' | '?') {
            if let Some((next_bi, next_ch)) = chars.get(i + 1) {
                if next_ch.is_whitespace() {
                    out.push(&text[seg_start..*next_bi]);
                    let mut j = i + 1;
                    while j < chars.len() && chars[j].1.is_whitespace() {
                        j += 1;
                    }
                    seg_start = if j < chars.len() { chars[j].0 } else { text.len() };
                    i = j;
                    continue;
                }
            }
        }
        i += 1;
    }
    if seg_start <= text.len() {
        out.push(&text[seg_start..]);
    }
    out
}

/// Extract directive negative constraints from a user message, filtering casual questions.
pub fn extract_constraints_impl(text: &str) -> Vec<String> {
    let mut hits = Vec::new();
    for raw in split_constraint_sentences(text) {
        let s = raw.trim();
        if s.chars().count() < 6 || !matches_constraint_rule(s) || constraint_noise_re().is_match(s)
        {
            continue;
        }
        let norm = handoff_one_line_impl(s, 140);
        if !hits.contains(&norm) {
            hits.push(norm);
        }
    }
    hits
}

/// Return true if a stdout line from an exit-0 command belongs in `Verified Checks`.
pub fn is_handoff_pass_line_impl(line: &str) -> bool {
    let s = line.trim();
    !s.is_empty()
        && !pass_noise_re().is_match(s)
        && pass_line_re().is_match(s)
        && !fail_in_pass_re().is_match(s)
}

/// Pick the highest-signal error line while skipping PowerShell boilerplate and bare numbers.
pub fn pick_handoff_error_line_impl(content: &str) -> String {
    let raw_lines: Vec<&str> = content
        .lines()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect();
    let clean: Vec<&str> = raw_lines
        .iter()
        .copied()
        .filter(|ln| {
            !ps_noise_re().is_match(ln)
                && !echo_prefix_re().is_match(ln)
                && !ln.bytes().all(|b| b.is_ascii_digit())
        })
        .collect();
    for ln in clean.iter().rev() {
        if err_core_re().is_match(ln) {
            return (*ln).to_string();
        }
    }
    for ln in &raw_lines {
        if ln.contains("FullyQualifiedErrorId") {
            if let Some((_k, v)) = ln.split_once(':') {
                return v.split(',').next().unwrap_or("").trim().to_string();
            }
        }
    }
    for ln in &clean {
        if ln.to_ascii_lowercase().contains("traceback") {
            return (*ln).to_string();
        }
    }
    clean.last().copied().unwrap_or("").to_string()
}

/// Select up to 6 high-signal decision/fact lines from recent assistant messages.
pub fn extract_decisions_impl(assistant_texts: &[String]) -> Vec<String> {
    let mut picks: Vec<String> = Vec::new();
    let start = assistant_texts.len().saturating_sub(14);
    for msg in assistant_texts[start..].iter().rev() {
        for raw_ln in msg.lines() {
            let trimmed = raw_ln.trim();
            let stripped = list_prefix_re().replace(trimmed, "");
            let ln = stripped.trim();
            if ln.chars().count() < 18
                || filler_re().is_match(ln)
                || ln.chars().next().is_some_and(is_thai_combining)
                || ln.starts_with(['#', '|', '>'])
                || ln.starts_with("```")
                || !high_signal_re().is_match(ln)
            {
                continue;
            }
            let norm = strip_unbalanced_md_impl(&handoff_one_line_impl(ln, 140));
            if !norm.is_empty() && !picks.contains(&norm) {
                picks.push(norm);
                if picks.len() >= 6 {
                    picks.reverse();
                    return picks;
                }
            }
        }
    }
    picks.reverse();
    picks
}

/// Extract up to 4 touched symbol names from code chunks (and optional line-range anchor).
pub fn extract_edit_anchors_impl(
    chunks: &[String],
    start_line: Option<i64>,
    end_line: Option<i64>,
) -> Vec<String> {
    let mut anchors: Vec<String> = Vec::new();
    if let (Some(s), Some(e)) = (start_line, end_line) {
        anchors.push(format!("L{s}-{e}"));
    }
    for ch in chunks {
        for caps in symbol_def_re().captures_iter(ch) {
            if let Some(m) = caps.get(1) {
                let sym = m.as_str();
                if !sym.is_empty() && !sym.starts_with("__") && !anchors.iter().any(|a| a == sym) {
                    anchors.push(sym.to_string());
                    if anchors.len() >= 4 {
                        return anchors;
                    }
                }
            }
        }
    }
    anchors
}

/// Preserve a 1-line anchor if a chat started from a prior handoff message.
pub fn extract_carried_anchor_impl(first_user_text: &str) -> String {
    let stripped = first_user_text.trim_start();
    if !stripped.starts_with("# Handoff (") && !stripped.starts_with("# Anchored Checkpoint") {
        return String::new();
    }
    let header = stripped.lines().next().unwrap_or("").trim();
    if let Some(caps) = next_goal_re().captures(first_user_text) {
        if let Some(m) = caps.get(1) {
            return format!("{} — prev goal: {}", header, handoff_one_line_impl(m.as_str(), 100));
        }
    }
    header.to_string()
}

/// Collapse repeated path separators (`/` or `\`) into `sep`.
pub fn collapse_path_seps_impl(path: &str, sep: &str) -> String {
    let mut out = String::with_capacity(path.len());
    let mut in_sep = false;
    for ch in path.chars() {
        if ch == '/' || ch == '\\' {
            if !in_sep {
                out.push_str(sep);
                in_sep = true;
            }
        } else {
            in_sep = false;
            out.push(ch);
        }
    }
    out
}

/// Build a short normalized command signature for rerun reconciliation.
pub fn cmd_signature_impl(cmd: &str) -> String {
    let tokens: Vec<&str> = cmd.split_whitespace().collect();
    if tokens.is_empty() {
        return String::new();
    }
    let head = tokens[0].to_ascii_lowercase();
    let take = if matches!(
        head.as_str(),
        "python" | "python3" | "py" | "pytest" | "cargo" | "npm" | "git" | "node"
    ) && tokens.len() >= 2
    {
        tokens.len().min(4)
    } else {
        tokens.len().min(3)
    };
    let joined = tokens[..take].join(" ");
    let cap = if take == tokens.len().min(4) && tokens.len() >= 2 && matches!(
        head.as_str(),
        "python" | "python3" | "py" | "pytest" | "cargo" | "npm" | "git" | "node"
    ) {
        64
    } else {
        48
    };
    joined.chars().take(cap).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redacts_secrets_and_filters_refs() {
        let (clean, n) = redact_secrets_impl("tok=sk-1234567890abcdef1234567890");
        assert_eq!(n, 1);
        assert_eq!(clean, "tok=[REDACTED_SECRET]");
        assert_eq!(extract_handoff_refs_impl("see #c1 foo#c2 (#c9z)"), vec!["c1", "c9z"]);
    }

    #[test]
    fn handles_constraints_errors_and_paths() {
        let cs = extract_constraints_impl("ไม่ต้องรอแล้วนะ\nห้ามลบ db จริง\nnever drop prod?");
        assert_eq!(cs, vec!["ห้ามลบ db จริง", "never drop prod?"]);
        assert!(extract_constraints_impl("ห้ามลบไหม?").is_empty());
        assert_eq!(
            pick_handoff_error_line_impl("+ FullyQualifiedErrorId : Fake\n280\nSyntaxError: bad"),
            "SyntaxError: bad"
        );
        assert_eq!(
            collapse_path_seps_impl(r"C:\\Users//demo\\a.py", "\\"),
            r"C:\Users\demo\a.py"
        );
        assert!(is_handoff_pass_line_impl("24 passed in 0.53s"));
        assert!(!is_handoff_pass_line_impl("1 failed, 23 passed in 0.71s"));
    }
}
