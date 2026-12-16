"""Regression tests for two context_engine gaps fixed in t4.

1. clone_for_agent dropped emergency_single_* config, compression_count and
   anti-thrash/backoff state, so cloned engines silently reset behavior.
2. memory_context was threaded compress() -> _tier2_compact_middle() ->
   _build_handoff_message() but never interpolated into the checkpoint body,
   so provider memory context vanished on every Tier-2 compaction.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("TRIMTOK_DATA_DIR", tempfile.mkdtemp(prefix="tt-t4-"))

from trimtok.context_engine import TrimtokContextEngine  # noqa: E402


class TestClonePreservesStateAndConfig(unittest.TestCase):
    def test_clone_for_agent_preserves_emergency_config_and_counters(self) -> None:
        engine = TrimtokContextEngine(
            emergency_single_ratio=0.11,
            emergency_single_tokens=4242,
        )
        engine.compression_count = 3
        engine._ineffective_compression_count = 1
        engine._anti_thrash_unblock_at = 123.5
        engine._structural_no_op_backoff_until = 456.5
        engine._structural_no_op_msg_count = 9

        cloned = engine.clone_for_agent()

        self.assertAlmostEqual(cloned.emergency_single_ratio, 0.11)
        self.assertEqual(cloned.emergency_single_tokens, 4242)
        self.assertEqual(cloned.compression_count, 3)
        self.assertEqual(cloned._ineffective_compression_count, 1)
        self.assertAlmostEqual(cloned._anti_thrash_unblock_at, 123.5)
        self.assertAlmostEqual(cloned._structural_no_op_backoff_until, 456.5)
        self.assertEqual(cloned._structural_no_op_msg_count, 9)


class TestMemoryContextInHandoff(unittest.TestCase):
    def test_build_handoff_message_includes_memory_context(self) -> None:
        engine = TrimtokContextEngine()
        middle = [
            {"role": "user", "content": "please refactor the parser module"},
            {"role": "assistant", "content": "working on it now"},
        ]
        msg = engine._build_handoff_message(
            middle, memory_context="MEMORY-MARKER-42: user prefers terse replies"
        )
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertIn("MEMORY-MARKER-42", str(msg["content"]))
        self.assertIn("## Memory Context", str(msg["content"]))

    def test_build_handoff_message_without_memory_context_has_no_section(self) -> None:
        engine = TrimtokContextEngine()
        middle = [{"role": "user", "content": "hello world this is a turn"}]
        msg = engine._build_handoff_message(middle, memory_context="")
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertNotIn("## Memory Context", str(msg["content"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
