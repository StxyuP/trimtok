//! PreToolUse router: the Rust port of `agy-plugin/scripts/agy_pre_tool_use.py`.
//!
//! Handles run_command wrapping, write-tool guards (cache invalidation, stub
//! write-back block, prompt-prefix config guard at >=80k), search dedupe,
//! read_board default limit, and the idempotent subagent budget hint.
//! Kill switches: TRIMTOK_AGY_DISABLE=1, TRIMTOK_AGY_WRAP=0,
//! TRIMTOK_AGY_DEDUPE=0, TRIMTOK_AGY_CACHE_GUARD=0, TRIMTOK_AGY_SUBAGENT_HINT=0.

use crate::common::{
    char_len, conv_state_path, env_bool, env_int, first_truthy_strip, gemini_root,
    invalidate_file_reads, is_disabled, load_json_dict, log_agy_event, normcase, normcase_abspath,
    parse_conv_state, path_str, payload_str, py_abspath, py_basename, py_int_value, py_join,
    py_str_or_empty, py_strip, py_truthy, read_latest_context_tokens, resolve_step_index,
    resolve_tool_path, save_conv_state, temp_dir, AgyEvent, FileLock, MAX_TRACKED_SEARCHES,
    SURFACE_DIRS,
};
use crate::guard::check_write_args;
use regex::Regex;
use serde_json::{json, Map, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::Instant;

const MAX_CMD: usize = 4000;

const WRITE_TOOLS: [&str; 5] = [
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
];

const PREFIX_BASENAMES: [&str; 5] = [
    "gemini.md",
    "hooks.json",
    "mcp_config.json",
    ".mcp.json",
    "skill.md",
];

const SUBAGENT_BUDGET_TAG: &str = "[Trimtok Budget]";
const SUBAGENT_BUDGET_NOTE: &str =
    "\n\n[Trimtok Budget]: Return concise findings with exact file paths and line ranges; never dump raw file contents.";

// `(?ix)` flags carry over verbatim; the one lookahead in SKIP_RE
// (`git\s+commit(?![^\n]*-m)`) is evaluated by `git_commit_without_m` below
// because the `regex` crate has no lookaround.
const WRAP_PATTERN: &str = r"(?ix)(\b(pytest|unittest|tox|nox|npm|npx|pnpm|yarn|bun|cargo|go|tsc|eslint|ruff|mypy|flake8|black|isort|dotnet|msbuild|make|cmake|docker|kubectl|pip|uv|poetry|conda|rg|grep|node|python|python3|py|mvn|gradle|gradlew|get-childitem|gci|select-string|sls)\b|\bgit\s+(diff|log|show|blame|grep|rev-list|ls-files|reflog|shortlog)\b)";

// SKIP_RE with the `git\s+commit(?![^\n]*-m)` alternative replaced by the
// never-matching `\b\B`; the git-commit case is checked separately.
const SKIP_PATTERN_BASE: &str = r"(?ix)((?:^|[;&|]\s*)(?:&\s*)?[\x22']?(?:[^\x22'\s]*[\\/])?trimtok(?:\.exe)?[\x22']?(?:\s|$)|(?:^|[;&|]\s*)(?:python3?|py)\s+-m\s+trimtok\b|agy_run_compressed(?:\.py)?(?:\s|[\x22']|$)|\bserve\b|--watch\b|\bwatch\b|tail\s+-f|get-content[^|]*-wait|-wait\b|start-process|read-host|\bpause\b|docker\s+run|\bssh\b|\bscp\b|start-job|\bnpm\s+(run\s+)?(start|dev)\b|npm\s+init\b|npm\s+login\b|\b\B|git\s+rebase\s+-i|git\s+add\s+-p|git\s+push\s+--force-with-lease\s*$|python3?[^\n]*\s-i\b|(?:^|[;&|]\s*)(?:python|python3|py)\s*$|\b(python|python3|py|node|npm|pnpm|git|cargo|go|dotnet)\s+(--version|-v|-V)\s*$|while\s*\(|for\s*\(\s*;\s*;\s*\))";

fn wrap_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(WRAP_PATTERN).expect("WRAP_RE"))
}

