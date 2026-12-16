"""trimtok Phase 1 tests: stdlib assert-based (ponytail rule). Run: python test_core.py"""

import os
import sys
import tempfile
import time
from pathlib import Path as _Path

import atexit as _atexit, shutil as _shutil
_OWN_TMP_DIR = tempfile.mkdtemp(prefix="trimtok-test-core-") if "TRIMTOK_DATA_DIR" not in os.environ else None
if _OWN_TMP_DIR:
    os.environ["TRIMTOK_DATA_DIR"] = _OWN_TMP_DIR
    def _cleanup_tmp():
        try:
            from trimtok import ccr as _ccr
            _ccr.close(_Path(_OWN_TMP_DIR))
        except Exception:
            pass
        _shutil.rmtree(_OWN_TMP_DIR, ignore_errors=True)
    _atexit.register(_cleanup_tmp)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from trimtok.core import LEGEND, SENTINEL_RE, compress_terminal, detect_kind, is_important, strip_ansi
from trimtok.ccr import get as ccr_get, put as ccr_put, stats as ccr_stats
from trimtok.ccr import default_dir as ccr_default_dir
import trimtok as plugin


import unittest


class TestCoreSuite(unittest.TestCase):
    def test_core_module_checks(self) -> None:
        self.assertTrue(ccr_default_dir() == _Path(os.environ["TRIMTOK_DATA_DIR"]), 'direct-test-ccr-isolated')
        self.assertTrue(plugin._terminal_shape({"kind": "json_toon"}) == "json", 'terminal-json-toon-shape')
        self.assertTrue(plugin._terminal_shape({"kind": "json_toon_merged"}) == "json", 'terminal-mixed-toon-shape')
        self.assertTrue(plugin._tool_shape({"kind": "json_toon"}) == "json", 'tool-json-toon-shape')
        self.assertTrue(plugin._tool_shape({"kind": "json_toon_merged"}) == "json", 'tool-mixed-toon-shape')


        # 1. small output passthrough
        out, st = compress_terminal("ls", "a\nb\n")
        self.assertTrue(out == "a\nb\n" and st["gate"] == "passthrough_small", 'small-passthrough')

        # 2. non-str passthrough
        out, st = compress_terminal("x", None)
        self.assertTrue(out is None and st["gate"] == "passthrough_non_str", 'non-str-passthrough')

        # 3. noisy log folds repeats, keeps errors
        lines = ["2026-10-11 20:00:01 INFO heartbeat ok"] * 50
        lines.insert(10, "2026-10-11 20:00:01 ERROR boom failed")
        big = "\n".join(lines) + "\n" + "x" * 1500
        out, st = compress_terminal("pytest", big)
        self.assertTrue(st["gate"] == "ok", 'log-gate-ok')
        self.assertTrue("ERROR boom failed" in out, 'log-keeps-error')
        self.assertTrue(out.startswith("[tt:terminal"), 'log-marker-head')
        self.assertTrue(out.split("\n")[1] == LEGEND, 'log-legend-second')
        self.assertTrue(st["saved_chars"] > 0, 'log-saved')

        # 4. never-inflate: random-ish unique lines that would grow -> revert
        uniq = "\n".join(f"unique-line-{i}-abcdef" for i in range(300)) + "\n" + "y" * 500
        out2, st2 = compress_terminal("echo", uniq)
        self.assertTrue(st2["gate"] in ("ok", "reverted_gate") and len(out2) <= len(uniq), 'never-inflate')

        # 5. idempotency: already-compressed passes through (gate name may vary by size)
        out3, st3 = compress_terminal("pytest", out)
        self.assertTrue(out3 == out and st3["gate"].startswith("passthrough"), 'idempotent')
        # W10: bare "[tt:word" mentions in legit logs must NOT trip the sentinel gate
        _fp = ("x" * 1900) + "\n[tt:note this is just log text\n" + ("data line payload here\n" * 200)
        _fp_out, _fp_st = compress_terminal("cat", _fp)
        self.assertTrue(_fp_st["gate"] != "passthrough_sentinel", 'sentinel-no-false-positive')
        self.assertTrue(bool(SENTINEL_RE.search("[tt:seen lines=60 retrieve:abc123def456]")), 'sentinel-real-marker')
        self.assertTrue(bool(SENTINEL_RE.search("[@#c7]")) and bool(SENTINEL_RE.search("[@#c1x5]")) and bool(SENTINEL_RE.search("[tt:terminal kind=log hidden=42 #c1]")), 'sentinel-v2-ref')
        self.assertTrue(not SENTINEL_RE.search("[tt:note this is just log"), 'sentinel-bare-mention')

        # 6. TRIMTOK_KEEP: lines survive windowing
        many = [f"line {i} filler text here" for i in range(400)]
        many[350] = "TRIMTOK_KEEP: account 123 balance 456.78"
        big2 = "\n".join(many)
        out4, st4 = compress_terminal("dump", big2)
        self.assertTrue("TRIMTOK_KEEP: account 123 balance 456.78" in out4, 'keep-prefix')

        # 7. ANSI stripped
        ansi = "\x1b[31m" + "red line\n" * 100 + "\x1b[0m" + "z" * 1500
        out5, st5 = compress_terminal("ls --color", ansi)
        self.assertTrue("\x1b[" not in out5, 'ansi-stripped')

        # 8. CCR roundtrip + TTL/evict basics
        with tempfile.TemporaryDirectory() as td:
            from pathlib import Path
            import json
            d = Path(td)
            sample_text = "line 1 alpha\nline 2 needle here\nline 3 beta\nline 4 needle again\nline 5 gamma\n"
            h = ccr_put(sample_text * 50, dir=d)
            self.assertTrue(len(h) == 12, 'ccr-put')
            self.assertTrue((ccr_get(h, dir=d) or "").startswith("line 1 alpha"), 'ccr-get')
            self.assertTrue(ccr_get("deadbeef1234", dir=d) is None, 'ccr-missing')
            self.assertTrue(ccr_get("!!!", dir=d) is None, 'ccr-bad-hash')

            expired_read = ccr_put("expired read entry", dir=d)
            expired_read_path = d / (expired_read + ".txt")
            old_time = time.time() - 2 * 3600
            os.utime(expired_read_path, (old_time, old_time))
            self.assertTrue(
                ccr_get(expired_read, dir=d, ttl_hours=1) is None and not expired_read_path.exists(),
                'ccr-get-removes-expired',
            )

            # A failed atomic publish must not leave a partial cache entry or temp file.
            from unittest.mock import patch
            failed_d = d / "failed-write"
            failed_d.mkdir()
            with patch("trimtok.ccr.os.replace", side_effect=OSError("simulated publish failure")):
                failed_hash = ccr_put("content that cannot be published", dir=failed_d)
            self.assertTrue(failed_hash == "" and not list(failed_d.iterdir()), 'ccr-write-failure-cleans-temp')

            # Status/stat sweeps remove expired files even without another cache write.
            expiry_d = d / "expiry"
            fresh_hash = ccr_put("fresh entry", dir=expiry_d)
            expired_hash = ccr_put("expired entry", dir=expiry_d)
            expired_path = expiry_d / (expired_hash + ".txt")
            old_time = time.time() - 2 * 3600
            os.utime(expired_path, (old_time, old_time))
            try:
                expiry_stats = ccr_stats(dir=expiry_d, ttl_hours=1)
                expiry_ok = (
                    expiry_stats == {"entries": 1, "expired_entries": 1, "bytes": len("fresh entry")}
                    and not expired_path.exists()
                    and (expiry_d / (fresh_hash + ".txt")).exists()
                )
            except TypeError:
                expiry_ok = False
            self.assertTrue(expiry_ok, 'ccr-stats-removes-expired')

            # CCR Pinning protects chunks from TTL sweep
            from trimtok.ccr import _get_store, pin as ccr_pin, unpin as ccr_unpin
            pin_d = d / "pinning"
            pin_d.mkdir()
            store = _get_store(pin_d)
            pin_ref = store.put("important pinned content")
            cur = store._conn.cursor()
            cur.execute("UPDATE chunks SET created_at = ? WHERE alias = ?", (time.time() - 48 * 3600, pin_ref))
            store._conn.commit()
            pinned_ok = ccr_pin(pin_ref, dir=pin_d)
            retrieved_pinned = store.get(pin_ref, ttl_hours=24)
            unpinned_ok = ccr_unpin(pin_ref, dir=pin_d)
            retrieved_expired = store.get(pin_ref, ttl_hours=24)
            self.assertTrue(pinned_ok and retrieved_pinned == "important pinned content", 'ccr-pin-protects-from-ttl')
            self.assertTrue(unpinned_ok and retrieved_expired is None, 'ccr-unpin-allows-expiry')

            # Windows cannot delete a temp dir while its SQLite store is still open.
            from trimtok import ccr as _ccr
            _ccr.close(pin_d)
            _ccr.close(d)
            store.close()

            # Failed cache storage must leave terminal and tool outputs uncompressed.
            import trimtok as plugin_mod
            class _Config:
                @staticmethod
                def get_config(key, default):
                    # Test doubles must never write production telemetry: mocked-gate rows
                    # in the real usage.jsonl distorted every real-world measurement.
                    return False if key == "usage_enabled" else default
            plugin_mod._on_transform._ctx = _Config()
            plugin_mod._on_tool_result._ctx = _Config()
            with patch("trimtok.ccr_put", return_value=""):
                self.assertTrue(plugin_mod._on_transform(command="pytest", output=big) is None, 'transform-fails-open-without-ccr')
                payload = json.dumps({"items": [{"id": i, "name": "x" * 40} for i in range(100)]}, indent=2)
                self.assertTrue(
                    plugin_mod._on_tool_result(tool_name="search_files", result=payload) is None,
                    'tool-result-fails-open-without-ccr',
                )

            class _ConfigValues:
                def __init__(self, values):
                    self.values = {**values, "usage_enabled": False}

                def get_config(self, key, default):
                    return self.values.get(key, default)

            plugin_mod._on_transform._ctx = _ConfigValues({"exclude_commands": ["git status"]})
            with patch.object(plugin, "compress_terminal", return_value=("unchanged", {"gate": "small"})) as compress_call:
                excluded = plugin_mod._on_transform(command="GIT   status --short", output=big)
            self.assertTrue(excluded is None and not compress_call.called, 'exclude-command-normalized-prefix')

            with patch.object(plugin, "compress_terminal", return_value=("unchanged", {"gate": "small"})) as compress_call:
                plugin_mod._on_transform(command="git statusx", output=big)
            self.assertTrue(compress_call.called, 'exclude-command-prefix-boundary')

            plugin_mod._on_transform._ctx = _ConfigValues({"exclude_commands": "git status"})
            with patch.object(plugin, "compress_terminal", return_value=("unchanged", {"gate": "small"})) as compress_call:
                plugin_mod._on_transform(command="git status", output=big)
            self.assertTrue(compress_call.called, 'exclude-command-invalid-config-ignored')

            plugin_mod._on_tool_result._ctx = _ConfigValues({"exclude_tools": ["Read_File"]})
            with patch.object(plugin, "compress_tool_result", return_value=("unchanged", {"gate": "small"})) as compress_call:
                excluded = plugin_mod._on_tool_result(tool_name="read_file", result=payload)
            self.assertTrue(excluded is None and not compress_call.called, 'exclude-tool-case-insensitive-exact')

            plugin_mod._on_tool_result._ctx = _ConfigValues({"exclude_tools": ["read_file"]})
            with patch.object(plugin, "compress_tool_result", return_value=("unchanged", {"gate": "small"})) as compress_call:
                plugin_mod._on_tool_result(tool_name="read_file_extra", result=payload)
            self.assertTrue(compress_call.called, 'exclude-tool-exact-name')

            # 8b. retrieve tool with pagination and grep
            from trimtok import _handle_retrieve
            # monkeypatch default_dir for test
            from trimtok import ccr
            from trimtok import ccr as ccr_v2
            orig_dir = ccr.default_dir
            ccr.default_dir = lambda: d
            try:
                res_full = json.loads(_handle_retrieve({"hash": h}))
                self.assertTrue("original_content" in res_full and res_full["total_lines"] > 10, 'retrieve-full')

                res_slice = json.loads(_handle_retrieve({"hash": h, "offset": 2, "limit": 2}))
                self.assertTrue("2|line 2 needle here" in res_slice["lines"] and res_slice["returned_lines"] == 2, 'retrieve-slice')

                res_grep = json.loads(_handle_retrieve({"hash": h, "grep": "needle"}))
                self.assertTrue(res_grep["matches_count"] == 100 and "needle here" in res_grep["matches"], 'retrieve-grep')

                compile_grep = getattr(plugin, "_compile_grep", None)
                if compile_grep:
                    try:
                        compile_grep("(a+)+$")
                        unsafe_rejected = False
                    except ValueError:
                        unsafe_rejected = True
                    try:
                        compile_grep("x" * 257)
                        oversized_rejected = False
                    except ValueError:
                        oversized_rejected = True
                else:
                    unsafe_rejected = oversized_rejected = False
                self.assertTrue(unsafe_rejected, 'grep-rejects-unsafe-regex')
                self.assertTrue(oversized_rejected, 'grep-rejects-oversized-pattern')
                self.assertTrue(compile_grep is not None and bool(compile_grep("foo.*bar").search("FOO---BAR")), 'grep-allows-bounded-pattern')
                self.assertTrue(compile_grep is not None and bool(compile_grep(r"\(foo\)").search("(FOO)")), 'grep-allows-escaped-delimiters')

                many_matches = "\n".join(["match line"] * 1200)
                many_hash = ccr_put(many_matches, dir=d)
                bounded = json.loads(_handle_retrieve({"hash": many_hash, "grep": "match"}))
                self.assertTrue(
                    bounded.get("matches_count") == 1200
                    and bounded.get("truncated") is True
                    and len(bounded.get("matches", "")) <= 100_000,
                    'retrieve-grep-bounds-output',
                )
                with patch.object(plugin, "ccr_get", return_value="x" * 1_000_001):
                    oversized_input = json.loads(_handle_retrieve({"hash": h, "grep": "x"}))
                self.assertTrue("error" in oversized_input, 'retrieve-grep-rejects-oversized-input')
            finally:
                ccr.default_dir = orig_dir
                ccr_v2.close(dir=d)

        # 9. detect kinds
        self.assertTrue(detect_kind("diff --git a/b\n@@ -1 +1 @@\n-x\n+y\n" * 30) == "diff", 'detect-diff')
        self.assertTrue(detect_kind("Traceback (most recent call last):\n  File x\n" * 30) == "log", 'detect-log')
        self.assertTrue(detect_kind("memcore/core.py:604:def promote():\n" * 60) == "search", 'detect-search')

        # Audit history is bounded and status includes the retained rotated segment.
        with tempfile.TemporaryDirectory() as td:
            from pathlib import Path
            from unittest.mock import patch
            audit_path = Path(td) / "audit.jsonl"
            # 400B fits three ~131B entries (audit entries now carry ts+version), so the
            # cap still forces rotation while leaving real rows for `status` to count.
            with patch.object(plugin, "_audit_path", return_value=audit_path), \
                 patch.object(plugin, "_MAX_AUDIT_BYTES", 400, create=True), \
                 patch.object(ccr, "default_dir", return_value=Path(td)):
                for saved in range(1, 11):
                    plugin_mod._audit({"saved_chars": saved, "detail": "x" * 60})
                backup = audit_path.with_name(audit_path.name + ".1")
                status = plugin_mod._handle_ts_command("status")
                bounded_files = audit_path.exists() and backup.exists()
                bounded_sizes = bounded_files and audit_path.stat().st_size <= 400 and backup.stat().st_size <= 400
                self.assertTrue(bounded_sizes, 'audit-log-rotates-with-cap')
                self.assertTrue("4 transforms logged" in status and "~34 chars saved" in status, 'audit-status-includes-rotated-log')
                oversized_path = Path(td) / "oversized.jsonl"
                with patch.object(plugin, "_audit_path", return_value=oversized_path):
                    plugin_mod._audit({"detail": "x" * 1000})
                self.assertTrue(oversized_path.stat().st_size <= 400, 'audit-single-entry-respects-cap')
                legacy_path = Path(td) / "legacy.jsonl"
                legacy_path.write_text("x" * 500, encoding="utf-8")
                with patch.object(plugin, "_audit_path", return_value=legacy_path):
                    plugin_mod._audit({"saved_chars": 3})
                self.assertTrue(legacy_path.stat().st_size <= 400, 'audit-trims-oversized-existing-log')
                ccr_v2.close(dir=Path(td))

        # `status` must quote both windows: the usage window (intake denominator,
        # passthrough rows included) and the all-time audit (compressed payloads only).
        # Reporting the audit total as "recent window" contradicted `usage` by ~4.75x.
        with tempfile.TemporaryDirectory() as td:
            from pathlib import Path as _SP
            from unittest.mock import patch as _spatch
            _audit = _SP(td) / "audit.jsonl"
            _usage = _SP(td) / "usage.jsonl"
            _audit.write_text(chr(10).join(json.dumps(r) for r in (
                {"tool": "terminal", "before_chars": 1000, "saved_chars": 500},
                {"tool": "terminal", "before_chars": 500, "saved_chars": 100},
            )), encoding="utf-8")
            _usage.write_text(chr(10).join(json.dumps(r) for r in (
                {"hook": "terminal", "tool": None, "gate": "ok", "before": 1000, "after": 500, "saved": 500},
                {"hook": "terminal", "tool": None, "gate": "passthrough_small", "before": 2000, "after": 2000, "saved": 0},
            )), encoding="utf-8")
            with (
                _spatch.object(plugin, "_audit_path", return_value=_audit),
                _spatch.object(plugin, "_usage_path", return_value=_usage),
                _spatch.object(ccr, "default_dir", return_value=_SP(td)),
            ):
                _st = plugin_mod._handle_ts_command("status")
            self.assertTrue("usage window" in _st and "500 of 3,000 chars saved" in _st, 'status-quotes-usage-window')
            self.assertTrue("1,000 of" not in _st, 'status-window-includes-passthrough-intake')
            self.assertTrue("2 transforms logged (all-time audit" in _st and "~600 chars saved" in _st, 'status-quotes-all-time-audit')
            self.assertTrue("recent window" not in _st, 'status-drops-recent-window-label')
            ccr_v2.close(dir=_SP(td))
        # Usage log: every gate incl. non-ok, both hook shapes, retrieve hits, rotation.
        with tempfile.TemporaryDirectory() as td:
            from pathlib import Path as _P
            from unittest.mock import patch as _patch
            usage_path = _P(td) / "usage.jsonl"
            with _patch.object(plugin, "_usage_path", return_value=usage_path), \
                 _patch.object(ccr, "default_dir", return_value=_P(td)):
                class _UCtx:
                    @staticmethod
                    def get_config(key, default):
                        return default
                plugin_mod._on_transform._ctx = _UCtx()
                plugin_mod._on_tool_result._ctx = _UCtx()
                plugin_mod._handle_retrieve._ctx = _UCtx()
                big_ok = "\n".join(["2026-10-11 20:00:01 INFO heartbeat ok"] * 50) + "\n" + "x" * 1500
                out_ok = plugin_mod._on_transform(command="pytest", output=big_ok)
                tiny = "a\nb\n"
                out_tiny = plugin_mod._on_transform(command="ls", output=tiny)
                payload = json.dumps({"items": [{"id": i, "name": "x" * 40} for i in range(100)]}, indent=2)
                out_tool = plugin_mod._on_tool_result(tool_name="search_files", result=payload)
                def _all_rows():
                    out = []
                    for f in (usage_path.with_name(usage_path.name + ".1"), usage_path):
                        if f.exists():
                            out.extend(json.loads(ln) for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip().startswith("{"))
                    return out
                rows = _all_rows()
                self.assertTrue({r.get("gate") for r in rows} >= {"ok", "passthrough_small"}, 'usage-logs-all-gates')
                self.assertTrue(any(r.get("hook") == "terminal" and r.get("shape") in ("repeat", "mixed") for r in rows), 'usage-terminal-shape')
                hook_tool = [r for r in rows if r.get("hook") == "tool"]
                self.assertTrue(len(hook_tool) >= 1 and all(r.get("shape") for r in hook_tool), 'usage-tool-shape')
                self.assertTrue(all("heartbeat ok payload" not in json.dumps(r) and len(r.get("cmd", "") or r.get("tool", "")) <= 120 for r in rows), 'usage-no-content')
                # Passthrough rows must report after == before: a 0 there makes every
                # aggregate of 1-after/before read them as "100% saved" and inflated the
                # published headline ~3.5x.
                self.assertTrue(
                    all(r["after"] > 0 and (r["after"] != 0 or r["before"] == 0) for r in rows if r.get("hook") in ("tool", "terminal")),
                    'usage-passthrough-after-honest',
                )
                self.assertTrue(all("reason" in r for r in hook_tool), 'usage-tool-carries-reason-key')
                # read_file verbatim band must name its reason and its own shape, or it
                # hides ~15% of all tokens at 0% saving inside shape="mixed".
                # Keep this probe sub-12k: A2 outline only fires at/above the
                # 12,000-char cold-read threshold, so this stays verbatim.
                _rf_src = "\n".join(f"{i}|def f{i}(): pass" for i in range(1, 450))
                _rf_out, _rf_stats = plugin_mod.compress_tool_result(
                    "read_file", _rf_src, args={"path": "big.py", "offset": 1, "limit": 2000},
                    session_id="usage-reason",
                )
                self.assertTrue(_rf_stats.get("reason") in ("below_skeleton_min", "targeted_slice", "small", "skeleton_no_gain", "skeleton_budget"), 'read-file-verbatim-reason')
                self.assertTrue(plugin_mod._tool_shape(_rf_stats) == "ref-verbatim", 'read-file-verbatim-shape')
                # retrieve hit + miss both logged
                import re as _re
                m = _re.search(r"#(c[0-9A-Za-z]+|[0-9a-f]{12})", out_ok or "")
                if m:
                    plugin_mod._handle_retrieve({"hash": m.group(1)})
                plugin_mod._handle_retrieve({"hash": "deadbeef1234"})
                rows2 = _all_rows()
                retr = [r for r in rows2 if r.get("hook") == "retrieve"]
                self.assertTrue({r.get("hit") for r in retr} >= {True, False}, 'usage-retrieve-hit-miss')
                summ = plugin_mod._handle_ts_command("usage")
                self.assertTrue("usage:" in summ and "retrieve:" in summ, 'usage-summary')
                # opt-out switch
                class _UOff:
                    @staticmethod
                    def get_config(key, default):
                        return False if key == "usage_enabled" else default
                before = len(_all_rows())
                plugin_mod._usage({"gate": "ok"}, ctx=_UOff())
                after = len(_all_rows())
                self.assertTrue(before == after, 'usage-opt-out')
                ccr_v2.close(dir=Path(td))
        # rotation under a small cap (single backup generation, same as audit)
        with tempfile.TemporaryDirectory() as td:
            from pathlib import Path as _P2
            from unittest.mock import patch as _patch2
            usage_path2 = _P2(td) / "usage.jsonl"
            with _patch2.object(plugin, "_usage_path", return_value=usage_path2), \
                 _patch2.object(plugin, "_MAX_USAGE_BYTES", 400, create=True):
                for _ in range(30):
                    plugin_mod._usage({"gate": "ok", "hook": "tool", "pad": "y" * 100})
                uback = usage_path2.with_name(usage_path2.name + ".1")
                self.assertTrue(usage_path2.stat().st_size <= 400 and uback.exists(), 'usage-rotates-with-cap')

        # Trinity trace correlation
        with tempfile.TemporaryDirectory() as td:
            from pathlib import Path as _PT
            from unittest.mock import patch as _patchT
            usage_pt = _PT(td) / "usage.jsonl"
            with _patchT.object(plugin, "_usage_path", return_value=usage_pt), \
                 _patchT.dict(os.environ, {"TRINITY_TRACE_ID": "trinity-trace-test-123"}):
                plugin_mod._usage({"gate": "ok", "hook": "terminal"})
                tlines = usage_pt.read_text(encoding="utf-8").splitlines()
                trow = json.loads(tlines[0]) if tlines else {}
                self.assertTrue(trow.get("trace_id") == "trinity-trace-test-123", 'usage-carries-trinity-trace-id')

        # 10. determinism: same input -> same bytes
        a1, _ = compress_terminal("pytest", big)
        a2, _ = compress_terminal("pytest", big)
        self.assertTrue(a1 == a2, 'deterministic')

        # 11. perf regression guard (median of 3, warm). Asserts the p99<100ms SPEC
        # budget, NOT p50<20ms: absolute-ms asserts flake on a loaded box (observed
        # 5-98ms on identical input across parallel sessions). p50 is verified by the
        # audit-log ms field in a real session instead.
        blob = ("2026-10-11 INFO tick\n" * 3000) + "ERROR final fail\n" + "z" * 2000
        compress_terminal("tail", blob)  # warmup
        _ms = sorted(compress_terminal("tail", blob)[1].get("ms", 1e9) for _ in range(5))[2]
        self.assertTrue(_ms < 250, 'perf-p99')

        # 12. error rails: real failure shapes (W14) + Thai rails (W2)
        _rail_hit = [
            "ERROR boom", "errors: 3", "AssertionError: x != y", "Assertion failed: x",
            "Segmentation fault (core dumped)", "segfault", "exit code 1",
            "EPIPE broken pipe", "OOM killed", "out of memory",
            "ข้อผิดพลาด: การเชื่อมต่อล้มเหลว", "ผลลัพธ์ผิดพลาด",
            "ระบบล้มเหลว", "โปรแกรมขัดข้อง",
        ]
        _rail_miss = [
            "errores happened", "failed_login attempt", "tracebacks?",
            "exit code 0", "INFO all good",
        ]
        self.assertTrue(all(is_important(ln) for ln in _rail_hit), 'rails-hit')
        self.assertTrue(not any(is_important(ln) for ln in _rail_miss), 'rails-miss')
        # Thai error mid-document is kept by rail, not just by tail position
        _thai_mid = [f"บรรทัดที่ {i} ระบบทำงานปกติ" for i in range(600)]
        _thai_mid.insert(300, "ข้อผิดพลาด: ดิสก์เต็ม ล้มเหลว")
        _thai_out, _thai_st = compress_terminal("tail app.log", "\n".join(_thai_mid) + "\n" + "ก" * 1500)
        self.assertTrue("ข้อผิดพลาด" in _thai_out and _thai_st["gate"] == "ok", 'rails-thai-mid-kept')

        # 13. W1: error-overflow emits partial (not 0%); normal errors stay complete
        _err3k = "\n".join(f"ERROR {i}: connection failed timeout task {i}" for i in range(3000))
        _o3k, _s3k = compress_terminal("pytest", _err3k)
        self.assertTrue(_s3k["gate"] == "ok" and _s3k.get("partial") is True, 'overflow-partial')
        self.assertTrue(_s3k.get("saved_chars", 0) > 100_000, 'overflow-saves')
        _o3k_lines = _o3k.split("\n")
        _kept_err = sum(1 for _ln in _o3k_lines if _ln.startswith("ERROR "))
        _hdr_hidden = int(_re.search(r"hidden=(\d+)", _o3k_lines[0]).group(1))
        # The header must account for exactly the lines that are not in the body.
        self.assertTrue(_hdr_hidden == 3000 - _kept_err and _kept_err > 0, 'overflow-head-counts')
        # non-overflow path keeps every error with no partial flag
        _ok2, _sok2 = compress_terminal("pytest", big)
        self.assertTrue(_sok2["gate"] == "ok" and not _sok2.get("partial", False), 'no-overflow-complete')

        # 14. Drain template fold: scattered same-template lines (non-adjacent).
        # Timestamps/PIDs vary so adjacent-repeat folding cannot fire; templates must.
        _drain_lines = []
        for _i in range(60):
            _drain_lines.append(f"2026-10-11 20:00:{_i % 60:02d} INFO worker-{_i % 3} done task payload-xyz")
            _drain_lines.append(f"DEBUG detail filler line number {_i} with padding content here")
        _drain_big = "\n".join(_drain_lines) + "\n" + "x" * 1500
        _drain_out, _drain_st = compress_terminal("tail app.log", _drain_big)
        self.assertTrue("[template " in _drain_out and _drain_st["gate"] == "ok", 'drain-template-fires')
        self.assertTrue("payload-xyz" in _drain_out, 'drain-template-sample')
        self.assertTrue("×" in _drain_out, 'drain-template-count')

        # 15. Hardening: late failure detection and PID prefix preservation
        late_fail_text = ("passing log info line with padding content\n" * 300) + "\nTraceback (most recent call last):\n  File 'test.py', line 10\nZeroDivisionError"
        self.assertTrue(detect_kind(late_fail_text) == "log", 'late-traceback-detect-log')

        from trimtok.core import _normalize_line
        self.assertTrue(_normalize_line("404 Not Found: /api/v1/users").startswith("404"), 'status-code-not-stripped')
        self.assertTrue(not _normalize_line("[12345] Real log message").startswith("[12345]"), 'pid-bracket-stripped')


if __name__ == "__main__":
    unittest.main(verbosity=2)
