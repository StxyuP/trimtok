"""Golden-vector replay for the Rust fold loops (Phase 2c).

Vectors were frozen from the pre-port Python `core._fold_templates` /
`core._fold_repeats`; the Rust entry points must return the same folded list,
hidden count and (for templates) group count.
"""

from __future__ import annotations

import json
from pathlib import Path

from trimtok import core
from trimtok.signals import _FAST

VECTORS = Path(__file__).resolve().parents[1] / "eval" / "vectors" / "fold_templates_repeats.json"


def _cases() -> list[dict]:
    return json.loads(VECTORS.read_text(encoding="utf-8"))["cases"]


def _flagged(raw: list) -> list[tuple[str, bool]]:
    return [(line, important) for line, important in raw]


def test_fold_templates_vectors() -> None:
    cases = _cases()
    assert cases
    for case in cases:
        flagged = _flagged(case["flagged"])
        got = _FAST.fold_templates(flagged, None)
        want = case["templates"]
        assert [list(x) for x in got[0]] == want["out"], flagged
        assert (got[1], got[2]) == (want["hidden"], want["groups"]), flagged


def test_fold_repeats_vectors() -> None:
    cases = _cases()
    assert cases
    for case in cases:
        flagged = _flagged(case["flagged"])
        got = _FAST.fold_repeats(flagged, None)
        want = case["repeats"]
        assert [list(x) for x in got[0]] == want["out"], flagged
        assert got[1] == want["hidden"], flagged


def test_core_wrappers_delegate_to_rust() -> None:
    flagged = [("x" * 30, False)] * 4
    out, hidden = core._fold_repeats(flagged)
    assert out[1] == ("[repeated 3x]", False)
    assert hidden == 3
