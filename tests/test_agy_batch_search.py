"""Unit and stdio MCP tests for agy_batch_search and agy_batch_mcp."""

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


class TestAgyBatchSearch(unittest.TestCase):
    """Per-behavior tests for the concurrent read-only batch search engine and MCP server."""

    def setUp(self) -> None:
        """Create an isolated workspace and HOME directory for each test."""
        self.tmp = tempfile.TemporaryDirectory(prefix="tt-batch-", ignore_cleanup_errors=True)
        self.root = pathlib.Path(self.tmp.name)
        self._env_backup = dict(os.environ)
        os.environ["HOME"] = os.environ["USERPROFILE"] = str(self.root)
        os.environ["TRIMTOK_AGY_STATE_DIR"] = str(self.root / "state")
        (self.root / "src").mkdir(parents=True, exist_ok=True)
        (self.root / "src" / "alpha.py").write_text("def hello():\n    return 'needle-ไทย'\n", encoding="utf-8")
        (self.root / "src" / "beta.ts").write_text("export const token = 42;\nexport const needle = true;\n", encoding="utf-8")

    def tearDown(self) -> None:
        """Restore environment variables and remove temporary fixtures."""
        os.environ.clear()
        os.environ.update(self._env_backup)
        self.tmp.cleanup()

    def test_text_regex_and_glob_queries(self) -> None:
        """Verify text, regex, and glob queries run together and preserve ordering."""
        import agy_batch_search as bs

        out, is_err = bs.run_batch_search(
            [
                {"type": "text", "pattern": "needle-ไทย"},
                {"type": "regex", "pattern": r"export\s+const\s+\w+"},
                {"type": "glob", "pattern": "*.ts", "sortBy": "path"},
            ],
            cwd=str(self.root),
        )
        self.assertFalse(is_err)
        self.assertIn("### [1] text: needle-ไทย", out)
        self.assertIn("alpha.py", out)
        self.assertIn("### [2] regex:", out)
        self.assertIn("beta.ts", out)
        self.assertIn("### [3] glob: *.ts", out)

    def test_git_allowlist_blocks_write_subcommands_and_flags(self) -> None:
        """Verify mutating git subcommands and destructive flags are rejected."""
        import agy_batch_search as bs

        out, is_err = bs.run_batch_search(
            [
                {"type": "git", "pattern": "commit -m nope"},
                {"type": "git", "pattern": "tag -d v1.0"},
                {"type": "git", "pattern": "branch -D feature"},
                {"type": "git", "pattern": "remote add origin https://example.com/a.git"},
            ],
            cwd=str(self.root),
        )
        self.assertFalse(is_err)
        self.assertEqual(out.count("[error]"), 4)

    def test_validation_rejects_bad_queries(self) -> None:
        """Verify empty, oversized, unknown-type, and empty-pattern inputs return explicit errors."""
        import agy_batch_search as bs

        self.assertTrue(bs.run_batch_search([], cwd=str(self.root))[1])
        self.assertTrue(bs.run_batch_search([{"type": "text", "pattern": "x"}] * 21, cwd=str(self.root))[1])
        self.assertTrue(bs.run_batch_search([{"type": "shell", "pattern": "ls"}], cwd=str(self.root))[1])
        self.assertTrue(bs.run_batch_search([{"type": "text", "pattern": "   "}], cwd=str(self.root))[1])

    def test_water_fill_cap_and_ccr_persistence(self) -> None:
        """Verify oversized combined results fit within max_bytes and persist raw text to CCR."""
        import agy_batch_search as bs

        stored: list[str] = []
        sections = [
            (0, "### [1] text: small", "small hit"),
            (1, "### [2] text: huge", "\n".join(f"hit-{i:04d} ไทย " + ("x" * 70) for i in range(250))),
        ]
        rendered, before, after, capped = bs._fit_sections(
            sections, 4000, ccr_put=lambda raw: (stored.append(raw) or "#cBatch1")
        )
        self.assertTrue(capped)
        self.assertGreater(before, after)
        self.assertEqual(len(stored), 1)
        self.assertLessEqual(len(rendered.encode("utf-8")), 4000)
        self.assertIn("small hit", rendered)
        self.assertIn("[tt:batch_cap", rendered)
        self.assertIn("#cBatch1", rendered)

    def test_fit_sections_fails_open_when_ccr_unavailable(self) -> None:
        """Verify oversized sections return raw text unchanged when CCR persistence fails."""
        import agy_batch_search as bs

        sections = [(0, "### [1] text: huge", "z" * 10000)]
        rendered, _, _, capped = bs._fit_sections(sections, 2000, ccr_put=lambda _: "")
        self.assertFalse(capped)
        self.assertIn("z" * 10000, rendered)

    def test_stdio_mcp_round_trip(self) -> None:
        """Verify initialize, tools/list, and tools/call work over newline-delimited JSON-RPC stdio."""
        server = SCRIPTS_DIR / "agy_batch_mcp.py"
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "batch_search",
                    "arguments": {
                        "cwd": str(self.root),
                        "queries": [{"type": "text", "pattern": "export const token"}],
                    },
                },
            },
        ]
        payload = "\n".join(json.dumps(r) for r in requests) + "\n"
        env = dict(os.environ)
        env["HOME"] = env["USERPROFILE"] = str(self.root)
        proc = subprocess.run(
            [sys.executable, str(server)],
            input=payload,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        self.assertEqual(replies[1]["result"]["tools"][0]["name"], "batch_search")
        call_res = replies[2]["result"]
        self.assertFalse(call_res["isError"])
        self.assertIn("beta.ts", call_res["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
