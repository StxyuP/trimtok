"""Antigravity PreToolUse router for Trimtok (Commands, Writes, Searches, Board & Subagents).

Handles:
  * run_command: wraps noisy single/batch commands through agy_run_compressed.py
    (PowerShell on Windows, POSIX sh on macOS/Linux).
  * write/edit tools: invalidates per-conversation read/search caches immediately,
    blocks persisted [tt:...] stub write-backs, and guards prompt-prefix configs
    (GEMINI.md, hooks.json, mcp_config.json, SKILL.md, rules/) at >=80k context.
  * grep_search / find_by_name: denies identical repeat searches once within 15 steps.
  * read_board: defaults omitted limit to 25 (when seqs is also omitted).
  * invoke_subagent: appends a concise token-budget rule idempotently.

Kill switches: TRIMTOK_AGY_DISABLE=1, TRIMTOK_AGY_WRAP=0, TRIMTOK_AGY_DEDUPE=0,
TRIMTOK_AGY_CACHE_GUARD=0, TRIMTOK_AGY_SUBAGENT_HINT=0.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import sys
import tempfile
import time
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from agy_common import (  # noqa: E402
    FileLock,
    MAX_TRACKED_SEARCHES,
    SURFACE_DIRS,
    conv_state_path,
    emit_json,
    env_bool,
    env_int,
    gemini_root,
    invalidate_file_reads,
    is_disabled,
    load_json_dict,
    log_agy_event,
    parse_conv_state,
    read_latest_context_tokens,
    resolve_step_index,
    resolve_tool_path,
    save_conv_state,
)

HERE = pathlib.Path(__file__).resolve().parent
RUNNER = HERE / "agy_run_compressed.py"

WRAP_RE = re.compile(
    r"(?ix)("
    r"\b("
    r"pytest|unittest|tox|nox|npm|npx|pnpm|yarn|bun|cargo|go|tsc|eslint|ruff|mypy|flake8|"
    r"black|isort|dotnet|msbuild|make|cmake|docker|kubectl|pip|uv|poetry|conda|"
    r"rg|grep|node|python|python3|py|mvn|gradle|gradlew|"
    r"get-childitem|gci|select-string|sls"
    r")\b"
    r"|\bgit\s+(diff|log|show|blame|grep|rev-list|ls-files|reflog|shortlog)\b"
    r")"
)

SKIP_RE = re.compile(
    r"(?ix)("
    r"(?:^|[;&|]\s*)(?:&\s*)?[\"']?(?:[^\"'\s]*[\\/])?trimtok(?:\.exe)?[\"']?(?:\s|$)|"
    r"(?:^|[;&|]\s*)(?:python3?|py)\s+-m\s+trimtok\b|"
    r"agy_run_compressed(?:\.py)?(?:\s|[\"']|$)|"
    r"\bserve\b|--watch\b|\bwatch\b|tail\s+-f|get-content[^|]*-wait|-wait\b|"
    r"start-process|read-host|\bpause\b|docker\s+run|\bssh\b|\bscp\b|start-job|"
    r"\bnpm\s+(run\s+)?(start|dev)\b|npm\s+init\b|npm\s+login\b|"
    r"\bgit\s+commit\b(?![^\n;&|]*\s(?:-m|--message)(?:$|[\s=;\x22'&|]))|git\s+rebase\s+-i|git\s+add\s+-p|git\s+push\s+--force-with-lease\s*$|"
    r"python3?[^\n]*\s-i\b|(?:^|[;&|]\s*)(?:python|python3|py)\s*$|"
    r"\b(python|python3|py|node|npm|pnpm|git|cargo|go|dotnet)\s+(--version|-v|-V)\s*$|"
    r"while\s*\(|for\s*\(\s*;\s*;\s*\)"
    r")"
)

MAX_CMD = 4000

WRITE_TOOLS = frozenset(
    {
        "write_file",
        "write_to_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
)

PREFIX_BASENAMES = frozenset(
    {
        "gemini.md",
        "hooks.json",
        "mcp_config.json",
        ".mcp.json",
        "skill.md",
    }
)

SUBAGENT_BUDGET_TAG = "[Trimtok Budget]"
SUBAGENT_BUDGET_NOTE = (
    "\n\n[Trimtok Budget]: Return concise findings with exact file paths "
    "and line ranges; never dump raw file contents."
)

# Fallback stub-detection patterns (mirrors trimtok.guard when wheel is unavailable)
_INLINE_BACKTICK_RE = re.compile(r"`[^`\n]+`")
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_FALLBACK_STUB_PATTERNS = (
    re.compile(r"\[tt:prose\s+L\d+-L\d+\s+\(\d+L\)(?:\s+#[0-9A-Za-z]+)?[^\]]*\]"),
    re.compile(r"\[tt:body\s+L\d+-L\d+\s+\(\d+L\s+of\s+[^)\]]+\)(?:\s+#[0-9A-Za-z]+)?[^\]]*\]"),
    re.compile(r"\[tt:folded\s+(?:L\d+-L\d+\s+\(\d+L\)|\d+\s+chars\s+#[0-9A-Za-z]+)[^\]]*\]"),
    re.compile(r"\[tt:(?:file_delta|file_large|file_unchanged|lockfile)\b[^\]]*(?:#[0-9A-Za-z]+|path=)[^\]]*\]"),
    re.compile(r"\[tt:(?:pointer_large|timeout_bounded|terminal|stashed|checkpoint|skill_cached|masked|headtail)\b[^\]]*#[0-9A-Za-z]+[^\]]*\]"),
    re.compile(r"\[\.\.\.\s*(?:implementation body folded|L\d+-L\d+\s+\(\d+\s+unchanged lines in #[\w]+\)|[\d,]+\s+lines in CCR)[^\]]*\]"),
    re.compile(r"\[@#c[0-9A-Za-z]+(?:x\d+)?\]"),
)
_WRITE_CONTENT_KEYS = (
    "content", "new_string", "replacement", "Replacement",
    "ReplacementContent", "Content", "patch", "diff", "body", "text", "code",
)
_NESTED_LIST_KEYS = ("operations", "edits", "Edits", "ReplacementChunks")


def _ps_quote(value: str) -> str:
    """Wrap value in PowerShell single quotes with internal single quotes doubled."""
    return "'" + value.replace("'", "''") + "'"


def _strip(value: object) -> str:
    """Strip surrounding whitespace and matching quotes from a string value."""
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def _script_dir() -> pathlib.Path:
    """Return a writable directory for ephemeral wrapped command scripts."""
    base = os.environ.get("PLUGIN_DATA") or tempfile.gettempdir()
    d = pathlib.Path(base) / "trimtok-agy-hooks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_script(command: str, *, session_id: str = "", transcript_path: str = "") -> pathlib.Path:
    """Write a platform-appropriate wrapper script preserving child exit codes."""
    meta = json.dumps(
        {"sid": session_id, "transcript": transcript_path, "raw_cmd": command},
        ensure_ascii=False,
    )
    stamp = f"cmd_{int(time.time() * 1000)}_{os.getpid()}"
    if os.name == "nt":
        body = (
            f"# __tt_meta__ {meta}\n"
            "$ErrorActionPreference = 'Continue'\n"
            "$global:LASTEXITCODE = $null\n"
            "$__tt_ok = $true\n"
            ". {\n"
            "try {\n"
            f"{command}\n"
            "} finally {\n"
            "$__tt_ok = $?\n"
            "}\n"
            "} | Out-Default\n"
            "$__tt_code = 0\n"
            "if (-not $__tt_ok) { $__tt_code = if ($LASTEXITCODE -ne $null -and $LASTEXITCODE -ne 0) { $LASTEXITCODE } else { 1 } }\n"
            "elseif ($LASTEXITCODE -ne $null) { $__tt_code = $LASTEXITCODE }\n"
            "exit $__tt_code\n"
        )
        path = _script_dir() / f"{stamp}.ps1"
        path.write_text(body, encoding="utf-8-sig")
    else:
        body = f"# __tt_meta__ {meta}\n{command}\n"
        path = _script_dir() / f"{stamp}.sh"
        path.write_text(body, encoding="utf-8")
    return path


def _is_prefix_config(path: str) -> bool:
    """Return True if path is a prompt-prefix config whose mid-session edit busts KV cache."""
    if not path:
        return False
    norm = os.path.normcase(os.path.abspath(path))
    groot = os.path.normcase(str(gemini_root()))
    if norm == os.path.normcase(os.path.join(groot, "GEMINI.md")):
        return True
    if norm.startswith(os.path.normcase(os.path.join(groot, "config")) + os.sep):
        return True
    if norm.startswith(os.path.normcase(os.path.join(groot, "skills")) + os.sep):
        return True
    base = os.path.basename(norm).lower()
    if base in PREFIX_BASENAMES:
        return True
    norm_fwd = norm.replace("\\", "/")
    if "/.gemini/rules/" in norm_fwd or "/.agents/rules/" in norm_fwd or "/.agent/rules/" in norm_fwd:
        return True
    for surf in SURFACE_DIRS:
        if norm == os.path.normcase(os.path.join(groot, surf, "mcp_config.json")):
            return True
    return False


def _fallback_check_write_args(tool_name: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """Detect accidental persisted Trimtok stubs in write/edit arguments without importing trimtok."""
    def _scan_text(text: str) -> str | None:
        """Scan prose/code lines outside fenced blocks and inline backticks for stub markers."""
        if "[tt:" not in text and "[@#" not in text and "[..." not in text:
            return None
        in_fence = False
        fence_char = ""
        fence_len = 0
        for line in text.splitlines():
            fm = _FENCE_LINE_RE.match(line)
            if fm:
                marker = fm.group(1)
                if not in_fence:
                    in_fence, fence_char, fence_len = True, marker[0], len(marker)
                elif marker[0] == fence_char and len(marker) >= fence_len:
                    in_fence = False
                continue
            if in_fence:
                continue
            cleaned = _INLINE_BACKTICK_RE.sub("", line)
            for rx in _FALLBACK_STUB_PATTERNS:
                m = rx.search(cleaned)
                if m:
                    return m.group(0)[:140]
        return None

    def _inspect(mapping: dict[str, Any]) -> dict[str, Any] | None:
        """Inspect write/edit argument mapping for persisted Trimtok stub markers."""
        target = str(
            mapping.get("path") or mapping.get("Path") or mapping.get("file_path")
            or mapping.get("TargetFile") or ""
        ).replace("\\", "/").lower()
        if "/tests/" in target or target.startswith("tests/"):
            return None
        for key in _WRITE_CONTENT_KEYS:
            val = mapping.get(key)
            if isinstance(val, str) and val:
                hit = _scan_text(val)
                if hit:
                    return {
                        "message": (
                            f"[trimtok guard] Blocked {tool_name} write containing compressed Trimtok stub "
                            f"({hit}). Call trimtok_retrieve or read_file with explicit StartLine/EndLine first."
                        )
                    }
        return None

    hit = _inspect(args)
    if hit:
        return hit
    for list_key in _NESTED_LIST_KEYS:
        ops = args.get(list_key)
        if isinstance(ops, list):
            for op in ops:
                if isinstance(op, dict):
                    hit = _inspect(op)
                    if hit:
                        return hit
    return None


def _check_stub_write(tool_name: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """Check write args for Trimtok stubs using trimtok.guard with local fallback."""
    try:
        from trimtok.guard import check_write_args

        return check_write_args(tool_name, args)
    except Exception:
        return _fallback_check_write_args(tool_name, args)


def _handle_run_command(data: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """Wrap noisy commands through agy_run_compressed.py via PreToolUse overwrite."""
    allow: dict[str, Any] = {"decision": "allow"}
    if not env_bool("TRIMTOK_AGY_WRAP", True):
        return allow
    cmd_key = "CommandLine" if "CommandLine" in args else ("command" if "command" in args else "")
    if not cmd_key:
        return allow
    command = _strip(args.get(cmd_key))
    cwd = _strip(args.get("Cwd"))
    if not cwd:
        paths = data.get("workspacePaths") or []
        if isinstance(paths, (list, tuple)) and paths:
            cwd = _strip(paths[0])
        elif isinstance(paths, str):
            cwd = _strip(paths)
    cwd = cwd if cwd and pathlib.Path(cwd).is_dir() else os.getcwd()
    if (
        not command
        or len(command) > MAX_CMD
        or SKIP_RE.search(command)
        or not WRAP_RE.search(command)
    ):
        return allow

    session_id = _strip(data.get("conversationId"))
    transcript_path = _strip(data.get("transcriptPath"))
    script = _write_script(command, session_id=session_id, transcript_path=transcript_path)
    hook_bin = HERE.parent / "bin" / ("trimtok-hook.exe" if os.name == "nt" else "trimtok-hook")
    if env_bool("TRIMTOK_AGY_RUST_RUN", True) and hook_bin.is_file():
        if os.name == "nt":
            rewritten = f"& {_ps_quote(str(hook_bin))} run {_ps_quote(str(script))} {_ps_quote(cwd)}"
        else:
            rewritten = f"{shlex.quote(str(hook_bin))} run {shlex.quote(str(script))} {shlex.quote(cwd)}"
    elif os.name == "nt":
        rewritten = f"& {_ps_quote(sys.executable)} {_ps_quote(str(RUNNER))} {_ps_quote(str(script))} {_ps_quote(cwd)}"
    else:
        rewritten = f"{shlex.quote(sys.executable)} {shlex.quote(str(RUNNER))} {shlex.quote(str(script))} {shlex.quote(cwd)}"
    return {"decision": "allow", "overwrite": {cmd_key: rewritten}}


def _handle_write_tool(data: dict[str, Any], name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Invalidate read/search caches, block stub write-backs, and guard prefix configs."""
    started = time.perf_counter()
    raw_path = str(
        args.get("Path") or args.get("AbsolutePath") or args.get("TargetFile") or args.get("FilePath") or args.get("path") or ""
    ).strip()
    path = resolve_tool_path(raw_path, data)
    conv_id = str(data.get("conversationId") or "").strip()

    if path and conv_id:
        norm_path = os.path.normcase(os.path.abspath(path))
        cpath = conv_state_path(conv_id)
        with FileLock(str(cpath) + ".lock"):
            state = parse_conv_state(load_json_dict(cpath))
            changed = invalidate_file_reads(state["seen_reads"], norm_path)
            if state["seen_searches"]:
                state["seen_searches"] = {}
                changed = True
            if changed:
                save_conv_state(cpath, state)

    blocked = _check_stub_write(name, args)
    if blocked:
        return {
            "decision": "deny",
            "reason": blocked.get("message") or "[trimtok guard] Blocked persisted Trimtok stub write.",
        }

    if env_bool("TRIMTOK_AGY_CACHE_GUARD", True) and _is_prefix_config(path):
        prefix_ctx_min = env_int("TRIMTOK_AGY_PREFIX_GUARD_CTX", 80_000, min_val=1)
        transcript_path = str(data.get("transcriptPath") or "").strip()
        ctx_tokens, _, _ = read_latest_context_tokens(transcript_path, conv_id=conv_id)
        if ctx_tokens >= prefix_ctx_min:
            k_tok = ctx_tokens // 1000
            log_agy_event(
                hook="write_file",
                cmd="prefix_guard",
                gate="ask",
                before=0,
                after=0,
                ms=(time.perf_counter() - started) * 1000.0,
                kind="prefix_cache_guard",
                reason=f"ctx_{k_tok}k_{os.path.basename(path)}",
            )
            return {
                "decision": "ask",
                "reason": (
                    f"[trimtok cache guard] Editing prompt-prefix config ({os.path.basename(path)}) mid-thread "
                    f"at ~{k_tok}k context invalidates the prompt cache (~{k_tok}k-token cold rebuild). "
                    "Approve if intentional, or make this edit in a fresh chat."
                ),
            }

    return {"decision": "allow"}


