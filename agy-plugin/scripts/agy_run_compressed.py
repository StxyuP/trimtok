"""Execute a rewritten Antigravity `run_command` payload and compress its output.

Invoked by agy_pre_tool_use.py via PreToolUse `overwrite`:
    & "<python>" "agy_run_compressed.py" "<script.ps1>" "<cwd>"

Capabilities:
  * Fast-path direct execution for simple native CLI commands (skips nested PowerShell)
  * Adaptive context pressure derived from AGY transcript size
  * Sandbox-aware CCR + usage vault fallback (%TEMP%/trimtok_ccr when brain/ is read-only)
  * Automatic cleanup of ephemeral cmd_*.ps1 wrapper scripts
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from agy_common import (  # noqa: E402
    plugin_version as _plugin_version,
    read_latest_context_tokens,
    resolve_ccr_dir,
)

MIN_CHARS = int(os.environ.get("TRIMTOK_AGY_MIN_CHARS", "8192") or 8192)
MAX_INLINE_BYTES = int(os.environ.get("TRIMTOK_AGY_MAX_BYTES", "8800") or 8800)
STREAM_AFTER_MS = int(os.environ.get("TRIMTOK_AGY_STREAM_AFTER_MS", "2000") or 0)
STREAM_MAX_BYTES = int(os.environ.get("TRIMTOK_AGY_STREAM_MAX_BYTES", "6400") or 0)
# ~600 KB transcript or ~160k tokens maps to high context pressure.
PRESSURE_FULL_BYTES = int(os.environ.get("TRIMTOK_AGY_PRESSURE_BYTES", "600000") or 600000)
PRESSURE_FULL_TOKENS = int(os.environ.get("TRIMTOK_AGY_PRESSURE_TOKENS", "160000") or 160000)

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_LINE_ERASE_CSI_RE = re.compile(r"\x1b\[(?:2K|0?K)")
_LEADING_CLEAR_TO_EOL_RE = re.compile(r"^(?:\x1b\[(?:[0-9;]*m|[01]?G|\?[0-9;]*[hl]))*(?:\x1b\[0?K)+")

_PRELUDE_CMDS = frozenset(
    {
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
    }
)

# PowerShell / shell metacharacters that require running through PowerShell.
_SHELL_META_RE = re.compile(r"[\r\n|;&><$`(){}*?]")


DATA_DIR = resolve_ccr_dir()


def _parse_meta(script_text: str) -> dict[str, str]:
    """Extract JSON metadata embedded in the first comment line of a wrapper script."""
    first_line = script_text.splitlines()[0].lstrip("\ufeff") if script_text else ""
    prefix = "# __tt_meta__ "
    if first_line.startswith(prefix):
        try:
            obj = json.loads(first_line[len(prefix) :])
            if isinstance(obj, dict):
                return {str(k): str(v or "") for k, v in obj.items()}
        except Exception:
            pass
    return {}


def _compute_pressure(transcript_path: str, session_id: str = "") -> float:
    """Estimate context pressure (0.0..1.0) from latest transcript tokens with byte-size fallback."""
    if transcript_path or session_id:
        ctx_tokens, _, _ = read_latest_context_tokens(transcript_path, conv_id=session_id)
        if ctx_tokens > 0 and PRESSURE_FULL_TOKENS > 0:
            return round(min(1.0, ctx_tokens / float(PRESSURE_FULL_TOKENS)), 3)
    if not transcript_path:
        return 0.0
    try:
        size = pathlib.Path(transcript_path).stat().st_size
        if size <= 0 or PRESSURE_FULL_BYTES <= 0:
            return 0.0
        return round(min(1.0, size / float(PRESSURE_FULL_BYTES)), 3)
    except OSError:
        return 0.0


def _try_native_argv(raw_cmd: str) -> list[str] | None:
    """Return direct argv if raw_cmd is a simple single-line native CLI command."""
    cmd = (raw_cmd or "").strip()
    if not cmd or _SHELL_META_RE.search(cmd) or "`" in cmd or '\\"' in cmd or "\\'" in cmd:
        return None
    try:
        tokens = shlex.split(cmd, posix=False)
    except ValueError:
        return None
    if not tokens:
        return None
    cleaned: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'":
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)
    exe = cleaned[0]
    # Avoid PowerShell cmdlets / aliases (e.g. Verb-Noun) or drive-relative scripts.
    if "-" in pathlib.Path(exe).stem and not exe.lower().endswith((".exe", ".cmd", ".bat")):
        return None
    resolved = shutil.which(exe)
    if not resolved:
        return None
    # Skip .ps1 scripts: they must run via PowerShell.
    if resolved.lower().endswith(".ps1"):
        return None
    cleaned[0] = resolved
    return cleaned


def _split_top_level_segments(command: str) -> list[str]:
    """Split a command on `;` or `&&` only outside single/double quotes."""
    out: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote and (i == 0 or command[i - 1] != "`"):
                quote = ""
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";" or ch == "\n":
            out.append("".join(buf))
            buf = []
            i += 1
            continue
        if ch == "&" and i + 1 < n and command[i + 1] == "&":
            out.append("".join(buf))
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    if buf:
        out.append("".join(buf))
    return out


def _command_name(script_text: str, raw_cmd: str = "") -> str:
    """Extract the real target command, skipping PowerShell setup/cd preludes."""
    source = raw_cmd.strip() or script_text
    candidates: list[str] = []
    for segment in _split_top_level_segments(source):
        seg = segment.strip()
        if (
            not seg
            or seg.startswith("#")
            or seg.startswith("$ErrorActionPreference")
            or seg.startswith("$__tt_code")
            or seg.startswith("if ($LASTEXITCODE")
            or seg.startswith("elseif (-not $?)")
            or seg.startswith("exit $__tt_code")
        ):
            continue
        # Skip variable assignments / env setups like `$env:FOO = 'bar'`
        if re.match(r"^\$[A-Za-z0-9_:]+\s*=", seg):
            continue
        # Strip leading PowerShell call operator `& `
        if seg.startswith("& "):
            seg = seg[2:].strip()
        if not seg:
            continue
        token = seg.split()[0].strip("\"'")
        stem = pathlib.Path(token).stem
        if not stem or not any(ch.isalpha() for ch in stem):
            continue
        candidates.append(stem)
        if stem.lower() not in _PRELUDE_CMDS:
            return stem
    return candidates[-1] if candidates else "powershell"


def _log_fast(
    command: str,
    before: int,
    ms: float,
    after: int | None = None,
    *,
    gate: str | None = None,
    reason: str | None = None,
) -> None:
    """Zero-import telemetry write for small/ANSI-stripped/live-stream outputs (avoids ~550ms trimtok import)."""
    try:
        eff_after = before if after is None else max(0, min(before, after))
        did_strip = eff_after < before
        eff_gate = gate if gate is not None else ("ok" if did_strip else "passthrough_small")
        eff_reason = reason if reason is not None else ("ansi_strip" if did_strip else "below_min_chars")
        row = {
            "hook": "terminal",
            "surface": "agy-hook",
            "cmd": command,
            "kind": None,
            "shape": "mixed",
            "gate": eff_gate,
            "before": before,
            "after": eff_after,
            "saved": max(0, before - eff_after),
            "hash": "",
            "reason": eff_reason,
            "ms": round(ms, 2),
            "ts": int(time.time()),
            "version": _plugin_version(),
        }
        with (DATA_DIR / "usage.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _normalize_terminal_output(raw: str) -> str:
    """Strip ANSI escapes and collapse carriage-return or line-erase progress frames."""
    if not raw or ("\x1b" not in raw and "\r" not in raw):
        return raw
    normalized_lines: list[str] = []
    for raw_line in raw.replace("\r\n", "\n").split("\n"):
        if not raw_line:
            normalized_lines.append("")
            continue
        had_erase = bool(_LINE_ERASE_CSI_RE.search(raw_line))
        working = raw_line
        last_full = working.rfind("\x1b[2K")
        if last_full != -1:
            working = working[last_full + 4 :]
        if "\r" not in working and not had_erase:
            normalized_lines.append(_ANSI_RE.sub("", working))
            continue
        frame = ""
        for idx, seg in enumerate(working.split("\r")):
            if idx > 0 and _LEADING_CLEAR_TO_EOL_RE.match(seg):
                seg = _LEADING_CLEAR_TO_EOL_RE.sub("", seg)
                frame = _ANSI_RE.sub("", seg)
                continue
            clean = _ANSI_RE.sub("", seg)
            if clean:
                frame = clean
        if had_erase and not frame:
            continue
        normalized_lines.append(frame)
    return "\n".join(normalized_lines)


def _slice_utf8_bytes(text: str, max_bytes: int, from_end: bool = False) -> str:
    """Slice text to at most max_bytes UTF-8 bytes without splitting code points."""
    if max_bytes <= 0 or not text:
        return ""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    if from_end:
        return data[-max_bytes:].decode("utf-8", errors="ignore")
    return data[:max_bytes].decode("utf-8", errors="ignore")


def _cap_inline_utf8(
    text: str,
    raw_combined: str,
    max_bytes: int,
    ccr_put: object,
    existing_ref: str = "",
) -> tuple[str, str, bool]:
    """Fold oversized output into head/tail within max_bytes after persisting raw text to CCR."""
    if max_bytes <= 0:
        return text, existing_ref, False
    encoded_len = len(text.encode("utf-8"))
    if encoded_len <= max_bytes:
        return text, existing_ref, False
    ref = existing_ref
    if not ref and callable(ccr_put):
        try:
            ref = str(ccr_put(raw_combined) or "")
        except Exception:
            ref = ""
    if not ref:
        # Fail-open when raw payload cannot be persisted safely in CCR.
        return text, "", False
    raw_bytes = len(raw_combined.encode("utf-8"))
    marker = f"\n[tt:inline_cap {raw_bytes}B->{max_bytes}B {ref} — retrieve raw via trimtok_retrieve]\n"
    marker_bytes = len(marker.encode("utf-8"))
    budget = max_bytes - marker_bytes
    if budget < 64:
        return _slice_utf8_bytes(marker.strip(), max_bytes), ref, True
    head_budget = int(budget * 0.55)
    tail_budget = budget - head_budget
    lines = text.splitlines()
    head_parts: list[str] = []
    head_used = 0
    for ln in lines:
        add = len((ln + "\n").encode("utf-8"))
        if head_used + add > head_budget:
            break
        head_parts.append(ln)
        head_used += add
    tail_parts: list[str] = []
    tail_used = 0
    for ln in reversed(lines[len(head_parts) :]):
        add = len((ln + "\n").encode("utf-8"))
        if tail_used + add > tail_budget:
            break
        tail_parts.append(ln)
        tail_used += add
    tail_parts.reverse()
    if not head_parts and not tail_parts:
        head_text = _slice_utf8_bytes(text, head_budget)
        tail_text = _slice_utf8_bytes(text, tail_budget, from_end=True)
        return f"{head_text}{marker}{tail_text}", ref, True
    head_text = "\n".join(head_parts)
    tail_text = "\n".join(tail_parts)
    return f"{head_text}{marker}{tail_text}", ref, True


def _build_subprocess_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return subprocess environment defaulting CI=1 unless already set or opted out."""
    env = dict(os.environ if base_env is None else base_env)
    no_ci = env.get("TRIMTOK_AGY_NO_CI", "").strip().lower() in ("1", "true", "yes", "on")
    if not no_ci and "CI" not in env:
        env["CI"] = "1"
    return env


