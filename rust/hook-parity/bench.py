"""Wall-clock cost of one AGY hook invocation: Python script vs `trimtok-hook`.

    python rust/hook-parity/bench.py [runs]

Spawns each hook as a real subprocess (the same way Antigravity does), in an
isolated HOME / state dir / gemini root, over the two payloads the Phase 4a
baseline was measured with:

  * pre-invocation with a 105k-token transcript (reads the transcript tail,
    touches conversation state, emits a tip)
  * pre-tool-use for `run_command pytest -q` (writes the wrapper script and
    rewrites the command line)

Prints best and median wall time per implementation.
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "agy-plugin"
SCRIPTS_DIR = PLUGIN_DIR / "scripts"
BIN = PLUGIN_DIR / "bin" / ("trimtok-hook.exe" if sys.platform == "win32" else "trimtok-hook")


def _env(sandbox: Path, *, for_rust: bool) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRIMTOK_")}
    for key in ("HOME", "USERPROFILE", "PLUGIN_DATA", "GEMINI_HOME", "PWD", "PYTHONPATH"):
        env.pop(key, None)
    home = sandbox / "home"
    home.mkdir(parents=True, exist_ok=True)
    for key, sub in (
        ("HOME", home),
        ("USERPROFILE", home),
        ("TRIMTOK_AGY_STATE_DIR", sandbox / "state"),
        ("TRIMTOK_GEMINI_ROOT", sandbox / "gemini"),
        ("PLUGIN_DATA", sandbox / "plugin_data"),
        ("TMPDIR", sandbox / "tmp"),
        ("TEMP", sandbox / "tmp"),
        ("TMP", sandbox / "tmp"),
    ):
        Path(sub).mkdir(parents=True, exist_ok=True)
        env[key] = str(sub)
    if for_rust:
        env["TRIMTOK_PYTHON"] = sys.executable
    return env


def _time_run(cmd: list[str], payload: bytes, sandbox: Path, for_rust: bool) -> float:
    env = _env(sandbox, for_rust=for_rust)
    started = time.perf_counter()
    proc = subprocess.run(
        cmd,
        input=payload,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(PLUGIN_DIR),
        env=env,
        check=False,
    )
    elapsed = (time.perf_counter() - started) * 1000.0
    if proc.returncode != 0:
        raise SystemExit(f"command failed ({proc.returncode}): {cmd}")
    return elapsed


def _pre_invocation_payload(sandbox: Path, conv_id: str) -> bytes:
    transcript = sandbox / "transcripts" / "transcript_full.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    created = (datetime.now(timezone.utc) - timedelta(seconds=10.1)).isoformat()
    row = {"input_tokens": 5_000, "cache_read_tokens": 100_000, "model": "gemini-pro", "created_at": created}
    transcript.write_text(json.dumps(row) + "\n", encoding="utf-8")
    payload = {"conversationId": conv_id, "transcriptPath": str(transcript).replace("\\", "/")}
    return json.dumps(payload).encode("utf-8")


def _pre_tool_payload(sandbox: Path) -> bytes:
    work = sandbox / "work"
    work.mkdir(parents=True, exist_ok=True)
    payload = {
        "conversationId": "conv-bench",
        "stepIdx": 1,
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "pytest -q", "Cwd": str(work).replace("\\", "/")},
        },
    }
    return json.dumps(payload).encode("utf-8")


def _summarise(label: str, times: list[float]) -> str:
    best = min(times)
    med = statistics.median(times)
    runs = " ".join(f"{t:.0f}" for t in times)
    return f"{label:<28} best {best:6.0f} ms  median {med:6.0f} ms   runs: {runs}"


def main() -> int:
    runs = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    if not BIN.is_file():
        print(f"missing binary: {BIN} -- run: python scripts/build_hook.py")
        return 2
    tmp_root = Path(tempfile.mkdtemp(prefix="tt-hook-bench-"))
    try:
        for title, hook, script, make_payload in (
            ("pre-invocation (105k transcript)", "pre-invocation", "agy_pre_invocation.py", _pre_invocation_payload),
            ("pre-tool-use (run_command pytest)", "pre-tool-use", "agy_pre_tool_use.py", lambda sb, _cid: _pre_tool_payload(sb)),
        ):
            print(f"\n== {title}")
            py_times: list[float] = []
            rs_times: list[float] = []
            for i in range(runs):
                py_sb = tmp_root / f"{hook}-py-{i}"
                py_sb.mkdir(parents=True, exist_ok=True)
                payload = make_payload(py_sb, f"conv-bench-py-{i}")
                py_times.append(
                    _time_run([sys.executable, str(SCRIPTS_DIR / script)], payload, py_sb, for_rust=False)
                )
                rs_sb = tmp_root / f"{hook}-rs-{i}"
                rs_sb.mkdir(parents=True, exist_ok=True)
                payload = make_payload(rs_sb, f"conv-bench-rs-{i}")
                rs_times.append(_time_run([str(BIN), hook], payload, rs_sb, for_rust=True))
            print(_summarise("python scripts/" + script, py_times))
            print(_summarise("bin/trimtok-hook " + hook, rs_times))
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
