//! Native fast-path runner for wrapped Antigravity commands (`trimtok-hook run`).
//!
//! Runs the wrapped command once with `CI=1` default and ANSI/CR cleanup.
//! Small outputs (< `TRIMTOK_AGY_MIN_CHARS` chars and <= `TRIMTOK_AGY_MAX_BYTES`
//! UTF-8 bytes) print directly and log telemetry without spawning Python.
//! Larger outputs pipe captured bytes to `agy_run_compressed.py --compress-stdin`
//! so the command never executes twice and CCR + <=8.8 KB cap stay authoritative.

use crate::common::{char_len, env_bool, env_int, log_agy_event, py_strip, AgyEvent};
use crate::pre_tool_use::{resolve_python, resolve_runner};
use regex::Regex;
use serde_json::Value;
use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::time::Instant;

const DEFAULT_MIN_CHARS: i64 = 8192;
const DEFAULT_MAX_BYTES: i64 = 8800;
const DEFAULT_COMPRESS_TIMEOUT_MS: i64 = 1500;
const DEFAULT_STREAM_AFTER_MS: i64 = 2000;
const DEFAULT_STREAM_MAX_BYTES: i64 = 6400;

const PRELUDE_CMDS: &[&str] = &[
    "cd",
    "sl",
    "set-location",
    "pushd",
    "push-location",
    "popd",
    "pop-location",
    "chcp",
    "clear",
    "cls",
    "clear-host",
];

fn ansi_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
            .expect("ANSI_RE")
    })
}

fn line_erase_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\x1b\[(?:2K|0?K)").expect("LINE_ERASE_RE"))
}

fn leading_clear_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"^(?:\x1b\[(?:[0-9;]*m|[01]?G|\?[0-9;]*[hl]))*(?:\x1b\[0?K)+")
            .expect("LEADING_CLEAR_RE")
    })
}

