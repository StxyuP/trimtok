"""T5 guard: every shipped fold is retrievable or verbatim (no CCR for tier0)."""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path

# Isolate CCR before trimtok import: default_dir() reads TRIMTOK_DATA_DIR
# (trimtok/ccr.py:59) — TRIMTOK_HOME is never consulted. setUp swaps in a
# fresh dir per test; tearDown restores whatever was there before.
os.environ.setdefault("TRIMTOK_DATA_DIR", tempfile.mkdtemp(prefix="t5guard-"))
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trimtok.ccr import get as ccr_get
from trimtok.core import _tier0_small
from trimtok.dedup import micro_minify_tool
from trimtok.toon_codec import decode as toon_decode

# CCR aliases start at #c1 in a fresh store (ccr.py:466 f"#c{_to_base62(seq)}"),
# so a {4,} floor silently misses every early ref — the exact false-negative
# this guard exists to catch. Two chars minimum keeps plain "# " headings out.
REF_RE = re.compile(r"#([0-9a-zA-Z]{2,})")


def _resolves(out: str, raw: str) -> bool:
    """True when a #ref printed in the shipped text resolves to the exact raw."""

    return any(ccr_get(r) == raw for r in REF_RE.findall(out))


def _canon_lines(s: str) -> list[str]:
    return [" ".join(ln.split()) for ln in s.splitlines()
            if " ".join(ln.split()) and not ln.lstrip().startswith("[tt:")]


class Tier0SmallGuardTest(unittest.TestCase):
    def setUp(self) -> None:
        # Fresh CCR dir per test so a resolution cannot be borrowed from a sibling.
        self._home = tempfile.mkdtemp(prefix="t5tier0-")
        self._prev = os.environ.get("TRIMTOK_DATA_DIR")
        os.environ["TRIMTOK_DATA_DIR"] = self._home

    def tearDown(self) -> None:
        if self._prev is None:
            os.environ.pop("TRIMTOK_DATA_DIR", None)
        else:
            os.environ["TRIMTOK_DATA_DIR"] = self._prev

    def test_repeated_lines_fold_via_finalize_is_retrievable(self) -> None:
        """_tier0_small ships lossy bytes; the hook's _finalize must store raw."""
        import trimtok

        raw = ("alpha beta gamma delta epsilon zeta eta theta iota kappa\n" * 12) \
            + "tail unique content line here for testing purposes now ok\n"
        out = trimtok._on_transform(command="cat x", output=raw, session_id="t5g1")
        self.assertIsNotNone(out)
        assert out is not None
        self.assertNotEqual(out, raw)
        self.assertTrue(_resolves(out, raw),
                        f"shipped fold carries no resolving ref: {out[:120]!r}")

    def test_tier0_clean_branch_is_semantically_lossless(self) -> None:
        """The tier0=True branch (strip_ansi+hygiene only) keeps every content line."""
        raw = ("line with trailing spaces   \n\n\n\nsecond line here ok fine\n" * 10)
        out, stats = _tier0_small(raw, None, time.perf_counter())
        self.assertTrue(stats.get("lossless_tier0"), f"expected tier0 clean branch, got {stats}")
        self.assertEqual(_canon_lines(raw), _canon_lines(out))


class MicroLaneGuardTest(unittest.TestCase):
    def test_toon_micro_round_trips(self) -> None:
        """Micro TOON lane claims lossless_tier0; decode(encode(x)) must equal x."""
        raw = json.dumps(
            [{"id": i, "name": "item-%d" % i, "v": "x" * 40} for i in range(40)],
            indent=2,
        )
        out, stats = micro_minify_tool(raw, "t5g-micro", time.perf_counter())
        self.assertEqual(stats.get("gate"), "ok")
        self.assertTrue(stats.get("lossless_tier0"))
        decoded, err = toon_decode(out)
        self.assertIsNone(err, f"micro TOON must decode cleanly: {err}")
        self.assertEqual(decoded, json.loads(raw))

    def test_minified_micro_parses_equal(self) -> None:
        raw = json.dumps(
            {"a": [1, 2, 3], "b": {"deep": "value " * 60}, "c": list(range(50))},
            indent=2,
        )
        out, stats = micro_minify_tool(raw, "t5g-micro2", time.perf_counter())
        self.assertEqual(stats.get("gate"), "ok")
        self.assertTrue(stats.get("lossless_tier0"))
        self.assertEqual(json.loads(out), json.loads(raw))


if __name__ == "__main__":
    unittest.main()
