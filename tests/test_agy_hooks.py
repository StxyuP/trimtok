"""Tests for Trimtok Antigravity (AGY) lifecycle hooks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib
import json
import os
import pathlib
import sys
import tempfile
import unittest
import unittest.mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "agy-plugin" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _iso_ago(seconds: int) -> str:
    """Return an ISO-8601 UTC timestamp offset into the past."""
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_transcript(path: pathlib.Path, input_tokens: int, cache_tokens: int, created_at: str, model: str = "gemini-pro") -> None:
    """Write a minimal JSONL transcript entry with token counts."""
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_tokens,
        "model": model,
        "created_at": created_at,
    }
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")


class TestAgyHooks(unittest.TestCase):
    """End-to-end unit tests for agy_common, agy_pre_invocation, agy_pre_read_gate, agy_pre_tool_use, and agy_run_compressed."""

    def setUp(self) -> None:
        """Isolate AGY state, CCR dir, and gemini root in a temporary directory."""
        self.tmp = tempfile.TemporaryDirectory(prefix="tt-agy-hooks-", ignore_cleanup_errors=True)
        self.root = pathlib.Path(self.tmp.name)
        self._env_backup = dict(os.environ)
        os.environ["HOME"] = os.environ["USERPROFILE"] = str(self.root)
        os.environ["TRIMTOK_AGY_STATE_DIR"] = str(self.root / "state")
        os.environ["TRIMTOK_GEMINI_ROOT"] = str(self.root / ".gemini")
        os.environ.pop("TRIMTOK_AGY_DIR", None)
        os.environ.pop("TRIMTOK_AGY_DISABLE", None)

    def tearDown(self) -> None:
        """Restore environment variables and remove temp files."""
        os.environ.clear()
        os.environ.update(self._env_backup)
        self.tmp.cleanup()

    def test_imports_clean_without_trimtok_agy_dir(self) -> None:
        """Verify all AGY hook scripts import cleanly when TRIMTOK_AGY_DIR is unset."""
        for mod_name in (
            "agy_common",
            "agy_pre_invocation",
            "agy_pre_read_gate",
            "agy_pre_tool_use",
            "agy_run_compressed",
        ):
            mod = importlib.import_module(mod_name)
            importlib.reload(mod)
            self.assertIsNotNone(mod)

    def test_pre_invocation_soft_tip_idle_and_rearm(self) -> None:
        """Verify 0-token UI tips, cache TTL pre-warn/cold alert, hard warn, and /compact re-arm."""
        import agy_common
        import agy_pre_invocation as pre_inv

        transcript = self.root / "logs" / "transcript_full.jsonl"
        conv_id = "conv-pre-inv-1"

        # Below threshold -> silent {}
        _write_transcript(transcript, 10_000, 30_000, _iso_ago(10))
        self.assertEqual(pre_inv.handle_pre_invocation({"conversationId": conv_id, "transcriptPath": str(transcript)}), {})

        # Below soft threshold (105k) -> stay silent to avoid alert fatigue
        _write_transcript(transcript, 5_000, 100_000, _iso_ago(10))
        self.assertEqual(pre_inv.handle_pre_invocation({"conversationId": conv_id, "transcriptPath": str(transcript)}), {})

        # 170k context -> 0-model-token UI tip
        _write_transcript(transcript, 20_000, 150_000, _iso_ago(10))
        res = pre_inv.handle_pre_invocation({"conversationId": conv_id, "transcriptPath": str(transcript)})
        step = res["injectSteps"][0]["systemMessage"]
        self.assertEqual(step["systemMessage"], "")
        self.assertIn("170k tok", step["metadata"]["user_markdown"])

        # Same tier again -> silent {}
        self.assertEqual(pre_inv.handle_pre_invocation({"conversationId": conv_id, "transcriptPath": str(transcript)}), {})

        # Idle 4m30s (270s) with default prewarn off -> silent {}
        _write_transcript(transcript, 20_000, 150_000, _iso_ago(270))
        self.assertEqual(pre_inv.handle_pre_invocation({"conversationId": conv_id, "transcriptPath": str(transcript)}), {})

        # Opt-in prewarn via env -> fires cache warmth tip
        with unittest.mock.patch.dict(os.environ, {"TRIMTOK_AGY_CACHE_PREWARN_SECS": "240"}):
            prewarn = pre_inv.handle_pre_invocation({"conversationId": conv_id, "transcriptPath": str(transcript)})
        step = prewarn["injectSteps"][0]["systemMessage"]
        self.assertEqual(step["systemMessage"], "")
        self.assertIn("Trimtok Warmth", step["metadata"]["user_markdown"])

        # Idle 6m (360s) at 170k -> cold cache alert (0 model tokens)
        _write_transcript(transcript, 20_000, 150_000, _iso_ago(360))
        cold = pre_inv.handle_pre_invocation({"conversationId": conv_id, "transcriptPath": str(transcript)})
        step = cold["injectSteps"][0]["systemMessage"]
        self.assertEqual(step["systemMessage"], "")
        self.assertIn("Cache Cold", step["metadata"]["user_markdown"])

        # New turn idle 6m within 30m cooldown -> suppressed {}
        _write_transcript(transcript, 20_000, 150_000, _iso_ago(350))
        self.assertEqual(pre_inv.handle_pre_invocation({"conversationId": conv_id, "transcriptPath": str(transcript)}), {})

        # 250k -> model-facing hard warning
        _write_transcript(transcript, 10_000, 240_000, _iso_ago(5))
        hard = pre_inv.handle_pre_invocation({"conversationId": conv_id, "transcriptPath": str(transcript)})
        step = hard["injectSteps"][0]["systemMessage"]
        self.assertIn("[trimtok context guard]", step["systemMessage"])

        # Seed seen_reads then simulate /compact drop (250k -> 45k) -> must clear caches & re-arm
        cpath = agy_common.conv_state_path(conv_id)
        st = agy_common.load_json_dict(cpath)
        st["seen_reads"] = {"foo|1|100": {"mtime_ns": 1, "step": 1, "warned": False}}
        st["seen_searches"] = {"grep_search|.|foo|": {"step": 1, "warned": False}}
        agy_common.save_conv_state(cpath, st)

        _write_transcript(transcript, 5_000, 40_000, _iso_ago(5))
        self.assertEqual(pre_inv.handle_pre_invocation({"conversationId": conv_id, "transcriptPath": str(transcript)}), {})
        after = agy_common.load_json_dict(cpath)
        self.assertEqual(after["threshold"], 0)
        self.assertEqual(after["seen_reads"], {})
        self.assertEqual(after["seen_searches"], {})

    def test_rotated_chunk_transcript_discovery(self) -> None:
        """Verify rotated chunks/transcript_full/*.jsonl are scanned when main file is absent."""
        import agy_common

        chunk = self.root / "logs" / "chunks" / "transcript_full" / "0001.jsonl"
        _write_transcript(chunk, 12_000, 88_000, _iso_ago(5))
        tokens, model, _ = agy_common.read_latest_context_tokens(str(self.root / "logs" / "transcript.jsonl"))
        self.assertEqual(tokens, 100_000)
        self.assertEqual(model, "gemini-pro")

    def test_read_gate_vision_bypass_lockfile_and_single_line_spill(self) -> None:
        """Verify media bypass, lockfile preview gate, and giant single-line spill guard."""
        import agy_pre_read_gate as gate

        # 1. Media/Vision bypass
        img = self.root / "shot.png"
        img.write_bytes(b"\x89PNG" + b"0" * 50_000)
        res = gate.handle_pre_read({"toolCall": {"name": "read_file", "args": {"Path": str(img)}}})
        self.assertEqual(res["decision"], "allow")

        # 2. Lockfile gate: deny once with preview, allow on retry
        lock = self.root / "package-lock.json"
        lock.write_text("\n".join(f'  "pkg-{i}": "1.0.{i}",' for i in range(400)), encoding="utf-8")
        payload = {"conversationId": "conv-lock", "stepIdx": 1, "toolCall": {"name": "read_file", "args": {"Path": str(lock)}}}
        first = gate.handle_pre_read(payload)
        self.assertEqual(first["decision"], "deny")
        self.assertIn("[trimtok lockfile gate]", first["reason"])
        self.assertIn("CCR ref: #c", first["reason"])
        retry = gate.handle_pre_read({**payload, "stepIdx": 2})
        self.assertEqual(retry["decision"], "allow")

        # 3. Giant single-line spill guard (>20 KB line)
        minified = self.root / "bundle.json"
        minified.write_text('{"data":"' + ("x" * 25_000) + '"}\n', encoding="utf-8")
        sp_payload = {"conversationId": "conv-spill", "stepIdx": 1, "toolCall": {"name": "read_file", "args": {"Path": str(minified)}}}
        first_sp = gate.handle_pre_read(sp_payload)
        self.assertEqual(first_sp["decision"], "deny")
        self.assertIn("[trimtok spill guard]", first_sp["reason"])
        retry_sp = gate.handle_pre_read({**sp_payload, "stepIdx": 2})
        self.assertEqual(retry_sp["decision"], "allow")

    def test_read_dedupe_contiguous_union_and_write_invalidation(self) -> None:
        """Verify contiguous-union read dedupe and immediate invalidation on write_file."""
        import agy_pre_read_gate as gate
        import agy_pre_tool_use as pre_tool

        src = self.root / "sample.py"
        src.write_text("\n".join(f"x_{i} = {i}" for i in range(250)) + "\n", encoding="utf-8")
        conv_id = "conv-dedupe"

        def _read(step: int, s: int, e: int) -> dict:
            """Invoke handle_pre_read for a bounded slice of src."""
            return gate.handle_pre_read(
                {
                    "conversationId": conv_id,
                    "stepIdx": step,
                    "toolCall": {"name": "read_file", "args": {"Path": str(src), "StartLine": s, "EndLine": e}},
                }
            )

        self.assertEqual(_read(1, 1, 100)["decision"], "allow")
        self.assertEqual(_read(2, 101, 200)["decision"], "allow")

        # Contiguous union (1..200) covers 50..150 -> deny once, allow on immediate retry
        dup = _read(3, 50, 150)
        self.assertEqual(dup["decision"], "deny")
        self.assertIn("[trimtok read dedupe]", dup["reason"])
        self.assertEqual(_read(4, 50, 150)["decision"], "allow")

        # Retrying 50..150 must not silence warning for another covered sub-range 10..40
        self.assertEqual(_read(5, 10, 40)["decision"], "deny")

        # Editing the file invalidates cached read slices immediately
        pre_tool.handle_pre_tool_use(
            {
                "conversationId": conv_id,
                "toolCall": {"name": "edit_file", "args": {"Path": str(src), "Replacement": "x_0 = 99"}},
            }
        )
        self.assertEqual(_read(6, 10, 40)["decision"], "allow")

    def test_structured_outline_auto_skeleton(self) -> None:
        """Verify whole-file auto-skeleton handles large Markdown files and allows repeat override."""
        import agy_pre_read_gate as gate

        doc = self.root / "guide.md"
        sections = []
        for i in range(1, 45):
            sections.append(f"## Section {i}\n" + ("body line content here\n" * 35))
        doc.write_text("\n".join(sections), encoding="utf-8")
        payload = {"conversationId": "conv-md", "stepIdx": 1, "toolCall": {"name": "read_file", "args": {"Path": str(doc)}}}
        first = gate.handle_pre_read(payload)
        self.assertEqual(first["decision"], "deny")
        self.assertIn("[trimtok auto-skeleton]", first["reason"])
        self.assertIn("## Section 1", first["reason"])
        second = gate.handle_pre_read({**payload, "stepIdx": 2})
        self.assertEqual(second["decision"], "allow")

    def test_pre_tool_use_prefix_guard_stub_guard_search_board_subagent(self) -> None:
        """Verify prefix-edit guard, stub write-back guard, search dedupe, board cap, and subagent hint."""
        import agy_pre_tool_use as pre_tool

        conv_id = "conv-router"
        transcript = self.root / "logs" / "transcript_full.jsonl"
        _write_transcript(transcript, 10_000, 90_000, _iso_ago(10))

        # 1. Stub write-back guard
        stub_res = pre_tool.handle_pre_tool_use(
            {
                "conversationId": conv_id,
                "toolCall": {
                    "name": "write_file",
                    "args": {"Path": str(self.root / "app.py"), "Content": "[tt:folded L1-L50 (50L) #c1]"},
                },
            }
        )
        self.assertEqual(stub_res["decision"], "deny")

        # 2. Prefix-edit cache guard at >=80k context -> ask
        gemini_md = self.root / ".gemini" / "GEMINI.md"
        gemini_md.parent.mkdir(parents=True, exist_ok=True)
        gemini_md.write_text("# rules\n", encoding="utf-8")
        prefix_res = pre_tool.handle_pre_tool_use(
            {
                "conversationId": conv_id,
                "transcriptPath": str(transcript),
                "toolCall": {"name": "edit_file", "args": {"Path": str(gemini_md), "Replacement": "# updated"}},
            }
        )
        self.assertEqual(prefix_res["decision"], "ask")
        self.assertIn("[trimtok cache guard]", prefix_res["reason"])

        # 3. Search dedupe + write invalidation
        search_payload = {
            "conversationId": conv_id,
            "stepIdx": 10,
            "toolCall": {"name": "grep_search", "args": {"SearchPath": str(self.root), "Query": "needle"}},
        }
        self.assertEqual(pre_tool.handle_pre_tool_use(search_payload)["decision"], "allow")
        self.assertEqual(pre_tool.handle_pre_tool_use({**search_payload, "stepIdx": 11})["decision"], "deny")
        self.assertEqual(pre_tool.handle_pre_tool_use({**search_payload, "stepIdx": 12})["decision"], "allow")

        # 4. read_board default cap
        board_res = pre_tool.handle_pre_tool_use({"toolCall": {"name": "read_board", "args": {}}})
        self.assertEqual(board_res.get("overwrite"), {"limit": 25})
        board_explicit = pre_tool.handle_pre_tool_use({"toolCall": {"name": "read_board", "args": {"limit": 50}}})
        self.assertNotIn("overwrite", board_explicit)

        # 5. invoke_subagent idempotent budget hint
        sub_res = pre_tool.handle_pre_tool_use({"toolCall": {"name": "invoke_subagent", "args": {"Prompt": "Audit foo.py"}}})
        prompt1 = sub_res["overwrite"]["Prompt"]
        self.assertIn("[Trimtok Budget]", prompt1)
        sub_res2 = pre_tool.handle_pre_tool_use({"toolCall": {"name": "invoke_subagent", "args": {"Prompt": prompt1}}})
        self.assertNotIn("overwrite", sub_res2)

        # 6. run_command wrap vs skip + PowerShell quote escaping
        wrap_res = pre_tool.handle_pre_tool_use({"toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}}})
        wrap_cmd = wrap_res["overwrite"]["CommandLine"]
        self.assertTrue("trimtok-hook" in wrap_cmd or "agy_run_compressed.py" in wrap_cmd, wrap_cmd)
        skip_res = pre_tool.handle_pre_tool_use({"toolCall": {"name": "run_command", "args": {"CommandLine": "trimtok status"}}})
        self.assertNotIn("overwrite", skip_res)
        self.assertEqual(pre_tool._ps_quote("a'b"), "'a''b'")

    def test_pre_tool_use_wraps_powershell_search_cmdlets(self) -> None:
        """Verify Get-ChildItem and Select-String wrap while git status stays unwrapped."""
        import agy_pre_tool_use as pre_tool

        for cmd in ("Get-ChildItem -Recurse", "gci src", "Select-String -Pattern foo", "sls bar"):
            res = pre_tool.handle_pre_tool_use({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            wrapped = res.get("overwrite", {}).get("CommandLine", "")
            self.assertTrue("trimtok-hook" in wrapped or "agy_run_compressed.py" in wrapped, f"{cmd}: {wrapped}")
        git_status = pre_tool.handle_pre_tool_use({"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}})
        self.assertNotIn("overwrite", git_status)

    def test_normalize_terminal_output_strips_ansi_and_progress_frames(self) -> None:
        """Verify ANSI CSI/OSC sequences and carriage-return spinner frames collapse cleanly."""
        import agy_run_compressed as runner

        raw = "\x1b[32mok\x1b[0m\nloading 10%\rloading 100%\n\x1b[2Ktemp\x1b[2K\nไทยทดสอบ\r\ndone"
        out = runner._normalize_terminal_output(raw)
        self.assertEqual(out, "ok\nloading 100%\nไทยทดสอบ\ndone")

    def test_cap_inline_utf8_bounds_bytes_and_persists_ccr(self) -> None:
        """Verify oversized output is head-tail capped within max_bytes with a CCR ref."""
        import agy_run_compressed as runner

        raw = "\n".join(f"line-{i:04d} ไทย " + ("x" * 60) for i in range(250))
        stored: list[str] = []

        def _fake_put(payload: str) -> str:
            stored.append(payload)
            return "#cTest1"

        capped, ref, did_cap = runner._cap_inline_utf8(raw, raw, 8800, _fake_put)
        self.assertTrue(did_cap)
        self.assertEqual(ref, "#cTest1")
        self.assertEqual(stored, [raw])
        self.assertLessEqual(len(capped.encode("utf-8")), 8800)
        self.assertIn("[tt:inline_cap", capped)
        self.assertIn("line-0000", capped)
        self.assertIn("line-0249", capped)

    def test_cap_inline_utf8_fails_open_without_ccr_ref(self) -> None:
        """Verify oversized output returns unchanged when CCR persistence fails or cap is disabled."""
        import agy_run_compressed as runner

        raw = "a" * 12000
        out_fail, ref_fail, did_fail = runner._cap_inline_utf8(raw, raw, 8800, lambda _: None)
        self.assertFalse(did_fail)
        self.assertEqual(ref_fail, "")
        self.assertEqual(out_fail, raw)

        out_off, _, did_off = runner._cap_inline_utf8(raw, raw, 0, lambda _: "#cNever")
        self.assertFalse(did_off)
        self.assertEqual(out_off, raw)

    def test_build_subprocess_env_defaults_ci_with_opt_out(self) -> None:
        """Verify CI=1 is defaulted unless CI is already set or TRIMTOK_AGY_NO_CI=1."""
        import agy_run_compressed as runner

        self.assertEqual(runner._build_subprocess_env({})["CI"], "1")
        self.assertEqual(runner._build_subprocess_env({"CI": ""})["CI"], "")
        self.assertNotIn("CI", runner._build_subprocess_env({"TRIMTOK_AGY_NO_CI": "1"}))

    def test_step_idx_fallback_and_tool_telemetry_hook(self) -> None:
        """Verify dedupe works without stepIdx and logs under hook='tool' for trimtok gain."""
        import agy_pre_read_gate as gate
        import agy_pre_tool_use as pre_tool

        src = self.root / "nostep.py"
        src.write_text("\n".join(f"v_{i} = {i}" for i in range(60)) + "\n", encoding="utf-8")

        p_read = {"conversationId": "conv-nostep", "toolCall": {"name": "read_file", "args": {"Path": str(src), "StartLine": 1, "EndLine": 40}}}
        self.assertEqual(gate.handle_pre_read(p_read)["decision"], "allow")
        self.assertEqual(gate.handle_pre_read(p_read)["decision"], "deny")
        self.assertEqual(gate.handle_pre_read(p_read)["decision"], "allow")

        p_search = {"conversationId": "conv-nostep", "toolCall": {"name": "grep_search", "args": {"SearchPath": str(self.root), "Query": "v_1"}}}
        self.assertEqual(pre_tool.handle_pre_tool_use(p_search)["decision"], "allow")
        self.assertEqual(pre_tool.handle_pre_tool_use(p_search)["decision"], "deny")

        usage_file = self.root / ".trimtok" / "usage.jsonl"
        rows = [json.loads(ln) for ln in usage_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertTrue(any(r.get("hook") == "tool" and r.get("cmd") == "read_file" for r in rows))
        self.assertTrue(any(r.get("hook") == "tool" and r.get("cmd") == "grep_search" for r in rows))

    def test_doctor_agy_health(self) -> None:
        """Verify the doctor agy_plugin_health check."""
        from trimtok import core, report

        pdir = self.root / ".gemini" / "config" / "plugins" / "trimtok"
        (pdir / "scripts").mkdir(parents=True, exist_ok=True)
        (pdir / "plugin.json").write_text(json.dumps({"version": core.VERSION}), encoding="utf-8")
        (pdir / "hooks.json").write_text(
            json.dumps({"t": {"PreInvocation": [{"type": "command", "command": "python scripts/agy_pre_invocation.py"}]}}),
            encoding="utf-8",
        )
        (pdir / "scripts" / "agy_pre_invocation.py").write_text("# ok\n", encoding="utf-8")
        ok_chk = report._check_agy_plugin_health(core.VERSION)
        self.assertIsNotNone(ok_chk)
        self.assertEqual(ok_chk["status"], "ok")

        # Duplicate enabled legacy hook -> warn
        (self.root / ".gemini" / "config" / "hooks.json").write_text(
            json.dumps({"trimtok-agy": {"enabled": True}}),
            encoding="utf-8",
        )
        warn_chk = report._check_agy_plugin_health(core.VERSION)
        self.assertEqual(warn_chk["status"], "warn")
        self.assertIn("duplicate legacy trimtok-agy", warn_chk["detail"])

    def test_read_gate_logs_ccr_hash_and_caps_single_line_before(self) -> None:
        """Verify lockfile_gate logs its CCR ref and single_line_guard caps before at 46,080 bytes."""
        import agy_pre_read_gate as gate

        lock = self.root / "yarn.lock"
        lock.write_text("\n".join(f'pkg-{i}@1.0.{i}: "sha"' for i in range(400)), encoding="utf-8")
        gate.handle_pre_read({"conversationId": "conv-h1", "stepIdx": 1, "toolCall": {"name": "read_file", "args": {"Path": str(lock)}}})

        huge = self.root / "huge.json"
        huge.write_text('{"x":"' + ("a" * 60_000) + '"}\n', encoding="utf-8")
        gate.handle_pre_read({"conversationId": "conv-h2", "stepIdx": 1, "toolCall": {"name": "read_file", "args": {"Path": str(huge)}}})

        usage_file = self.root / ".trimtok" / "usage.jsonl"
        rows = [json.loads(ln) for ln in usage_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        lock_row = next(r for r in rows if r.get("kind") == "lockfile_gate")
        spill_row = next(r for r in rows if r.get("kind") == "single_line_guard")
        self.assertTrue(str(lock_row.get("hash") or "").startswith("#c"))
        self.assertTrue(str(spill_row.get("hash") or "").startswith("#c"))
        self.assertEqual(spill_row["before"], 46_080)

    def test_log_fast_records_ansi_strip_savings(self) -> None:
        """Verify _log_fast reports gate=ok/ansi_strip when normalization shrunk raw output."""
        import agy_run_compressed as runner

        runner.DATA_DIR = self.root / ".trimtok"
        runner.DATA_DIR.mkdir(parents=True, exist_ok=True)
        runner._log_fast("python", 180_000, 1.2, after=2_000)
        runner._log_fast("python", 500, 0.1, after=500)
        rows = [json.loads(ln) for ln in (runner.DATA_DIR / "usage.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(rows[0]["gate"], "ok")
        self.assertEqual(rows[0]["reason"], "ansi_strip")
        self.assertEqual(rows[0]["after"], 2_000)
        self.assertEqual(rows[0]["saved"], 178_000)
        self.assertEqual(rows[1]["gate"], "passthrough_small")
        self.assertEqual(rows[1]["reason"], "below_min_chars")

    def test_wrapper_script_preserves_cmdlet_failure_after_native_ok(self) -> None:
        """Verify the PowerShell wrapper resets LASTEXITCODE, flushes tables, and checks $? first."""
        import agy_pre_tool_use as pre_tool
        import subprocess

        if os.name != "nt":
            self.skipTest("PowerShell wrapper check is Windows-only")
        script = pre_tool._write_script("python -c \"print('ok')\"; Get-Content C:\\no_such_file_xyz")
        try:
            body = script.read_text(encoding="utf-8")
            self.assertIn("$global:LASTEXITCODE = $null", body)
            self.assertIn("} | Out-Default", body)
            self.assertIn("$__tt_ok = $?", body)
            self.assertLess(body.index("$__tt_ok = $?"), body.index("$__tt_code = 0"))
            self.assertLess(body.index("if (-not $__tt_ok)"), body.index("elseif ($LASTEXITCODE -ne $null)"))
        finally:
            script.unlink(missing_ok=True)

        # Regression: Select-Object table output must not vanish when wrapper calls exit 0.
        tbl_script = pre_tool._write_script(f"Get-ChildItem '{self.root}' | Select-Object Name -First 2")
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(tbl_script)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("Name", proc.stdout)
        finally:
            tbl_script.unlink(missing_ok=True)

    def test_run_with_streaming_emits_live_before_exit(self) -> None:
        """Verify slow commands flush lines live before process exit without duplicating output."""
        import agy_run_compressed as runner
        import io
        from contextlib import redirect_stdout

        code = "import sys, time; print('FIRST_LINE', flush=True); time.sleep(0.35); print('SECOND_LINE', flush=True)"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc, raw, streamed, capped = runner._run_with_streaming(
                [sys.executable, "-c", code], None, stream_after_ms=120, stream_max_bytes=6400
            )
        self.assertEqual(rc, 0)
        self.assertTrue(streamed)
        self.assertFalse(capped)
        self.assertIn("FIRST_LINE", buf.getvalue())
        self.assertIn("SECOND_LINE", buf.getvalue())
        self.assertIn("FIRST_LINE", raw)
        self.assertEqual(buf.getvalue().count("FIRST_LINE"), 1)

    def test_run_with_streaming_caps_noisy_live_output(self) -> None:
        """Verify noisy slow commands stop live echoing at stream_max_bytes while capturing full raw."""
        import agy_run_compressed as runner
        import io
        from contextlib import redirect_stdout

        code = "import time\nfor i in range(40): print(f'row-{i:02d}-' + 'x'*40, flush=True)\ntime.sleep(0.30)\nprint('TAIL_END', flush=True)"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc, raw, streamed, capped = runner._run_with_streaming(
                [sys.executable, "-c", code], None, stream_after_ms=80, stream_max_bytes=300
            )
        self.assertEqual(rc, 0)
        self.assertTrue(streamed)
        self.assertTrue(capped)
        self.assertIn("[tt:stream_cap", buf.getvalue())
        self.assertIn("TAIL_END", raw)

    def test_wrapper_script_has_utf8_bom_thai_and_early_return_exit_code(self) -> None:
        """Verify Windows wrapper writes UTF-8 BOM, preserves Thai, and catches failed cmdlet before return."""
        import agy_pre_tool_use as pre_tool
        import agy_run_compressed as runner
        import subprocess

        if os.name != "nt":
            self.skipTest("PowerShell wrapper check is Windows-only")

        thai_script = pre_tool._write_script("Write-Output 'ทดสอบภาษาไทย'")
        try:
            raw = thai_script.read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), f"missing UTF-8 BOM: {raw[:8]!r}")
            parsed = runner._parse_meta(thai_script.read_text(encoding="utf-8"))
            self.assertIn("ทดสอบภาษาไทย", parsed.get("raw_cmd", ""))
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(thai_script)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("ทดสอบภาษาไทย", proc.stdout)
        finally:
            thai_script.unlink(missing_ok=True)

        fail_script = pre_tool._write_script("Get-Item 'C:\\definitely_missing_trimtok_xyz'; return")
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(fail_script)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
        finally:
            fail_script.unlink(missing_ok=True)

        ok_script = pre_tool._write_script(
            "Get-Item 'C:\\definitely_missing_trimtok_xyz' -ErrorAction SilentlyContinue; Write-Output 'still_ok'"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ok_script)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("still_ok", proc.stdout)
        finally:
            ok_script.unlink(missing_ok=True)

    def test_run_with_streaming_thai_split_and_stderr_no_mojibake(self) -> None:
        """Verify split 3-byte Thai UTF-8 sequences and concurrent stderr stay intact per stream."""
        import agy_run_compressed as runner
        import io
        from contextlib import redirect_stdout

        code = (
            "import sys, time\n"
            "b = 'ทดสอบภาษาไทย\\n'.encode('utf-8')\n"
            "sys.stdout.buffer.write(b[:2]); sys.stdout.buffer.flush()\n"
            "sys.stderr.write('ERR_MID_LINE\\n'); sys.stderr.flush()\n"
            "time.sleep(0.20)\n"
            "sys.stdout.buffer.write(b[2:]); sys.stdout.buffer.flush()\n"
            "time.sleep(0.10)\n"
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc, raw, streamed, capped = runner._run_with_streaming(
                [sys.executable, "-c", code], None, stream_after_ms=60, stream_max_bytes=6400
            )
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertTrue(streamed)
        self.assertFalse(capped)
        self.assertNotIn("\ufffd", out)
        self.assertNotIn("\ufffd", raw)
        self.assertIn("ทดสอบภาษาไทย", out)
        self.assertIn("ERR_MID_LINE", out)
        self.assertEqual(out.count("ทดสอบภาษาไทย"), 1)

    def test_stream_cap_no_double_print_on_7kb(self) -> None:
        """Verify ~7KB output capped during live streaming emits unstreamed tail without duplicating lines."""
        import agy_pre_tool_use as pre_tool
        import agy_run_compressed as runner
        import io
        from contextlib import redirect_stdout

        runner.DATA_DIR = self.root / ".trimtok"
        runner.DATA_DIR.mkdir(parents=True, exist_ok=True)
        emitter = self.root / "emit_7k.py"
        emitter.write_text(
            "import time\n"
            "time.sleep(0.08)\n"
            "for i in range(100):\n"
            "    print(f'row-{i:03d}-' + 'x' * 61, flush=True)\n"
            "time.sleep(0.25)\n"
            "print('FINAL_TAIL_MARKER', flush=True)\n",
            encoding="utf-8",
        )
        cmd = f'& "{sys.executable}" "{emitter}"' if os.name == "nt" else f'"{sys.executable}" "{emitter}"'
        script = pre_tool._write_script(cmd)

        buf = io.StringIO()
        try:
            with (
                unittest.mock.patch.object(runner, "STREAM_AFTER_MS", 40),
                unittest.mock.patch.object(runner, "STREAM_MAX_BYTES", 6400),
                unittest.mock.patch.object(runner, "MIN_CHARS", 8192),
                unittest.mock.patch.object(runner, "MAX_INLINE_BYTES", 8800),
                unittest.mock.patch.object(sys, "argv", ["agy_run_compressed.py", str(script), str(self.root)]),
                redirect_stdout(buf),
            ):
                rc = runner.main()
        finally:
            script.unlink(missing_ok=True)

        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("[tt:stream_cap", out)
        self.assertIn("FINAL_TAIL_MARKER", out)
        for i in range(100):
            self.assertEqual(out.count(f"row-{i:03d}-"), 1, f"row-{i:03d}- duplicated or missing")
        self.assertEqual(out.count("FINAL_TAIL_MARKER"), 1)
        rows = [json.loads(ln) for ln in (runner.DATA_DIR / "usage.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(rows[-1]["gate"], "passthrough_stream")
        self.assertEqual(rows[-1]["reason"], "stream_cap_tail")

    def test_log_fast_passthrough_stream_telemetry(self) -> None:
        """Verify _log_fast accepts explicit gate and reason for live streaming telemetry parity."""
        import agy_run_compressed as runner

        runner.DATA_DIR = self.root / ".trimtok"
        runner.DATA_DIR.mkdir(parents=True, exist_ok=True)
        runner._log_fast(
            "python",
            1234,
            0.5,
            after=1234,
            gate="passthrough_stream",
            reason="stream_live",
        )
        rows = [json.loads(ln) for ln in (runner.DATA_DIR / "usage.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(rows[-1]["gate"], "passthrough_stream")
        self.assertEqual(rows[-1]["reason"], "stream_live")
        self.assertEqual(rows[-1]["saved"], 0)

    def test_git_commit_skip_requires_standalone_message_flag(self) -> None:
        """Verify git commit matches -m/--message as standalone flags, not substrings like foo-main."""
        import agy_pre_tool_use as pre_tool

        for should_skip in (
            "git commit",
            "git commit foo-main",
            "git commit -main",
            "git commit --amend --no-edit",
            "git commit --my-flag",
            "git commit --amend; echo -m",
        ):
            self.assertIsNotNone(pre_tool.SKIP_RE.search(should_skip), f"expected skip for {should_skip!r}")
            res = pre_tool.handle_pre_tool_use(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": f"pytest -q && {should_skip}"}}}
            )
            self.assertNotIn("overwrite", res, f"expected unwrapped for pytest && {should_skip!r}")

        for should_allow_wrap in (
            'git commit -m "fix"',
            'git commit -m"fix"',
            'git commit --message "fix"',
            'git commit --message="fix"',
            'GIT COMMIT -M "fix"',
            'git commit -a -m "fix"',
        ):
            self.assertIsNone(pre_tool.SKIP_RE.search(should_allow_wrap), f"expected wrap-eligible for {should_allow_wrap!r}")
            res = pre_tool.handle_pre_tool_use(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": f"pytest -q && {should_allow_wrap}"}}}
            )
            self.assertIn("overwrite", res, f"expected wrapped for pytest && {should_allow_wrap!r}")


if __name__ == "__main__":
    unittest.main()
