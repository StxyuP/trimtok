//! Pure content-policy classifier, pressure levels, and model-family matching.

use crate::looks_secret_str;
use regex::Regex;
use std::sync::OnceLock;

/// Output of `classify_impl`: verbatim flag, reason tag, level, and TOON permission.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PolicyDecision {
    pub verbatim: bool,
    pub reason: &'static str,
    pub level: &'static str,
    pub toon_ok: bool,
}

const SOURCE_EXTS: &[&str] = &[
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".c", ".h", ".cpp",
    ".cc", ".rb", ".php", ".cs", ".swift", ".scala",
];

const EDIT_TOOLS: &[&str] = &[
    "patch",
    "edit_file",
    "write_file",
    "replace_in_file",
    "apply_patch",
    "skill_manage",
    "multi_edit",
    "create_file",
    "str_replace_editor",
    "write_to_file",
    "replace_file_content",
];

const CONTENT_TOOLS: &[&str] = &[
    "trimtok_retrieve",
    "trimtok_exec",
    "skill_view",
    "skills_list",
    "brain_read",
    "session_search",
    "todo_list",
];

// Longest-first, ties alphabetical (matching `sorted(..., key=lambda s: (-len(s), s))`).
const TOON_FAMILIES_ORDERED: &[&str] = &[
    "anthropic",
    "deepseek",
    "moonshot",
    "mistral",
    "minimax",
    "claude",
    "gemini",
    "google",
    "openai",
    "llama",
    "zhipu",
    "grok",
    "kimi",
    "qwen",
    "glm",
    "gpt",
    "qwq",
    "xai",
    "zai",
    "o3",
    "o4",
];

const SHORT_FAMILIES: &[&str] = &["o3", "o4", "zai", "xai", "gpt", "glm", "qwq"];

fn secret_path_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(?:^|[/\\])(?:\.env(?:\.[\w-]+)?|\.npmrc|\.netrc|\.pypirc|\.git-credentials|id_rsa|id_ed25519|id_ecdsa|.*\.pem|.*\.key|.*\.p12|.*\.pfx|credentials(?:\.\w+)?|secrets?(?:\.\w+)?|.*\.kdbx)$",
        )
        .expect("SECRET_PATH_RE")
    })
}

fn security_path_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(?:^|[/\\])(?:security|auth|policy|policies|permissions?|acl|rbac|rules)(?:[/\\]|\.\w+$)",
        )
        .expect("SECURITY_PATH_RE")
    })
}

fn instruction_path_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)(?:^|[/\\])(?:SKILL|AGENTS|CLAUDE|GEMINI|SOUL|CURSORRULES)\.md$")
            .expect("INSTRUCTION_PATH_RE")
    })
}

fn diff_head_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?m)^(?:diff --git |--- a/|\+\+\+ b/|@@ -\d)").expect("DIFF_HEAD_RE")
    })
}

/// First `n` Unicode scalar values slice of `s`.
fn char_head(s: &str, n: usize) -> &str {
    match s.char_indices().nth(n) {
        Some((idx, _)) => &s[..idx],
        None => s,
    }
}

/// Map context pressure fraction (0..1) to `"light"`, `"normal"`, or `"aggressive"`.
pub fn level_for_pressure_impl(pressure: f64) -> &'static str {
    if !pressure.is_finite() || pressure <= 0.0 {
        return "normal";
    }
    if pressure < 0.35 {
        return "light";
    }
    if pressure < 0.75 {
        return "normal";
    }
    "aggressive"
}

/// Multiply default budget by level multiplier, floored at 10.
pub fn budget_for_impl(level: &str, default: i64) -> i64 {
    let mult = match level {
        "light" => 1.6_f64,
        "aggressive" => 0.55_f64,
        _ => 1.0_f64,
    };
    ((default as f64) * mult).max(10.0) as i64
}

/// Minimum lines before folding for a compression level.
pub fn fold_min_lines_impl(level: &str) -> i64 {
    match level {
        "light" => 20,
        "aggressive" => 4,
        _ => 8,
    }
}

/// Boundary-checked substring match equivalent to `(?<![a-z0-9]){fam}(?![a-z0-9])`.
fn has_ascii_alnum_bounded(haystack: &str, needle: &str) -> bool {
    let hb = haystack.as_bytes();
    let nb = needle.as_bytes();
    if nb.is_empty() || nb.len() > hb.len() {
        return false;
    }
    let mut start = 0usize;
    while let Some(pos) = haystack[start..].find(needle) {
        let abs = start + pos;
        let end = abs + nb.len();
        let left_ok = abs == 0 || !hb[abs - 1].is_ascii_alphanumeric();
        let right_ok = end == hb.len() || !hb[end].is_ascii_alphanumeric();
        if left_ok && right_ok {
            return true;
        }
        start = abs + 1;
    }
    false
}