fn skip_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(SKIP_PATTERN_BASE).expect("SKIP_RE"))
}

fn git_commit_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)\bgit\s+commit\b").expect("git commit regex"))
}

fn git_commit_msg_flag_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r#"(?i)\s(?:-m|--message)(?:$|\s|=|"|')"#)
            .expect("git commit msg flag regex")
    })
}

/// `SKIP_RE.search(command)` including the negative lookahead: a `git commit`
/// only skips the wrap when the rest of that command segment has no standalone
/// `-m` / `--message` flag token.
fn skip_matches(command: &str) -> bool {
    if skip_re().is_match(command) {
        return true;
    }
    for m in git_commit_re().find_iter(command) {
        let rest = &command[m.end()..];
        let line_rest = match rest.find(|c| matches!(c, '\n' | ';' | '&' | '|')) {
            Some(idx) => &rest[..idx],
            None => rest,
        };
        if !git_commit_msg_flag_re().is_match(line_rest) {
            return true;
        }
    }
    false
}

/// Wrap value in PowerShell single quotes, doubling internal single quotes.
fn ps_quote(value: &str) -> String {
    format!("'{}'", value.replace('\'', "''"))
}

/// `shlex.quote` (POSIX shells; unused on Windows where the command is PowerShell).
#[cfg(not(windows))]
fn shlex_quote(s: &str) -> String {
    if s.is_empty() {
        return "''".to_string();
    }
    let safe = s.chars().all(|c| {
        c.is_ascii_alphanumeric()
            || matches!(c, '_' | '@' | '%' | '+' | '=' | ':' | ',' | '.' | '/' | '-')
    });
    if safe {
        return s.to_string();
    }
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}

/// `_strip(value)`: strip whitespace, then matching surrounding quotes.
fn strip_value(v: Option<&Value>) -> String {
    let text = py_strip(&py_str_or_empty(v));
    let chars: Vec<char> = text.chars().collect();
    if chars.len() >= 2
        && chars[0] == chars[chars.len() - 1]
        && (chars[0] == '"' || chars[0] == '\'')
    {
        let inner: String = chars[1..chars.len() - 1].iter().collect();
        return py_strip(&inner);
    }
    text
}

