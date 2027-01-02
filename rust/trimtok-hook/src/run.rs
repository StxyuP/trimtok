//! Native fast-path runner for wrapped Antigravity commands (`trimtok-hook run`).
//!
//! Runs the wrapped command once with `CI=1` default and ANSI/CR cleanup.
//! Small outputs (< `TRIMTOK_AGY_MIN_CHARS` chars and <= `TRIMTOK_AGY_MAX_BYTES`
//! UTF-8 bytes) print directly and log telemetry without spawning Python.
//! Larger outputs pipe captured bytes to `agy_run_compressed.py --compress-stdin`
//! so the command never executes twice and CCR + <=8.8 KB cap stay authoritative.

use crate::ccr;
use crate::common::{char_len, env_bool, env_int, log_agy_event, py_splitlines, py_strip, AgyEvent};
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
const DEFAULT_TIER0_MIN_CHARS: i64 = 3072;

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

/// Strictly-exact lossless Tier-0 adjacent-repeat fold.
/// Skips diffs (`diff --git` / `@@ `), JSON (`{`/`[` leading char), and `TRIMTOK_KEEP:` lines.
/// Collapses only exact adjacent duplicate lines (trimmed match, run >= 3, trimmed key len >= 12)
/// into `<line>\n[repeated {run-1}x]`, emitting only when `after.len() + 40 <= before.len()`.
pub fn tier0_exact_repeat_fold(text: &str) -> Option<String> {
    let trimmed_start = text.trim_start();
    if trimmed_start.starts_with('{') || trimmed_start.starts_with('[') {
        return None;
    }
    if text.contains("diff --git") || text.lines().any(|l| l.starts_with("@@ ")) {
        return None;
    }
    let lines: Vec<&str> = text.split('\n').collect();
    let mut out: Vec<String> = Vec::with_capacity(lines.len());
    let mut i = 0;
    while i < lines.len() {
        let line = lines[i];
        let key = line.trim();
        if line.contains("TRIMTOK_KEEP:") || key.chars().count() < 12 {
            out.push(line.to_string());
            i += 1;
            continue;
        }
        let mut j = i + 1;
        while j < lines.len()
            && !lines[j].contains("TRIMTOK_KEEP:")
            && lines[j].trim() == key
        {
            j += 1;
        }
        let run = j - i;
        if run >= 3 {
            out.push(line.to_string());
            out.push(format!("[repeated {}x]", run - 1));
            i = j;
        } else {
            out.push(line.to_string());
            i += 1;
        }
    }
    let folded = out.join("\n");
    if folded.len() + 40 <= text.len() {
        Some(folded)
    } else {
        None
    }
}

/// Parse the `# __tt_meta__ {...}` header line and return `raw_cmd`.
fn parse_raw_cmd(script_text: &str) -> String {
    let first = script_text
        .lines()
        .next()
        .unwrap_or("")
        .trim_start_matches('\u{feff}');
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
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::{mpsc, Arc};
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
    let cancel = Arc::new(AtomicBool::new(false));
    let stdin_writer = child.stdin.take().map(|mut stdin| {
        let buf = raw_combined.as_bytes().to_vec();
        let cancel_w = Arc::clone(&cancel);
        thread::spawn(move || {
            for chunk in buf.chunks(8192) {
                if cancel_w.load(Ordering::Relaxed) {
                    break;
                }
                if stdin.write_all(chunk).is_err() {
                    break;
                }
            }
        })
    });
    let (out_tx, out_rx) = mpsc::sync_channel::<Vec<u8>>(1);
    let stdout_reader = child.stdout.take().map(|mut stdout| {
        let cancel_r = Arc::clone(&cancel);
        thread::spawn(move || {
            let mut out = Vec::new();
            let mut tmp = [0u8; 8192];
            loop {
                if cancel_r.load(Ordering::Relaxed) {
                    break;
                }
                match stdout.read(&mut tmp) {
                    Ok(0) | Err(_) => break,
                    Ok(n) => out.extend_from_slice(&tmp[..n]),
                }
            }
            let _ = out_tx.send(out);
        })
    });
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) => {
                if Instant::now() >= deadline {
                    cancel.store(true, Ordering::Relaxed);
                    let _ = child.kill();
                    let _ = child.wait();
                    if let Some(h) = stdin_writer {
                        let _ = h.join();
                    }
                    let _ = out_rx.recv_timeout(Duration::from_millis(200));
                    return None;
                }
                thread::sleep(Duration::from_millis(10));
            }
            Err(_) => {
                cancel.store(true, Ordering::Relaxed);
                let _ = child.kill();
                let _ = child.wait();
                if let Some(h) = stdin_writer {
                    let _ = h.join();
                }
                let _ = out_rx.recv_timeout(Duration::from_millis(200));
                return None;
            }
        }
    };
    if let Some(h) = stdin_writer {
        let _ = h.join();
    }
    let out_bytes = stdout_reader
        .and_then(|h| {
            let res = out_rx.recv_timeout(Duration::from_millis(500)).ok();
            if res.is_some() {
                let _ = h.join();
            }
            res
        })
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

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum StreamKind {
    Stdout,
    Stderr,
}

