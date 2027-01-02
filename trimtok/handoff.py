"""Anchored zero-LLM handoff extractor backed by Rust `trimtok_core.handoff`.

Keeps JSONL traversal, SQLite live-ref checks, optional FTS5 discovery, git
status probing, and priority byte-budgeting in Python while delegating all regex
parsing, secret redaction, constraint extraction, error selection, and anchor
extraction to Rust via `trimtok_fast` (zero Python `re` imports).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sqlite3
import subprocess
import time
from typing import Any

from . import ccr
from . import trimtok_fast as _FAST

MAX_HANDOFF_BYTES = 4800
MAX_TITLE_CHARS = 56
_URL_HOST_NOISE = ("http://", "https://", "file://", "img.shields", "shields.io", "github.com")
_READ_TOOLS = frozenset({"read_file", "view_file", "list_dir", "grep_search", "find_by_name"})
_MOD_TOOLS = frozenset({
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
})
_TITLE_ACK_NOISE = frozenset({
    "ok", "okay", "yes", "yep", "no", "go", "done", "continue", "next",
    "โอเค", "เค", "ได้เลย", "ได้", "ต่อ", "ทำเลย", "ลุย", "ลุยต่อ",
    "ครับ", "ค่ะ", "นะ", "ใช่", "เอาเลย", "ตกลง", "รับทราบ",
})
_TITLE_LEAD_FILLERS = (
    "โอเค", "งั้น", "เออ", "เดี๋ยว",
    "ok", "okay", "alright", "now", "please",
)


def redact_secrets(text: str) -> tuple[str, int]:
    """Replace credential-shaped substrings via Rust `trimtok_fast`."""
    return _FAST.redact_secrets(text)


def _is_thai_combining(ch: str) -> bool:
    """Return True for Thai combining marks (excluding spacing vowels า/ำ) stripped on hard cut."""
    o = ord(ch)
    return o == 0x0E31 or (0x0E34 <= o <= 0x0E3A) or (0x0E47 <= o <= 0x0E4E)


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


def _load_ref_labels(
    refs: list[str],
    audit_path: pathlib.Path | None = None,
    max_tail_bytes: int = 262_144,
) -> dict[str, str]:
    """Read tail of Trimtok audit.jsonl to attach short labels to live #refs."""
    if not refs:
        return {}
    path = audit_path or (pathlib.Path(ccr.default_dir()) / "audit.jsonl")
    if not path.is_file():
        return {}
    wanted = {r.lstrip("#") for r in refs}
    labels: dict[str, str] = {}
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_tail_bytes))
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return {}
    for line in reversed(tail.splitlines()):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        h = str(row.get("hash") or "").lstrip("#")
        if not h or h not in wanted or h in labels:
            continue
        cmd = str(row.get("command") or "").strip()
        if not cmd:
            kind = str(row.get("kind") or "").strip()
            if kind:
                labels[h] = kind[:24]
            continue
        # Strip leading cd/Set-Location prelude so the label names the real command.
        if "&&" in cmd:
            cmd = cmd.split("&&")[-1].strip()
        elif ";" in cmd:
            cmd = cmd.split(";")[-1].strip()
        labels[h] = _FAST.handoff_one_line(cmd, 28)
        if len(labels) == len(wanted):
            break
    return labels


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