def _log(command: str, raw: str, stats: dict, ms: float, after_text: str | None = None) -> None:
    """Record a compressed terminal invocation to Trimtok usage telemetry."""
    try:
        from trimtok import _terminal_shape, _usage

        before = len(raw)
        gate = stats.get("gate")
        after = len(after_text) if after_text is not None else (int(stats.get("after_chars") or 0) if gate == "ok" else before)
        if not after:
            after = before
        # Never let telemetry I/O warnings leak into tool stdout/stderr.
        with contextlib.redirect_stderr(io.StringIO()):
            _usage(
                {
                    "hook": "terminal",
                    "surface": "agy-hook",
                    "cmd": command,
                    "kind": stats.get("kind"),
                    "shape": _terminal_shape(stats),
                    "gate": gate,
                    "before": before,
                    "after": after,
                    "saved": max(0, before - after),
                    "hash": str(stats.get("digest") or ""),
                    "reason": stats.get("reason"),
                    "ms": round(ms, 2),
                }
            )
    except Exception:
        pass


def _combine_streams(out_bytes: bytes, err_bytes: bytes) -> str:
    """Decode stdout and stderr separately and join without mashing incomplete lines."""
    out_s = out_bytes.decode("utf-8", errors="replace")
    err_s = err_bytes.decode("utf-8", errors="replace")
    if not out_s:
        return err_s
    if not err_s:
        return out_s
    if not out_s.endswith("\n"):
        return f"{out_s}\n{err_s}"
    return f"{out_s}{err_s}"


