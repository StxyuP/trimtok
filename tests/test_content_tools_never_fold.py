"""Content-delivery tools are never folded (loop guard, 2026-12-17).

Measured on ~4k real telemetry rows: folding the result of a tool whose output
*is* the answer made the model call the same tool again (trimtok_retrieve 82/105,
skill_view 55/81, session_search 11/17, skills_list 11/18, trimtok_exec 18/21,
brain_read 3/11, todo_list 3/3). These tests pin the new contract: verbatim,
and a rerun after any fold ships the body instead of a shorter pointer.
"""

from __future__ import annotations

import json

from trimtok.dedup import compress_tool_result
from trimtok.policy import _CONTENT_TOOLS, classify

CONTENT_TOOLS = (
    "trimtok_retrieve",
    "trimtok_exec",
    "skill_view",
    "skills_list",
    "brain_read",
    "session_search",
    "todo_list",
)


def test_content_tool_set_covers_the_measured_seven() -> None:
    assert set(CONTENT_TOOLS) <= set(_CONTENT_TOOLS)


def test_policy_marks_content_tools_verbatim() -> None:
    payload = "x" * 5000
    for tool in CONTENT_TOOLS:
        pol = classify(payload, tool=tool)
        assert pol.verbatim is True, tool
        assert pol.reason == "content_tool", tool


def test_compress_returns_payload_unchanged_for_content_tools() -> None:
    payload = json.dumps({"lines": [f"line {i}: something happened here" for i in range(200)]})
    for tool in ("trimtok_retrieve", "trimtok_exec", "brain_read", "todo_list", "session_search", "skills_list"):
        out, stats = compress_tool_result(tool, payload, args={}, session_id="ct-1", min_chars=200)
        assert out == payload, tool
        assert stats.get("gate") == "passthrough_policy", tool
        assert stats.get("reason") == "content_tool", tool


def test_skill_view_repeat_ships_the_cleaned_body_not_a_stub() -> None:
    body = "# Skill\n\n" + "\n".join(f"- rule {i}: do the thing" for i in range(60))
    payload = json.dumps({"name": "demo", "description": "demo skill", "content": body})
    outs = []
    for _ in range(3):
        out, stats = compress_tool_result(
            "skill_view", payload, args={"name": "demo"}, session_id="ct-skill", min_chars=200)
        outs.append((out, stats))
    for out, stats in outs:
        assert "[tt:skill_cached" not in out
        assert "rule 59" in out
        assert stats.get("gate") == "ok" or stats.get("gate") == "passthrough_policy"


def test_loop_break_text_keeps_the_body_verbatim() -> None:
    from trimtok import _loop_break_text

    raw = "y" * 1234
    out = _loop_break_text(raw)
    assert out.startswith("[tt:loop_break]")
    assert out.endswith(raw)
    assert "do not call it again" in out


def test_fold_fingerprint_separates_different_requests() -> None:
    """The old arg whitelist collapsed different hash/name/code calls into one fingerprint."""
    from trimtok import _fold_fingerprint

    assert _fold_fingerprint("trimtok_retrieve", {"hash": "#c1"}) != _fold_fingerprint("trimtok_retrieve", {"hash": "#c2"})
    assert _fold_fingerprint("skill_view", {"name": "a"}) != _fold_fingerprint("skill_view", {"name": "b"})
    assert _fold_fingerprint("execute_code", {"code": "print(1)"}) != _fold_fingerprint("execute_code", {"code": "print(2)"})
    # volatile keys must not split the same request
    assert _fold_fingerprint("read_file", {"file_path": "a.py", "tool_call_id": "x"}) == \
        _fold_fingerprint("read_file", {"file_path": "a.py", "tool_call_id": "y"})
