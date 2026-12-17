//! Stub write-back guard for the AGY PreToolUse hook.
//!
//! The Python hook (`agy_pre_tool_use._check_stub_write`) first tries
//! `from trimtok.guard import check_write_args` and only falls back to its own
//! inline patterns when the `trimtok` package is not importable. In the shipped
//! layout the plugin lives inside the trimtok checkout (and `pip install
//! trimtok` puts the package on sys.path), so the primary path is what actually
//! runs; this module reproduces `trimtok.guard.check_write_args` exactly —
//! same `_EDIT_TOOLS` gate (note: `multi_replace_file_content` is NOT in that
//! set, so it is not blocked, same as the Python primary path), same content
//! keys, same per-line fence/backtick scan, same nine patterns, same 140-char
//! marker truncation, same message text. `rust/hook-parity/check.py` diffs it
//! against the Python script, which imports trimtok.guard in the repo venv.

use crate::common::{char_prefix, first_truthy_strip, py_splitlines, py_strip};
use regex::Regex;
use serde_json::{json, Map, Value};
use std::sync::OnceLock;

const EDIT_TOOLS: [&str; 11] = [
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

const WRITE_CONTENT_KEYS: [&str; 11] = [
    "content",
    "new_string",
    "replacement",
    "Replacement",
    "ReplacementContent",
    "Content",
    "patch",
    "diff",
    "body",
    "text",
    "code",
];

const NESTED_LIST_KEYS: [&str; 3] = ["operations", "edits", "ReplacementChunks"];

const STUB_PATTERNS: [&str; 9] = [
    r"\[tt:prose\s+L\d+-L\d+\s+\(\d+L\)(?:\s+#[0-9A-Za-z]+)?[^\]]*\]",
    r"\[tt:body\s+L\d+-L\d+\s+\(\d+L\s+of\s+[^)\]]+\)(?:\s+#[0-9A-Za-z]+)?[^\]]*\]",
    r"\[tt:folded\s+(?:L\d+-L\d+\s+\(\d+L\)|\d+\s+chars\s+#[0-9A-Za-z]+)[^\]]*\]",
    r"\[tt:(?:file_delta|file_large|file_unchanged|lockfile)\b[^\]]*(?:#[0-9A-Za-z]+|path=)[^\]]*\]",
    r"\[tt:(?:pointer_large|timeout_bounded)\b[^\]]*#[0-9A-Za-z]+[^\]]*\]",
    r"\[tt:stashed\s+(?:\d+\s+chars|[^\]]*trimtok_retrieve\s+'#c?[0-9A-Za-z]+')[^\]]*\]",
    r"\[tt:(?:checkpoint|skill_cached|masked|headtail)\b[^\]]*#[0-9A-Za-z]+[^\]]*\]",
    r"\[\.\.\.\s*(?:implementation body folded|L\d+-L\d+\s+\(\d+\s+unchanged lines in #[\w]+\)|[\d,]+\s+lines in CCR)[^\]]*\]",
    r"\[@#c[0-9A-Za-z]+(?:x\d+)?\]",
];

fn stub_regexes() -> &'static Vec<Regex> {
    static RE: OnceLock<Vec<Regex>> = OnceLock::new();
    RE.get_or_init(|| {
        STUB_PATTERNS
            .iter()
            .map(|p| Regex::new(p).expect("stub pattern"))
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

/// First concrete stub marker outside fenced blocks and inline backticks
/// (`find_stub_markers(text)[0]["marker"]`), truncated to 140 code points.
pub fn find_first_stub_marker(text: &str) -> Option<String> {
    if text.is_empty() {
        return None;
    }
    if char_prefix(text, 600).contains("trimtok-guard:emit") {
        // Module that prints stub templates: its markers are output, not corruption.
        return None;
    }
    if !text.contains("[tt:") && !text.contains("[@#") && !text.contains("[...") {
        return None;
    }
    let mut in_fence = false;
    let mut fence_char = '\0';
    let mut fence_len = 0usize;
    for line in py_splitlines(text) {
        if let Some(cap) = fence_line_re().captures(&line) {
            let marker = cap.get(1).map(|m| m.as_str()).unwrap_or("");
            if let Some(first) = marker.chars().next() {
                if !in_fence {
                    in_fence = true;
                    fence_char = first;
                    fence_len = marker.chars().count();
                } else if first == fence_char && marker.chars().count() >= fence_len {
                    in_fence = false;
                    fence_char = '\0';
                    fence_len = 0;
                }
            }
            continue;
        }
        if in_fence {
            continue;
        }
        if !line.contains("[tt:") && !line.contains("[@#") && !line.contains("[...") {
            continue;
        }
        let cleaned = inline_backtick_re().replace_all(&line, "");
        for rx in stub_regexes() {
            if let Some(m) = rx.find(&cleaned) {
                return Some(char_prefix(m.as_str(), 140));
            }
        }
    }
    None
}

fn inspect_mapping(tool_name: &str, m: &Map<String, Value>, target_path: &str) -> Option<Value> {
    let mut keys: Vec<&str> = vec![
        "path",
        "Path",
        "file_path",
        "target_file",
        "TargetFile",
        "name",
    ];
    keys.push("__target__");
    let mut sub_path = first_truthy_strip(m, &keys[..6]);
    if sub_path.is_empty() {
        sub_path = target_path.to_string();
    }
    let norm_sub = sub_path.replace('\\', "/").to_lowercase();
    if norm_sub.contains("/tests/") || norm_sub.starts_with("tests/") {
        return None;
    }
    for key in WRITE_CONTENT_KEYS {
        let Some(Value::String(val)) = m.get(key) else {
            continue;
        };
        if val.is_empty() {
            continue;
        }
        if let Some(marker) = find_first_stub_marker(val) {
            return Some(json!({
                "blocked": true,
                "reason": "stub_write_back_detected",
                "tool": tool_name,
                "field": key,
                "path": sub_path,
                "hits": [{"marker": marker}],
                "message": format!(
                    "[trimtok guard] Blocked {} write containing compressed Trimtok stub ({}). Call `trimtok_retrieve` or `read_file` with explicit offset/limit to recover exact lines before writing.",
                    tool_name, marker
                ),
            }));
        }
    }
    None
}

/// `trimtok.guard.check_write_args(tool_name, args)`: `Some(block)` when the
/// arguments would persist a compressed Trimtok stub into a source file.
pub fn check_write_args(tool_name: &str, args: &Map<String, Value>) -> Option<Value> {
    let name = py_strip(tool_name);
    if !EDIT_TOOLS.contains(&name.as_str()) && !EDIT_TOOLS.contains(&name.to_lowercase().as_str()) {
        return None;
    }
    let target_path = first_truthy_strip(
        args,
        &[
            "path",
            "Path",
            "file_path",
            "target_file",
            "TargetFile",
            "name",
        ],
    );
    if let Some(hit) = inspect_mapping(&name, args, &target_path) {
        return Some(hit);
    }
    for list_key in NESTED_LIST_KEYS {
        if let Some(Value::Array(ops)) = args.get(list_key) {
            for op in ops {
                if let Value::Object(obj) = op {
                    if let Some(hit) = inspect_mapping(&name, obj, &target_path) {
                        return Some(hit);
                    }
                }
            }
        }
    }
    None
}