fn shell_meta_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[\r\n|;&><$`(){}*?]").expect("SHELL_META_RE"))
}

fn var_assign_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\$[A-Za-z0-9_:]+\s*=").expect("VAR_ASSIGN_RE"))
}

/// Strip ANSI CSI/OSC sequences and collapse `\x1b[2K`/`\r` progress frames.
pub fn normalize_terminal_output(raw: &str) -> String {
    if raw.is_empty() || (!raw.contains('\x1b') && !raw.contains('\r')) {
        return raw.to_string();
    }
    let normalized = raw.replace("\r\n", "\n");
    let mut out: Vec<String> = Vec::new();
    for raw_line in normalized.split('\n') {
        if raw_line.is_empty() {
            out.push(String::new());
            continue;
        }
        let had_erase = line_erase_re().is_match(raw_line);
        let working = match raw_line.rfind("\x1b[2K") {
            Some(idx) => &raw_line[idx + 4..],
            None => raw_line,
        };
        if !working.contains('\r') && !had_erase {
            out.push(ansi_re().replace_all(working, "").into_owned());
            continue;
        }
        let mut frame = String::new();
        for (idx, seg) in working.split('\r').enumerate() {
            if idx > 0 && leading_clear_re().is_match(seg) {
                let stripped = leading_clear_re().replace(seg, "");
                frame = ansi_re().replace_all(&stripped, "").into_owned();
                continue;
            }
            let clean = ansi_re().replace_all(seg, "");
            if !clean.is_empty() {
                frame = clean.into_owned();
            }
        }
        if had_erase && frame.is_empty() {
            continue;
        }
        out.push(frame);
    }
    out.join("\n")
}

/// Parse the `# __tt_meta__ {...}` header line and return `raw_cmd`.
fn parse_raw_cmd(script_text: &str) -> String {
    let first = script_text.lines().next().unwrap_or("");
    let Some(rest) = first.strip_prefix("# __tt_meta__ ") else {
        return String::new();
    };
    serde_json::from_str::<Value>(rest)
        .ok()
        .and_then(|v| v.get("raw_cmd").and_then(|x| x.as_str()).map(|s| s.to_string()))
        .unwrap_or_default()
}

/// Split a command on top-level `;`, `\n`, or `&&` outside quotes.
fn split_top_level_segments(command: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut buf = String::new();
    let chars: Vec<char> = command.chars().collect();
    let mut quote: Option<char> = None;
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        if let Some(q) = quote {
            buf.push(ch);
            if ch == q && (i == 0 || chars[i - 1] != '`') {
                quote = None;
            }
            i += 1;
            continue;
        }
        if ch == '"' || ch == '\'' {
            quote = Some(ch);
            buf.push(ch);
            i += 1;
            continue;
        }
        if ch == ';' || ch == '\n' {
            out.push(std::mem::take(&mut buf));
            i += 1;
            continue;
        }
        if ch == '&' && i + 1 < chars.len() && chars[i + 1] == '&' {
            out.push(std::mem::take(&mut buf));
            i += 2;
            continue;
        }
        buf.push(ch);
        i += 1;
    }
    if !buf.is_empty() {
        out.push(buf);
    }
    out
}

/// Extract the primary command stem, skipping setup and directory preludes.
fn command_name(script_text: &str, raw_cmd: &str) -> String {
    let source = if !raw_cmd.trim().is_empty() {
        raw_cmd.trim()
    } else {
        script_text
    };
    let mut candidates = Vec::new();
    for seg in split_top_level_segments(source) {
        let mut s = seg.trim();
        if s.is_empty()
            || s.starts_with('#')
            || s.starts_with("$ErrorActionPreference")
            || s.starts_with("$__tt_code")
            || s.starts_with("if ($LASTEXITCODE")
            || s.starts_with("elseif (-not $?)")
            || s.starts_with("exit $__tt_code")
            || var_assign_re().is_match(s)
        {
            continue;
        }
        if let Some(after) = s.strip_prefix("& ") {
            s = after.trim();
        }
        let Some(tok) = s.split_whitespace().next() else {
            continue;
        };
        let tok = tok.trim_matches(|c| c == '"' || c == '\'');
        let stem = Path::new(tok)
            .file_stem()
            .and_then(|x| x.to_str())
            .unwrap_or("")
            .to_string();
        if stem.is_empty() || !stem.chars().any(|c| c.is_ascii_alphabetic()) {
            continue;
        }
        if !PRELUDE_CMDS.contains(&stem.to_ascii_lowercase().as_str()) {
            return stem;
        }
        candidates.push(stem);
    }
    candidates
        .pop()
        .unwrap_or_else(|| "powershell".to_string())
}

/// Resolve a simple executable name on PATH, skipping `.ps1` scripts.
fn resolve_exe(name: &str) -> Option<PathBuf> {
    let p = Path::new(name);
    let stem = p.file_stem().and_then(|x| x.to_str()).unwrap_or("");
    let lower = name.to_ascii_lowercase();
    if stem.contains('-')
        && !lower.ends_with(".exe")
        && !lower.ends_with(".cmd")
        && !lower.ends_with(".bat")
    {
        return None;
    }
    if p.is_absolute() && p.is_file() && !lower.ends_with(".ps1") {
        return Some(p.to_path_buf());
    }
    let path_var = std::env::var_os("PATH")?;
    #[cfg(windows)]
    let exts: Vec<String> = std::env::var("PATHEXT")
        .unwrap_or_else(|_| ".COM;.EXE;.BAT;.CMD".to_string())
        .split(';')
        .filter(|s| !s.is_empty())
        .map(|s| s.to_ascii_lowercase())
        .collect();
    for dir in std::env::split_paths(&path_var) {
        let cand = dir.join(name);
        if cand.is_file() {
            let cl = cand.to_string_lossy().to_ascii_lowercase();
            if !cl.ends_with(".ps1") {
                return Some(cand);
            }
        }
        #[cfg(windows)]
        if p.extension().is_none() {
            for ext in &exts {
                if ext == ".ps1" {
                    continue;
                }
                let cand_ext = dir.join(format!("{}{}", name, ext));
                if cand_ext.is_file() {
                    return Some(cand_ext);
                }
            }
        }
    }
    None
}

/// Tokenize a simple quote-delimited command line without shell expansion.
fn try_native_argv(raw_cmd: &str) -> Option<Vec<String>> {
    let cmd = raw_cmd.trim();
    // Fall back to PowerShell/sh for escaped quotes or backticks so inline strings keep exact quoting.
    if cmd.is_empty()
        || shell_meta_re().is_match(cmd)
        || cmd.contains('`')
        || cmd.contains("\\\"")
        || cmd.contains("\\'")
    {
        return None;
    }
    let mut tokens = Vec::new();
    let mut cur = String::new();
    let mut quote: Option<char> = None;
    for ch in cmd.chars() {
        if let Some(q) = quote {
            if ch == q {
                quote = None;
            } else {
                cur.push(ch);
            }
            continue;
        }
        if ch == '"' || ch == '\'' {
            quote = Some(ch);
        } else if ch.is_whitespace() {
            if !cur.is_empty() {
                tokens.push(std::mem::take(&mut cur));
            }
        } else {
            cur.push(ch);
        }
    }
    if quote.is_some() {
        return None;
    }
    if !cur.is_empty() {
        tokens.push(cur);
    }
    if tokens.is_empty() {
        return None;
    }
    let resolved = resolve_exe(&tokens[0])?;
    tokens[0] = resolved.to_string_lossy().into_owned();
    Some(tokens)
}

/// Build the child command, preferring direct native CLI execution over nested PowerShell.
fn build_command(script: &Path, raw_cmd: &str, cwd: Option<&str>) -> Command {
    let mut cmd = if let Some(argv) = try_native_argv(raw_cmd) {
        let mut c = Command::new(&argv[0]);
        c.args(&argv[1..]);
        c
    } else if cfg!(windows) {
        let mut c = Command::new("powershell");
        c.args([
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
        ])
        .arg(script);
        c
    } else {
        let mut c = Command::new("sh");
        c.arg(script);
        c
    };
    if let Some(dir) = cwd {
        if !dir.trim().is_empty() {
            cmd.current_dir(dir);
        }
    }
    if !env_bool("TRIMTOK_AGY_NO_CI", false) && std::env::var_os("CI").is_none() {
        cmd.env("CI", "1");
    }
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    cmd
}

/// Write output bytes to stdout, ensuring a trailing newline when non-empty.
fn write_stdout_line(text: &str) {
    let mut out = io::stdout().lock();
    let _ = out.write_all(text.as_bytes());
    if !text.is_empty() && !text.ends_with('\n') {
        let _ = out.write_all(b"\n");
    }
    let _ = out.flush();
}

/// Delegate oversized already-captured output to `agy_run_compressed.py --compress-stdin`
/// with a hard fail-open deadline so stalled Python imports never block the tool call.
fn delegate_compress_stdin(
    script: &Path,
    exit_code: i32,
    raw_combined: &str,
) -> Option<String> {
    use std::io::Read;
    use std::thread;
    use std::time::Duration;

    let timeout_ms = env_int("TRIMTOK_AGY_COMPRESS_TIMEOUT_MS", DEFAULT_COMPRESS_TIMEOUT_MS, 50) as u64;
    let deadline = Instant::now() + Duration::from_millis(timeout_ms);
    let python = resolve_python();
    let runner = resolve_runner();
    let mut child = Command::new(python)
        .arg(runner)
        .arg("--compress-stdin")
        .arg(script)
        .arg(exit_code.to_string())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let stdin_writer = child.stdin.take().map(|mut stdin| {
        let buf = raw_combined.as_bytes().to_vec();
        thread::spawn(move || {
            let _ = stdin.write_all(&buf);
        })
    });
    let stdout_reader = child.stdout.take().map(|mut stdout| {
        thread::spawn(move || {
            let mut out = Vec::new();
            let _ = stdout.read_to_end(&mut out);
            out
        })
    });
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
                thread::sleep(Duration::from_millis(10));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
    };
    if let Some(h) = stdin_writer {
        let _ = h.join();
    }
    let out_bytes = stdout_reader
        .and_then(|h| h.join().ok())
        .unwrap_or_default();
    if !status.success() {
        return None;
    }
    Some(String::from_utf8_lossy(&out_bytes).into_owned())
}