struct StreamResult {
    exit_code: i32,
    raw_out: Vec<u8>,
    raw_err: Vec<u8>,
    flushed_out_raw: usize,
    flushed_err_raw: usize,
    streamed: bool,
    stream_capped: bool,
}

/// Decode stdout and stderr separately and join without mashing incomplete lines.
fn combine_streams(out_bytes: &[u8], err_bytes: &[u8]) -> String {
    let out_s = String::from_utf8_lossy(out_bytes);
    let err_s = String::from_utf8_lossy(err_bytes);
    if out_s.is_empty() {
        return err_s.into_owned();
    }
    if err_s.is_empty() {
        return out_s.into_owned();
    }
    let mut combined = String::with_capacity(out_s.len() + err_s.len() + 1);
    combined.push_str(&out_s);
    if !combined.ends_with('\n') {
        combined.push('\n');
    }
    combined.push_str(&err_s);
    combined
}

/// Spawn a reader thread forwarding tagged child pipe chunks into a shared channel.
fn spawn_pipe_reader<R: std::io::Read + Send + 'static>(
    mut reader: R,
    kind: StreamKind,
    tx: std::sync::mpsc::Sender<(StreamKind, Vec<u8>)>,
) -> std::thread::JoinHandle<()> {
    std::thread::spawn(move || {
        let mut buf = [0u8; 4096];
        loop {
            match reader.read(&mut buf) {
                Ok(0) | Err(_) => break,
                Ok(n) => {
                    if tx.send((kind, buf[..n].to_vec())).is_err() {
                        break;
                    }
                }
            }
        }
    })
}

/// Flush complete normalized `\n`-terminated lines for one stream up to `max_bytes`,
/// writing emitted bytes to `sink` and tracking exact raw bytes consumed.
fn flush_stream_lines_to<W: Write>(
    pending: &mut Vec<u8>,
    flushed_raw: &mut usize,
    streamed_bytes: &mut usize,
    max_bytes: usize,
    capped: &mut bool,
    flush_eof: bool,
    sink: &mut W,
) {
    if *capped {
        pending.clear();
        return;
    }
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
        let chunk = &pending[..end];
        let line_raw = String::from_utf8_lossy(chunk);
        let mut norm = normalize_terminal_output(&line_raw);
        if flush_eof && !norm.is_empty() && !norm.ends_with('\n') {
            norm.push('\n');
        }
        if max_bytes > 0 && *streamed_bytes + norm.len() > max_bytes {
            let notice = format!(
                "[tt:stream_cap {}B live; buffering remaining output until exit]\n",
                *streamed_bytes
            );
            let _ = sink.write_all(notice.as_bytes());
            let _ = sink.flush();
            *capped = true;
            pending.clear();
            break;
        }
        pending.drain(..end);
        *flushed_raw += end;
        if !norm.is_empty() {
            let _ = sink.write_all(norm.as_bytes());
            let _ = sink.flush();
            *streamed_bytes += norm.len();
        }
    }
}

