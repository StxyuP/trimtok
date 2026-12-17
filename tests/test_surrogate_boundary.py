"""Golden-vector replay for the surrogate boundary decoder (Phase 2e).

The vectors were frozen from CPython's `encode("utf-8", "replace")` path before
`signals._surrogate_safe` was removed; the Rust entry points must produce the
same bytes directly from lists that still carry lone surrogates.
"""

from __future__ import annotations

import json
from pathlib import Path

from trimtok.signals import _FAST

VECTORS = Path(__file__).resolve().parents[1] / "eval" / "vectors" / "surrogate_boundary.json"


def _cases() -> list[dict]:
    return json.loads(VECTORS.read_text(encoding="utf-8"))["cases"]


def test_normalize_batch_replaces_lone_surrogates_with_question_mark() -> None:
    assert _FAST.normalize_batch(["a\ud800b"]) == ["a?b"]
    assert _FAST.normalize_batch(["\ud83d\ude00ok"]) == ["??ok"]
    assert _FAST.normalize_batch(["plain"]) == ["plain"]


def test_vectors_match_rust_entry_points() -> None:
    cases = _cases()
    assert cases
    for case in cases:
        lines = case["lines"]
        assert _FAST.normalize_batch(lines) == case["normalize"], lines
        assert _FAST.fault_sig_batch(lines) == case["fault_sig"], lines
        assert _FAST.fault_batch(lines) == case["fault"], lines
        assert [_FAST.is_exempt(x) for x in lines] == case["exempt"], lines


def test_signals_has_no_python_surrogate_sanitizer() -> None:
    from trimtok import signals

    assert not hasattr(signals, "_surrogate_safe")
