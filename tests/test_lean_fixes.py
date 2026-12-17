"""Guards for the three long-horizon fixes: corrupt purge, edit_tool skip, 24h gates."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from trimtok import ccr
from trimtok.cost import _overhead_chars
from trimtok.dedup import _extract_file_args, _seen, compress_tool_result
from trimtok.report import run_doctor


class OverheadTest(unittest.TestCase):
    def test_overhead_counts_only_registered_schemas(self) -> None:
        schema = _overhead_chars()
        self.assertLess(schema, 3_000, "5-tool schema leaked back into the cost model")
        self.assertGreater(schema, 1_500)


class PurgeCorruptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self._old = (os.environ.get("HOME"), os.environ.get("USERPROFILE"))
        os.environ["HOME"] = os.environ["USERPROFILE"] = str(self.dir)
        ccr._GLOBAL_STORE = None

    def tearDown(self) -> None:
        if ccr._GLOBAL_STORE is not None:
            ccr._GLOBAL_STORE.close()
        ccr._GLOBAL_STORE = None
        for key, val in zip(("HOME", "USERPROFILE"), self._old):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        self.tmp.cleanup()

    def test_deletes_only_undecodable_rows(self) -> None:
        good = ccr.put("real content " * 50)
        self.assertTrue(good)
        store = ccr._get_store()
        # A row written as text but tagged as a compressed frame: decodes to noise.
        store._conn.execute(
            "INSERT INTO chunks (sha, alias, content, created_at) VALUES (?, ?, ?, ?)",
            ("deadbeef", "#deadbeef", "zstd:\ufffd\ufffd\ufffd\ufffd" * 20, time.time()),
        )
        store._conn.commit()

        self.assertEqual(ccr.purge_corrupt(), 1)
        self.assertEqual(len(ccr.get(good, ttl_hours=168) or ""), len("real content " * 50))


class EditToolSkipTest(unittest.TestCase):
    def test_patch_result_is_never_compressed_and_still_invalidates_cache(self) -> None:
        body = "diff --git a/x.py b/x.py\n" + "".join(f"+line {i} code\n" for i in range(2_000))
        # Pre-seed a cached file (same normalized key the pipeline uses).
        key, _, _ = _extract_file_args({"path": "C:/tmp/x.py"})
        _seen("lean2").setdefault("files", {})[key] = {"mutated": False}

        out, stats = compress_tool_result("patch", body, args={"path": "C:/tmp/x.py"}, session_id="lean2")

        self.assertEqual(out, body)
        self.assertEqual(stats["gate"], "passthrough_policy")
        self.assertEqual(stats["reason"], "edit_tool")
        self.assertTrue(_seen("lean2")["files"][key]["mutated"])


class FailGateWindowTest(unittest.TestCase):
    def _doctor_detail(self, rows: list[dict]) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "usage.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
            )
            res = run_doctor(data_dir=base)
        checks = {c["id"]: c for c in res["checks"]}
        return checks["telemetry_health"]["detail"]

    def test_old_failure_no_longer_warns(self) -> None:
        old = {"ts": int(time.time()) - 3 * 86_400, "hook": "terminal", "gate": "passthrough_timeout"}
        detail = self._doctor_detail([old])
        self.assertNotIn("passthrough_timeout", detail)

    def test_recent_failure_still_warns(self) -> None:
        fresh = {"ts": int(time.time()) - 60, "hook": "terminal", "gate": "passthrough_timeout"}
        detail = self._doctor_detail([fresh])
        self.assertIn("passthrough_timeout", detail)


if __name__ == "__main__":
    unittest.main()
