"""Lean zero-LLM handoff extractor for coding-agent transcripts.

Builds a compact (<= 4 KB) secret-redacted Markdown handoff from AGY
`transcript.jsonl` or generic role/content JSONL files so a fresh chat can
resume with the next goal, verified checks, active files, real failing commands,
git HEAD/status, and live Trimtok CCR `#refs`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any

from . import ccr

MAX_HANDOFF_BYTES = 4000
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:file:///|https?://)[^)]+\)")
_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{16,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_\-]{20,}|"
    r"xox[baprs]-[A-Za-z0-9\-]{16,}|"
    r"Bearer\s+[A-Za-z0-9\-._~+/=]{20,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----)"
)
_EXTS = r"(?:py|rs|toml|jsonl|json|yaml|yml|md|ts|tsx|js|jsx|mjs|cjs|sh|ps1|svg|png|gif|html|css|sql|txt|cfg|ini|lock)"
_PATH_RE = re.compile(
    rf"(?<![:/\w])(?:[A-Za-z]:[\\/][\w.\-\\/]+|[\w.\-]+(?:[\\/][\w.\-]+)+|[\w.\-]+)\.{_EXTS}\b"
)
_REF_RE = re.compile(r"(?<![A-Za-z0-9_])#(c[A-Za-z0-9]{1,8})\b")
_FILLER_RE = re.compile(
    r"^(?:กำลัง|รอ|เดี๋ยว|ทวนก่อน|\*\(ทวน|running |building |checking |waiting )",
    re.I,
)
_THAI_COMBINING_START_RE = re.compile(r"^[\u0e30-\u0e3a\u0e47-\u0e4e]")
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*•]+|\d+[.)])\s+")
_HIGH_SIGNAL_RE = re.compile(
    r"([0-9a-f]{7,}\.\.[0-9a-f]{7,}|`[0-9a-f]{7}`|\b(GO|ITERATE|RETHINK|KILL|BLOCKER|CONFLICT|DRIFT|PASSED|PASS|FAIL|FAILED)\b|->|→|commit|push|built)",
    re.I,
)
_PASS_LINE_RE = re.compile(
    r"(\b\d+\s+passed\b|\b\d+/\d+\s+identical\b|hook parity PASSED|Validation passed|^built\s*->|^\[\w+\s+[0-9a-f]{7}\]|\b[0-9a-f]{7}\.\.[0-9a-f]{7}\b)",
    re.I,
)
_ERR_CORE_RE = re.compile(
    r"(error|exception|failed|unterminated|parsererror|fatal:|panic)",
    re.I,
)
_URL_HOST_NOISE = ("http://", "https://", "file://", "img.shields", "shields.io", "github.com")
_ECHO_PREFIX_RE = re.compile(r"^\+\s*(?:\.\.\.|[A-Za-z_]\w*\s*=|\$)")


def redact_secrets(text: str) -> tuple[str, int]:
    """Replace credential-shaped substrings with a redaction marker."""
    hits = 0

    def _sub(_match: re.Match[str]) -> str:
        nonlocal hits
        hits += 1
        return "[REDACTED_SECRET]"

    return _SECRET_RE.sub(_sub, text), hits


def filter_live_refs(candidates: list[str], db_path: pathlib.Path | None = None) -> list[str]:
    """Keep only #ref aliases confirmed present in Trimtok's local SQLite vault."""
    if not candidates:
        return []
    db = db_path or (pathlib.Path(ccr.default_dir()) / "trimtok_ccr_v2.sqlite3")
    if not db.is_file():
        return []
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in reversed(candidates):
        alias = raw.lstrip("#")
        if alias and alias not in seen:
            seen.add(alias)
            ordered.append(alias)
    if not ordered:
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.5)
        try:
            q_vals = ordered + [f"#{a}" for a in ordered]
            placeholders = ",".join("?" for _ in q_vals)
            rows = con.execute(
                f"SELECT alias FROM chunks WHERE alias IN ({placeholders})", q_vals
            ).fetchall()
            live = {str(r[0]).lstrip("#") for r in rows if r and r[0]}
        finally:
            con.close()
    except sqlite3.Error:
        return []
    return [f"#{a}" for a in ordered if a in live][:12]


