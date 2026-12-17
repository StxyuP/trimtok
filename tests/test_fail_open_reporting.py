"""Tests for how `telemetry_health` reports fail-open folds.

A `passthrough_timeout` row means the guard bailed and the payload shipped
verbatim, so it is only a defect when the rate is a regression. These tests pin
that: a tail rate is reported without warning, a rate above the threshold warns
with a fix hint, and storage failures always warn.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from trimtok import ccr, report


def _seed_usage(path: Path, ok_n: int, timeout_n: int, hard_n: int = 0) -> None:
    """Write ok, fail-open and storage-failure rows so a rate can be computed."""
    now = int(time.time())
    rows = []
    for i in range(ok_n):
        rows.append({"ts": now, "hook": "tool", "tool": "read_file", "gate": "ok",
                     "before": 20_000, "after": 5_000, "saved": 15_000, "ms": 12.0})
    for i in range(timeout_n):
        rows.append({"ts": now, "hook": "tool", "tool": "read_file",
                     "gate": "passthrough_timeout", "before": 13_000, "after": 13_000,
                     "saved": 0, "ms": 203.0})
    for i in range(hard_n):
        rows.append({"ts": now, "hook": "tool", "tool": "read_file",
                     "gate": "passthrough_storage_failure", "before": 13_000,
                     "after": 13_000, "saved": 0, "ms": 20.0})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


class TestFailOpenReporting(unittest.TestCase):
    """Pin how a fail-open rate is reported, warned and costed."""

    def _doctor(self, ok_n: int, timeout_n: int, hard_n: int = 0) -> dict:
        """Run doctor against a seeded usage log and return its envelope."""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            data = home / ".trimtok"
            data.mkdir(parents=True)
            _seed_usage(data / "usage.jsonl", ok_n, timeout_n, hard_n)
            with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
                ccr.close()
                try:
                    return report.run_doctor(data_dir=data)
                finally:
                    ccr.close()

    def _telemetry(self, doc: dict) -> dict:
        """Return the telemetry_health check from a doctor envelope."""
        return next(c for c in doc["checks"] if c["id"] == "telemetry_health")

    def test_tail_rate_is_reported_not_warned(self) -> None:
        """A 0.2% fail-open rate stays OK but shows count, rate and raw cost."""
        doc = self._doctor(ok_n=2_856, timeout_n=6)
        check = self._telemetry(doc)
        self.assertEqual(check["status"], "ok", check)
        self.assertIn("6/2862", check["detail"])
        self.assertIn("0.2%", check["detail"])
        self.assertIn("78,000 chars", check["detail"])
        self.assertEqual(doc["metrics"]["fail_open_timeouts"], 6)
        self.assertAlmostEqual(doc["metrics"]["fail_open_rate"], 0.0021, places=3)

    def test_rate_regression_warns(self) -> None:
        """A 20% fail-open rate warns and points at guard_ms."""
        doc = self._doctor(ok_n=400, timeout_n=100)
        check = self._telemetry(doc)
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("exceeds 2%", check["detail"])
        self.assertIn("guard_ms", check["fix_hint"])

    def test_storage_failure_always_warns(self) -> None:
        """A single storage failure warns regardless of the rate."""
        doc = self._doctor(ok_n=2_856, timeout_n=0, hard_n=1)
        check = self._telemetry(doc)
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("passthrough_storage_failure=1", check["detail"])

    def test_no_failures_is_clean(self) -> None:
        """A log with no failures carries no fail-open line at all."""
        doc = self._doctor(ok_n=500, timeout_n=0)
        check = self._telemetry(doc)
        self.assertEqual(check["status"], "ok", check)
        self.assertNotIn("fail-open", check["detail"])


if __name__ == "__main__":
    unittest.main()
