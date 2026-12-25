"""Unit and MCP round-trip tests for agy_ccr_exec and reusable Blocks recipes."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "agy-plugin" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestAgyCcrExec(unittest.TestCase):
    """Per-behavior tests for CCR code-mode execution and built-in block recipes."""

    def setUp(self) -> None:
        """Isolate CCR SQLite store and HOME directory per test."""
        self.tmp = tempfile.TemporaryDirectory(prefix="tt-ccrexec-", ignore_cleanup_errors=True)
        self.root = pathlib.Path(self.tmp.name)
        self._env_backup = dict(os.environ)
        os.environ["HOME"] = os.environ["USERPROFILE"] = str(self.root)
        os.environ["TRIMTOK_AGY_STATE_DIR"] = str(self.root / "state")
        from trimtok import ccr

        self.ccr = ccr

    def tearDown(self) -> None:
        """Restore environment variables and clean temp directory."""
        os.environ.clear()
        os.environ.update(self._env_backup)
        self.tmp.cleanup()

    def test_validation_rejects_bad_arguments(self) -> None:
        """Verify missing '#', empty body, both recipe+code, and unknown recipe return errors."""
        import agy_ccr_exec as ce

        self.assertTrue(ce.run_ccr_exec("c1", recipe="json-peek")[1])
        self.assertTrue(ce.run_ccr_exec("#c1")[1])
        self.assertTrue(ce.run_ccr_exec("#c1", recipe="json-peek", code="print(1)")[1])
        self.assertTrue(ce.run_ccr_exec("#c1", recipe="nope")[1])

    def test_json_peek_summarizes_large_array(self) -> None:
        """Verify json-peek reports structure of a >50 KB JSON array in tiny output."""
        import agy_ccr_exec as ce

        big_json = json.dumps([{"id": i, "name": f"item-{i}", "payload": "x" * 60} for i in range(600)])
        ref = self.ccr.put(big_json)
        out, is_err = ce.run_ccr_exec(ref, recipe="json-peek")
        self.assertFalse(is_err, out)
        self.assertIn("list len: 600", out)
        self.assertIn("sample[0] keys:", out)
        self.assertLess(len(out), 500)

    def test_jsonl_stats_counts_rows_and_levels(self) -> None:
        """Verify jsonl-stats aggregates row counts, bad JSON, and levels."""
        import agy_ccr_exec as ce

        rows = [json.dumps({"level": "info", "msg": "ok"}) for _ in range(5)]
        rows.append(json.dumps({"level": "error", "msg": "boom"}))
        rows.append("not-json")
        ref = self.ccr.put("\n".join(rows))
        out, is_err = ce.run_ccr_exec(ref, recipe="jsonl-stats")
        self.assertFalse(is_err, out)
        self.assertIn("rows=7 bad_json=1", out)
        self.assertIn("'error': 1", out)

    def test_first_error_and_test_summary_recipes(self) -> None:
        """Verify first-error locates tracebacks and test-summary extracts failures."""
        import agy_ccr_exec as ce

        log = "\n".join(
            [*(f"ok line {i}" for i in range(10)), "FAILED tests/test_a.py::test_boom", "1 failed, 9 passed in 0.2s"]
        )
        ref = self.ccr.put(log)
        e_out, e_err = ce.run_ccr_exec(ref, recipe="first-error")
        self.assertFalse(e_err, e_out)
        self.assertIn("first_error at line 11/12", e_out)
        t_out, t_err = ce.run_ccr_exec(ref, recipe="test-summary")
        self.assertFalse(t_err, t_out)
        self.assertIn("fail_lines=1", t_out)
        self.assertIn("1 failed, 9 passed", t_out)

    def test_mcp_exposes_ccr_exec_and_runs_over_stdio(self) -> None:
        """Verify agy_batch_mcp advertises both tools and executes ccr_exec over stdio."""
        ref = self.ccr.put('{"alpha": 1, "beta": [1, 2, 3]}')
        server = SCRIPTS_DIR / "agy_batch_mcp.py"
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ccr_exec", "arguments": {"ref": ref, "recipe": "json-peek"}},
            },
        ]
        env = dict(os.environ)
        env["HOME"] = env["USERPROFILE"] = str(self.root)
        proc = subprocess.run(
            [sys.executable, str(server)],
            input="\n".join(json.dumps(r) for r in reqs) + "\n",
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        names = [t["name"] for t in replies[0]["result"]["tools"]]
        self.assertEqual(names, ["batch_search", "ccr_exec"])
        self.assertFalse(replies[1]["result"]["isError"])
        self.assertIn("dict keys: 2", replies[1]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
