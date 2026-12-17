"""Golden-vector replay for unwrap_numbered_lines (Phase 2d)."""

from __future__ import annotations

import json
import random
from pathlib import Path

from trimtok.dedup import _unwrap_numbered_lines
from trimtok.dedup_file_lane import _NUMBERED_LINE_RE
from trimtok.signals import _FAST

VECTORS = Path(__file__).resolve().parents[1] / "eval" / "vectors" / "unwrap_numbered.json"


def test_vectors_match_rust_entry_point() -> None:
    cases = json.loads(VECTORS.read_text(encoding="utf-8"))["cases"]
    assert cases
    for c in cases:
        body, prefixes, nos, headers, footers = _unwrap_numbered_lines(c["text"])
        assert (body, prefixes, nos, headers, footers) == (
            c["body"], c["prefixes"], c["line_nos"], c["headers"], c["footers"]
        ), c["text"]


def test_wrapper_parses_unicode_digits_and_big_numbers() -> None:
    text = "\n".join(["1|a", "2|b", "\u0663|c", "999999999999999999999999|d"])
    body, prefixes, nos, _, _ = _unwrap_numbered_lines(text)
    assert nos == [1, 2, 3, 999999999999999999999999]
    assert body == "a\nb\nc\nd"


def test_rust_gate_matches_spec_regex() -> None:
    """The Rust numbered-line gate agrees with the spec regex on random lines."""
    rng = random.Random(20261220)
    pool = ["1|a", "  22|b", "\t3|c", "x", "", "\u0663|d", "4 |e", "5|", "12|  lead"]
    for _ in range(5_000):
        text = "\n".join(rng.choice(pool) for _ in range(rng.randint(4, 8)))
        body, prefixes, nos, _, _ = _unwrap_numbered_lines(text)
        lines = text.split("\n")
        matches = [ln for ln in lines if _NUMBERED_LINE_RE.match(ln)]
        if nos is None:
            assert body == text
        else:
            assert matches, text
            assert prefixes and nos and len(prefixes) == len(nos)


def test_batch_entry_point_is_rust() -> None:
    body, prefixes, nos, headers, footers = _FAST.unwrap_numbered_lines("1|a\n2|b\n3|c\n4|d")
    assert (body, prefixes, nos, headers, footers) == ("a\nb\nc\nd", ["1|", "2|", "3|", "4|"], ["1", "2", "3", "4"], [], [])
