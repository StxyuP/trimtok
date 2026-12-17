"""The core error type maps back to the original Python exception (Q2).

`TtError::Deadline` must re-raise the exact TimeoutError the deadline object
raised (message included), and `group_search_hits` keeps its fail-open contract.
"""

from __future__ import annotations

import pytest

from trimtok.signals import _FAST


class _AlwaysTimeout:
    def __init__(self) -> None:
        self.calls = 0

    def check(self) -> None:
        self.calls += 1
        raise TimeoutError("Trimtok deadline exceeded (0.1ms)")


class _TickAfter:
    """Raises on the N-th check so the loop has already started."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.calls = 0

    def check(self) -> None:
        self.calls += 1
        if self.calls >= self.n:
            raise TimeoutError("Trimtok deadline exceeded (0.1ms)")


def test_fold_repeats_reraises_the_original_timeout_error() -> None:
    flagged = [("a long enough line to normalize here", False)] * 4
    with pytest.raises(TimeoutError, match=r"Trimtok deadline exceeded \(0\.1ms\)"):
        _FAST.fold_repeats(flagged, _AlwaysTimeout())


def test_fold_templates_reraises_the_original_timeout_error() -> None:
    flagged = [("a long enough line to normalize here", False)] * 4
    dl = _AlwaysTimeout()
    with pytest.raises(TimeoutError, match=r"Trimtok deadline exceeded \(0\.1ms\)"):
        _FAST.fold_templates(flagged, dl)
    assert dl.calls >= 1


def test_no_deadline_is_fine() -> None:
    flagged = [("x" * 40, False)] * 4
    out, hidden = _FAST.fold_repeats(flagged, None)
    assert hidden == 3 and out[1][0] == "[repeated 3x]"


def test_group_search_hits_fails_open_on_deadline() -> None:
    text = "\n".join(f"src/file_{i}.py:{i}: hit line {i}" for i in range(40))
    out, saved = _FAST.group_search_hits(text, "owner", _AlwaysTimeout())
    assert out == text and saved == 0
