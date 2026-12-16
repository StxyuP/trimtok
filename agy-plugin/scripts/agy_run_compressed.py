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
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from agy_common import (  # noqa: E402
    plugin_version as _plugin_version,
    read_latest_context_tokens,
    resolve_ccr_dir,
)

MIN_CHARS = int(os.environ.get("TRIMTOK_AGY_MIN_CHARS", "2048") or 2048)
# ~600 KB transcript or ~160k tokens maps to high context pressure.
PRESSURE_FULL_BYTES = int(os.environ.get("TRIMTOK_AGY_PRESSURE_BYTES", "600000") or 600000)
PRESSURE_FULL_TOKENS = int(os.environ.get("TRIMTOK_AGY_PRESSURE_TOKENS", "160000") or 160000)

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
    first_line = script_text.splitlines()[0] if script_text else ""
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
    if not cmd or _SHELL_META_RE.search(cmd):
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


def _log_fast(command: str, before: int, ms: float) -> None:
    """Zero-import telemetry write for passthrough_small (avoids ~550ms trimtok import)."""
    try:
        row = {
            "hook": "terminal",
            "surface": "agy-hook",
            "cmd": command,
            "kind": None,
            "shape": "mixed",
            "gate": "passthrough_small",
            "before": before,
            "after": before,
            "saved": 0,
            "hash": "",
            "reason": "below_min_chars",
            "ms": round(ms, 2),
            "ts": int(time.time()),
            "version": _plugin_version(),
        }
        with (DATA_DIR / "usage.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _log(command: str, raw: str, stats: dict, ms: float) -> None:
    """Record a compressed terminal invocation to Trimtok usage telemetry."""
    try:
        from trimtok import _terminal_shape, _usage

        before = len(raw)
        gate = stats.get("gate")
        after = int(stats.get("after_chars") or 0) if gate == "ok" else before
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


def main() -> int:
    """Run a wrapped command, compress its output, and preserve its exit code."""
    if len(sys.argv) < 2:
        sys.stderr.write("usage: agy_run_compressed.py <script.ps1> [cwd]\n")
        return 2
    script = pathlib.Path(sys.argv[1])
    cwd = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2].strip() else None
    try:
        try:
            text = script.read_text(encoding="utf-8")
        except OSError as exc:
            sys.stderr.write(f"trimtok: cannot read wrapper script: {exc}\n")
            return 1

        meta = _parse_meta(text)
        raw_cmd = meta.get("raw_cmd", "")
        session_id = meta.get("sid", "")
        pressure = _compute_pressure(meta.get("transcript", ""), session_id=session_id)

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
            proc = subprocess.run(
                exec_cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            sys.stderr.write(f"trimtok: cannot start command: {exc}\n")
            return 1

        combined = (proc.stdout or "") + (proc.stderr or "")
        command = _command_name(text, raw_cmd=raw_cmd)
        compress_cmd = raw_cmd or command
        compressed, stats = combined, {}
        compress_started = time.perf_counter()
        if len(combined) < MIN_CHARS:
            compress_ms = (time.perf_counter() - compress_started) * 1000.0
            if compressed and not compressed.endswith("\n"):
                compressed += "\n"
            sys.stdout.write(compressed)
            sys.stdout.flush()
            _log_fast(command, len(combined), compress_ms)
            return int(proc.returncode or 0)
        try:
            from trimtok import ccr, compress_terminal

            compressed, stats = compress_terminal(
                compress_cmd,
                combined,
                min_chars=MIN_CHARS,
                session_id=session_id,
                pressure=pressure,
                exit_code=proc.returncode,
            )
            if stats.get("gate") == "ok" and not stats.get("lossless_tier0"):
                ref = ccr.put(combined)
                digest = stats.get("digest")
                if ref and digest:
                    compressed = compressed.replace(f"#{digest}", ref)
                elif not ref:
                    compressed = combined
        except Exception as exc:  # never lose the real output on a compressor bug
            sys.stderr.write(f"trimtok: compression skipped ({exc})\n")
            compressed = combined
        compress_ms = (time.perf_counter() - compress_started) * 1000.0

        if compressed and not compressed.endswith("\n"):
            compressed += "\n"
        sys.stdout.write(compressed)
        sys.stdout.flush()
        _log(command, combined, stats, compress_ms)
        return int(proc.returncode or 0)
    finally:
        # Clean up ephemeral hook wrapper scripts so temp dir never accumulates clutter.
        if script.parent.name == "trimtok-agy-hooks" and script.name.startswith("cmd_"):
            try:
                script.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
