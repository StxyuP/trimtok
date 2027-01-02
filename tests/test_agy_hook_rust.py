"""Differential parity test: Rust `trimtok-hook` vs the Python AGY hook scripts.

Runs `rust/hook-parity/check.py` as a subprocess (each hook invocation happens
inside the oracle, in its own isolated sandbox) and asserts the oracle's
`N/N identical` line. Skips cleanly when the hook binary has not been built
(`python scripts/build_hook.py`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ORACLE = ROOT / "rust" / "hook-parity" / "check.py"
BIN = ROOT / "agy-plugin" / "bin" / ("trimtok-hook.exe" if sys.platform == "win32" else "trimtok-hook")


def _safe_tmp_root() -> Path:
    """A temp dir that is guaranteed to sit outside the repository."""
    candidates = [Path(tempfile.gettempdir()), Path.home(), Path("/tmp")]
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if not cand.is_dir():
            continue
        if resolved == ROOT or ROOT in resolved.parents:
            continue
        return Path(tempfile.mkdtemp(prefix="tt-hook-parity-test-", dir=str(cand)))
    raise RuntimeError("no temp directory outside the repository")


def _isolated_hook_env(sb: Path) -> dict[str, str]:
    """Build an isolated env for trimtok-hook with HOME/state/tmp inside sb."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRIMTOK_")}
    home = sb / "home"
    home.mkdir(parents=True, exist_ok=True)
    for k, p in (
        ("HOME", home),
        ("USERPROFILE", home),
        ("TRIMTOK_AGY_STATE_DIR", sb / "state"),
        ("TRIMTOK_GEMINI_ROOT", sb / "gemini"),
        ("PLUGIN_DATA", sb / "plugin_data"),
        ("TMPDIR", sb / "tmp"),
        ("TEMP", sb / "tmp"),
        ("TMP", sb / "tmp"),
    ):
        p.mkdir(parents=True, exist_ok=True)
        env[k] = str(p)
    env["TRIMTOK_PYTHON"] = sys.executable
    return env


def test_agy_hook_rust_matches_python_oracle() -> None:
    """The native hook binary must be byte-for-byte equivalent to the Python hooks."""
    if not BIN.is_file():
        pytest.skip(f"hook binary not built: {BIN} (run: python scripts/build_hook.py)")
    assert ORACLE.is_file(), f"missing oracle: {ORACLE}"

    tmp_root = _safe_tmp_root()
    try:
        env = dict(os.environ)
        env["TMPDIR"] = env["TEMP"] = env["TMP"] = str(tmp_root)
        proc = subprocess.run(
            [sys.executable, str(ORACLE), "--quick"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            check=False,
        )
        out = proc.stdout or ""
        tail = "\n".join(out.strip().splitlines()[-12:])
        assert proc.returncode == 0, f"oracle exited {proc.returncode}:\n{tail}"
        match = re.search(r"^(\d+)/(\d+) identical$", out, re.MULTILINE)
        assert match, f"oracle printed no 'N/N identical' line:\n{tail}"
        identical, total = int(match.group(1)), int(match.group(2))
        assert total >= 20, f"quick corpus too small: {total} payloads"
        assert identical == total, f"{identical}/{total} identical:\n{tail}"
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_rust_read_gate_native_ccr_put_and_python_get() -> None:
    """Native read-gate lockfile, spill, and outline gates persist CCR refs readable by Python."""
    if not BIN.is_file():
        pytest.skip(f"hook binary not built: {BIN} (run: python scripts/build_hook.py)")

    from trimtok.ccr import close as ccr_close, get as ccr_get

    tmp_root = _safe_tmp_root()
    try:
        env = _isolated_hook_env(tmp_root)
        ccr_dir = tmp_root / "home" / ".trimtok"
        lock_file = tmp_root / "package-lock.json"
        lock_txt = "{\n" + ",\n".join(f'  "pkg_{i}": "1.0.{i}"' for i in range(400)) + "\n}\n"
        lock_file.write_text(lock_txt, encoding="utf-8")

        payload = json.dumps({
            "conversationId": "conv-native-rg",
            "stepIdx": 1,
            "toolCall": {"name": "read_file", "args": {"Path": str(lock_file)}},
        })
        proc = subprocess.run(
            [str(BIN), "read-gate"],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        resp = json.loads(proc.stdout)
        assert resp["decision"] == "deny"
        m = re.search(r"CCR ref: (#c[0-9A-Za-z]+)", resp["reason"])
        assert m, resp["reason"]
        assert ccr_get(m.group(1), dir=ccr_dir) == lock_txt
        ccr_close(ccr_dir)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_rust_run_native_inline_cap_persists_thai_ccr() -> None:
    """Native trimtok-hook run enforces <=8.8KB cap on <8192-char Thai output with CCR ref."""
    if not BIN.is_file():
        pytest.skip(f"hook binary not built: {BIN} (run: python scripts/build_hook.py)")

    from trimtok.ccr import close as ccr_close, get as ccr_get

    tmp_root = _safe_tmp_root()
    try:
        env = _isolated_hook_env(tmp_root)
        ccr_dir = tmp_root / "home" / ".trimtok"
        emitter = tmp_root / "emit.py"
        emitter.write_text(
            "for i in range(180): print(f'row-{i:03d} ' + '\\u0e01'*25)\n",
            encoding="utf-8",
        )
        expected_raw = "\n".join(f"row-{i:03d} " + ("\u0e01" * 25) for i in range(180))
        script = tmp_root / "cmd.ps1"
        raw_cmd = f'"{sys.executable}" "{emitter}"'
        meta = json.dumps({"sid": "conv-inline", "transcript": "", "raw_cmd": raw_cmd})
        script.write_text(f"# __tt_meta__ {meta}\n{raw_cmd}\n", encoding="utf-8-sig")

        proc = subprocess.run(
            [str(BIN), "run", str(script), str(tmp_root)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert len(proc.stdout.strip().encode("utf-8")) <= 8800
        assert "[tt:inline_cap" in proc.stdout
        m = re.search(r"(#c[0-9A-Za-z]+)", proc.stdout)
        assert m, proc.stdout
        stored = ccr_get(m.group(1), dir=ccr_dir)
        assert stored is not None and stored.strip() == expected_raw
        ccr_close(ccr_dir)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