/// Extract deterministic model family key from a model identifier.
pub fn model_family_of_impl(model_name: &str) -> &'static str {
    let n = model_name.trim().to_ascii_lowercase();
    if n.is_empty() {
        return "";
    }
    for &fam in TOON_FAMILIES_ORDERED {
        if SHORT_FAMILIES.contains(&fam) {
            if has_ascii_alnum_bounded(&n, fam) {
                return fam;
            }
        } else if n.contains(fam) {
            return fam;
        }
    }
    ""
}

/// Return whether TOON encoding is allowed for a model family under `mode`.
pub fn toon_allowed_for_impl(family: &str, mode: &str) -> bool {
    if mode == "never" {
        return false;
    }
    if mode == "always" {
        return true;
    }
    let fam = model_family_of_impl(family);
    let effective = if !fam.is_empty() {
        fam
    } else {
        family.trim()
    };
    let lower = effective.to_ascii_lowercase();
    if lower.is_empty() {
        return true;
    }
    TOON_FAMILIES_ORDERED.contains(&lower.as_str())
}

/// Decide verbatim-vs-compress and compression level for one payload.
pub fn classify_impl(
    text: &str,
    tool: &str,
    path: &str,
    pressure: f64,
    toon_ok: bool,
    allow_secret_scan: bool,
) -> PolicyDecision {
    if text.is_empty() {
        return PolicyDecision {
            verbatim: false,
            reason: "",
            level: "normal",
            toon_ok,
        };
    }
    if !path.is_empty() {
        if secret_path_re().is_match(path) {
            return PolicyDecision {
                verbatim: true,
                reason: "secret_path",
                level: "off",
                toon_ok: true,
            };
        }
        if instruction_path_re().is_match(path) {
            return PolicyDecision {
                verbatim: true,
                reason: "instruction_file",
                level: "off",
                toon_ok: true,
            };
        }
        if security_path_re().is_match(path) {
            let norm = path.replace('\\', "/");
            let tail = norm.rsplit('/').next().unwrap_or(norm.as_str());
            let ext = match tail.rfind('.') {
                Some(idx) => tail[idx..].to_ascii_lowercase(),
                None => String::new(),
            };
            if !SOURCE_EXTS.contains(&ext.as_str()) {
                return PolicyDecision {
                    verbatim: true,
                    reason: "security_path",
                    level: "off",
                    toon_ok: true,
                };
            }
        }
    }
    let tool_norm = tool.trim().to_ascii_lowercase();
    if EDIT_TOOLS.contains(&tool_norm.as_str()) {
        return PolicyDecision {
            verbatim: true,
            reason: "edit_tool",
            level: "off",
            toon_ok: true,
        };
    }
    if CONTENT_TOOLS.contains(&tool_norm.as_str()) {
        return PolicyDecision {
            verbatim: true,
            reason: "content_tool",
            level: "off",
            toon_ok: true,
        };
    }
    if !tool_norm.is_empty() && tool_norm != "terminal" && diff_head_re().is_match(char_head(text, 2048)) {
        return PolicyDecision {
            verbatim: true,
            reason: "patch_payload",
            level: "off",
            toon_ok: true,
        };
    }
    if allow_secret_scan && !looks_secret_str(text, 4096).is_empty() {
        return PolicyDecision {
            verbatim: true,
            reason: "secret_value",
            level: "off",
            toon_ok: true,
        };
    }
    PolicyDecision {
        verbatim: false,
        reason: "",
        level: level_for_pressure_impl(pressure),
        toon_ok,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn enforces_secret_instruction_security_and_tool_rules() {
        assert_eq!(classify_impl("x", "read_file", ".env", 0.5, true, true).reason, "secret_path");
        assert_eq!(classify_impl("x", "read_file", "skills/a/SKILL.md", 0.5, true, true).reason, "instruction_file");
        assert_eq!(classify_impl("x", "read_file", "security/rbac.json", 0.5, true, true).reason, "security_path");
        assert!(!classify_impl("x", "read_file", "security/auth.py", 0.5, true, true).verbatim);
        assert_eq!(classify_impl("x", "trimtok_retrieve", "", 0.9, true, true).reason, "content_tool");
    }

    #[test]
    fn bounds_short_model_family_tokens() {
        assert_eq!(model_family_of_impl("o3-mini"), "o3");
        assert_eq!(model_family_of_impl("foo3bar"), "");
        assert_eq!(model_family_of_impl("claude-sonnet-5"), "claude");
    }
}