/// Remove ephemeral `cmd_*.ps1`/`.sh` scripts written by `pre-tool-use`.
fn cleanup_script(script: &Path) {
    let is_hook_dir = script
        .parent()
        .and_then(|p| p.file_name())
        .and_then(|n| n.to_str())
        == Some("trimtok-agy-hooks");
    let is_cmd_file = script
        .file_name()
        .and_then(|n| n.to_str())
        .map(|n| n.starts_with("cmd_"))
        .unwrap_or(false);
    if is_hook_dir && is_cmd_file {
        let _ = fs::remove_file(script);
    }
}

/// Spawn a reader thread forwarding child pipe chunks into a shared channel.
fn spawn_pipe_reader<R: std::io::Read + Send + 'static>(
    mut reader: R,
    tx: std::sync::mpsc::Sender<Vec<u8>>,
) -> std::thread::JoinHandle<()> {
    std::thread::spawn(move || {
        let mut buf = [0u8; 4096];
        loop {
            match reader.read(&mut buf) {
                Ok(0) | Err(_) => break,
                Ok(n) => {
                    if tx.send(buf[..n].to_vec()).is_err() {
                        break;
                    }
                }
            }
        }
    })
}

/// Flush complete normalized lines up to `max_bytes`, keeping any partial tail buffered.
fn flush_stream_lines(
    pending: &mut Vec<u8>,
    streamed_bytes: &mut usize,
    max_bytes: usize,
    capped: &mut bool,
    flush_eof: bool,
) {
    if *capped {
        pending.clear();
        return;
    }
    let mut out = io::stdout().lock();
    loop {
        let split_at = if let Some(pos) = pending.iter().position(|&b| b == b'\n') {
            Some(pos + 1)
        } else if flush_eof && !pending.is_empty() {
            Some(pending.len())
        } else {
            None
        };
        let Some(end) = split_at else {
            break;
        };
        let chunk: Vec<u8> = pending.drain(..end).collect();
        let line_raw = String::from_utf8_lossy(&chunk);
        let mut norm = normalize_terminal_output(&line_raw);
        if flush_eof && !norm.is_empty() && !norm.ends_with('\n') {
            norm.push('\n');
        }
        if max_bytes > 0 && *streamed_bytes + norm.len() > max_bytes {
            let notice = format!(
                "[tt:stream_cap {}B live; buffering remaining output until exit]\n",
                *streamed_bytes
            );
            let _ = out.write_all(notice.as_bytes());
            let _ = out.flush();
            *capped = true;
            pending.clear();
            break;
        }
        if !norm.is_empty() {
            let _ = out.write_all(norm.as_bytes());
            let _ = out.flush();
            *streamed_bytes += norm.len();
        }
    }
}

