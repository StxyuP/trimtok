"""Focused unit tests for lean zero-LLM handoff extraction."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from trimtok.handoff import build_handoff_from_text, redact_secrets


class HandoffTests(unittest.TestCase):
    """Cover security, live refs, passed/failed checks, goal, carry-over, Thai safety, and byte cap."""

    def test_redacts_secret_tokens(self) -> None:
        raw = "token=sk-1234567890abcdef1234567890 and ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ12"
        clean, count = redact_secrets(raw)
        self.assertEqual(count, 2)
        self.assertNotIn("sk-1234567890", clean)
        self.assertNotIn("ghp_ABCDEF", clean)
        self.assertEqual(clean.count("[REDACTED_SECRET]"), 2)

    def test_filters_refs_against_live_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "trimtok_ccr_v2.sqlite3"
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE chunks (sha TEXT PRIMARY KEY, alias TEXT UNIQUE, content BLOB, created_at REAL, pinned INTEGER)")
            con.execute("INSERT INTO chunks VALUES ('abc', '#c1', X'', 0.0, 0)")
            con.commit()
            con.close()
            lines = [
                json.dumps({"type": "PLANNER_RESPONSE", "content": "See #c1 and #comparison and #cbd5e1 and #c99"}),
            ]
            res = build_handoff_from_text("\n".join(lines), db_path=db, include_git=False)
            self.assertEqual(res["liveRefs"], ["#c1"])
            self.assertNotIn("#comparison", res["markdown"])
            self.assertNotIn("#cbd5e1", res["markdown"])

    def test_separates_passed_checks_and_real_nonzero_errors(self) -> None:
        lines = [
            json.dumps({"type": "GENERIC", "exit_code": 0, "content": "fault_lines: list[str] = []\nDECISIONS: - pushed a576aa1..c73d481\n5 passed in 0.16s\n166/166 identical"}),
            json.dumps({"type": "GENERIC", "exit_code": 1, "content": "Traceback (most recent call last):\n+ s = \"error\"\nSyntaxError: bad"}),
        ]
        res = build_handoff_from_text("\n".join(lines), include_git=False)
        self.assertEqual(res["passedCount"], 2)
        self.assertEqual(res["errorsCount"], 1)
        self.assertIn("5 passed in 0.16s", res["markdown"])
        self.assertIn("166/166 identical", res["markdown"])
        self.assertNotIn("DECISIONS:", res["markdown"])
        self.assertIn("SyntaxError: bad", res["markdown"])
        self.assertNotIn("fault_lines", res["markdown"])
        self.assertNotIn('+ s = "error"', res["markdown"])

    def test_drops_urls_and_skips_thai_midword_fragment(self) -> None:
        lines = [
            json.dumps({
                "type": "PLANNER_RESPONSE",
                "content": (
                    "Badge https://img.shields.io/badge/x-y and file [handoff.py](file:///C:/repo/trimtok/handoff.py) committed `a1b2c3d`.\n"
                    "ืออยากย้ายไป fresh chat → commit `a1b2c3d`"
                ),
                "input_tokens": 12000,
                "cache_read_tokens": 80000,
            }),
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nbuild handoff\n</USER_REQUEST>"}),
        ]
        res = build_handoff_from_text("\n".join(lines), source_id="abcd1234-test", include_git=False)
        self.assertIn("WAIT FOR USER", res["markdown"])
        active_files = res["markdown"].split("## Active Files")[1]
        self.assertIn("handoff.py", active_files)
        self.assertNotIn("img.shields", active_files)
        self.assertNotIn("file:///", res["markdown"])
        self.assertNotIn("ืออยากย้าย", res["markdown"])
        self.assertEqual(res["ctxTokens"], 92000)

    def test_goal_and_carried_over_anchor(self) -> None:
        lines = [
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n# Handoff (prev1234 · ~190k tok)\n\n## Next Goal\n- Ship Phase 1\n</USER_REQUEST>"}),
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nverify tests\n</USER_REQUEST>"}),
        ]
        res = build_handoff_from_text("\n".join(lines), goal="Run release tag", include_git=False)
        self.assertIn("## Next Goal\n- Run release tag", res["markdown"])
        self.assertIn("Execute the Next Goal below", res["markdown"])
        self.assertNotIn("WAIT FOR USER", res["markdown"])
        self.assertIn("## Carried Over\n- # Handoff (prev1234 · ~190k tok) — prev goal: Ship Phase 1", res["markdown"])

    def test_enforces_utf8_byte_cap(self) -> None:
        lines = [
            json.dumps({"type": "USER_INPUT", "content": f"<USER_REQUEST>\nคำขอที่ {i} " + ("ก" * 120) + "\n</USER_REQUEST>"})
            for i in range(10)
        ]
        res = build_handoff_from_text("\n".join(lines), max_bytes=900, include_git=False)
        self.assertLessEqual(len(res["markdown"].encode("utf-8")), 900)


if __name__ == "__main__":
    unittest.main()
