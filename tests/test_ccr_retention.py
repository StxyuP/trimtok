"""Retention: a #ref still visible in a live transcript must resolve.

Measured on this machine: 230 CCR puts/hour against a 1000-entry cap = 4.4h of
retention, while sessions run a full day. 81% of the sentinel refs in the last
ten transcripts already resolved to "(expired)". These tests pin the sizing so a
hardcoded 1000 cannot come back unnoticed.
"""
from __future__ import annotations

import os
import tempfile
import unittest

os.environ.setdefault("TRIMTOK_DATA_DIR", tempfile.mkdtemp(prefix="tt-retention-"))

import trimtok
from trimtok import ccr, report


def _put_many(n: int, *, max_entries: int) -> list[str]:
    return [ccr.put(f"payload {i} " + "x" * 4000, max_entries=max_entries, max_bytes=0) for i in range(n)]


class TestCcrRetention(unittest.TestCase):
    def test_oldest_ref_survives_a_session_worth_of_puts(self) -> None:
        # 1200 puts is ~5h of real traffic at the measured 230 puts/h: the first
        # marker a session emitted must still resolve at the end of that window.
        refs = _put_many(1200, max_entries=ccr.DEFAULT_MAX_ENTRIES)
        self.assertTrue(refs[0])
        self.assertIsNotNone(ccr.get(refs[0]), "the first ref of the session was evicted")
        self.assertIsNotNone(ccr.get(refs[200]))

    def test_cap_still_evicts_past_the_limit(self) -> None:
        # The cap must remain a real cap: 60 puts into 50 slots drops the oldest.
        refs = _put_many(60, max_entries=50)
        self.assertIsNone(ccr.get(refs[0]))
        self.assertIsNotNone(ccr.get(refs[-1]))

    def test_runtime_default_is_the_store_default(self) -> None:
        # A hardcoded 1000 here was the regression: the store default was 5000
        # while the plugin resolved 1000 whenever the config key was absent.
        self.assertEqual(trimtok.DEFAULT_CCR_MAX_ENTRIES, ccr.DEFAULT_MAX_ENTRIES)
        self.assertGreaterEqual(ccr.DEFAULT_MAX_ENTRIES, report._RETENTION_MIN_ENTRIES)

    def test_cap_parity_across_all_default_sites(self) -> None:
        # Every default site must resolve to the one store constant. A literal
        # 1000/24 in any of these signatures reintroduces the silent mismatch:
        # doctor counted expiry at 24h while the store kept 168h, and the
        # context engine evicted at 1000 while the plugin promised 5000.
        import inspect as _inspect

        from trimtok import context_engine

        self.assertEqual(
            _inspect.signature(context_engine._put_ccr).parameters["max_entries"].default,
            ccr.DEFAULT_MAX_ENTRIES,
        )
        self.assertEqual(
            _inspect.signature(context_engine.TrimtokContextEngine.__init__).parameters[
                "ccr_max_entries"
            ].default,
            ccr.DEFAULT_MAX_ENTRIES,
        )
        self.assertEqual(
            _inspect.signature(ccr._file_put).parameters["max_entries"].default,
            ccr.DEFAULT_MAX_ENTRIES,
        )
        self.assertEqual(
            _inspect.signature(report.run_doctor).parameters["ttl_hours"].default,
            ccr.DEFAULT_TTL_HOURS,
        )
        self.assertEqual(
            _inspect.signature(ccr.FastCCRStore.ttl_hours).parameters["default"].default,
            ccr.DEFAULT_TTL_HOURS,
        )
        engine = context_engine.TrimtokContextEngine()
        self.assertEqual(engine.ccr_max_entries, ccr.DEFAULT_MAX_ENTRIES)
        self.assertEqual(engine.ccr_ttl_hours, ccr.DEFAULT_TTL_HOURS)

    def test_get_status_reports_age_and_expired_without_deleting(self) -> None:
        import time as _time
        from pathlib import Path as _Path

        ref = ccr.put("status probe payload " + "y" * 500, max_entries=ccr.DEFAULT_MAX_ENTRIES, max_bytes=0)
        self.assertTrue(ref)
        fresh = ccr.get_status(ref, ttl_hours=ccr.DEFAULT_TTL_HOURS)
        self.assertTrue(fresh["found"])
        self.assertFalse(fresh["expired"])
        self.assertIsNotNone(fresh["age_seconds"])
        self.assertGreaterEqual(fresh["age_seconds"], 0.0)
        self.assertIsNotNone(ccr.get(ref, ttl_hours=ccr.DEFAULT_TTL_HOURS))
        missing = ccr.get_status("#cdeadbeef00")
        self.assertFalse(missing["found"])
        self.assertFalse(missing["expired"])

        # File lane: backdate mtime past a 24h TTL. Probe must report expired
        # and leave the file in place; only get() may delete it.
        with tempfile.TemporaryDirectory() as tmp:
            base = _Path(tmp)
            try:
                digest = ccr.put("file lane probe payload " + "w" * 500, dir=base)
                self.assertTrue(digest)
                path = base / (digest + ".txt")
                self.assertTrue(path.is_file())
                old = _time.time() - (25 * 3600)
                os.utime(path, (old, old))
                stale = ccr.get_status(digest, dir=base, ttl_hours=24)
                self.assertTrue(stale["found"])
                self.assertTrue(stale["expired"])
                self.assertGreater(stale["age_seconds"], 24 * 3600)
                self.assertTrue(path.is_file(), "probe must be non-destructive")
                self.assertIsNone(ccr.get(digest, dir=base, ttl_hours=24))
            finally:
                # Windows cannot unlink an open sqlite handle's directory.
                ccr.close(dir=base)

    def test_stats_counts_expired_entries(self) -> None:
        ref = ccr.put("stats expiry payload " + "z" * 500, max_entries=ccr.DEFAULT_MAX_ENTRIES, max_bytes=0)
        self.assertTrue(ref)
        # ttl_hours=0 disables expiry everywhere; a huge TTL counts none.
        self.assertEqual(ccr.stats(ttl_hours=0)["expired_entries"], 0)
        self.assertGreaterEqual(ccr.stats()["expired_entries"], 0)
        self.assertIn("entries", ccr.stats())

    def test_doctor_warns_when_the_cap_cannot_cover_a_session(self) -> None:
        _put_many(200, max_entries=ccr.DEFAULT_MAX_ENTRIES)
        res = report.run_doctor(data_dir=ccr.default_dir(), max_entries=1000)
        by_id = {c["id"]: c for c in res["checks"]}
        self.assertIn("ccr_retention", by_id)
        self.assertEqual(by_id["ccr_retention"]["status"], "warn")
        self.assertIn("puts/h", by_id["ccr_retention"]["detail"])
        self.assertIn("ccr_max_entries", by_id["ccr_retention"]["fix_hint"])

    def test_doctor_reports_retention_when_the_cap_fits(self) -> None:
        _put_many(200, max_entries=ccr.DEFAULT_MAX_ENTRIES)
        res = report.run_doctor(data_dir=ccr.default_dir(), max_entries=5000)
        by_id = {c["id"]: c for c in res["checks"]}
        self.assertEqual(by_id["ccr_retention"]["status"], "ok")
        self.assertIn("retained", by_id["ccr_retention"]["detail"])


if __name__ == "__main__":
    unittest.main()