def _extract_path_arg(args: dict[str, Any]) -> str:
    """Extract target file path across AGY read and edit tool call arguments."""
    for key in ("Path", "TargetFile", "file_path", "path", "AbsolutePath", "SearchPath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return _clean_path(val.strip())
    return ""


def _extract_edit_anchors(tname: str, args: dict[str, Any]) -> list[str]:
    """Collect edit/write code chunks and delegate symbol/line extraction to Rust."""
    chunks: list[str] = []
    start_line: int | None = None
    end_line: int | None = None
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
        s_ln, e_ln = args.get("StartLine"), args.get("EndLine")
        if isinstance(s_ln, int) and isinstance(e_ln, int):
            start_line, end_line = s_ln, e_ln
        if isinstance(args.get("ReplacementContent"), str):
            chunks.append(args["ReplacementContent"])
    return _FAST.extract_edit_anchors(chunks, start_line, end_line)


def _compress_paths(paths: list[str]) -> tuple[str, list[str]]:
    """Factor a shared directory prefix out of multiple file paths to save bytes."""
    if len(paths) < 2:
        return "", paths
    sep = "\\" if any("\\" in p for p in paths) else "/"
    normed = [_FAST.collapse_path_seps(p, sep) for p in paths]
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


def _is_bare_slash_cmd(text: str) -> bool:
    """Return True for single-token slash commands such as `/compact` or `/trimtok-handoff`."""
    s = text.strip()
    return s.startswith("/") and len(s.split()) == 1 and "/" not in s[1:] and "\\" not in s


def _strip_title_fillers(text: str) -> str:
    """Remove leading conversational filler words only when followed by whitespace."""
    cur = text.strip()
    for _ in range(3):
        parts = cur.split(None, 1)
        if len(parts) < 2:
            break
        head, rest = parts[0].strip(",:;!"), parts[1].strip()
        if head.lower() in _TITLE_LEAD_FILLERS and len(rest) >= 8:
            cur = rest
            continue
        break
    return cur


def _extract_repo_name(git_hint: str) -> str:
    """Extract repository name from a formatted `repo \\`name\\`` git hint."""
    marker = "repo `"
    pos = git_hint.find(marker)
    if pos == -1:
        return ""
    rest = git_hint[pos + len(marker):]
    end = rest.find("`")
    return rest[:end].strip() if end > 0 else ""


def _suggest_handoff_title(
    *,
    source_id: str,
    goal: str,
    pending_steps: list[str],
    last_step_idx: int,
    user_reqs: list[str],
    last_req_idx: int,
    mod_all: list[str],
    git_hint: str,
) -> str:
    """Derive a short secret-redacted conversation title from the latest task state."""
    candidate = ""
    if goal.strip():
        candidate = goal.strip()
    else:
        active_step = next(
            (st[len("[in_progress] "):].strip() for st in pending_steps if st.startswith("[in_progress] ")),
            "",
        )
        if active_step and last_step_idx >= last_req_idx:
            candidate = active_step
        else:
            for req in reversed(user_reqs):
                cleaned = _strip_title_fillers(req)
                if len(cleaned) < 4 or _is_bare_slash_cmd(cleaned):
                    continue
                if cleaned.lower().strip(".!?") in _TITLE_ACK_NOISE:
                    continue
                candidate = cleaned
                break
        if not candidate and mod_all:
            repo = _extract_repo_name(git_hint)
            names = ", ".join(_format_compact_names(mod_all)[:2])
            candidate = f"{repo}: {names}" if repo else names
        if not candidate:
            repo = _extract_repo_name(git_hint)
            candidate = f"Handoff {repo} ({source_id[:8]})" if repo else f"Handoff ({source_id[:8]})"
    clean, _ = redact_secrets(_FAST.handoff_one_line(candidate, MAX_TITLE_CHARS))
    return clean or f"Handoff ({source_id[:8]})"


def _append_unique(items: list[str], value: str, cap: int) -> None:
    """Move or append value to the end of items while enforcing cap."""
    if not value:
        return
    if value in items:
        items.remove(value)
    items.append(value)
    if len(items) > cap:
        del items[:-cap]


def _extract_git_hint(paths: list[str]) -> str:
    """Return branch, HEAD commit, and short status for the first repo found."""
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
            ec = ec_raw if isinstance(ec_raw, int) else _FAST.extract_exit_code(content)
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
    split: bool = False,
    intent: str = "",
    owns: str = "",
    do_not_touch: str = "",
    done_when: str = "",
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
    last_step_idx = -1
    last_req_idx = -1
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
            clean = _FAST.extract_user_req(content)
            if not seen_first_user:
                seen_first_user = True
                carried_anchor = _FAST.extract_carried_anchor(clean)
            if clean and not _is_bare_slash_cmd(clean) and not clean.lstrip().startswith(("# Handoff (", "# Anchored Checkpoint")):
                _append_unique(user_reqs, _FAST.handoff_one_line(clean, 150), 8)
                last_req_idx = idx
                for hit in _FAST.extract_constraints(clean):
                    _append_unique(constraints, hit, 12)
            for cp in _FAST.extract_handoff_paths(clean):
                prev = path_counts.get(cp, (0, 0))
                path_counts[cp] = (prev[0] + 3, idx)
        elif kind == "assistant":
            if content.strip():
                assistant_texts.append(content)
                ref_candidates.extend(_FAST.extract_handoff_refs(content))
                for cp in _FAST.extract_handoff_paths(content):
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
                    pending_cmds.append(_FAST.cmd_signature(str(args.get("CommandLine") or "")))
                elif tname == "manage_task":
                    if str(args.get("Action") or "").strip().lower() == "kill":
                        kill_tid = str(args.get("TaskId") or "").strip()
                        if kill_tid:
                            task_cmds.pop(kill_tid, None)
                elif tname == "update_steps":
                    steps = args.get("steps")
                    if isinstance(steps, list):
                        state_steps = [
                            f"[{st.get('status')}] {_FAST.handoff_one_line(str(st.get('title') or ''), 70)}"
                            for st in steps
                            if isinstance(st, dict) and st.get("status") in ("in_progress", "pending", "failed")
                        ]
                        pending_steps = state_steps[:6]
                        last_step_idx = idx
        elif kind == "tool" and content.strip():
            ref_candidates.extend(_FAST.extract_handoff_refs(content))
            for cp in _FAST.extract_handoff_paths(content[:4000]):
                prev = tool_path_counts.get(cp, (0, 0))
                tool_path_counts[cp] = (prev[0] + 1, idx)
            tid = _FAST.extract_task_id(content)
            low_content = content.lower()
            if tid and "running as a background task" in low_content:
                if pending_cmds:
                    task_cmds[tid] = pending_cmds.pop(0)
                continue
            if tid and tid in task_cmds and exit_code is None and any(
                marker in low_content
                for marker in (
                    "finished with result",
                    "task finished",
                    "task completed",
                    "has finished",
                    "has completed",
                    "was killed",
                    "been killed",
                    "terminated",
                    "cancelled",
                    "canceled",
                )
            ):
                task_cmds.pop(tid, None)
                continue
            if exit_code == 0:
                sig = task_cmds.pop(tid) if (tid and tid in task_cmds) else (
                    pending_cmds.pop(0) if pending_cmds else ""
                )
                if sig and sig in active_errors:
                    old_ln = active_errors.pop(sig).split(": ", 1)[-1].lower()
                    seen_err_lines.discard(old_ln)
                    resolved_errors += 1
                for raw_ln in content.splitlines():
                    if _FAST.is_handoff_pass_line(raw_ln):
                        _append_unique(passed_checks, _FAST.handoff_one_line(raw_ln, 100), 8)
            elif exit_code not in (None, 0):
                sig = task_cmds.pop(tid) if (tid and tid in task_cmds) else (
                    pending_cmds.pop(0) if pending_cmds else f"cmd_{idx}"
                )
                best = _FAST.pick_handoff_error_line(content)
                if best:
                    best_clean = _FAST.handoff_one_line(best, 115)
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
    ref_labels = _load_ref_labels(
        all_refs,
        audit_path=(db_path.parent / "audit.jsonl") if db_path is not None else None,
    )
    ref_display = ", ".join(
        f"{r} ({ref_labels[r.lstrip('#')]})" if r.lstrip("#") in ref_labels else r
        for r in all_refs
    )

    decisions = _FAST.extract_decisions(assistant_texts)
    constraint_prefixes = {c[:24].lower() for c in constraints}
    dedup_reqs = [r for r in user_reqs if r[:24].lower() not in constraint_prefixes][-4:]
    recent_passed = passed_checks[-5:]
    recent_errs = list(active_errors.values())[-4:]
    git_paths = list(reversed(mod_all)) + list(reversed(read_only)) + fallback_paths
    git_hint = _extract_git_hint(git_paths) if include_git else ""
    goal_clean = redact_secrets(_FAST.handoff_one_line(goal, 220))[0] if goal.strip() else ""
    active_bg_tasks = [
        redact_secrets(f"{tid} ({cmd})" if cmd else tid)[0]
        for tid, cmd in task_cmds.items()
    ]
    split_lines: list[str] = []
    split_contract: dict[str, str] = {}
    if split:
        s_intent_raw = intent.strip() or goal_clean
        s_intent = redact_secrets(_FAST.handoff_one_line(s_intent_raw, 200))[0] if s_intent_raw else "<unspecified — confirm objective before editing>"
        s_owns = redact_secrets(_FAST.handoff_one_line(owns.strip(), 200))[0] if owns.strip() else "<unspecified — confirm files/systems this room owns>"
        if do_not_touch.strip():
            s_dnt = redact_secrets(_FAST.handoff_one_line(do_not_touch.strip(), 200))[0]
        elif active_bg_tasks:
            s_dnt = redact_secrets(
                _FAST.handoff_one_line(
                    f"parent room scope; active bg task(s): {', '.join(active_bg_tasks[:4])}",
                    200,
                )
            )[0]
        else:
            s_dnt = "parent room scope (confirm before editing shared files/crons)"
        s_done = redact_secrets(_FAST.handoff_one_line(done_when.strip(), 200))[0] if done_when.strip() else "<unspecified — confirm proof command/artifact>"
        split_contract = {
            "intent": s_intent,
            "owns": s_owns,
            "doNotTouch": s_dnt,
            "doneWhen": s_done,
        }
        split_lines = [
            f"Intent: {s_intent}",
            f"Owns: {s_owns}",
            f"Do NOT touch: {s_dnt}",
            f"Done when: {s_done}",
        ]
    suggested_title = _suggest_handoff_title(
        source_id=source_id,
        goal=(split_contract.get("intent", "") if split and not intent.strip() == "" else goal_clean),
        pending_steps=pending_steps,
        last_step_idx=last_step_idx,
        user_reqs=user_reqs,
        last_req_idx=last_req_idx,
        mod_all=mod_all,
        git_hint=git_hint,
    )

    ctx_label = f" · ~{ctx_tokens // 1000}k tok" if ctx_tokens > 0 else ""
    if split:
        guard_line = (
            "> SPLIT WORKER — verify live files before editing. Stay strictly inside Owns, NEVER touch Do NOT touch, and treat prior requests as historical context only."
            if (intent.strip() or goal_clean)
            else "> WAIT FOR USER (SPLIT WORKER) — confirm Intent, Owns, Do NOT touch, and Done when before editing. Do NOT auto-execute historical requests."
        )
    else:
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

    tier_blocks: list[tuple[str, str, list[str]]] = [
        ("P0", "## Split Contract", split_lines),
        ("P0", "## Next Goal", ([goal_clean] if goal_clean and not split else [])),
        ("P0", "## Hard Constraints (Pinned)", list(constraints)),
        ("P1", "## Carried Over", ([carried_anchor] if carried_anchor else [])),
        ("P1", "## Pending Steps", list(pending_steps)),
        ("P1", "## Live CCR Refs", ([ref_display] if ref_display else [])),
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
            if title == "## Split Contract":
                continue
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
    if len(markdown.encode("utf-8")) > max_bytes:
        split_idx = next((i for i, (_p, t, _its) in enumerate(kept) if t == "## Split Contract"), -1)
        if split_idx != -1:
            _, _, s_items = kept[split_idx]
            for _ in range(12):
                cur_bytes = len(markdown.encode("utf-8"))
                if cur_bytes <= max_bytes:
                    break
                excess = cur_bytes - max_bytes
                parsed = [it.split(": ", 1) if ": " in it else ["", it] for it in s_items]
                val_bytes = [len(p[1].encode("utf-8")) for p in parsed]
                total_vb = sum(val_bytes)
                if total_vb <= 0:
                    break
                ratio = max(0, total_vb - excess) / total_vb
                changed = False
                new_items: list[str] = []
                for (lbl, val), vb in zip(parsed, val_bytes):
                    if not lbl or val in ("", "…") or len(val) <= 2:
                        new_items.append(f"{lbl}: {val}" if lbl else val)
                        continue
                    max_chars = max(1, min(len(val) - 1, int(len(val) * ratio)))
                    shrunk = _FAST.handoff_one_line(val, max_chars)
                    if len(shrunk.encode("utf-8")) < vb:
                        changed = True
                        new_items.append(f"{lbl}: {shrunk}")
                    elif vb > 3:
                        changed = True
                        new_items.append(f"{lbl}: …")
                    else:
                        new_items.append(f"{lbl}: {val}")
                if not changed:
                    break
                s_items[:] = new_items
                kept[split_idx] = (kept[split_idx][0], kept[split_idx][1], s_items)
                markdown = _assemble(kept)
            markdown, extra_hits = redact_secrets(markdown)
            redacted_hits += extra_hits
    encoded = markdown.encode("utf-8")
    hard_truncated = False
    suffix = "\n…(truncated)"
    suffix_bytes = len(suffix.encode("utf-8"))
    if len(encoded) > max_bytes:
        hard_truncated = True
        cut = encoded[: max(0, max_bytes - suffix_bytes)].decode("utf-8", errors="ignore").rstrip()
        while cut and _is_thai_combining(cut[-1]):
            cut = cut[:-1]
        markdown = cut.rstrip() + suffix
        encoded = markdown.encode("utf-8")

    out_bytes = len(encoded)
    return {
        "sourceId": source_id,
        "suggestedTitle": suggested_title,
        "goal": goal_clean,
        "split": split,
        "splitContract": split_contract,
        "activeBgTasks": active_bg_tasks,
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
    split: bool = False,
    intent: str = "",
    owns: str = "",
    do_not_touch: str = "",
    done_when: str = "",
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
        split=split,
        intent=intent,
        owns=owns,
        do_not_touch=do_not_touch,
        done_when=done_when,
    )
