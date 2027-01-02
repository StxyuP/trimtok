"""Focused unit tests for anchored zero-LLM handoff extraction."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from trimtok.handoff import build_handoff_from_text, redact_secrets


class HandoffTests(unittest.TestCase):
    """Cover security, live refs, AGY exit reconciliation, constraints, file anchors, and byte budgeting."""

    def test_redacts_secret_tokens(self) -> None:
        """Verify credential patterns are replaced before handoff emission."""
        raw = "token=sk-1234567890abcdef1234567890 and ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ12"
        clean, count = redact_secrets(raw)
        self.assertEqual(count, 2)
        self.assertNotIn("sk-1234567890", clean)
        self.assertNotIn("ghp_ABCDEF", clean)
        self.assertEqual(clean.count("[REDACTED_SECRET]"), 2)

    def test_filters_refs_against_live_sqlite(self) -> None:
        """Verify only live CCR aliases survive filtering."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "trimtok_ccr_v2.sqlite3"
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE chunks (sha TEXT PRIMARY KEY, alias TEXT UNIQUE, content BLOB, created_at REAL, pinned INTEGER)")
            con.execute("INSERT INTO chunks VALUES ('abc', '#c1', X'', 0.0, 0)")
            con.commit()
            con.close()
            (Path(td) / "audit.jsonl").write_text(
                json.dumps({"hash": "#c1", "command": "cd repo && pytest -q", "kind": "text"}) + "\n",
                encoding="utf-8",
            )
            lines = [
                json.dumps({"type": "PLANNER_RESPONSE", "content": "See #c1 and #comparison and #cbd5e1 and #c99"}),
            ]
            res = build_handoff_from_text("\n".join(lines), db_path=db, include_git=False)
            self.assertEqual(res["liveRefs"], ["#c1"])
            self.assertIn("#c1 (pytest -q)", res["markdown"])
            self.assertNotIn("#comparison", res["markdown"])
            self.assertNotIn("#cbd5e1", res["markdown"])

    def test_separates_passed_checks_and_real_nonzero_errors(self) -> None:
        """Verify generic JSONL exit_code records keep real passes and errors without noise."""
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

    def test_agy_exit_text_and_background_task_reconciliation(self) -> None:
        """Verify AGY text exit codes resolve matching background failures and drop numeric/PS noise."""
        lines = [
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_a.py"}}]}),
            json.dumps({"type": "GENERIC", "content": 'Tool is running as a background task with task id: abc-123/task-9'}),
            json.dumps({"type": "SYSTEM_MESSAGE", "content": 'Task id "abc-123/task-9" finished with result:\nCommand exited with code 1.\n+ FullyQualifiedErrorId : FakeId\nAssertionError: boom'}),
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_a.py"}}]}),
            json.dumps({"type": "GENERIC", "content": "Command exited with code 0.\n12 passed in 0.5s"}),
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "bad-cmd"}}]}),
            json.dumps({"type": "GENERIC", "content": "Command exited with code 1.\n280\nNameError: missing_x"}),
        ]
        res = build_handoff_from_text("\n".join(lines), include_git=False)
        self.assertEqual(res["resolvedErrorsCount"], 1)
        self.assertEqual(res["errorsCount"], 1)
        self.assertEqual(res["passedCount"], 1)
        self.assertIn("NameError: missing_x", res["markdown"])
        self.assertNotIn("AssertionError: boom", res["markdown"])
        self.assertNotIn("FullyQualifiedErrorId", res["markdown"])
        self.assertNotIn(": 280", res["markdown"])

    def test_filters_failed_summary_from_verified_checks_and_collapses_escaped_paths(self) -> None:
        """Verify chained exit-0 outputs drop failed pytest lines and collapse double backslashes."""
        lines = [
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "edit_file", "args": {"Path": r"C:\\Users\\demo\\repo\\a.py", "Replacement": "def f(): pass"}},
                {"name": "edit_file", "args": {"Path": r"C:\\Users\\demo\\repo\\b.py", "Replacement": "def g(): pass"}},
            ]}),
            json.dumps({"type": "GENERIC", "content": "Command exited with code 0.\n1 failed, 23 passed in 0.71s\n24 passed in 0.53s"}),
        ]
        res = build_handoff_from_text("\n".join(lines), include_git=False)
        self.assertEqual(res["passedCount"], 1)
        self.assertIn("24 passed in 0.53s", res["markdown"])
        self.assertNotIn("1 failed", res["markdown"])
        self.assertIn("root: `C:\\Users\\demo\\repo\\`", res["markdown"])
        self.assertIn("a.py (f), b.py (g)", res["markdown"])
        self.assertNotIn("\\\\", res["markdown"])

    def test_disambiguates_colliding_basenames_and_keeps_hot_read_line_anchor(self) -> None:
        """Verify duplicate basenames retain parent dir and frequent reads keep line-range hints."""
        lines = [
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "read_file", "args": {"Path": r"C:\repo\pkg_a\SKILL.md", "StartLine": 1, "EndLine": 40}},
                {"name": "read_file", "args": {"Path": r"C:\repo\pkg_b\SKILL.md", "StartLine": 10, "EndLine": 60}},
                {"name": "read_file", "args": {"Path": r"C:\repo\pkg_a\SKILL.md", "StartLine": 1, "EndLine": 40}},
            ]}),
        ]
        res = build_handoff_from_text("\n".join(lines), include_git=False)
        self.assertIn("pkg_a/SKILL.md (L1-40)", res["markdown"])
        self.assertIn("pkg_b/SKILL.md (L10-60)", res["markdown"])

    def test_modified_vs_read_files_with_common_root_and_symbols(self) -> None:
        """Verify modified files keep inline touched symbols and factor shared root prefix."""
        lines = [
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "read_file", "args": {"Path": r"C:\repo\app\docs\guide.md"}},
                {"name": "edit_file", "args": {"Path": r"C:\repo\app\src\alpha.py", "Replacement": "def compute_delta(x):\n    return x"}},
                {"name": "write_file", "args": {"Path": r"C:\repo\app\src\beta.py", "Content": "class StateLedger:\n    pass\n"}},
            ]}),
        ]
        res = build_handoff_from_text("\n".join(lines), include_git=False)
        self.assertEqual(res["modifiedCount"], 2)
        self.assertIn("root: `C:\\repo\\app\\src\\`", res["markdown"])
        self.assertIn("alpha.py (compute_delta)", res["markdown"])
        self.assertIn("beta.py (StateLedger)", res["markdown"])
        self.assertIn("## Read Files (hot)", res["markdown"])
        self.assertIn("guide.md", res["markdown"])

    def test_drops_urls_and_skips_thai_midword_fragment(self) -> None:
        """Verify URLs and dangling Thai combining fragments are excluded."""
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
        active_files = res["markdown"].split("## Active Files")[1].split("\n\n## ")[0]
        self.assertIn("handoff.py", active_files)
        self.assertNotIn("img.shields", active_files)
        self.assertNotIn("file:///", res["markdown"])
        self.assertNotIn("ืออยากย้าย", res["markdown"])
        self.assertEqual(res["ctxTokens"], 92000)

    def test_strips_unbalanced_markdown_and_dedupes_constraints(self) -> None:
        """Verify dangling bold markers are stripped and pinned constraints do not repeat in recent requests."""
        lines = [
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nห้ามแก้ schema เดิมโดยเด็ดขาดนะ\n</USER_REQUEST>"}),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "- Verdict: `GO` (แก้ด่วนก่อนเลย)** — test suite"}),
        ]
        res = build_handoff_from_text("\n".join(lines), include_git=False)
        self.assertEqual(res["constraintsCount"], 1)
        self.assertIn("## Hard Constraints (Pinned)", res["markdown"])
        self.assertNotIn("## Recent Requests", res["markdown"])
        for ln in res["markdown"].splitlines():
            self.assertEqual(ln.count("**") % 2, 0, f"unbalanced bold in: {ln}")

    def test_goal_and_carried_over_anchor(self) -> None:
        """Verify explicit Next Goal overrides wait guard and preserves carried-over anchor."""
        lines = [
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n# Handoff (prev1234 · ~190k tok)\n\n## Next Goal\n- Ship Phase 1\n</USER_REQUEST>"}),
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nverify tests\n</USER_REQUEST>"}),
        ]
        res = build_handoff_from_text("\n".join(lines), goal="Run release tag", include_git=False)
        self.assertIn("## Next Goal\n- Run release tag", res["markdown"])
        self.assertIn("Execute the Next Goal below", res["markdown"])
        self.assertNotIn("WAIT FOR USER", res["markdown"])
        self.assertIn("## Carried Over\n- # Handoff (prev1234 · ~190k tok) — prev goal: Ship Phase 1", res["markdown"])

    def test_priority_budget_keeps_refs_and_constraints_under_tight_cap(self) -> None:
        """Verify priority budgeting preserves pinned constraints and live refs without slicing tail."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "trimtok_ccr_v2.sqlite3"
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE chunks (sha TEXT PRIMARY KEY, alias TEXT UNIQUE, content BLOB, created_at REAL, pinned INTEGER)")
            con.execute("INSERT INTO chunks VALUES ('abc', '#c7', X'', 0.0, 0)")
            con.commit()
            con.close()
            lines = [
                json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nห้ามลบ production db\n</USER_REQUEST>"}),
                json.dumps({"type": "GENERIC", "content": "saved ref #c7"}),
            ] + [
                json.dumps({"type": "USER_INPUT", "content": f"<USER_REQUEST>\nคำขอที่ {i} " + ("ก" * 120) + "\n</USER_REQUEST>"})
                for i in range(10)
            ]
            res = build_handoff_from_text("\n".join(lines), max_bytes=900, db_path=db, include_git=False)
            self.assertLessEqual(len(res["markdown"].encode("utf-8")), 900)
            self.assertFalse(res["hardTruncated"])
            self.assertIn("ห้ามลบ production db", res["markdown"])
            self.assertIn("#c7", res["markdown"])

    def test_suggests_title_from_goal_active_step_or_latest_request(self) -> None:
        """Verify auto-title prefers explicit goal, active step, or latest substantive request."""
        # Explicit goal wins.
        lines = [json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nold task\n</USER_REQUEST>"})]
        res_goal = build_handoff_from_text("\n".join(lines), goal="Release v5.16 tag", include_git=False)
        self.assertEqual(res_goal["suggestedTitle"], "Release v5.16 tag")

        # Active in_progress step wins when it is at or after the latest user message.
        step_lines = [
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nปรับระบบตั้งชื่อแชต\n</USER_REQUEST>"}),
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "update_steps", "args": {"steps": [{"title": "Add handoff auto-title", "status": "in_progress"}]}},
            ]}),
        ]
        res_step = build_handoff_from_text("\n".join(step_lines), include_git=False)
        self.assertEqual(res_step["suggestedTitle"], "Add handoff auto-title")

        # Newer user request overrides stale in_progress step; skips slash commands, acks, and fillers.
        req_lines = step_lines + [
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nโอเค ฝากเคลียร์ขยะใน Rustup และ Cargo ด้วย\n</USER_REQUEST>"}),
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nโอเค\n</USER_REQUEST>"}),
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n/trimtok-handoff\n</USER_REQUEST>"}),
        ]
        res_req = build_handoff_from_text("\n".join(req_lines), include_git=False)
        self.assertEqual(res_req["suggestedTitle"], "ฝากเคลียร์ขยะใน Rustup และ Cargo ด้วย")
        self.assertNotIn("/trimtok-handoff", res_req["markdown"])

    def test_suggests_title_fallback_to_modified_files_and_source_id(self) -> None:
        """Verify auto-title falls back to modified files or source id and redacts secrets."""
        file_lines = [
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
                {"name": "edit_file", "args": {"Path": r"C:\repo\trimtok\handoff.py", "Replacement": "def x(): pass"}},
                {"name": "edit_file", "args": {"Path": r"C:\repo\trimtok\__main__.py", "Replacement": "def y(): pass"}},
            ]}),
        ]
        res_files = build_handoff_from_text("\n".join(file_lines), source_id="abcd1234", include_git=False)
        self.assertEqual(res_files["suggestedTitle"], "handoff.py, __main__.py")

        res_empty = build_handoff_from_text("", source_id="deadbeef-999", include_git=False)
        self.assertEqual(res_empty["suggestedTitle"], "Handoff (deadbeef)")

        res_secret = build_handoff_from_text("", goal="fix sk-1234567890abcdef1234567890", include_git=False)
        self.assertNotIn("sk-1234567890", res_secret["suggestedTitle"])
        self.assertIn("[REDACTED_SECRET]", res_secret["suggestedTitle"])

    def test_split_mode_prepends_four_line_contract_and_preserves_bg_tasks(self) -> None:
        """Verify split mode adds a pinned 4-line contract, auto-lists live bg tasks, and redacts secrets."""
        lines = [
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python sync_sonniss.py"}}]}),
            json.dumps({"type": "GENERIC", "content": "Tool is running as a background task with task id: abc-999/task-7"}),
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nห้ามลบ log กลางทาง\n</USER_REQUEST>"}),
        ] + [
            json.dumps({"type": "USER_INPUT", "content": f"<USER_REQUEST>\nงานเก่าที่ {i} " + ("ก" * 120) + "\n</USER_REQUEST>"})
            for i in range(6)
        ]
        res = build_handoff_from_text(
            "\n".join(lines),
            source_id="split1234",
            split=True,
            intent="Fix streaming in run.rs with sk-1234567890abcdef1234567890",
            owns="rust/trimtok-hook/src/run.rs",
            done_when="cargo test + hook parity PASSED",
            max_bytes=950,
            include_git=False,
        )
        self.assertTrue(res["split"])
        self.assertEqual(len(res["activeBgTasks"]), 1)
        self.assertIn("abc-999/task-7", res["activeBgTasks"][0])
        md = res["markdown"]
        self.assertLessEqual(len(md.encode("utf-8")), 950)
        self.assertIn("SPLIT WORKER", md)
        self.assertIn("## Split Contract", md)
        self.assertIn("- Intent: Fix streaming in run.rs with [REDACTED_SECRET]", md)
        self.assertIn("- Owns: rust/trimtok-hook/src/run.rs", md)
        self.assertIn("- Do NOT touch: parent room scope; active bg task(s): abc-999/task-7", md)
        self.assertIn("- Done when: cargo test + hook parity PASSED", md)
        self.assertNotIn("sk-1234567890", md)
        self.assertLess(md.index("## Split Contract"), md.index("## Hard Constraints (Pinned)"))

    def test_default_mode_omits_split_contract(self) -> None:
        """Verify non-split handoffs keep exact default structure without Split Contract."""
        res = build_handoff_from_text("", goal="Continue work", include_git=False)
        self.assertFalse(res["split"])
        self.assertNotIn("## Split Contract", res["markdown"])
        self.assertIn("## Next Goal\n- Continue work", res["markdown"])

    def test_split_redacts_goal_and_active_bg_tasks_in_dict(self) -> None:
        """Verify goal and activeBgTasks are redacted before returning in JSON dict."""
        secret = "sk-1234567890abcdef1234567890"
        lines = [
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"curl -H {secret} https://example.com"}}]}),
            json.dumps({"type": "GENERIC", "content": "Tool is running as a background task with task id: abc-1/task-2"}),
        ]
        res = build_handoff_from_text(
            "\n".join(lines),
            goal=f"Deploy with {secret}",
            split=True,
            include_git=False,
        )
        self.assertNotIn(secret, res["goal"])
        self.assertIn("[REDACTED_SECRET]", res["goal"])
        self.assertEqual(len(res["activeBgTasks"]), 1)
        self.assertNotIn(secret, res["activeBgTasks"][0])
        self.assertIn("[REDACTED_SECRET]", res["activeBgTasks"][0])

    def test_split_clears_killed_and_completed_bg_tasks(self) -> None:
        """Verify manage_task kill and completion notices without exit code drop stale tasks."""
        lines = [
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python task_kill.py"}}]}),
            json.dumps({"type": "GENERIC", "content": "Tool is running as a background task with task id: aaa-1/task-1"}),
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python task_done.py"}}]}),
            json.dumps({"type": "GENERIC", "content": "Tool is running as a background task with task id: aaa-1/task-2"}),
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python task_live.py"}}]}),
            json.dumps({"type": "GENERIC", "content": "Tool is running as a background task with task id: aaa-1/task-3"}),
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "manage_task", "args": {"Action": "kill", "TaskId": "aaa-1/task-1"}}]}),
            json.dumps({"type": "SYSTEM_MESSAGE", "content": 'Task id "aaa-1/task-2" finished with result: done'}),
        ]
        res = build_handoff_from_text("\n".join(lines), split=True, include_git=False)
        self.assertEqual(len(res["activeBgTasks"]), 1)
        self.assertIn("aaa-1/task-3", res["activeBgTasks"][0])
        self.assertNotIn("aaa-1/task-1", res["splitContract"]["doNotTouch"])
        self.assertNotIn("aaa-1/task-2", res["splitContract"]["doNotTouch"])
        self.assertIn("aaa-1/task-3", res["splitContract"]["doNotTouch"])

    def test_split_caps_auto_dnt_and_shrinks_contract_before_hard_cut(self) -> None:
        """Verify auto Do NOT touch is capped at 200 chars and tight max_bytes shrinks contract fields."""
        lines = []
        for i in range(4):
            lines.append(json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python " + (f"long_worker_{i}_" * 8) + ".py"}}]}))
            lines.append(json.dumps({"type": "GENERIC", "content": f"Tool is running as a background task with task id: bbb-1/task-{i}"}))
        res = build_handoff_from_text(
            "\n".join(lines),
            source_id="captest1",
            split=True,
            intent="Refactor " + ("component " * 18),
            owns="packages/" + ("module_name/" * 12),
            done_when="verify " + ("check_ok " * 18),
            max_bytes=480,
            include_git=False,
        )
        self.assertEqual(len(res["activeBgTasks"]), 4)
        self.assertIn("bbb-1/task-0", res["splitContract"]["doNotTouch"])
        self.assertLessEqual(len(res["splitContract"]["doNotTouch"]), 200)
        self.assertLessEqual(len(res["markdown"].encode("utf-8")), 480)
        self.assertFalse(res["hardTruncated"])
        for label in ("Intent:", "Owns:", "Do NOT touch:", "Done when:"):
            self.assertIn(label, res["markdown"])

    def test_hard_truncation_strips_dangling_thai_combining_marks(self) -> None:
        """Verify hard UTF-8 truncation never leaves dangling Thai combining marks before suffix."""
        # "ก" (3B) + U+0E35 (3B) + U+0E48 (3B) repeats on a 9-byte cycle.
        payload = "ก\u0e35\u0e48" * 80
        # Choose max_bytes so the byte cut lands right after a combining mark inside the cycle.
        base = build_handoff_from_text("", source_id="thai1234", goal=payload, include_git=False)
        full_len = len(base["markdown"].encode("utf-8"))
        found_combining_boundary = False
        for target_cap in range(max(40, full_len - 30), full_len):
            res = build_handoff_from_text("", source_id="thai1234", goal=payload, max_bytes=target_cap, include_git=False)
            self.assertTrue(res["hardTruncated"])
            self.assertLessEqual(len(res["markdown"].encode("utf-8")), target_cap)
            head = res["markdown"].split("\n…(truncated)")[0]
            if head:
                cp = ord(head[-1])
                self.assertFalse((0x0E31 <= cp <= 0x0E3A) or (0x0E47 <= cp <= 0x0E4E), f"dangling mark U+{cp:04X} at cap={target_cap}")
                found_combining_boundary = True
        self.assertTrue(found_combining_boundary)


if __name__ == "__main__":
    unittest.main()