/// Python `json.dumps(s, ensure_ascii=False)` for one string.
fn py_json_string(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// Directory for ephemeral wrapped-command scripts.
fn script_dir() -> PathBuf {
    let base = match std::env::var("PLUGIN_DATA") {
        Ok(v) if !v.is_empty() => PathBuf::from(v),
        _ => temp_dir(),
    };
    let d = base.join("trimtok-agy-hooks");
    let _ = fs::create_dir_all(&d);
    d
}

/// Write the platform wrapper script that preserves the child exit code.
/// Python writes it with `Path.write_text` (text mode -> CRLF on Windows) and
/// `json.dumps` default separators, so the bytes match.
fn write_script(command: &str, session_id: &str, transcript_path: &str) -> PathBuf {
    let meta = format!(
        "{{\"sid\": {}, \"transcript\": {}, \"raw_cmd\": {}}}",
        py_json_string(session_id),
        py_json_string(transcript_path),
        py_json_string(command)
    );
    let stamp = format!("cmd_{}_{}", unix_millis(), std::process::id());
    #[cfg(windows)]
    let (body, name) = (
        format!(
            "# __tt_meta__ {}\n$ErrorActionPreference = 'Continue'\n$global:LASTEXITCODE = $null\n$__tt_ok = $true\n. {{\ntry {{\n{}\n}} finally {{\n$__tt_ok = $?\n}}\n}} | Out-Default\n$__tt_code = 0\nif (-not $__tt_ok) {{ $__tt_code = if ($LASTEXITCODE -ne $null -and $LASTEXITCODE -ne 0) {{ $LASTEXITCODE }} else {{ 1 }} }}\nelseif ($LASTEXITCODE -ne $null) {{ $__tt_code = $LASTEXITCODE }}\nexit $__tt_code\n",
            meta, command
        ),
        format!("{}.ps1", stamp),
    );
    #[cfg(not(windows))]
    let (body, name) = (
        format!("# __tt_meta__ {}\n{}\n", meta, command),
        format!("{}.sh", stamp),
    );
    let path = script_dir().join(name);
    #[cfg(windows)]
    let bytes = {
        let crlf = body.replace('\n', "\r\n");
        let mut out = Vec::with_capacity(3 + crlf.len());
        out.extend_from_slice(b"\xef\xbb\xbf");
        out.extend_from_slice(crlf.as_bytes());
        out
    };
    #[cfg(not(windows))]
    let bytes = body.into_bytes();
    let _ = fs::write(&path, &bytes);
    path
}

fn unix_millis() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

// ---------------------------------------------------------------------------
// Runner + interpreter resolution (the two decisions that replace
// sys.executable / __file__ from the Python script; see docs/RUST_DESIGN.md)
// ---------------------------------------------------------------------------

/// Python interpreter for the rewritten command line.
/// DECISION (a): the Python script used `sys.executable`. The binary has no
/// interpreter of its own, so: `TRIMTOK_PYTHON` when set and non-empty, else
/// `python` resolved to an absolute path on PATH, else the literal `python`.
pub(crate) fn resolve_python() -> String {
    if let Ok(p) = std::env::var("TRIMTOK_PYTHON") {
        if !p.trim().is_empty() {
            return p;
        }
    }
    if let Some(found) = which_on_path("python") {
        return found;
    }
    "python".to_string()
}

fn which_on_path(name: &str) -> Option<String> {
    let path_var = std::env::var_os("PATH")?;
    let exts: Vec<String> = {
        #[cfg(windows)]
        {
            let mut v: Vec<String> = std::env::var("PATHEXT")
                .unwrap_or_else(|_| ".COM;.EXE;.BAT;.CMD".to_string())
                .split(';')
                .filter(|s| !s.is_empty())
                .map(|s| s.to_lowercase())
                .collect();
            if v.is_empty() {
                v = vec![".exe".to_string(), ".bat".to_string(), ".cmd".to_string()];
            }
            v
        }
        #[cfg(not(windows))]
        {
            Vec::new()
        }
    };
    for dir in std::env::split_paths(&path_var) {
        if dir.as_os_str().is_empty() {
            continue;
        }
        #[cfg(windows)]
        {
            for ext in &exts {
                let cand = dir.join(format!("{}{}", name, ext));
                if cand.is_file() {
                    return Some(path_str(&cand));
                }
            }
        }
        #[cfg(not(windows))]
        {
            let cand = dir.join(name);
            if cand.is_file() {
                return Some(path_str(&cand));
            }
        }
    }
    None
}

/// `agy_run_compressed.py` for the rewritten command line.
/// DECISION (b): the Python script used `Path(__file__).resolve().parent /
/// "agy_run_compressed.py"`. The binary ships at `agy-plugin/bin/`, so the
/// runner is `exe_dir/../scripts/agy_run_compressed.py`, canonicalised to an
/// absolute path (the `\\?\` verbatim prefix stripped) when it exists; the
/// lexically normalised absolute path otherwise.
pub(crate) fn resolve_runner() -> String {
    let candidate = match std::env::current_exe() {
        Ok(exe) => exe
            .parent()
            .map(|bin| bin.join("..").join("scripts").join("agy_run_compressed.py"))
            .unwrap_or_else(|| PathBuf::from("agy_run_compressed.py")),
        Err(_) => PathBuf::from("agy_run_compressed.py"),
    };
    let abs = if candidate.is_absolute() {
        candidate.clone()
    } else {
        std::env::current_dir()
            .map(|cwd| cwd.join(&candidate))
            .unwrap_or(candidate.clone())
    };
    if candidate.exists() {
        if let Ok(canon) = fs::canonicalize(&abs) {
            let s = canon.to_string_lossy().into_owned();
            let s = s.strip_prefix(r"\\?\").unwrap_or(&s).to_string();
            return s.replace('/', "\\");
        }
    }
    normcase_free_abs(&path_str(&abs))
}

/// Lexical absolute path with `/` normalised to `\` on Windows (no case fold).
fn normcase_free_abs(p: &str) -> String {
    let abs = py_abspath(p);
    #[cfg(windows)]
    {
        abs.replace('/', "\\")
    }
    #[cfg(not(windows))]
    {
        abs
    }
}

// ---------------------------------------------------------------------------
// Handlers
// ---------------------------------------------------------------------------

fn handle_run_command(data: &Map<String, Value>, args: &Map<String, Value>) -> Value {
    let allow = json!({"decision": "allow"});
    if !env_bool("TRIMTOK_AGY_WRAP", true) {
        return allow;
    }
    let cmd_key = if args.contains_key("CommandLine") {
        "CommandLine"
    } else if args.contains_key("command") {
        "command"
    } else {
        ""
    };
    if cmd_key.is_empty() {
        return allow;
    }
    let command = strip_value(args.get(cmd_key));
    let mut cwd = strip_value(args.get("Cwd"));
    if cwd.is_empty() {
        match data.get("workspacePaths") {
            Some(Value::Array(paths)) if !paths.is_empty() => {
                cwd = strip_value(paths.first());
            }
            Some(Value::String(s)) => {
                cwd = strip_value(Some(&Value::String(s.clone())));
            }
            _ => {}
        }
    }
    if cwd.is_empty() || !Path::new(&cwd).is_dir() {
        cwd = std::env::current_dir()
            .map(|d| path_str(&d))
            .unwrap_or_default();
    }
    if command.is_empty()
        || char_len(&command) > MAX_CMD
        || skip_matches(&command)
        || !wrap_re().is_match(&command)
    {
        return allow;
    }

    let session_id = strip_value(data.get("conversationId"));
    let transcript_path = strip_value(data.get("transcriptPath"));
    let script = write_script(&command, &session_id, &transcript_path);
    let script_s = path_str(&script);
    let use_rust_run = env_bool("TRIMTOK_AGY_RUST_RUN", true);
    let self_exe = std::env::current_exe().ok();
    let rewritten = if use_rust_run && self_exe.is_some() {
        let exe_s = path_str(&self_exe.unwrap());
        #[cfg(windows)]
        {
            format!(
                "& {} run {} {}",
                ps_quote(&exe_s),
                ps_quote(&script_s),
                ps_quote(&cwd)
            )
        }
        #[cfg(not(windows))]
        {
            format!(
                "{} run {} {}",
                shlex_quote(&exe_s),
                shlex_quote(&script_s),
                shlex_quote(&cwd)
            )
        }
    } else {
        let python = resolve_python();
        let runner = resolve_runner();
        #[cfg(windows)]
        {
            format!(
                "& {} {} {} {}",
                ps_quote(&python),
                ps_quote(&runner),
                ps_quote(&script_s),
                ps_quote(&cwd)
            )
        }
        #[cfg(not(windows))]
        {
            format!(
                "{} {} {} {}",
                shlex_quote(&python),
                shlex_quote(&runner),
                shlex_quote(&script_s),
                shlex_quote(&cwd)
            )
        }
    };
    json!({"decision": "allow", "overwrite": {cmd_key: rewritten}})
}

/// Prompt-prefix config whose mid-session edit busts the KV cache.
fn is_prefix_config(path: &str) -> bool {
    if path.is_empty() {
        return false;
    }
    let norm = normcase_abspath(path);
    let groot = normcase(&path_str(&gemini_root()));
    let groot_join = |parts: &[&str]| -> String {
        let mut p = groot.clone();
        for part in parts {
            p = py_join(&p, part);
        }
        normcase(&p)
    };
    if norm == groot_join(&["GEMINI.md"]) {
        return true;
    }
    #[cfg(windows)]
    let sep = "\\";
    #[cfg(not(windows))]
    let sep = "/";
    if norm.starts_with(&format!("{}{}", groot_join(&["config"]), sep)) {
        return true;
    }
    if norm.starts_with(&format!("{}{}", groot_join(&["skills"]), sep)) {
        return true;
    }
    let base = py_basename(&norm).to_lowercase();
    if PREFIX_BASENAMES.contains(&base.as_str()) {
        return true;
    }
    let norm_fwd = norm.replace('\\', "/");
    if norm_fwd.contains("/.gemini/rules/")
        || norm_fwd.contains("/.agents/rules/")
        || norm_fwd.contains("/.agent/rules/")
    {
        return true;
    }
    for surf in SURFACE_DIRS {
        if norm == groot_join(&[surf, "mcp_config.json"]) {
            return true;
        }
    }
    false
}

fn handle_write_tool(data: &Map<String, Value>, name: &str, args: &Map<String, Value>) -> Value {
    let started = Instant::now();
    let raw_path = first_truthy_strip(
        args,
        &["Path", "AbsolutePath", "TargetFile", "FilePath", "path"],
    );
    let path = resolve_tool_path(&raw_path, data);
    let conv_id = payload_str(data, "conversationId");

    if !path.is_empty() && !conv_id.is_empty() {
        let norm_path = normcase_abspath(&path);
        let cpath = conv_state_path(&conv_id);
        let mut lock_path = cpath.clone().into_os_string();
        lock_path.push(".lock");
        let _lock = FileLock::acquire(Path::new(&lock_path));
        let mut state = parse_conv_state(&load_json_dict(&cpath));
        let mut changed = false;
        if let Some(Value::Object(seen)) = state.get_mut("seen_reads") {
            changed = invalidate_file_reads(seen, &norm_path);
        }
        let searches_empty = state
            .get("seen_searches")
            .and_then(|v| v.as_object())
            .map(|m| m.is_empty())
            .unwrap_or(true);
        if !searches_empty {
            state.insert("seen_searches".into(), json!({}));
            changed = true;
        }
        if changed {
            save_conv_state(&cpath, &state);
        }
    }

    if let Some(blocked) = check_write_args(name, args) {
        let reason = blocked
            .get("message")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or("[trimtok guard] Blocked persisted Trimtok stub write.")
            .to_string();
        return json!({"decision": "deny", "reason": reason});
    }

    if env_bool("TRIMTOK_AGY_CACHE_GUARD", true) && is_prefix_config(&path) {
        let prefix_ctx_min = env_int("TRIMTOK_AGY_PREFIX_GUARD_CTX", 80_000, 1);
        let transcript_path = payload_str(data, "transcriptPath");
        let (ctx_tokens, _, _) = read_latest_context_tokens(&transcript_path, &conv_id);
        if ctx_tokens >= prefix_ctx_min {
            let k_tok = ctx_tokens / 1000;
            let base = py_basename(&path);
            log_agy_event(&AgyEvent {
                hook: "write_file",
                cmd: "prefix_guard",
                gate: "ask",
                before: 0,
                after: 0,
                ms: started.elapsed().as_secs_f64() * 1000.0,
                kind: Some("prefix_cache_guard"),
                shape: "meta",
                reason: Some(&format!("ctx_{}k_{}", k_tok, base)),
            });
            return json!({
                "decision": "ask",
                "reason": format!(
                    "[trimtok cache guard] Editing prompt-prefix config ({}) mid-thread at ~{}k context invalidates the prompt cache (~{}k-token cold rebuild). Approve if intentional, or make this edit in a fresh chat.",
                    base, k_tok, k_tok
                ),
            });
        }
    }

    json!({"decision": "allow"})
}

fn handle_search_tool(data: &Map<String, Value>, name: &str, args: &Map<String, Value>) -> Value {
    let allow = json!({"decision": "allow"});
    if !env_bool("TRIMTOK_AGY_DEDUPE", true) {
        return allow;
    }
    let mut conv_id = payload_str(data, "conversationId");
    if conv_id.is_empty() {
        conv_id = "__default__".to_string();
    }
    let step_idx_raw = data.get("stepIdx");

    let started = Instant::now();
    let dup_window = env_int("TRIMTOK_AGY_DUP_WINDOW", 15, 1);
    let search_key = format!(
        "{}|{}|{}|{}",
        name,
        first_truthy_strip(args, &["SearchPath", "SearchDirectory", "path"]),
        first_truthy_strip(args, &["Query", "Pattern", "query"]),
        first_truthy_strip(args, &["Includes", "Extensions"]),
    );
    let cpath = conv_state_path(&conv_id);
    let mut dup_denied = false;

    {
        let mut lock_path = cpath.clone().into_os_string();
        lock_path.push(".lock");
        let _lock = FileLock::acquire(Path::new(&lock_path));
        let mut state = parse_conv_state(&load_json_dict(&cpath));
        let step_idx = resolve_step_index(&mut state, step_idx_raw);
        let mut seen_s: Map<String, Value> = state
            .get("seen_searches")
            .and_then(|v| v.as_object())
            .cloned()
            .unwrap_or_default();
        let prev_s = seen_s.get(&search_key).cloned();
        let mut handled = false;
        if let Some(Value::Object(mut prev)) = prev_s {
            let prev_step = match prev.get("step") {
                None => -999,
                Some(v) => py_int_value(Some(v)),
            };
            let warned = prev.get("warned").map(py_truthy).unwrap_or(false);
            if (0..=dup_window).contains(&(step_idx - prev_step)) && !warned {
                prev.insert("warned".into(), json!(true));
                seen_s.insert(search_key.clone(), Value::Object(prev));
                dup_denied = true;
                handled = true;
            }
        }
        if !handled {
            seen_s.insert(
                search_key.clone(),
                json!({"step": step_idx, "warned": false}),
            );
            if seen_s.len() > MAX_TRACKED_SEARCHES {
                let mut keys: Vec<String> = seen_s.keys().cloned().collect();
                keys.sort_by_key(|k| match seen_s.get(k) {
                    Some(Value::Object(m)) => {
                        m.get("step").map(|v| py_int_value(Some(v))).unwrap_or(0)
                    }
                    _ => 0,
                });
                let drop_n = keys.len() - MAX_TRACKED_SEARCHES;
                for old_k in keys.iter().take(drop_n) {
                    seen_s.remove(old_k);
                }
            }
        }
        state.insert("seen_searches".into(), Value::Object(seen_s));
        save_conv_state(&cpath, &state);
    }

    if dup_denied {
        let reason = format!(
            "[trimtok search dedupe] Identical {} query was just run recently and its results are already in active context. Narrow the query/path, reuse prior results, or retry once if files changed.",
            name
        );
        log_agy_event(&AgyEvent {
            hook: "tool",
            cmd: name,
            gate: "ok",
            before: 2000,
            after: char_len(&reason) as i64,
            ms: started.elapsed().as_secs_f64() * 1000.0,
            kind: Some("search_dedupe"),
            shape: "dedupe",
            reason: None,
        });
        return json!({"decision": "deny", "reason": reason});
    }
    allow
}

/// `handle_pre_tool_use(data)`.
pub fn handle(data: &Map<String, Value>) -> Value {
    let allow = json!({"decision": "allow"});
    if is_disabled(None) {
        return allow;
    }
    let call = match data.get("toolCall") {
        Some(v) if py_truthy(v) => v,
        _ => return allow,
    };
    let Some(call_obj) = call.as_object() else {
        return allow;
    };
    let name = payload_str(call_obj, "name");
    let args_val = match call_obj.get("args") {
        Some(v) if py_truthy(v) => v.clone(),
        _ => json!({}),
    };
    let Some(args) = args_val.as_object() else {
        return allow;
    };

    if name == "run_command" {
        return handle_run_command(data, args);
    }
    if WRITE_TOOLS.contains(&name.as_str()) {
        return handle_write_tool(data, &name, args);
    }
    if name == "grep_search" || name == "find_by_name" {
        return handle_search_tool(data, &name, args);
    }
    if name == "read_board" {
        let limit_none = args.get("limit").map(|v| v.is_null()).unwrap_or(true);
        let seqs_none = args.get("seqs").map(|v| v.is_null()).unwrap_or(true);
        if limit_none && seqs_none {
            let limit = env_int("TRIMTOK_AGY_BOARD_LIMIT", 25, 1);
            return json!({"decision": "allow", "overwrite": {"limit": limit}});
        }
        return allow;
    }
    if name == "invoke_subagent" && env_bool("TRIMTOK_AGY_SUBAGENT_HINT", true) {
        let prompt = py_str_or_empty(args.get("Prompt"));
        if !prompt.is_empty() && !prompt.contains(SUBAGENT_BUDGET_TAG) {
            return json!({
                "decision": "allow",
                "overwrite": {"Prompt": format!("{}{}", prompt, SUBAGENT_BUDGET_NOTE)},
            });
        }
        return allow;
    }
    allow
}
