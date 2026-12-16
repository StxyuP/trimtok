"""Shared runner for the port-parity oracle.

Runs the current trimtok implementation over the eval corpus with **no
deadline**, so the output depends only on the code and never on machine speed.
`oracle.py` freezes these bytes, `check.py` gates against them; both use this
runner, so a green gate means the implementation still produces the frozen
bytes.

One fresh CCR data dir per process, matching eval/eval_real.py. Set TMPDIR to a
scratch dir before running -- an unset TMPDIR makes tempfile land in the repo
root, which is how the test debris got there.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "eval" / "corpus"

sys.path.insert(0, str(ROOT))

_DATA = Path(tempfile.mkdtemp(prefix="tt-parity-"))
if ROOT in _DATA.parents:
    raise SystemExit(
        f"CCR data dir landed inside the repo ({_DATA}).\n"
        'Set TMPDIR to a scratch dir first, e.g. TMPDIR="C:/Users/gugmn/AppData/Local/hermes/cache/scratch".'
    )
os.environ["TRIMTOK_DATA_DIR"] = str(_DATA)

import trimtok as tt  # noqa: E402
from trimtok.core import compress_terminal  # noqa: E402


def payloads() -> list[tuple[str, dict]]:
    """(payload id, corpus item) for every eval corpus file, in stable order."""
    return [(p.stem, json.loads(p.read_text(encoding="utf-8"))) for p in sorted(CORPUS.glob("*.json"))]


def run_one(pid: str, item: dict) -> tuple[str, dict]:
    """Compressed output + stats (timing dropped) for one payload."""
    content = item["content"]
    if item["kind"] == "terminal":
        out, stats = compress_terminal(
            item["args"].get("cmd") or pid, content, session_id=pid, deadline=None
        )
    else:
        out, stats = tt.compress_tool_result(
            item["tool"], content, args=item["args"] or None, session_id=pid, deadline=None
        )
    if not isinstance(out, str):
        out = content
    return out, {k: v for k, v in stats.items() if k != "ms"}


def run_all() -> dict[str, tuple[str, dict]]:
    return {pid: run_one(pid, item) for pid, item in payloads()}