/// Run child while capturing all raw bytes and switching to live streaming after `stream_after_ms`.
fn run_child_with_streaming(
    mut cmd: Command,
    stream_after_ms: u64,
    stream_max_bytes: usize,
) -> io::Result<(i32, Vec<u8>, bool, bool)> {
    use std::sync::mpsc;
    use std::time::Duration;

    let mut child = cmd.spawn()?;
    let (tx, rx) = mpsc::channel::<Vec<u8>>();
    let r_out = child.stdout.take().map(|s| spawn_pipe_reader(s, tx.clone()));
    let r_err = child.stderr.take().map(|s| spawn_pipe_reader(s, tx.clone()));
    drop(tx);

    let start = Instant::now();
    let mut raw_bytes: Vec<u8> = Vec::new();
    let mut pending: Vec<u8> = Vec::new();
    let mut streaming = false;
    let mut stream_capped = false;
    let mut streamed_bytes: usize = 0;

    let mut exit_code: Option<i32> = None;
    loop {
        match rx.recv_timeout(Duration::from_millis(50)) {
            Ok(chunk) => {
                raw_bytes.extend_from_slice(&chunk);
                if streaming && !stream_capped {
                    pending.extend_from_slice(&chunk);
                    flush_stream_lines(&mut pending, &mut streamed_bytes, stream_max_bytes, &mut stream_capped, false);
                }
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {}
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                if exit_code.is_none() {
                    exit_code = Some(child.wait()?.code().unwrap_or(1));
                }
                break;
            }
        }
        if exit_code.is_none() {
            if let Ok(Some(st)) = child.try_wait() {
                exit_code = Some(st.code().unwrap_or(1));
            }
        }
        if !streaming
            && exit_code.is_none()
            && stream_after_ms > 0
            && start.elapsed() >= Duration::from_millis(stream_after_ms)
        {
            streaming = true;
            pending.extend_from_slice(&raw_bytes);
            flush_stream_lines(&mut pending, &mut streamed_bytes, stream_max_bytes, &mut stream_capped, false);
        }
    }

    if let Some(h) = r_out {
        let _ = h.join();
    }
    if let Some(h) = r_err {
        let _ = h.join();
    }
    if streaming && !stream_capped && !pending.is_empty() {
        flush_stream_lines(&mut pending, &mut streamed_bytes, stream_max_bytes, &mut stream_capped, true);
    }
    Ok((exit_code.unwrap_or(1), raw_bytes, streaming, stream_capped))
}

