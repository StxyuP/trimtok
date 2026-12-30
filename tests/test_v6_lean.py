"""Unit tests for trimtok v6 Lean modules and P0/P1 fixes."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGY_SCRIPTS = REPO_ROOT / "agy-plugin" / "scripts"
for _p in (str(REPO_ROOT), str(AGY_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from trimtok import context_engine, delta, policy, signal_renderer, spill
import agy_ccr_exec
import agy_run_compressed


class TestV6Lean(unittest.TestCase):
    def test_secret_scan_catches_middle_band_and_unified_patterns(self) -> None:
        filler = "worker=ok latency=12ms\n" * 2500  # ~57 KB
        for token in (
            "sk-" + "proj-" + ("AbCdEfGh12345678" * 2),
            "ghp_" + ("1234567890abcdefABCD" * 2),
            "AIza" + "SyA1B2C3D4E5F6G7H8I9J0K1L2M3N4",
            "Bearer " + "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.sig123456789",
        ):
            payload = filler[:15_000] + "\nvalue=" + token + "\n" + filler[15_000:]
            self.assertTrue(bool(policy.looks_secret(payload)), f"Missed secret: {token[:10]}")

    def test_spill_lossless_git_exclude_and_secret_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")

            body = "pytest output line\n" * 100
            meta = spill.write_spill(body, label="pytest", cwd=repo, check_secret=True)
            self.assertIsNotNone(meta)
            assert meta is not None
            saved = Path(meta["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(saved).hexdigest(), meta["sha256"])
            self.assertEqual(saved.decode("utf-8"), body)
            self.assertIn(".trimtok/spill/", (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8"))
            self.assertEqual((repo / ".gitignore").read_text(encoding="utf-8"), "*.pyc\n")

            secret_body = "api_key=" + "sk-" + "proj-" + ("aB3dE5fG7hJ9kL1m" * 3)
            self.assertIsNone(spill.write_spill(secret_body, label="sec", cwd=repo, check_secret=True))

    def test_signal_renderer_clusters_and_preserves_fault_diff(self) -> None:
        blocks = []
        for i in range(1, 6):
            blocks.append(
                f"____ test_case_{i} ____\n"
                f"tests/test_a.py:{i}: in test_case_{i}\n"
                "src/auth.py:84: in login\n"
                "E   ZeroDivisionError: division by zero\n"
                "E   - expected: 200\n"
                "E   + actual: 500\n"
            )
        raw = "\n".join(blocks)
        rendered, stats = signal_renderer.cluster_tracebacks(raw)
        self.assertEqual(stats["clusters"], 1)
        self.assertEqual(stats["collapsed_failures"], 4)
        self.assertIn("[tt:root_cluster +4 similar failures", rendered)
        self.assertIn("E   - expected: 200", rendered)
        self.assertLess(len(rendered), len(raw))

        lines = ["ctx0", "ctx1", "src/auth.py:84: fail", "E   assert 1 == 2", "E   - 1", "E   + 2", "tail"]
        flags = [False, False, True, False, False, False, False]
        kept = signal_renderer.extract_fault_context(lines, flags, before=2, after=5)
        self.assertTrue(all(kept[0:6]))

    def test_compact_json_prune_valid_roundtrip(self) -> None:
        raw = json.dumps({
            "ok": True,
            "served_by": "node1",
            "utm_source": "cli",
            "related_skills": [],
            "items": [{"id": 1, "error": None, "served_by": "node1"}],
        }, indent=2)
        res = signal_renderer.compact_json_prune(raw)
        self.assertIsNotNone(res)
        assert res is not None
        out, stats = res
        parsed = json.loads(out)
        self.assertNotIn("served_by", parsed)
        self.assertNotIn("utm_source", parsed)
        self.assertEqual(parsed["items"][0]["id"], 1)
        self.assertGreater(stats["saved_bytes"], 0)

    def test_delta_collapses_pre_existing_and_highlights_new(self) -> None:
        run1 = (
            "____ test_old_1 ____\nE   AssertionError: old1\n\n"
            "____ test_old_2 ____\nE   AssertionError: old2\n\n"
            "=== 2 failed ===\n"
        )
        run2 = (
            "____ test_old_1 ____\nE   AssertionError: old1\n\n"
            "____ test_old_2 ____\nE   AssertionError: old2\n\n"
            "____ test_new_reg ____\nE   ValueError: boom\n\n"
            "=== 3 failed ===\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "delta.sqlite3"
            out1, st1 = delta.render_delta(tmp, "pytest", run1, db_path=db)
            self.assertFalse(st1["has_baseline"])
            self.assertEqual(out1, run1)

            out2, st2 = delta.render_delta(tmp, "pytest", run2, db_path=db)
            self.assertTrue(st2["has_baseline"])
            self.assertEqual(st2["new"], 1)
            self.assertEqual(st2["pre_existing"], 2)
            self.assertIn("[tt:delta +1 NEW | 0 FIXED | 2 PRE-EXISTING]", out2)
            self.assertIn("test_new_reg", out2)
            self.assertIn("ValueError: boom", out2)

    def test_ux_and_p1_fixes(self) -> None:
        self.assertIn("trimtok_retrieve", context_engine._NEVER_STASH_TOOLS)
        self.assertIn("trimtok_exec", context_engine._NEVER_STASH_TOOLS)
        self.assertIsNone(agy_run_compressed._try_native_argv('python -c "print(\\"hi\\")"'))
        msg, _ = agy_ccr_exec.run_ccr_exec(ref="c1", recipe="json-peek")
        self.assertNotIn("starting with '#'", msg)

    def test_core_wires_delta_and_spill_end_to_end(self) -> None:
        from trimtok.core import compress_terminal

        base_blocks = [
            f"____ test_old_{i} ____\n"
            f"tests/test_suite.py:{i}: in test_old_{i}\n"
            "E   AssertionError: expected ok\n"
            + ("    ctx line unchanged\n" * 6)
            for i in range(1, 13)
        ]
        run1 = "\n".join(base_blocks) + "\n=== 12 failed ===\n"
        new_block = (
            "____ test_new_regression ____\n"
            "tests/test_new.py:42: in test_new_regression\n"
            "E   ValueError: boom_regression\n"
        )
        run2 = "\n".join(base_blocks) + "\n" + new_block + "\n=== 13 failed ===\n"

        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "delta.sqlite3")
            out1, st1 = compress_terminal(
                "pytest tests/", run1, cwd=tmp, delta_enabled=True, spill_enabled=True, delta_db_path=db
            )
            self.assertEqual(st1.get("gate"), "ok")
            self.assertIn("spill_path", st1)
            self.assertTrue(Path(st1["spill_path"]).is_file())
            self.assertEqual(
                hashlib.sha256(Path(st1["spill_path"]).read_bytes()).hexdigest(),
                st1["spill_sha256"],
            )
            self.assertIn("[full output:", out1)

            out2, st2 = compress_terminal(
                "pytest tests/", run2, cwd=tmp, delta_enabled=True, spill_enabled=True, delta_db_path=db
            )
            self.assertEqual(st2.get("gate"), "ok")
            self.assertIn("delta", st2)
            self.assertEqual(st2["delta"]["new"], 1)
            self.assertEqual(st2["delta"]["pre_existing"], 12)
            self.assertIn("boom_regression", out2)
            self.assertLess(len(out2), len(run2))

    def test_dedup_wires_spill_on_large_tool_result(self) -> None:
        from trimtok.dedup import compress_tool_result

        rows = [{"id": i, "status": "ok", "msg": "worker heartbeat healthy"} for i in range(120)]
        raw = json.dumps(rows, indent=2)
        with tempfile.TemporaryDirectory() as tmp:
            out, st = compress_tool_result(
                "fetch_status", raw, session_id="loop3-spill-test", cwd=tmp, spill_enabled=True
            )
            self.assertEqual(st.get("gate"), "ok")
            self.assertIn("spill_path", st)
            self.assertTrue(Path(st["spill_path"]).is_file())
            self.assertEqual(Path(st["spill_path"]).read_text(encoding="utf-8"), raw)
            self.assertIn("[full output:", out)
            self.assertLess(len(out), len(raw))


if __name__ == "__main__":
    unittest.main()