def _run_with_streaming_tail(
    exec_cmd: list[str],
    cwd: str | None,
    stream_after_ms: int,
    stream_max_bytes: int,
) -> tuple[int, str, str, int, bool, bool]:
    """Run child with separate per-stream UTF-8 buffers and return (rc, raw, tail, flushed_raw, streamed, capped)."""
    proc = subprocess.Popen(
        exec_cmd,
        cwd=cwd,
        env=_build_subprocess_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    q: queue.Queue[tuple[str, bytes | None]] = queue.Queue()
    open_pipes = 0

    def _pump(tag: str, pipe: object) -> None:
        try:
            if pipe is not None:
                while True:
                    chunk = pipe.read(4096)  # type: ignore[union-attr]
                    if not chunk:
                        break
                    q.put((tag, chunk))
        finally:
            q.put((tag, None))

    threads: list[threading.Thread] = []
    for tag, p in (("stdout", proc.stdout), ("stderr", proc.stderr)):
        if p is not None:
            open_pipes += 1
            t = threading.Thread(target=_pump, args=(tag, p), daemon=True)
            t.start()
            threads.append(t)

    start = time.monotonic()
    raw_out = bytearray()
    raw_err = bytearray()
    pending_out = bytearray()
    pending_err = bytearray()
    flushed_out_raw = 0
    flushed_err_raw = 0
    streaming = False
    stream_capped = False
    streamed_bytes = 0

    def _flush_buffer(tag: str, flush_eof: bool = False) -> None:
        nonlocal streamed_bytes, stream_capped, flushed_out_raw, flushed_err_raw
        pending = pending_out if tag == "stdout" else pending_err
        if stream_capped:
            pending.clear()
            return
        while True:
            nl = pending.find(b"\n")
            if nl != -1:
                piece_len = nl + 1
                piece = bytes(pending[:piece_len])
            elif flush_eof and pending:
                piece_len = len(pending)
                piece = bytes(pending)
            else:
                break
            norm = _normalize_terminal_output(piece.decode("utf-8", errors="replace"))
            if flush_eof and norm and not norm.endswith("\n"):
                norm += "\n"
            nb = len(norm.encode("utf-8"))
            if stream_max_bytes > 0 and streamed_bytes + nb > stream_max_bytes:
                sys.stdout.write(
                    f"[tt:stream_cap {streamed_bytes}B live; buffering remaining output until exit]\n"
                )
                sys.stdout.flush()
                stream_capped = True
                pending_out.clear()
                pending_err.clear()
                break
            del pending[:piece_len]
            if tag == "stdout":
                flushed_out_raw += piece_len
            else:
                flushed_err_raw += piece_len
            if norm:
                sys.stdout.write(norm)
                sys.stdout.flush()
                streamed_bytes += nb

    closed = 0
    while closed < open_pipes or proc.poll() is None:
        try:
            tag, item = q.get(timeout=0.05)
            if item is None:
                closed += 1
            else:
                if tag == "stdout":
                    raw_out.extend(item)
                    if streaming and not stream_capped:
                        pending_out.extend(item)
                        _flush_buffer("stdout", False)
                else:
                    raw_err.extend(item)
                    if streaming and not stream_capped:
                        pending_err.extend(item)
                        _flush_buffer("stderr", False)
        except queue.Empty:
            pass
        if (
            not streaming
            and proc.poll() is None
            and stream_after_ms > 0
            and (time.monotonic() - start) * 1000.0 >= stream_after_ms
        ):
            streaming = True
            pending_out.extend(raw_out)
            pending_err.extend(raw_err)
            _flush_buffer("stdout", False)
            if not stream_capped:
                _flush_buffer("stderr", False)

    rc = proc.wait()
    for t in threads:
        t.join(timeout=1.0)
    if streaming and not stream_capped:
        if pending_out:
            _flush_buffer("stdout", True)
        if not stream_capped and pending_err:
            _flush_buffer("stderr", True)
    raw_combined = _combine_streams(bytes(raw_out), bytes(raw_err))
    unstreamed_tail = _combine_streams(bytes(raw_out[flushed_out_raw:]), bytes(raw_err[flushed_err_raw:]))
    flushed_raw = flushed_out_raw + flushed_err_raw
    return rc, raw_combined, unstreamed_tail, flushed_raw, streaming, stream_capped


def _run_with_streaming(
    exec_cmd: list[str],
    cwd: str | None,
    stream_after_ms: int,
    stream_max_bytes: int,
) -> tuple[int, str, bool, bool]:
    """Run child process while buffering raw text and live-streaming slow tasks."""
    rc, raw_combined, _tail, _flushed, streaming, stream_capped = _run_with_streaming_tail(
        exec_cmd, cwd, stream_after_ms, stream_max_bytes
    )
    return rc, raw_combined, streaming, stream_capped


def _compress_and_emit(text: str, raw_combined: str, returncode: int) -> int:
    """Normalize, compress, cap <= MAX_INLINE_BYTES with CCR, emit stdout, and log telemetry."""
    meta = _parse_meta(text)
    raw_cmd = meta.get("raw_cmd", "")
    session_id = meta.get("sid", "")
    pressure = _compute_pressure(meta.get("transcript", ""), session_id=session_id)
    combined = _normalize_terminal_output(raw_combined)
    command = _command_name(text, raw_cmd=raw_cmd)
    compress_cmd = raw_cmd or command
    compressed, stats = combined, {}
    compress_started = time.perf_counter()
    exceeds_cap = MAX_INLINE_BYTES > 0 and len(combined.encode("utf-8")) > MAX_INLINE_BYTES
    if len(combined) < MIN_CHARS and not exceeds_cap:
        compress_ms = (time.perf_counter() - compress_started) * 1000.0
        if compressed and not compressed.endswith("\n"):
            compressed += "\n"
        sys.stdout.write(compressed)
        sys.stdout.flush()
        # Exclude pure CRLF->LF line-ending normalization from ansi_strip savings.
        lf_before = len(raw_combined.replace("\r\n", "\n"))
        _log_fast(command, lf_before, compress_ms, after=len(combined))
        return int(returncode or 0)
    ccr_put = None
    ccr_ref = ""
    try:
        from trimtok import ccr, compress_terminal

        ccr_put = ccr.put
        if len(combined) >= MIN_CHARS:
            compressed, stats = compress_terminal(
                compress_cmd,
                combined,
                min_chars=MIN_CHARS,
                session_id=session_id,
                pressure=pressure,
                exit_code=returncode,
                cwd=os.getcwd(),
            )
            if stats.get("gate") == "ok" and not stats.get("lossless_tier0"):
                # Hash normalized `combined` so core.py's internal _ccr_put(output) deduplicates instead of double-writing.
                ref = ccr.put(combined)
                digest = stats.get("digest")
                if ref and digest:
                    ccr_ref = str(ref)
                    compressed = compressed.replace(f"#{digest}", ccr_ref)
                elif not ref:
                    compressed = combined
    except Exception as exc:  # never lose the real output on a compressor bug
        sys.stderr.write(f"trimtok: compression skipped ({exc})\n")
        compressed = combined
    compressed, ccr_ref, capped = _cap_inline_utf8(
        compressed,
        combined,
        MAX_INLINE_BYTES,
        ccr_put,
        existing_ref=ccr_ref,
    )
    if capped:
        stats = dict(stats)
        stats["gate"] = "ok"
        stats["reason"] = "inline_cap"
        stats["after_chars"] = len(compressed)
    compress_ms = (time.perf_counter() - compress_started) * 1000.0

    if compressed and not compressed.endswith("\n"):
        compressed += "\n"
    sys.stdout.write(compressed)
    sys.stdout.flush()
    _log(command, raw_combined, stats, compress_ms, after_text=compressed)
    return int(returncode or 0)


def main() -> int:
    """Run a wrapped command (or compress `--compress-stdin` bytes from `trimtok-hook run`)."""
    if len(sys.argv) >= 4 and sys.argv[1] == "--compress-stdin":
        script = pathlib.Path(sys.argv[2])
        try:
            returncode = int(sys.argv[3])
        except ValueError:
            returncode = 1
        try:
            text = script.read_text(encoding="utf-8-sig")
        except OSError:
            text = ""
        raw_combined = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        _compress_and_emit(text, raw_combined, returncode)
        # Exit 0 means compression succeeded; caller (`trimtok-hook run`) preserves child exit_code.
        return 0

    if len(sys.argv) < 2:
        sys.stderr.write("usage: agy_run_compressed.py <script.ps1> [cwd]\n")
        return 2
    script = pathlib.Path(sys.argv[1])
    cwd = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2].strip() else None
    try:
        try:
            text = script.read_text(encoding="utf-8-sig")
        except OSError as exc:
            sys.stderr.write(f"trimtok: cannot read wrapper script: {exc}\n")
            return 1

        meta = _parse_meta(text)
        raw_cmd = meta.get("raw_cmd", "")
        native_argv = _try_native_argv(raw_cmd)
        if native_argv:
            exec_cmd = native_argv
        elif os.name == "nt":
            exec_cmd = [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
            ]
        else:
            exec_cmd = ["sh", str(script)]

        try:
            rc, raw_combined, unstreamed_tail, flushed_raw, streamed, stream_capped = _run_with_streaming_tail(
                exec_cmd, cwd, STREAM_AFTER_MS, STREAM_MAX_BYTES
            )
        except OSError as exc:
            sys.stderr.write(f"trimtok: cannot start command: {exc}\n")
            return 1

        if streamed and not stream_capped:
            meta_cmd = _command_name(text, raw_cmd=raw_cmd)
            _log_fast(
                meta_cmd,
                len(raw_combined),
                0.0,
                after=len(raw_combined),
                gate="passthrough_stream",
                reason="stream_live",
            )
            return int(rc or 0)
        if stream_capped:
            tail_norm = _normalize_terminal_output(unstreamed_tail)
            tail_exceeds = MAX_INLINE_BYTES > 0 and len(tail_norm.encode("utf-8")) > MAX_INLINE_BYTES
            if len(tail_norm) < MIN_CHARS and not tail_exceeds:
                if tail_norm and not tail_norm.endswith("\n"):
                    tail_norm += "\n"
                sys.stdout.write(tail_norm)
                sys.stdout.flush()
                meta_cmd = _command_name(text, raw_cmd=raw_cmd)
                _log_fast(
                    meta_cmd,
                    len(unstreamed_tail.replace("\r\n", "\n")),
                    0.0,
                    after=len(tail_norm.rstrip("\n")) if not unstreamed_tail.endswith("\n") else len(tail_norm),
                    gate="passthrough_stream",
                    reason="stream_cap_tail",
                )
                return int(rc or 0)
            if flushed_raw > 0:
                sys.stdout.write(f"[tt:stream_tail {flushed_raw}B live already printed above]\n")
                sys.stdout.flush()
            return _compress_and_emit(text, unstreamed_tail, rc)
        return _compress_and_emit(text, raw_combined, rc)
    finally:
        # Clean up ephemeral hook wrapper scripts so temp dir never accumulates clutter.
        if script.parent.name == "trimtok-agy-hooks" and script.name.startswith("cmd_"):
            try:
                script.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
