"""Differential parity test: Rust `trimtok-hook` vs the Python AGY hook scripts.

Runs `rust/hook-parity/check.py` as a subprocess (each hook invocation happens
inside the oracle, in its own isolated sandbox) and asserts the oracle's
`N/N identical` line. Skips cleanly when the hook binary has not been built
(`python scripts/build_hook.py`).
"""

from __future__ import annotations

import os
import re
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


def test_agy_hook_rust_matches_python_oracle() -> None:
    """The native hook binary must be byte-for-byte equivalent to the Python hooks."""
    if not BIN.is_file():
        pytest.skip(f"hook binary not built: {BIN} (run: python scripts/build_hook.py)")
    assert ORACLE.is_file(), f"missing oracle: {ORACLE}"

    tmp_root = _safe_tmp_root()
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