/// Run child while capturing per-stream raw bytes and switching to live streaming after `stream_after_ms`.
fn run_child_with_streaming(
    mut cmd: Command,
    stream_after_ms: u64,
    stream_max_bytes: usize,
) -> io::Result<StreamResult> {
    use std::sync::mpsc;
    use std::time::Duration;

    let mut child = cmd.spawn()?;
    let (tx, rx) = mpsc::channel::<(StreamKind, Vec<u8>)>();
    let r_out = child
        .stdout
        .take()
        .map(|s| spawn_pipe_reader(s, StreamKind::Stdout, tx.clone()));
    let r_err = child
        .stderr
        .take()
        .map(|s| spawn_pipe_reader(s, StreamKind::Stderr, tx.clone()));
    drop(tx);

    let start = Instant::now();
    let mut raw_out: Vec<u8> = Vec::new();
    let mut raw_err: Vec<u8> = Vec::new();
    let mut pending_out: Vec<u8> = Vec::new();
    let mut pending_err: Vec<u8> = Vec::new();
    let mut flushed_out_raw: usize = 0;
    let mut flushed_err_raw: usize = 0;
    let mut streaming = false;
    let mut stream_capped = false;
    let mut streamed_bytes: usize = 0;

    let mut exit_code: Option<i32> = None;
    loop {
        match rx.recv_timeout(Duration::from_millis(50)) {
            Ok((StreamKind::Stdout, chunk)) => {
                raw_out.extend_from_slice(&chunk);
                if streaming && !stream_capped {
                    pending_out.extend_from_slice(&chunk);
                    let mut out = io::stdout().lock();
                    flush_stream_lines_to(
                        &mut pending_out,
                        &mut flushed_out_raw,
                        &mut streamed_bytes,
                        stream_max_bytes,
                        &mut stream_capped,
                        false,
                        &mut out,
                    );
                    if stream_capped {
                        pending_err.clear();
                    }
                }
            }
            Ok((StreamKind::Stderr, chunk)) => {
                raw_err.extend_from_slice(&chunk);
                if streaming && !stream_capped {
                    pending_err.extend_from_slice(&chunk);
                    let mut out = io::stdout().lock();
                    flush_stream_lines_to(
                        &mut pending_err,
                        &mut flushed_err_raw,
                        &mut streamed_bytes,
                        stream_max_bytes,
                        &mut stream_capped,
                        false,
                        &mut out,
                    );
                    if stream_capped {
                        pending_out.clear();
                    }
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
            pending_out.extend_from_slice(&raw_out);
            pending_err.extend_from_slice(&raw_err);
            let mut out = io::stdout().lock();
            flush_stream_lines_to(
                &mut pending_out,
                &mut flushed_out_raw,
                &mut streamed_bytes,
                stream_max_bytes,
                &mut stream_capped,
                false,
                &mut out,
            );
            if !stream_capped {
                flush_stream_lines_to(
                    &mut pending_err,
                    &mut flushed_err_raw,
                    &mut streamed_bytes,
                    stream_max_bytes,
                    &mut stream_capped,
                    false,
                    &mut out,
                );
            }
            if stream_capped {
                pending_out.clear();
                pending_err.clear();
            }
        }
    }

    if let Some(h) = r_out {
        let _ = h.join();
    }
    if let Some(h) = r_err {
        let _ = h.join();
    }
    if streaming && !stream_capped {
        let mut out = io::stdout().lock();
        if !pending_out.is_empty() {
            flush_stream_lines_to(
                &mut pending_out,
                &mut flushed_out_raw,
                &mut streamed_bytes,
                stream_max_bytes,
                &mut stream_capped,
                true,
                &mut out,
            );
        }
        if !stream_capped && !pending_err.is_empty() {
            flush_stream_lines_to(
                &mut pending_err,
                &mut flushed_err_raw,
                &mut streamed_bytes,
                stream_max_bytes,
                &mut stream_capped,
                true,
                &mut out,
            );
        }
    }
    Ok(StreamResult {
        exit_code: exit_code.unwrap_or(1),
        raw_out,
        raw_err,
        flushed_out_raw,
        flushed_err_raw,
        streamed: streaming,
        stream_capped,
    })
}

/// Slice `text` to at most `max_bytes` UTF-8 bytes without splitting code points.
fn slice_utf8_bytes(text: &str, max_bytes: usize, from_end: bool) -> String {
    if max_bytes == 0 || text.is_empty() {
        return String::new();
    }
    if text.len() <= max_bytes {
        return text.to_string();
    }
    if from_end {
        let mut start = text.len() - max_bytes;
        while !text.is_char_boundary(start) {
            start += 1;
        }
        text[start..].to_string()
    } else {
        let mut end = max_bytes;
        while !text.is_char_boundary(end) {
            end -= 1;
        }
        text[..end].to_string()
    }
}

/// Fold oversized output into head/tail within `max_bytes` UTF-8 bytes after persisting raw text via `ccr::put`.
/// Fails open (returns `text` unchanged with `capped = false`) if CCR persistence fails.
pub fn cap_inline_utf8_with_put<F>(
    text: &str,
    raw_combined: &str,
    max_bytes: usize,
    existing_ref: &str,
    ccr_put: F,
) -> (String, String, bool)
where
    F: FnOnce(&str) -> Option<String>,
{
    if max_bytes == 0 || text.len() <= max_bytes {
        return (text.to_string(), existing_ref.to_string(), false);
    }
    let ccr_ref = if !existing_ref.is_empty() {
        existing_ref.to_string()
    } else {
        ccr_put(raw_combined).unwrap_or_default()
    };
    if ccr_ref.is_empty() {
        return (text.to_string(), String::new(), false);
    }
    let raw_bytes = raw_combined.len();
    let marker = format!(
        "\n[tt:inline_cap {}B->{}B {} \u{2014} retrieve raw via trimtok_retrieve]\n",
        raw_bytes, max_bytes, ccr_ref
    );
    let marker_bytes = marker.len();
    if max_bytes < marker_bytes + 64 {
        return (
            slice_utf8_bytes(marker.trim(), max_bytes, false),
            ccr_ref,
            true,
        );
    }
    let budget = max_bytes - marker_bytes;
    let head_budget = ((budget as f64) * 0.55) as usize;
    let tail_budget = budget - head_budget;
    let lines = py_splitlines(text);
    let mut head_parts: Vec<&str> = Vec::new();
    let mut head_used = 0usize;
    for ln in &lines {
        let add = ln.len() + 1;
        if head_used + add > head_budget {
            break;
        }
        head_parts.push(ln.as_str());
        head_used += add;
    }
    let mut tail_parts: Vec<&str> = Vec::new();
    let mut tail_used = 0usize;
    for ln in lines[head_parts.len()..].iter().rev() {
        let add = ln.len() + 1;
        if tail_used + add > tail_budget {
            break;
        }
        tail_parts.push(ln.as_str());
        tail_used += add;
    }
    tail_parts.reverse();
    if head_parts.is_empty() && tail_parts.is_empty() {
        let head_text = slice_utf8_bytes(text, head_budget, false);
        let tail_text = slice_utf8_bytes(text, tail_budget, true);
        return (format!("{head_text}{marker}{tail_text}"), ccr_ref, true);
    }
    let head_text = head_parts.join("\n");
    let tail_text = tail_parts.join("\n");
    (format!("{head_text}{marker}{tail_text}"), ccr_ref, true)
}

/// Handle `>= min_chars` or `> max_bytes` output natively for `inline_cap` (`< min_chars`) and
/// with native `ccr::put` pre-store + fail-open cap around `delegate_compress_stdin`.
#[allow(clippy::too_many_arguments)]
fn compress_or_cap_output(
    script: &Path,
    script_text: &str,
    raw_cmd: &str,
    exit_code: i32,
    raw_for_python: &str,
    norm_text: &str,
    min_chars: usize,
    max_bytes: usize,
    flushed_bytes: usize,
    started: Instant,
) -> String {
    let norm_chars = char_len(norm_text);
    let cmd_name = command_name(script_text, raw_cmd);
    let before_chars = char_len(&raw_for_python.replace("\r\n", "\n")) as i64;

    if norm_chars < min_chars {
        let (emitted, ccr_ref, capped) =
            cap_inline_utf8_with_put(norm_text, norm_text, max_bytes, "", ccr::put);
        let ms = started.elapsed().as_secs_f64() * 1000.0;
        let (gate, reason) = if capped {
            ("ok", Some("inline_cap"))
        } else {
            ("passthrough_small", Some("below_min_chars"))
        };
        ccr::log_agy_event_with_hash(
            "terminal",
            &cmd_name,
            gate,
            before_chars,
            char_len(&emitted) as i64,
            ms,
            None,
            "mixed",
            reason,
            &ccr_ref,
        );
        return if flushed_bytes > 0 {
            format!(
                "[tt:stream_tail {}B live already printed above]\n{}",
                flushed_bytes, emitted
            )
        } else {
            emitted
        };
    }

    // Pre-persist normalized raw output natively via ccr::put (dedupes with Python by SHA-256).
    let pre_ref = ccr::put(norm_text).unwrap_or_default();
    let final_body = match delegate_compress_stdin(script, exit_code, raw_for_python) {
        Some(compressed) => {
            let trimmed = py_strip(&compressed);
            if max_bytes > 0 && trimmed.len() > max_bytes {
                let (capped, ccr_ref, did_cap) =
                    cap_inline_utf8_with_put(&trimmed, norm_text, max_bytes, &pre_ref, ccr::put);
                if did_cap {
                    ccr::log_agy_event_with_hash(
                        "terminal",
                        &cmd_name,
                        "ok",
                        before_chars,
                        char_len(&capped) as i64,
                        started.elapsed().as_secs_f64() * 1000.0,
                        None,
                        "mixed",
                        Some("inline_cap"),
                        &ccr_ref,
                    );
                }
                capped
            } else {
                trimmed
            }
        }
        None => {
            let (emitted, ccr_ref, capped) =
                cap_inline_utf8_with_put(norm_text, norm_text, max_bytes, &pre_ref, ccr::put);
            let (gate, reason) = if capped {
                ("ok", Some("inline_cap"))
            } else {
                ("passthrough_timeout", Some("compress_timeout"))
            };
            ccr::log_agy_event_with_hash(
                "terminal",
                &cmd_name,
                gate,
                before_chars,
                char_len(&emitted) as i64,
                started.elapsed().as_secs_f64() * 1000.0,
                None,
                "mixed",
                reason,
                &ccr_ref,
            );
            emitted
        }
    };

    if flushed_bytes > 0 {
        format!(
            "[tt:stream_tail {}B live already printed above]\n{}",
            flushed_bytes, final_body
        )
    } else {
        final_body
    }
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
    let res = match run_child_with_streaming(
        build_command(&script, &raw_cmd, cwd),
        stream_after_ms,
        stream_max_bytes,
    ) {
        Ok(v) => v,
        Err(err) => {
            cleanup_script(&script);
            eprintln!("trimtok: cannot start command: {}", err);
            return 1;
        }
    };
    let exit_code = res.exit_code;
    let raw_combined = combine_streams(&res.raw_out, &res.raw_err);
    let started = Instant::now();
    if res.streamed && !res.stream_capped {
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

    let min_chars = env_int("TRIMTOK_AGY_MIN_CHARS", DEFAULT_MIN_CHARS, 0) as usize;
    let max_bytes = env_int("TRIMTOK_AGY_MAX_BYTES", DEFAULT_MAX_BYTES, 0) as usize;

    if res.stream_capped {
        let unstreamed_tail = combine_streams(
            &res.raw_out[res.flushed_out_raw..],
            &res.raw_err[res.flushed_err_raw..],
        );
        let tail_norm = normalize_terminal_output(&unstreamed_tail);
        let tail_exceeds_cap = max_bytes > 0 && tail_norm.len() > max_bytes;
        if char_len(&tail_norm) < min_chars && !tail_exceeds_cap {
            let cmd_name = command_name(&script_text, &raw_cmd);
            let before_chars = char_len(&unstreamed_tail.replace("\r\n", "\n")) as i64;
            let after_chars = char_len(&tail_norm) as i64;
            write_stdout_line(&tail_norm);
            log_agy_event(&AgyEvent {
                hook: "terminal",
                cmd: &cmd_name,
                gate: "passthrough_stream",
                before: before_chars,
                after: after_chars,
                ms: started.elapsed().as_secs_f64() * 1000.0,
                kind: None,
                shape: "mixed",
                reason: Some("stream_cap_tail"),
            });
            cleanup_script(&script);
            return exit_code;
        }
        let flushed_bytes = res.flushed_out_raw + res.flushed_err_raw;
        let final_out = compress_or_cap_output(
            &script,
            &script_text,
            &raw_cmd,
            exit_code,
            &unstreamed_tail,
            &tail_norm,
            min_chars,
            max_bytes,
            flushed_bytes,
            started,
        );
        cleanup_script(&script);
        write_stdout_line(&py_strip(&final_out));
        return exit_code;
    }

    let normalized = normalize_terminal_output(&raw_combined);
    let exceeds_cap = max_bytes > 0 && normalized.len() > max_bytes;

    if char_len(&normalized) < min_chars && !exceeds_cap {
        let tier0_min = env_int("TRIMTOK_AGY_TIER0_MIN_CHARS", DEFAULT_TIER0_MIN_CHARS, 0) as usize;
        let (emitted, tier0_applied) = if tier0_min > 0 && char_len(&normalized) >= tier0_min {
            match tier0_exact_repeat_fold(&normalized) {
                Some(folded) => (folded, true),
                None => (normalized, false),
            }
        } else {
            (normalized, false)
        };
        let ms = started.elapsed().as_secs_f64() * 1000.0;
        let cmd_name = command_name(&script_text, &raw_cmd);
        let before_chars = char_len(&raw_combined.replace("\r\n", "\n")) as i64;
        let after_chars = char_len(&emitted) as i64;
        let (gate, kind, reason) = if tier0_applied {
            ("ok", Some("tier0_exact_repeat"), Some("tier0_lossless"))
        } else if after_chars < before_chars {
            ("ok", None, Some("ansi_strip"))
        } else {
            ("passthrough_small", None, Some("below_min_chars"))
        };
        write_stdout_line(&emitted);
        log_agy_event(&AgyEvent {
            hook: "terminal",
            cmd: &cmd_name,
            gate,
            before: before_chars,
            after: after_chars,
            ms,
            kind,
            shape: "mixed",
            reason,
        });
        cleanup_script(&script);
        return exit_code;
    }

    let final_out = compress_or_cap_output(
        &script,
        &script_text,
        &raw_cmd,
        exit_code,
        &raw_combined,
        &normalized,
        min_chars,
        max_bytes,
        0,
        started,
    );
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

    #[test]
    fn parse_raw_cmd_strips_utf8_bom() {
        let script = "\u{feff}# __tt_meta__ {\"raw_cmd\": \"echo ไทย\"}\n";
        assert_eq!(parse_raw_cmd(script), "echo ไทย");
    }

    #[test]
    fn tier0_folds_exact_adjacent_repeats_and_respects_skips() {
        let line = "INFO service worker heartbeat healthy";
        let input = std::iter::repeat(line)
            .take(5)
            .collect::<Vec<_>>()
            .join("\n");
        let folded = tier0_exact_repeat_fold(&input).expect("should fold");
        assert_eq!(folded, format!("{}\n[repeated 4x]", line));

        // JSON skipped
        let json_in = format!("{{\n{}\n}}", input);
        assert!(tier0_exact_repeat_fold(&json_in).is_none());

        // Diff skipped
        let diff_in = format!("diff --git a/x b/x\n@@ -1 +1 @@\n{}", input);
        assert!(tier0_exact_repeat_fold(&diff_in).is_none());

        // TRIMTOK_KEEP lines never folded
        let keep_line = "TRIMTOK_KEEP: exact repeated marker line";
        let keep_in = std::iter::repeat(keep_line)
            .take(5)
            .collect::<Vec<_>>()
            .join("\n");
        assert!(tier0_exact_repeat_fold(&keep_in).is_none());

        // Short (<12 char) lines never folded
        let short_in = std::iter::repeat("short line")
            .take(10)
            .collect::<Vec<_>>()
            .join("\n");
        assert!(tier0_exact_repeat_fold(&short_in).is_none());
    }

    #[test]
    fn per_stream_utf8_buffer_keeps_split_thai_intact() {
        let thai_line = "ทดสอบภาษาไทย\n";
        let bytes = thai_line.as_bytes();
        let err_line = "ERR_STREAM_LINE\n";
        let mut pending_out = Vec::new();
        let mut pending_err = Vec::new();
        let mut flushed_out = 0usize;
        let mut flushed_err = 0usize;
        let mut streamed_bytes = 0usize;
        let mut capped = false;
        let mut sink = Vec::new();

        // Split mid-codepoint in a 3-byte Thai UTF-8 sequence.
        pending_out.extend_from_slice(&bytes[..2]);
        flush_stream_lines_to(
            &mut pending_out,
            &mut flushed_out,
            &mut streamed_bytes,
            6400,
            &mut capped,
            false,
            &mut sink,
        );
        assert!(sink.is_empty());
        assert_eq!(flushed_out, 0);

        pending_err.extend_from_slice(err_line.as_bytes());
        flush_stream_lines_to(
            &mut pending_err,
            &mut flushed_err,
            &mut streamed_bytes,
            6400,
            &mut capped,
            false,
            &mut sink,
        );

        pending_out.extend_from_slice(&bytes[2..]);
        flush_stream_lines_to(
            &mut pending_out,
            &mut flushed_out,
            &mut streamed_bytes,
            6400,
            &mut capped,
            false,
            &mut sink,
        );

        assert!(!capped);
        assert_eq!(flushed_out, bytes.len());
        assert_eq!(flushed_err, err_line.len());
        assert_eq!(
            String::from_utf8(sink).expect("valid utf-8"),
            format!("{}{}", err_line, thai_line)
        );
    }

    #[test]
    fn cap_inline_utf8_bounds_thai_bytes_and_fails_open_without_ccr() {
        let raw = (0..200)
            .map(|i| format!("row-{i:03} \u{0e44}\u{0e17}\u{0e22} {}", "x".repeat(40)))
            .collect::<Vec<_>>()
            .join("\n");
        let (capped, r, did_cap) =
            cap_inline_utf8_with_put(&raw, &raw, 8800, "", |_| Some("#cTest1".to_string()));
        assert!(did_cap);
        assert_eq!(r, "#cTest1");
        assert!(capped.len() <= 8800);
        assert!(capped.contains("[tt:inline_cap"));
        assert!(capped.contains("row-000"));
        assert!(capped.contains("row-199"));

        let (fail_open, r_fail, did_fail) =
            cap_inline_utf8_with_put(&raw, &raw, 8800, "", |_| None);
        assert!(!did_fail);
        assert!(r_fail.is_empty());
        assert_eq!(fail_open, raw);
    }
}
