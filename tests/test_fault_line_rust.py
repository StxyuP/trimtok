"""Parity guards for the Rust scalar fault classifier (Phase 2b)."""

from __future__ import annotations

import pytest

from trimtok import signals
from trimtok.signals import is_fault_line


@pytest.mark.parametrize(
    "line, want",
    [
        ("Traceback (most recent call last):", True),
        ("FAILED", True),
        ("no error FAILED ", True),
        ("PASS FAILED to write", True),
        ("no error", False),
        ("error-handling policy", False),
        ("PASS test_x", False),
        # Python \\b: a combining mark (Mn) is not a word char, so the
        # case-insensitive FooError branch still matches after it.
        ("\u0e35errorerrorserror-handling", True),
        # the group tail (?![A-Za-z0-9_]) still applies after a merged lookahead
        ("AssertionErrorfailed", False),
        ("http/1.1 500x", False),
        ("http/1.1 500", True),
        ("status=500 x", True),
        ("GET /x HTTP/1.1 502", True),
        ("123: 0xabc", True),
        ("  at foo.js:1:1", True),
        # CPython str.lower() expands U+0130 to "i\\u0307", so the hint prefilter
        # rejects a line the (?i) error regex alone would match.
        ("fa\u0130lure\u017f ", False),
        ("k\u0130lled", False),
        # Python \\s includes U+001C..U+001F
        ("\x1cERROR: x", True),
        ("error\ud800", True),
        ("", False),
    ],
)
def test_is_fault_line_matches_cpython(line: str, want: bool) -> None:
    assert is_fault_line(line) is want


def test_scalar_fault_path_is_rust_owned() -> None:
    assert not hasattr(signals, "_compute_fault")
    assert not hasattr(signals, "_ERROR_RE")
    assert not hasattr(signals, "looks_suspicious")