def find_latest_transcript() -> pathlib.Path | None:
    """Return the most recently modified Antigravity transcript.jsonl, if any."""
    brain = pathlib.Path.home() / ".gemini" / "antigravity" / "brain"
    if not brain.is_dir():
        return None
    matches = sorted(
        brain.glob("*/.system_generated/logs/transcript.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return matches[0] if matches else None


def _idle_seconds(iso_ts: str) -> int:
    if not iso_ts:
        return 0
    try:
        ts = dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        return max(0, int((dt.datetime.now(dt.timezone.utc) - ts).total_seconds()))
    except ValueError:
        return 0


def _clean_path(raw: str) -> str:
    low = raw.lower()
    if any(n in low for n in _URL_HOST_NOISE):
        return ""
    if raw.startswith("//") or raw.startswith("s://"):
        return ""
    return raw.strip("`'\"(),;:[]")


def _one_line(text: str, limit: int = 160) -> str:
    cleaned = _MD_LINK_RE.sub(r"\1", text)
    s = " ".join(cleaned.strip().split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _extract_decisions(assistant_texts: list[str]) -> list[str]:
    """Select up to 6 high-signal factual lines from recent assistant turns."""
    picks: list[str] = []
    seen: set[str] = set()
    for msg in reversed(assistant_texts[-14:]):
        for raw_ln in msg.splitlines():
            ln = _LIST_PREFIX_RE.sub("", raw_ln.strip()).strip()
            if len(ln) < 18 or _FILLER_RE.match(ln) or _THAI_COMBINING_START_RE.match(ln):
                continue
            if ln.startswith(("#", "|", "```", ">")):
                continue
            if not _HIGH_SIGNAL_RE.search(ln):
                continue
            norm = _one_line(ln, 145)
            if norm not in seen:
                seen.add(norm)
                picks.append(norm)
                if len(picks) >= 6:
                    return list(reversed(picks))
    return list(reversed(picks))


def _extract_git_hint(paths: list[str]) -> str:
    """Return branch, HEAD commit, and short `git status -s` for the first repo found."""
    seen_roots: set[pathlib.Path] = set()
    for p in paths:
        if len(p) < 4 or (":" not in p and not p.startswith("/")):
            continue
        cp = pathlib.Path(p)
        parent = cp if cp.is_dir() else cp.parent
        for anc in [parent] + list(parent.parents)[:5]:
            if anc in seen_roots:
                break
            if (anc / ".git").exists():
                seen_roots.add(anc)
                try:
                    br = subprocess.run(
                        ["git", "-C", str(anc), "branch", "--show-current"],
                        capture_output=True, text=True, timeout=2,
                    ).stdout.strip()
                    head = subprocess.run(
                        ["git", "-C", str(anc), "log", "-1", "--oneline"],
                        capture_output=True, text=True, timeout=2,
                    ).stdout.strip()
                    st = subprocess.run(
                        ["git", "-C", str(anc), "status", "-s"],
                        capture_output=True, text=True, timeout=2,
                    ).stdout.splitlines()
                    dirty = [ln for ln in st if ln.strip()][:6]
                    parts = [f"repo `{anc.name}`"]
                    if br:
                        parts.append(f"branch `{br}`")
                    if head:
                        parts.append(f"HEAD `{head[:72]}`")
                    parts.append("dirty: " + "; ".join(dirty) if dirty else "clean")
                    return " | ".join(parts)
                except (OSError, subprocess.SubprocessError):
                    return ""
    return ""


def _pick_error_line(content: str) -> str:
    """Pick the most informative diagnostic line from a non-zero exit output."""
    err_lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    for ln in reversed(err_lines):
        if _ECHO_PREFIX_RE.match(ln):
            continue
        if _ERR_CORE_RE.search(ln):
            return ln
    for ln in err_lines:
        if "traceback" in ln.lower():
            return ln
    return err_lines[-1] if err_lines else ""


def _extract_carried_anchor(first_user_text: str) -> str:
    """Preserve a 1-line anchor if this chat itself started from a prior Handoff."""
    if not first_user_text.lstrip().startswith("# Handoff ("):
        return ""
    header = first_user_text.lstrip().splitlines()[0].strip()
    m = re.search(r"## Next Goal\s*\n-\s*(.+)", first_user_text)
    if m:
        return f"{header} — prev goal: {_one_line(m.group(1), 100)}"
    return header


def _parse_jsonl_row(row: dict[str, Any]) -> tuple[str, str, int, int | None, str, str]:
    """Normalize AGY or generic JSONL rows into (kind, text, ctx, exit_code, model, ts)."""
    ts = str(row.get("created_at") or row.get("timestamp") or "")
    rtype = row.get("type")
    if isinstance(rtype, str):
        content = row.get("content") if isinstance(row.get("content"), str) else ""
        if rtype == "PLANNER_RESPONSE":
            inp = int(row.get("input_tokens") or 0)
            cr = int(row.get("cache_read_tokens") or 0)
            return ("assistant", content, inp + cr, None, str(row.get("model") or ""), ts)
        if rtype == "USER_INPUT":
            return ("user", content, 0, None, "", ts)
        if rtype == "GENERIC":
            ec = row.get("exit_code")
            return ("tool", content, 0, int(ec) if isinstance(ec, int) else None, "", ts)
        return ("other", "", 0, None, "", ts)

    role = str(row.get("role") or "")
    content_raw = row.get("content")
    if isinstance(content_raw, list):
        content = "\n".join(str(b.get("text") or "") for b in content_raw if isinstance(b, dict))
    else:
        content = str(content_raw or "")
    if role in ("user", "assistant", "tool"):
        ec = row.get("exit_code")
        return (role, content, 0, int(ec) if isinstance(ec, int) else None, str(row.get("model") or ""), ts)
    return ("other", "", 0, None, "", ts)


def build_handoff_from_text(
    raw_text: str,
    *,
    source_id: str = "session",
    goal: str = "",
    max_bytes: int = MAX_HANDOFF_BYTES,
    db_path: pathlib.Path | None = None,
    include_git: bool = True,
) -> dict[str, Any]:
    """Build a compact secret-redacted Markdown handoff from JSONL transcript text."""
    t0 = time.perf_counter()
    raw_bytes = len(raw_text.encode("utf-8"))
    user_reqs: list[str] = []
    assistant_texts: list[str] = []
    passed_checks: list[str] = []
    errors: list[str] = []
    path_counts: dict[str, tuple[int, int]] = {}
    tool_path_counts: dict[str, tuple[int, int]] = {}
    ref_candidates: list[str] = []
    carried_anchor = ""
    seen_first_user = False
    ctx_tokens = 0
    last_ts = ""
    model = ""
    lines_read = 0

    for idx, line in enumerate(raw_text.splitlines()):
        if not line.strip():
            continue
        lines_read += 1
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        kind, content, row_ctx, exit_code, row_model, ts = _parse_jsonl_row(row)
        if ts:
            last_ts = ts
        if row_ctx > 0:
            ctx_tokens = row_ctx
        if row_model:
            model = row_model
        if not content.strip():
            continue

        if kind == "assistant":
            assistant_texts.append(content)
            ref_candidates.extend(_REF_RE.findall(content))
            for p_raw in _PATH_RE.findall(content):
                cp = _clean_path(p_raw)
                if cp:
                    prev = path_counts.get(cp, (0, 0))
                    path_counts[cp] = (prev[0] + 2, idx)
        elif kind == "user":
            m = _USER_REQ_RE.search(content)
            clean = (m.group(1) if m else content).strip()
            if not seen_first_user:
                seen_first_user = True
                carried_anchor = _extract_carried_anchor(clean)
            if clean and clean != "/compact" and not clean.lstrip().startswith("# Handoff ("):
                user_reqs.append(_one_line(clean, 170))
            for p_raw in _PATH_RE.findall(clean):
                cp = _clean_path(p_raw)
                if cp:
                    prev = path_counts.get(cp, (0, 0))
                    path_counts[cp] = (prev[0] + 3, idx)
        elif kind == "tool":
            ref_candidates.extend(_REF_RE.findall(content))
            for p_raw in _PATH_RE.findall(content[:4000]):
                cp = _clean_path(p_raw)
                if cp:
                    prev = tool_path_counts.get(cp, (0, 0))
                    tool_path_counts[cp] = (prev[0] + 1, idx)
            if exit_code == 0:
                for raw_ln in content.splitlines():
                    s = raw_ln.strip()
                    if s and _PASS_LINE_RE.search(s):
                        item = _one_line(s, 110)
                        if item in passed_checks:
                            passed_checks.remove(item)
                        passed_checks.append(item)
            elif exit_code not in (None, 0):
                best = _pick_error_line(content)
                if best:
                    item = f"exit {exit_code}: {_one_line(best, 130)}"
                    if item in errors:
                        errors.remove(item)
                    errors.append(item)

    if not path_counts and tool_path_counts:
        path_counts = tool_path_counts
    total = max(lines_read, 1)
    ranked_paths = sorted(
        path_counts.items(),
        key=lambda kv: (kv[1][0] * 1.5 + (kv[1][1] / total) * 4.0, kv[1][1]),
        reverse=True,
    )
    top_paths = [k for k, _ in ranked_paths[:12]]
    live_refs = filter_live_refs(ref_candidates, db_path=db_path)
    decisions = _extract_decisions(assistant_texts)
    recent_reqs = user_reqs[-5:]
    recent_passed = passed_checks[-4:]
    recent_errs = errors[-4:]
    git_hint = _extract_git_hint(top_paths) if include_git else ""
    goal_clean = _one_line(goal, 220) if goal.strip() else ""

    ctx_label = f" · ~{ctx_tokens // 1000}k tok" if ctx_tokens > 0 else ""
    guard_line = (
        "> Verify live files/git state before editing. Execute the Next Goal below; treat prior requests as historical context only."
        if goal_clean
        else "> WAIT FOR USER — background state from the previous chat only. Do NOT auto-execute the historical requests below; verify live files before editing, confirm ready in 2 lines, and wait."
    )
    sections = [f"# Handoff ({source_id[:8]}{ctx_label})", guard_line]
    if goal_clean:
        sections.append(f"## Next Goal\n- {goal_clean}")
    if carried_anchor:
        sections.append(f"## Carried Over\n- {carried_anchor}")
    if recent_reqs:
        sections.append("## Recent Requests\n" + "\n".join(f"- {r}" for r in recent_reqs))
    if decisions:
        sections.append("## Key Facts & Decisions\n" + "\n".join(f"- {d}" for d in decisions))
    if recent_passed:
        sections.append("## Verified Checks (exit 0)\n" + "\n".join(f"- {p}" for p in recent_passed))
    if top_paths:
        sections.append("## Active Files\n" + "\n".join(f"- {p}" for p in top_paths))
    if git_hint:
        sections.append(f"## Git\n- {git_hint}")
    if recent_errs:
        sections.append("## Recent Non-Zero Exits (avoid repeating)\n" + "\n".join(f"- {e}" for e in recent_errs))
    if live_refs:
        sections.append("## Live CCR Refs\n- " + ", ".join(live_refs))

    markdown, redacted_hits = redact_secrets("\n\n".join(sections))
    encoded = markdown.encode("utf-8")
    if len(encoded) > max_bytes:
        markdown = encoded[: max(0, max_bytes - 16)].decode("utf-8", errors="ignore").rstrip() + "\n…(truncated)"
        encoded = markdown.encode("utf-8")

    out_bytes = len(encoded)
    return {
        "sourceId": source_id,
        "goal": goal_clean,
        "carriedOver": carried_anchor,
        "markdown": markdown,
        "rawBytes": raw_bytes,
        "handoffBytes": out_bytes,
        "savedPct": round((1.0 - out_bytes / max(raw_bytes, 1)) * 100.0, 1),
        "ctxTokens": ctx_tokens,
        "idleSeconds": _idle_seconds(last_ts),
        "model": model,
        "redactedSecrets": redacted_hits,
        "liveRefs": live_refs,
        "passedCount": len(recent_passed),
        "errorsCount": len(recent_errs),
        "filesCount": len(top_paths),
        "ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def build_handoff(
    transcript_path: str | pathlib.Path,
    *,
    goal: str = "",
    max_bytes: int = MAX_HANDOFF_BYTES,
    db_path: pathlib.Path | None = None,
    include_git: bool = True,
) -> dict[str, Any]:
    """Read a transcript JSONL file and return a compact handoff dict."""
    path = pathlib.Path(transcript_path)
    source_id = path.parts[-4] if len(path.parts) >= 4 and path.name == "transcript.jsonl" else path.stem
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    return build_handoff_from_text(
        raw_text,
        source_id=source_id,
        goal=goal,
        max_bytes=max_bytes,
        db_path=db_path,
        include_git=include_git,
    )


def create_agy_handoff_chat(markdown: str, *, title: str = "Handoff continuation") -> str:
    """Create a fresh Antigravity conversation pre-loaded with handoff Markdown."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        raise RuntimeError("ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not set in environment.")
    body: dict[str, Any] = {
        "title": title,
        "prompt": [{"text": markdown}],
    }
    project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    if project_id:
        body["projectId"] = project_id
    req = urllib.request.Request(
        f"http://{addr}/product.v1.ConversationService/CreateConversation",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"ConversationService/CreateConversation failed: {exc}") from exc
    conv_id = str((data.get("conversation") or {}).get("id") or "")
    if not conv_id:
        raise RuntimeError("CreateConversation returned no conversation.id.")
    return conv_id