/// Execute `trimtok-hook run <script> [cwd]` and return the child process exit code.
pub fn main_run(args: &[String]) -> i32 {
    let Some(script_arg) = args.first() else {
        eprintln!("usage: trimtok-hook run <script> [cwd]");
        return 2;
    };
    let script = PathBuf::from(script_arg);
    let cwd = args.get(1).map(|s| s.as_str());
    let script_text = match fs::read_to_string(&script) {
        Ok(t) => t,
        Err(err) => {
            eprintln!("trimtok: cannot read wrapper script: {}", err);
            return 1;
        }
    };
    let raw_cmd = parse_raw_cmd(&script_text);
    let stream_after_ms = env_int("TRIMTOK_AGY_STREAM_AFTER_MS", DEFAULT_STREAM_AFTER_MS, 0) as u64;
    let stream_max_bytes = env_int("TRIMTOK_AGY_STREAM_MAX_BYTES", DEFAULT_STREAM_MAX_BYTES, 0) as usize;
    let (exit_code, raw_bytes, streamed, stream_capped) =
        match run_child_with_streaming(build_command(&script, &raw_cmd, cwd), stream_after_ms, stream_max_bytes) {
            Ok(v) => v,
            Err(err) => {
                cleanup_script(&script);
                eprintln!("trimtok: cannot start command: {}", err);
                return 1;
            }
        };
    let raw_combined = String::from_utf8_lossy(&raw_bytes).into_owned();
    let started = Instant::now();
    if streamed && !stream_capped {
        let cmd_name = command_name(&script_text, &raw_cmd);
        let before_chars = char_len(&raw_combined) as i64;
        log_agy_event(&AgyEvent {
            hook: "terminal",
            cmd: &cmd_name,
            gate: "passthrough_stream",
            before: before_chars,
            after: before_chars,
            ms: started.elapsed().as_secs_f64() * 1000.0,
            kind: None,
            shape: "mixed",
            reason: Some("stream_live"),
        });
        cleanup_script(&script);
        return exit_code;
    }
    let normalized = normalize_terminal_output(&raw_combined);
    let min_chars = env_int("TRIMTOK_AGY_MIN_CHARS", DEFAULT_MIN_CHARS, 0) as usize;
    let max_bytes = env_int("TRIMTOK_AGY_MAX_BYTES", DEFAULT_MAX_BYTES, 0) as usize;
    let exceeds_cap = max_bytes > 0 && normalized.len() > max_bytes;

    if !stream_capped && char_len(&normalized) < min_chars && !exceeds_cap {
        let ms = started.elapsed().as_secs_f64() * 1000.0;
        let cmd_name = command_name(&script_text, &raw_cmd);
        let before_chars = char_len(&raw_combined.replace("\r\n", "\n")) as i64;
        let after_chars = char_len(&normalized) as i64;
        let (gate, reason) = if after_chars < before_chars {
            ("ok", Some("ansi_strip"))
        } else {
            ("passthrough_small", Some("below_min_chars"))
        };
        write_stdout_line(&normalized);
        log_agy_event(&AgyEvent {
            hook: "terminal",
            cmd: &cmd_name,
            gate,
            before: before_chars,
            after: after_chars,
            ms,
            kind: None,
            shape: "mixed",
            reason,
        });
        cleanup_script(&script);
        return exit_code;
    }

    let final_out = delegate_compress_stdin(&script, exit_code, &raw_combined)
        .unwrap_or_else(|| normalized);
    cleanup_script(&script);
    write_stdout_line(&py_strip(&final_out));
    exit_code
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_ansi_and_progress_frames() {
        let raw = "\x1b[32mok\x1b[0m\nload 10%\rload 100%\n\x1b[2Ktemp\x1b[2K\nไทย\r\ndone";
        assert_eq!(normalize_terminal_output(raw), "ok\nload 100%\nไทย\ndone");
    }

    #[test]
    fn extracts_command_name_past_prelude() {
        let raw = "Set-Location C:\\repo; pytest -q";
        assert_eq!(command_name("", raw), "pytest");
    }

    #[test]
    fn rejects_shell_metacharacters_from_native_argv() {
        assert!(try_native_argv("pytest -q | Select-Object -First 5").is_none());
        assert!(try_native_argv(r#"python -c "print(\"hi\")""#).is_none());
        assert!(try_native_argv("python -c \"print(`$x)\"").is_none());
    }
}