def _handle_search_tool(data: dict[str, Any], name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Deny identical repeat grep_search/find_by_name queries once within dup_window steps."""
    allow: dict[str, Any] = {"decision": "allow"}
    if not env_bool("TRIMTOK_AGY_DEDUPE", True):
        return allow
    conv_id = str(data.get("conversationId") or "").strip() or "__default__"
    step_idx_raw = data.get("stepIdx")

    started = time.perf_counter()
    dup_window = env_int("TRIMTOK_AGY_DUP_WINDOW", 15, min_val=1)
    sig_parts = [
        name,
        str(args.get("SearchPath") or args.get("SearchDirectory") or args.get("path") or ""),
        str(args.get("Query") or args.get("Pattern") or args.get("query") or ""),
        str(args.get("Includes") or args.get("Extensions") or ""),
    ]
    search_key = "|".join(sig_parts)
    cpath = conv_state_path(conv_id)
    dup_denied = False

    with FileLock(str(cpath) + ".lock"):
        state = parse_conv_state(load_json_dict(cpath))
        step_idx = resolve_step_index(state, step_idx_raw)
        seen_s = state["seen_searches"]
        prev_s = seen_s.get(search_key)
        if (
            isinstance(prev_s, dict)
            and 0 <= (step_idx - int(prev_s.get("step", -999))) <= dup_window
            and not prev_s.get("warned", False)
        ):
            prev_s["warned"] = True
            seen_s[search_key] = prev_s
            dup_denied = True
        else:
            seen_s[search_key] = {"step": step_idx, "warned": False}
            if len(seen_s) > MAX_TRACKED_SEARCHES:
                sorted_sk = sorted(seen_s.keys(), key=lambda k: int((seen_s[k] or {}).get("step", 0)))
                for old_k in sorted_sk[:-MAX_TRACKED_SEARCHES]:
                    seen_s.pop(old_k, None)
        state["seen_searches"] = seen_s
        save_conv_state(cpath, state)

    if dup_denied:
        reason = (
            f"[trimtok search dedupe] Identical {name} query was just run recently and its results are already "
            "in active context. Narrow the query/path, reuse prior results, or retry once if files changed."
        )
        log_agy_event(
            hook="tool",
            cmd=name,
            gate="ok",
            before=2000,
            after=len(reason),
            ms=(time.perf_counter() - started) * 1000.0,
            kind="search_dedupe",
            shape="dedupe",
        )
        return {"decision": "deny", "reason": reason}
    return allow


def handle_pre_tool_use(data: dict[str, Any]) -> dict[str, Any]:
    """Dispatch PreToolUse calls across commands, writes, searches, board, and subagents."""
    allow: dict[str, Any] = {"decision": "allow"}
    if is_disabled():
        return allow
    call = data.get("toolCall") or {}
    if not isinstance(call, dict):
        return allow
    name = str(call.get("name") or "").strip()
    args = call.get("args") or {}
    if not isinstance(args, dict):
        return allow

    if name == "run_command":
        return _handle_run_command(data, args)
    if name in WRITE_TOOLS:
        return _handle_write_tool(data, name, args)
    if name in {"grep_search", "find_by_name"}:
        return _handle_search_tool(data, name, args)
    if name == "read_board":
        if args.get("limit") is None and args.get("seqs") is None:
            limit = env_int("TRIMTOK_AGY_BOARD_LIMIT", 25, min_val=1)
            return {"decision": "allow", "overwrite": {"limit": limit}}
        return allow
    if name == "invoke_subagent" and env_bool("TRIMTOK_AGY_SUBAGENT_HINT", True):
        prompt = str(args.get("Prompt") or "")
        if prompt and SUBAGENT_BUDGET_TAG not in prompt:
            return {"decision": "allow", "overwrite": {"Prompt": prompt + SUBAGENT_BUDGET_NOTE}}
        return allow
    return allow


def main() -> int:
    """Entrypoint for Antigravity PreToolUse hook (always fail-open)."""
    allow = {"decision": "allow"}
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            emit_json(allow)
            return 0
        emit_json(handle_pre_tool_use(data))
        return 0
    except Exception:
        emit_json(allow)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
