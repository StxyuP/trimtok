//! Stub write-back guard for the AGY PreToolUse hook backed by `trimtok-core`.

use crate::common::{first_truthy_strip, py_strip};
use serde_json::{json, Map, Value};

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

/// First concrete stub marker outside fenced blocks and inline backticks, truncated to 140 chars.
pub fn find_first_stub_marker(text: &str) -> Option<String> {
    trimtok_core::find_first_stub_marker_impl(text)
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
