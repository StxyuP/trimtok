"""Anchored zero-LLM handoff extractor for Antigravity and generic agent transcripts.

Builds a priority-budgeted (<= 4 KB) secret-redacted Markdown checkpoint with
pinned negative constraints, AGY exit-code and background task reconciliation,
common-root modified/read file tracking with inline touched symbols, live
Trimtok CCR `#refs`, optional FTS5-linked refs, and git state.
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
from typing import Any

from . import ccr

MAX_HANDOFF_BYTES = 4800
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
_EXIT_CODE_RE = re.compile(r"Command exited with code (-?\d+)\.")
_TASK_ID_RE = re.compile(r"task id[:\s]+\"?([0-9a-f\-]+/task-\d+)\"?", re.I)
_CMD_NORM_RE = re.compile(r"\s+")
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
_CONSTRAINT_RE = re.compile(
    r"(?:ห้าม|อย่า|ไม่ต้อง(?!รอ)|เลิก(?:ใช้|ทำ)?|ตัดทิ้ง|ห้ามแตะ|"
    r"\b(?:never|do\s+not|don't|must\s+not|avoid|stop\s+using|no\s+longer)\b)",
    re.I,
)
_CONSTRAINT_NOISE_RE = re.compile(r"(?:\b(?:if|whether)\b|ไหม\?|มั้ย\?|ป่ะ\?|หรือเปล่า)", re.I)
_PASS_LINE_RE = re.compile(
    r"(\b\d+\s+passed\b|\b\d+/\d+\s+identical\b|hook parity PASSED|Validation passed|^\[[\w\-/]+\s+[0-9a-f]{7}\]|\b[0-9a-f]{7}\.\.[0-9a-f]{7}\b)",
    re.I,
)
_PASS_NOISE_RE = re.compile(r"^(?:DECISIONS:|Key Facts|##\s|-\s+)", re.I)
_FAIL_IN_PASS_RE = re.compile(r"\b[1-9]\d*\s+(?:failed|errors?)\b", re.I)
_ERR_CORE_RE = re.compile(
    r"(syntaxerror|typeerror|nameerror|valueerror|keyerror|attributeerror|importerror|modulenotfounderror|"
    r"assertionerror|filenotfounderror|permissionerror|indexerror|runtimeerror|traceback|"
    r"fatal:|panic:|error|exception|failed|unterminated|parsererror|namedparameternotfound|"
    r"terminatorexpected|unexpectedtoken|commandnotfound)",
    re.I,
)
_PS_NOISE_RE = re.compile(
    r"^(?:\+\s*FullyQualifiedErrorId|\+\s*CategoryInfo|\+\s*~+|At line:|At [A-Za-z]:\\|"
    r"Created At:|Completed At:|Command exited|A pre-tool hook|\+\s*\.\.\.)",
    re.I,
)
_BARE_NUM_RE = re.compile(r"^\d+$")
_SYMBOL_DEF_RE = re.compile(
    r"^\s*(?:async\s+)?(?:def|class|function|export\s+(?:async\s+)?function|pub\s+(?:async\s+)?fn|fn|struct|impl)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.M,
)
_URL_HOST_NOISE = ("http://", "https://", "file://", "img.shields", "shields.io", "github.com")
_ECHO_PREFIX_RE = re.compile(r"^\+\s*(?:\.\.\.|[A-Za-z_]\w*\s*=|\$)")
_READ_TOOLS = frozenset({"read_file", "view_file", "list_dir", "grep_search", "find_by_name"})
_MOD_TOOLS = frozenset({
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
})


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
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in reversed(candidates):
        alias = raw.lstrip("#")
        if alias and alias not in seen:
            seen.add(alias)
            ordered.append(alias)
    if not ordered:
        return []
    db = db_path or (pathlib.Path(ccr.default_dir()) / "trimtok_ccr_v2.sqlite3")
    if not db.is_file():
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
    return [f"#{a}" for a in ordered if a in live][:16]


def _discover_fts_refs(
    query_terms: list[str],
    existing_refs: list[str],
    *,
    limit: int = 4,
) -> list[str]:
    """Find extra live CCR refs related to recently edited files via FTS5."""
    found: list[str] = []
    existing = set(existing_refs)
    for term in query_terms[:3]:
        if len(term) < 4:
            continue
        try:
            for row in ccr.search(term, limit=2):
                alias = str(row.get("alias") or "").lstrip("#")
                ref = f"#{alias}" if alias else ""
                if ref and ref not in existing and ref not in found:
                    found.append(ref)
                    if len(found) >= limit:
                        return found
        except Exception:
            break
    return found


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
    """Compute elapsed seconds since an ISO timestamp, returning 0 on parse failure."""
    if not iso_ts:
        return 0
    try:
        ts = dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        return max(0, int((dt.datetime.now(dt.timezone.utc) - ts).total_seconds()))
    except ValueError:
        return 0


def _clean_path(raw: str) -> str:
    """Normalize a candidate file path and filter URLs or broken prefixes."""
    low = raw.lower()
    if any(n in low for n in _URL_HOST_NOISE):
        return ""
    if raw.startswith("//") or raw.startswith("s://"):
        return ""
    return raw.strip("`'\"(),;:[]")


def _strip_unbalanced_md(line: str) -> str:
    """Drop dangling bold or inline-code markers from a compacted bullet line."""
    s = line
    if s.count("**") % 2 == 1:
        s = s.replace("**", "")
    if s.count("`") % 2 == 1:
        s = s.replace("`", "")
    return s.strip()


def _one_line(text: str, limit: int = 160) -> str:
    """Collapse text to one line using word and Thai combining-mark-safe truncation."""
    cleaned = _MD_LINK_RE.sub(r"\1", text)
    s = " ".join(cleaned.strip().split())
    if len(s) <= limit:
        return s
    cut = s[: limit - 1]
    sp = cut.rfind(" ")
    if sp >= int(limit * 0.65):
        cut = cut[:sp]
    else:
        while cut and ("\u0e31" <= cut[-1] <= "\u0e3a" or "\u0e47" <= cut[-1] <= "\u0e4e"):
            cut = cut[:-1]
    return cut.rstrip(" ,;:.") + "…"


def _cmd_signature(cmd: str) -> str:
    """Build a short normalized command signature for rerun reconciliation."""
    tokens = _CMD_NORM_RE.sub(" ", cmd.strip()).split()
    if not tokens:
        return ""
    head = tokens[0].lower()
    if head in ("python", "python3", "py", "pytest", "cargo", "npm", "git", "node") and len(tokens) >= 2:
        return " ".join(tokens[: min(4, len(tokens))])[:64]
    return " ".join(tokens[:3])[:48]


def _extract_path_arg(args: dict[str, Any]) -> str:
    """Extract target file path across AGY read and edit tool call arguments."""
    for key in ("Path", "TargetFile", "file_path", "path", "AbsolutePath", "SearchPath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return _clean_path(val.strip())
    return ""


def _extract_edit_anchors(tname: str, args: dict[str, Any]) -> list[str]:
    """Extract touched symbol names and line ranges from write/edit tool arguments."""
    anchors: list[str] = []
    chunks: list[str] = []
    if tname == "write_file":
        chunks.append(str(args.get("Content") or "")[:3000])
    elif tname == "edit_file":
        for key in ("Replacement", "Target"):
            if isinstance(args.get(key), str):
                chunks.append(args[key])
        for ed in args.get("Edits") or []:
            if isinstance(ed, dict):
                chunks.append(str(ed.get("Replacement") or ""))
                chunks.append(str(ed.get("Target") or ""))
    elif tname in ("replace_file_content", "multi_replace_file_content"):
        s_ln = args.get("StartLine")
        e_ln = args.get("EndLine")
        if isinstance(s_ln, int) and isinstance(e_ln, int):
            anchors.append(f"L{s_ln}-{e_ln}")
        if isinstance(args.get("ReplacementContent"), str):
            chunks.append(args["ReplacementContent"])
    for chunk in chunks:
        for sym in _SYMBOL_DEF_RE.findall(chunk):
            if sym and sym not in anchors and not sym.startswith("__"):
                anchors.append(sym)
            if len(anchors) >= 4:
                return anchors
    return anchors


def _extract_constraints(text: str) -> list[str]:
    """Extract directive negative rules from user text while skipping casual questions."""
    hits: list[str] = []
    for raw in re.split(r"[\n]+|(?<=[.!?])\s+", text):
        s = raw.strip()
        if len(s) < 6 or not _CONSTRAINT_RE.search(s) or _CONSTRAINT_NOISE_RE.search(s):
            continue
        norm = _one_line(s, 140)
        if norm not in hits:
            hits.append(norm)
    return hits


def _compress_paths(paths: list[str]) -> tuple[str, list[str]]:
    """Factor a shared directory prefix out of multiple file paths to save bytes."""
    if len(paths) < 2:
        return "", paths
    sep = "\\" if any("\\" in p for p in paths) else "/"
    normed = [re.sub(r"[\\/]+", lambda _m: sep, p) for p in paths]
    try:
        common = os.path.commonpath(normed)
    except ValueError:
        return "", paths
    if len(common) < 12 or common.endswith(":"):
        return "", paths
    if not common.endswith(sep):
        common += sep
    return common, [p[len(common):] if p.startswith(common) else p for p in normed]


def _format_compact_names(paths: list[str]) -> list[str]:
    """Shorten paths to basenames while keeping parent/name whenever basenames collide."""
    names = [pathlib.Path(p).name for p in paths]
    counts: dict[str, int] = {}
    for n in names:
        low = n.lower()
        counts[low] = counts.get(low, 0) + 1
    out: list[str] = []
    for p, n in zip(paths, names):
        if counts.get(n.lower(), 0) > 1:
            parent = pathlib.Path(p).parent.name
            out.append(f"{parent}/{n}" if parent else n)
        else:
            out.append(n)
    return out
def _append_unique(items: list[str], value: str, cap: int) -> None:
    """Move or append value to the end of items while enforcing cap."""
    if not value:
        return
    if value in items:
        items.remove(value)
    items.append(value)
    if len(items) > cap:
        del items[:-cap]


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
            norm = _strip_unbalanced_md(_one_line(ln, 140))
            if norm and norm not in seen:
                seen.add(norm)
                picks.append(norm)
                if len(picks) >= 6:
                    return list(reversed(picks))
    return list(reversed(picks))


def _extract_git_hint(paths: list[str]) -> str:
    """Return branch, HEAD commit, and short diff stat for the first repo found."""
    seen_roots: set[pathlib.Path] = set()
    candidates = list(paths)
    try:
        candidates.append(str(pathlib.Path.cwd()))
    except OSError:
        pass
    for p in candidates:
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
                        capture_output=True, text=True, timeout=1.5,
                    ).stdout.strip()
                    head = subprocess.run(
                        ["git", "-C", str(anc), "log", "-1", "--oneline"],
                        capture_output=True, text=True, timeout=1.5,
                    ).stdout.strip()
                    st = subprocess.run(
                        ["git", "-C", str(anc), "status", "-s"],
                        capture_output=True, text=True, timeout=1.5,
                    ).stdout.splitlines()
                    dirty = [ln for ln in st if ln.strip()][:5]
                    parts = [f"repo `{anc.name}`"]
                    if br:
                        parts.append(f"`{br}`")
                    if head:
                        parts.append(f"HEAD `{head[:56]}`")
                    parts.append("dirty: " + "; ".join(dirty) if dirty else "clean")
                    return " | ".join(parts)
                except (OSError, subprocess.SubprocessError):
                    return ""
    return ""


def _pick_error_line(content: str) -> str:
    """Pick the most informative diagnostic line skipping PowerShell and numeric noise."""
    raw_lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    clean = [
        ln for ln in raw_lines
        if not _PS_NOISE_RE.match(ln) and not _ECHO_PREFIX_RE.match(ln) and not _BARE_NUM_RE.match(ln)
    ]
    for ln in reversed(clean):
        if _ERR_CORE_RE.search(ln):
            return ln
    for ln in raw_lines:
        if "FullyQualifiedErrorId" in ln and ":" in ln:
            return ln.split(":", 1)[1].split(",")[0].strip()
    for ln in clean:
        if "traceback" in ln.lower():
            return ln
    return clean[-1] if clean else ""


def _extract_carried_anchor(first_user_text: str) -> str:
    """Preserve a 1-line anchor if this chat itself started from a prior handoff."""
    stripped = first_user_text.lstrip()
    if not stripped.startswith(("# Handoff (", "# Anchored Checkpoint")):
        return ""
    header = stripped.splitlines()[0].strip()
    m = re.search(r"## Next Goal\s*\n-\s*(.+)", first_user_text)
    if m:
        return f"{header} — prev goal: {_one_line(m.group(1), 100)}"
    return header


def _parse_jsonl_row(row: dict[str, Any]) -> tuple[str, str, int, int | None, str, str, list[dict[str, Any]]]:
    """Normalize AGY or generic JSONL rows into (kind, text, ctx, exit_code, model, ts, tool_calls)."""
    ts = str(row.get("created_at") or row.get("timestamp") or "")
    rtype = row.get("type")
    if isinstance(rtype, str):
        content = row.get("content") if isinstance(row.get("content"), str) else ""
        if rtype == "PLANNER_RESPONSE":
            inp = int(row.get("input_tokens") or 0)
            cr = int(row.get("cache_read_tokens") or 0)
            tcs = row.get("tool_calls") if isinstance(row.get("tool_calls"), list) else []
            return ("assistant", content, inp + cr, None, str(row.get("model") or ""), ts, tcs)
        if rtype == "USER_INPUT":
            return ("user", content, 0, None, "", ts, [])
        if rtype in ("GENERIC", "SYSTEM_MESSAGE"):
            ec_raw = row.get("exit_code")
            if isinstance(ec_raw, int):
                ec: int | None = ec_raw
            else:
                m_ec = _EXIT_CODE_RE.search(content)
                ec = int(m_ec.group(1)) if m_ec else None
            return ("tool", content, 0, ec, "", ts, [])
        return ("other", "", 0, None, "", ts, [])

    role = str(row.get("role") or "")
    content_raw = row.get("content")
    if isinstance(content_raw, list):
        content = "\n".join(str(b.get("text") or "") for b in content_raw if isinstance(b, dict))
    else:
        content = str(content_raw or "")
    if role in ("user", "assistant", "tool"):
        ec_raw = row.get("exit_code")
        ec = int(ec_raw) if isinstance(ec_raw, int) else None
        tcs = row.get("tool_calls") if isinstance(row.get("tool_calls"), list) else []
        return (role, content, 0, ec, str(row.get("model") or ""), ts, tcs)
    return ("other", "", 0, None, "", ts, [])


def build_handoff_from_text(
    raw_text: str,
    *,
    source_id: str = "session",
    goal: str = "",
    max_bytes: int = MAX_HANDOFF_BYTES,
    db_path: pathlib.Path | None = None,
    include_git: bool = True,
    include_fts: bool = False,
) -> dict[str, Any]:
    """Build a priority-budgeted secret-redacted Markdown handoff from JSONL transcript text."""
    t0 = time.perf_counter()
    raw_bytes = len(raw_text.encode("utf-8"))
    user_reqs: list[str] = []
    constraints: list[str] = []
    assistant_texts: list[str] = []
    passed_checks: list[str] = []
    active_errors: dict[str, str] = {}
    seen_err_lines: set[str] = set()
    resolved_errors = 0
    pending_cmds: list[str] = []
    task_cmds: dict[str, str] = {}
    pending_steps: list[str] = []
    read_files: list[str] = []
    modified_files: list[str] = []
    read_stats: dict[str, tuple[int, int]] = {}
    mod_stats: dict[str, tuple[int, int]] = {}
    file_anchors: dict[str, list[str]] = {}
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
        kind, content, row_ctx, exit_code, row_model, ts, tool_calls = _parse_jsonl_row(row)
        if ts:
            last_ts = ts
        if row_ctx > 0:
            ctx_tokens = row_ctx
        if row_model:
            model = row_model

        if kind == "user":
            pending_cmds.clear()
            if not content.strip():
                continue
            m = _USER_REQ_RE.search(content)
            clean = (m.group(1) if m else content).strip()
            if not seen_first_user:
                seen_first_user = True
                carried_anchor = _extract_carried_anchor(clean)
            if clean and clean != "/compact" and not clean.lstrip().startswith(("# Handoff (", "# Anchored Checkpoint")):
                _append_unique(user_reqs, _one_line(clean, 150), 8)
                for hit in _extract_constraints(clean):
                    _append_unique(constraints, hit, 12)
            for p_raw in _PATH_RE.findall(clean):
                cp = _clean_path(p_raw)
                if cp:
                    prev = path_counts.get(cp, (0, 0))
                    path_counts[cp] = (prev[0] + 3, idx)
        elif kind == "assistant":
            if content.strip():
                assistant_texts.append(content)
                ref_candidates.extend(_REF_RE.findall(content))
                for p_raw in _PATH_RE.findall(content):
                    cp = _clean_path(p_raw)
                    if cp:
                        prev = path_counts.get(cp, (0, 0))
                        path_counts[cp] = (prev[0] + 2, idx)
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name") or (tc.get("function") or {}).get("name") or "")
                args = tc.get("args")
                if not isinstance(args, dict):
                    raw_args = (tc.get("function") or {}).get("arguments")
                    if isinstance(raw_args, str):
                        try:
                            args = json.loads(raw_args)
                        except json.JSONDecodeError:
                            args = {}
                    else:
                        args = {}
                if tname in _READ_TOOLS:
                    p = _extract_path_arg(args)
                    if p:
                        _append_unique(read_files, p, 80)
                        prev = read_stats.get(p, (0, 0))
                        read_stats[p] = (prev[0] + 1, idx)
                        s_ln, e_ln = args.get("StartLine"), args.get("EndLine")
                        if isinstance(s_ln, int) and isinstance(e_ln, int):
                            cur = file_anchors.setdefault(p, [])
                            tag = f"L{s_ln}-{e_ln}"
                            if tag not in cur:
                                cur.append(tag)
                            if len(cur) > 3:
                                del cur[:-3]
                elif tname in _MOD_TOOLS:
                    p = _extract_path_arg(args)
                    if p:
                        _append_unique(modified_files, p, 80)
                        prev = mod_stats.get(p, (0, 0))
                        mod_stats[p] = (prev[0] + 1, idx)
                        anc = _extract_edit_anchors(tname, args)
                        if anc:
                            cur = file_anchors.setdefault(p, [])
                            for a in anc:
                                if a not in cur:
                                    cur.append(a)
                            if len(cur) > 4:
                                del cur[:-4]
                elif tname == "run_command":
                    pending_cmds.append(_cmd_signature(str(args.get("CommandLine") or "")))
                elif tname == "update_steps":
                    steps = args.get("steps")
                    if isinstance(steps, list):
                        pending_steps = [
                            f"[{st.get('status')}] {_one_line(str(st.get('title') or ''), 70)}"
                            for st in steps
                            if isinstance(st, dict) and st.get("status") in ("in_progress", "pending", "failed")
                        ][:6]
        elif kind == "tool" and content.strip():
            ref_candidates.extend(_REF_RE.findall(content))
            for p_raw in _PATH_RE.findall(content[:4000]):
                cp = _clean_path(p_raw)
                if cp:
                    prev = tool_path_counts.get(cp, (0, 0))
                    tool_path_counts[cp] = (prev[0] + 1, idx)
            m_tid = _TASK_ID_RE.search(content)
            if m_tid and "running as a background task" in content.lower():
                if pending_cmds:
                    task_cmds[m_tid.group(1)] = pending_cmds.pop(0)
                continue
            if exit_code == 0:
                sig = task_cmds.pop(m_tid.group(1)) if (m_tid and m_tid.group(1) in task_cmds) else (
                    pending_cmds.pop(0) if pending_cmds else ""
                )
                if sig and sig in active_errors:
                    old_ln = active_errors.pop(sig).split(": ", 1)[-1].lower()
                    seen_err_lines.discard(old_ln)
                    resolved_errors += 1
                for raw_ln in content.splitlines():
                    s = raw_ln.strip()
                    if s and not _PASS_NOISE_RE.match(s) and _PASS_LINE_RE.search(s) and not _FAIL_IN_PASS_RE.search(s):
                        _append_unique(passed_checks, _one_line(s, 100), 8)
            elif exit_code not in (None, 0):
                sig = task_cmds.pop(m_tid.group(1)) if (m_tid and m_tid.group(1) in task_cmds) else (
                    pending_cmds.pop(0) if pending_cmds else f"cmd_{idx}"
                )
                best = _pick_error_line(content)
                if best:
                    best_clean = _one_line(best, 115)
                    err_key = best_clean.lower()
                    if err_key not in seen_err_lines:
                        seen_err_lines.add(err_key)
                        active_errors[sig] = (
                            f"exit {exit_code} ({sig[:30]}): {best_clean}"
                            if not sig.startswith("cmd_")
                            else f"exit {exit_code}: {best_clean}"
                        )
                        if len(active_errors) > 10:
                            oldest = next(iter(active_errors))
                            old_ln = active_errors.pop(oldest).split(": ", 1)[-1].lower()
                            seen_err_lines.discard(old_ln)

    if not path_counts and tool_path_counts:
        path_counts = tool_path_counts
    total = max(lines_read, 1)
    ranked_paths = sorted(
        path_counts.items(),
        key=lambda kv: (kv[1][0] * 1.5 + (kv[1][1] / total) * 4.0, kv[1][1]),
        reverse=True,
    )
    fallback_paths = [k for k, _ in ranked_paths[:12]]
    # Rank modified and read files by frequency + recency so hot files survive handoff.
    mod_all = [
        k for k, _ in sorted(
            mod_stats.items(),
            key=lambda kv: (kv[1][0] * 2.0 + (kv[1][1] / total) * 4.0, kv[1][1]),
            reverse=True,
        )[:40]
    ] if mod_stats else modified_files[-40:]
    mod_set = set(mod_all)
    read_only = [
        k for k, _ in sorted(
            read_stats.items(),
            key=lambda kv: (kv[1][0] * 2.5 + (kv[1][1] / total) * 3.0, kv[1][1]),
            reverse=True,
        )
        if k not in mod_set
    ][:32] if read_stats else [p for p in read_files if p not in mod_set][-32:]

    live_refs = filter_live_refs(ref_candidates, db_path=db_path)
    fts_terms = [pathlib.Path(p).stem for p in mod_all[-3:]]
    fts_refs = _discover_fts_refs(fts_terms, live_refs) if (include_fts and db_path is None) else []
    all_refs = live_refs + fts_refs

    decisions = _extract_decisions(assistant_texts)
    constraint_prefixes = {c[:24].lower() for c in constraints}
    dedup_reqs = [r for r in user_reqs if r[:24].lower() not in constraint_prefixes][-4:]
    recent_passed = passed_checks[-5:]
    recent_errs = list(active_errors.values())[-4:]
    git_paths = list(reversed(mod_all)) + list(reversed(read_only)) + fallback_paths
    git_hint = _extract_git_hint(git_paths) if include_git else ""
    goal_clean = _one_line(goal, 220) if goal.strip() else ""

    ctx_label = f" · ~{ctx_tokens // 1000}k tok" if ctx_tokens > 0 else ""
    guard_line = (
        "> Verify live files/git state before editing. Execute the Next Goal below; treat prior requests as historical context only."
        if goal_clean
        else "> WAIT FOR USER — background state from the previous chat only. Do NOT auto-execute the historical requests below; verify live files before editing, confirm ready in 2 lines, and wait."
    )
    header = f"# Handoff ({source_id[:8]}{ctx_label})\n\n{guard_line}"

    mod_lines: list[str] = []
    if mod_all:
        mod_root, mod_rels = _compress_paths(mod_all)
        mod_short = _format_compact_names(mod_all)
        if mod_root:
            mod_lines.append(f"root: `{mod_root}`")
        # Top 12 hottest modified files keep relative path + symbols; older ones compact to disambiguated basenames.
        for i, (full_p, rel_p, short_p) in enumerate(zip(mod_all, mod_rels, mod_short)):
            label = rel_p if i < 12 else short_p
            if i < 12 and file_anchors.get(full_p):
                mod_lines.append(f"{label} ({','.join(file_anchors[full_p][:2])})")
            else:
                mod_lines.append(label)

    read_line = ""
    if read_only:
        read_short = _format_compact_names(read_only)
        read_bits: list[str] = []
        for i, (full_p, short_p) in enumerate(zip(read_only, read_short)):
            anc = file_anchors.get(full_p)
            if i < 6 and anc:
                read_bits.append(f"{short_p} ({anc[-1]})")
            else:
                read_bits.append(short_p)
        read_line = ", ".join(read_bits)

    # Ordered highest -> lowest retention priority; lower tiers trim/drop before pinned sections.
    tier_blocks: list[tuple[str, str, list[str]]] = [
        ("P0", "## Next Goal", ([goal_clean] if goal_clean else [])),
        ("P0", "## Hard Constraints (Pinned)", list(constraints)),
        ("P1", "## Carried Over", ([carried_anchor] if carried_anchor else [])),
        ("P1", "## Pending Steps", list(pending_steps)),
        ("P1", "## Live CCR Refs", ([", ".join(all_refs)] if all_refs else [])),
        ("P2", "## Active Errors (Unresolved)", recent_errs),
        ("P2", "## Git", ([git_hint] if git_hint else [])),
        ("P2", "## Modified Files", mod_lines),
        ("P2", "## Active Files", (fallback_paths if not mod_lines else [])),
        ("P3", "## Read Files (hot)", ([read_line] if read_line else [])),
        ("P4", "## Verified Checks (exit 0)", recent_passed),
        ("P4", "## Key Facts & Decisions", decisions),
        ("P5", "## Recent Requests", dedup_reqs),
    ]
    kept = [(p, t, [it for it in items if it]) for p, t, items in tier_blocks if items]

    def _assemble(blocks: list[tuple[str, str, list[str]]]) -> str:
        parts = [header]
        for _prio, title, items in blocks:
            if title == "## Modified Files" and len(items) > 1:
                h_root = items[0] if items[0].startswith("root: ") else ""
                rest = items[1:] if h_root else items
                body = (f"- {h_root}\n" if h_root else "") + "- " + ", ".join(rest)
                parts.append(title + "\n" + body)
            else:
                parts.append(title + "\n" + "\n".join(f"- {it}" for it in items))
        md, _ = redact_secrets("\n\n".join(parts))
        return md

    markdown = _assemble(kept)
    while len(markdown.encode("utf-8")) > max_bytes:
        trimmed = False
        for i in range(len(kept) - 1, -1, -1):
            prio, title, items = kept[i]
            if prio == "P0" and len(items) == 1:
                continue
            if title == "## Live CCR Refs" and len(items) == 1:
                continue
            if len(items) > 1:
                if title == "## Modified Files" and items[0].startswith("root: "):
                    if len(items) > 2:
                        items.pop(1)
                    else:
                        continue
                else:
                    items.pop(0)
                trimmed = True
                break
            if prio != "P0":
                kept.pop(i)
                trimmed = True
                break
        if not trimmed:
            break
        markdown = _assemble(kept)

    markdown, redacted_hits = redact_secrets(markdown)
    encoded = markdown.encode("utf-8")
    hard_truncated = False
    if len(encoded) > max_bytes:
        hard_truncated = True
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
        "ftsRefs": fts_refs,
        "passedCount": len(recent_passed),
        "errorsCount": len(recent_errs),
        "resolvedErrorsCount": resolved_errors,
        "constraintsCount": len(constraints),
        "modifiedCount": len(mod_all),
        "filesCount": len(mod_all) if mod_all else len(fallback_paths),
        "hardTruncated": hard_truncated,
        "ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def build_handoff(
    transcript_path: str | pathlib.Path,
    *,
    goal: str = "",
    max_bytes: int = MAX_HANDOFF_BYTES,
    db_path: pathlib.Path | None = None,
    include_git: bool = True,
    include_fts: bool = False,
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
        include_fts=include_fts,
    )
