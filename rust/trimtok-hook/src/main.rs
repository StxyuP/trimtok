//! `trimtok-hook` — native Antigravity hook binary (Phase 4a).
//!
//!   trimtok-hook pre-invocation   (PreInvocation hook, stdin JSON -> stdout JSON)
//!   trimtok-hook pre-tool-use     (PreToolUse router for run_command / writes / searches / board / subagents)
//!
//! Both subcommands are ports of `agy-plugin/scripts/agy_pre_invocation.py` and
//! `agy-plugin/scripts/agy_pre_tool_use.py` (plus the `agy_common.py` helpers
//! they use) and are diffed against those scripts by
//! `rust/hook-parity/check.py`. `agy_pre_read_gate.py` stays Python until CCR
//! lands in Rust (it imports `trimtok.ccr` and CPython `ast`).
//!
//! Fail-open contract: any error (bad stdin, non-object JSON, panic) prints the
//! same line the Python `main()` prints — `{}` for pre-invocation,
//! `{"decision":"allow"}` for pre-tool-use — and exits 0.

#[allow(dead_code)]
mod ccr;
mod common;
mod guard;
mod pre_invocation;
mod pre_tool_use;
mod read_gate;
mod run;

use common::emit_json;
use serde_json::{json, Value};
use std::io::Read;

fn read_stdin_lossy() -> String {
    let mut buf: Vec<u8> = Vec::new();
    let mut stdin = std::io::stdin().lock();
    if stdin.read_to_end(&mut buf).is_err() {
        return String::new();
    }
    // Python: sys.stdin.buffer.read().decode("utf-8", errors="replace")
    String::from_utf8_lossy(&buf).into_owned()
}

/// `json.loads(raw) if raw.strip() else {}`; malformed JSON -> None (fail open).
fn parse_payload(raw: &str) -> Option<Value> {
    if common::py_strip(raw).is_empty() {
        return Some(json!({}));
    }
    serde_json::from_str::<Value>(raw).ok()
}

fn run(sub: &str) -> Option<Value> {
    let raw = read_stdin_lossy();
    let payload = parse_payload(&raw);
    match sub {
        "pre-invocation" => Some(match payload {
            Some(v) if v.is_object() => pre_invocation::handle(v.as_object().unwrap()),
            _ => json!({}),
        }),
        "pre-tool-use" => Some(match payload {
            Some(v) if v.is_object() => pre_tool_use::handle(v.as_object().unwrap()),
            _ => json!({"decision": "allow"}),
        }),
        "read-gate" => Some(match payload {
            Some(v) if v.is_object() => read_gate::handle(v.as_object().unwrap(), &raw),
            _ => json!({"decision": "allow"}),
        }),
        _ => None,
    }
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let sub = args.get(1).map(|s| s.as_str()).unwrap_or("");
    if sub == "run" {
        std::process::exit(run::main_run(&args[2..]));
    }
    if sub != "pre-invocation" && sub != "pre-tool-use" && sub != "read-gate" {
        eprintln!(
            "usage: trimtok-hook <pre-invocation|pre-tool-use|read-gate|run>  (JSON payload on stdin, or <script> [cwd] for run)"
        );
        std::process::exit(2);
    }
    let fallback = if sub == "pre-invocation" {
        json!({})
    } else {
        json!({"decision": "allow"})
    };
    // Belt and braces: a panic anywhere must still emit the fail-open line.
    let out = match std::panic::catch_unwind(|| run(sub)) {
        Ok(Some(v)) => v,
        _ => fallback,
    };
    emit_json(&out);
}
