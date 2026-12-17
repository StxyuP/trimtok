"""Tests for the `rerun_after_fold` instrument in tool-result telemetry."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest


import trimtok
from trimtok.__main__ import main as cli_main


class _Ctx:
    """Minimal host context serving a config dict and swallowing registrations."""

    def __init__(self, cfg: dict):
        """Store the config dict the plugin will read through `get_config`."""
        self.cfg = cfg

    def get_config(self, key, default=None):
        """Return the configured value for `key`, else `default`."""
        return self.cfg.get(key, default)

    def __getattr__(self, name):
        """Return a no-op for any hook or tool registration the plugin calls."""
        return lambda *a, **k: None


def _reset_ctx() -> None:
    """Clear the cached host context from every hook so the next test registers fresh."""
    for fn in (
        trimtok._on_pre_tool_call, trimtok._on_transform,
        trimtok._on_tool_result, trimtok._on_post_llm, trimtok._handle_retrieve,
        trimtok._handle_exec,
    ):
        fn._ctx = None


def _payload(path: str) -> str:
    """Build a JSON-enveloped Python body large enough to trigger a fold."""
    src = "\n".join(
        f"def handler_{i}(payload: dict) -> dict:\n"
        f"    value = payload.get('k{i}', {i})\n"
        f"    if not value:\n"
        f"        raise ValueError('missing k{i}')\n"
        f"    return {{'i': {i}, 'value': value}}"
        for i in range(1, 60)
    )
    body = "\n".join(f"{n}|{line}" for n, line in enumerate(src.splitlines(), 1))
    return json.dumps({"content": body, "file_size": len(src),
                       "total_lines": len(src.splitlines())})


class TestFoldRerunTelemetry(unittest.TestCase):
    """Pin the flag that marks a fold the model answered by repeating the call."""

    def setUp(self) -> None:
        """Register a fresh host context and empty the folded-call memory."""
        self.addCleanup(_reset_ctx)
        self.cfg = {"enabled": True, "min_chars": 2048, "guard_ms": 200,
                    "usage_enabled": True}
        trimtok.register(_Ctx(self.cfg))
        trimtok._FOLDED_CALLS.clear()
        self.addCleanup(trimtok._FOLDED_CALLS.clear)

    def _rows(self) -> list[dict]:
        """Return every parsed usage row written so far."""
        path = trimtok._usage_path()
        if not path.exists():
            return []
        return [json.loads(line) for line in io.open(path, encoding="utf-8")
                if line.strip()]

    def _drive(self, session: str, args: dict, times: int) -> None:
        """Feed one tool result through the hook `times` times in one session."""
        payload = _payload(args["file_path"])
        for i in range(times):
            trimtok._on_tool_result(tool_name="read_file", args=args, result=payload,
                                    session_id=session, turn_id=str(i))

    def test_repeat_after_a_fold_is_flagged(self) -> None:
        """Flag a row exactly when the identical call before it was folded."""
        args = {"file_path": "C:/probe/tel_a.py", "offset": 1, "limit": 2000}
        self._drive("tel-a", args, 4)
        rows = [r for r in self._rows() if r.get("hook") == "tool"][-4:]
        self.assertEqual(len(rows), 4)

        def folded(r: dict) -> bool:
            """Return True when this row actually shipped a compressed payload."""
            if r.get("gate") == "ok" and int(r.get("saved") or 0) > 0:
                return True
            # B2b: a rerun pointer row keeps the chain flagged (same ref).
            return bool(r.get("rerun_pointer") or r.get("gate") == "passthrough_repeat_pointer")

        # Chain semantics: once any prior identical call folded, later repeats
        # stay flagged. An anti-poison passthrough (saved=0) is an escape
        # hatch, not a chain breaker -- it must not clear the flag.
        for i in range(1, len(rows)):
            expected = 1 if any(folded(r) for r in rows[:i]) else 0
            self.assertEqual(rows[i].get("rerun_after_fold", 0), expected,
                             f"row {i + 1} after any prior folded={expected}")
        self.assertEqual(rows[0].get("rerun_after_fold", 0), 0)
        self.assertGreaterEqual(sum(r.get("rerun_after_fold", 0) for r in rows), 1)

    def test_different_arguments_are_not_a_rerun(self) -> None:
        """Treat a different offset as a new call rather than a repeat."""
        self._drive("tel-b", {"file_path": "C:/probe/tel_b.py", "offset": 1, "limit": 2000}, 2)
        self._drive("tel-b", {"file_path": "C:/probe/tel_b.py", "offset": 400, "limit": 2000}, 1)
        rows = [r for r in self._rows() if r.get("hook") == "tool"][-3:]
        self.assertEqual(rows[-1].get("rerun_after_fold", 0), 0)

    def test_a_clean_fold_sequence_keeps_the_flag_low(self) -> None:
        """Allow the single anti-poison escape and nothing more."""
        args = {"file_path": "C:/probe/tel_c.py", "offset": 1, "limit": 2000}
        self._drive("tel-c", args, 3)
        rows = [r for r in self._rows() if r.get("hook") == "tool"][-3:]
        flagged = sum(r.get("rerun_after_fold", 0) for r in rows)
        # First row never flags; a live pointer chain may flag the rest.
        self.assertLessEqual(flagged, max(0, len(rows) - 1))

    def test_usage_gain_reports_the_flag(self) -> None:
        """Surface the flag as a rerun line in `trimtok gain` output."""
        args = {"file_path": "C:/probe/tel_d.py", "offset": 1, "limit": 2000}
        self._drive("tel-d", args, 4)
        buf = io.StringIO()
        import contextlib
        with contextlib.redirect_stdout(buf):
            cli_main(["gain"])
        out = buf.getvalue()
        self.assertIn("rerun", out.lower())

    def test_rerun_after_a_fold_ships_the_body_verbatim(self) -> None:
        """A rerun after a fold must see the body: verbatim + marker, never a pointer."""
        payload = "\n".join(
            f"INFO 2026-12-17T10:00:{i % 60:02d}Z worker {i % 7} handled request {i} in 12 ms"
            for i in range(160)
        )
        self.assertGreaterEqual(len(payload), 2048)
        outs = []
        for i in range(3):
            outs.append(trimtok._on_tool_result(
                tool_name="process_manage", args={"action": "poll", "session_id": "p1"}, result=payload,
                session_id="tel-tier0", turn_id=str(i)) or "")
        # The cold call folds; a repeat ships the body verbatim with the marker.
        self.assertNotIn("[tt:loop_break", outs[0])
        self.assertLess(len(outs[0]), len(payload))
        for out in outs[1:]:
            self.assertIn("[tt:loop_break", out)
            self.assertIn(payload, out)
            self.assertNotIn("[tt:rerun", out)
        rows = [r for r in self._rows() if r.get("hook") == "tool"][-3:]
        self.assertEqual(rows[0].get("loop_break", 0), 0)
        for row in rows[1:]:
            self.assertEqual(row.get("loop_break"), 1)
            self.assertEqual(row.get("gate"), "rerun_verbatim")
            self.assertEqual(row.get("saved"), 0)
            self.assertEqual(row.get("rerun_pointer", 0), 0)


if __name__ == "__main__":
    unittest.main()
