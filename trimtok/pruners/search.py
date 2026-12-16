"""Scoped search grouping: fold repetitive path:line hits into per-file segments.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

import re
from typing import Any

try:
    from ..signals import KEEP_PREFIX, _fault_batch, seen_lines
except ImportError:  # direct module execution outside the package
    from signals import KEEP_PREFIX, _fault_batch, seen_lines

_HIT_RE = re.compile(r"^([\w./\\~$@+:-]+?):(\d+):(.*)$")
_PATH_LINE_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|/|[a-zA-Z0-9_.-]+[/\\])[^\s:*?\"<>|]+\.[a-zA-Z0-9_]+$")
_INDENT_HIT_RE = re.compile(r"^\s*(\d+):\s*(.*)$")
_DEF_RE = re.compile(
    r"^\s*(?:async\s+)?(?:def|class|func(?:tion)?|fn)\s+([A-Za-z_$][\w$]*)"
)

_MIN_LINES = 12
_MIN_HITS = 10
_MIN_PATHS = 2
_HIT_FRACTION = 0.6
_KEEP_ALL = 3
_MIN_RUN = 2
_MAX_DEFS = 2


def looks_search_shaped(text: str) -> bool:
    """True when the doc is a multi-file path:line:text or path-grouped hit list."""
    try:
        lines = [ln for ln in (text or "").split("\n") if ln.strip()]
        if len(lines) < _MIN_LINES:
            return False
        hits = 0
        paths: set[str] = set()
        active_path: str | None = None
        for ln in lines:
            m = _HIT_RE.match(ln)
            if m:
                hits += 1
                paths.add(m.group(1))
                active_path = None
                continue
            if _PATH_LINE_RE.match(ln):
                active_path = ln
                continue
            if active_path and _INDENT_HIT_RE.match(ln):
                hits += 1
                paths.add(active_path)
                continue
            active_path = None
        if hits < _MIN_HITS or (len(paths) < _MIN_PATHS and hits < 15):
            return False
        return hits / len(lines) >= _HIT_FRACTION
    except Exception:
        return False


def _render_segment(
    path: str,
    hits: list[tuple[int, str, str]],
    owner: str | None,
    deadline: Any | None,
    *,
    had_header: bool = False,
) -> list[str]:
    """Render one file's hits, folding uninteresting runs into a seen-lines stub.

    The first and last hit always survive, as do KEEP-prefixed and fault-flagged
    lines; any other run of at least ``_MIN_RUN`` lines collapses to a stub.
    Returns the hits untouched when nothing was folded, so a small segment never
    gains a header it did not have.
    """
    raw = [h[2] for h in hits]
    n = len(hits)
    if n <= _KEEP_ALL:
        return ([path] + raw) if had_header else raw
    keep = {0, n - 1}
    # is_important == TRIMTOK_KEEP prefix OR fault verdict; in _render_segment
    # the batch runs on raw hit lines, KEEP-prefix hits included via startswith.
    fault_flags = _fault_batch(raw)
    for i, line in enumerate(raw):
        if line.startswith(KEEP_PREFIX) or fault_flags[i]:
            keep.add(i)
    defs: list[str] = []
    seen: set[str] = set()
    total_defs = 0
    for lineno, text, _ in hits:
        m = _DEF_RE.match(text)
        if m:
            total_defs += 1
            name = m.group(1)
            if name not in seen and len(defs) < _MAX_DEFS:
                seen.add(name)
                defs.append(f"{name}@L{lineno}")
    header = f"=== {path} ({n} hits)"
    if defs:
        extra = total_defs - len(defs)
        header += " [defs: " + " ".join(defs) + (f" …+{extra}" if extra > 0 else "") + "]"
    header += " ==="

    out: list[str] = []
    run: list[int] = []
    folded_any = False

    def _flush() -> None:
        nonlocal folded_any
        if not run:
            return
        if len(run) >= _MIN_RUN:
            out.append(seen_lines(len(run), owner or ""))
            folded_any = True
        else:
            out.extend(raw[k] for k in run)
        run.clear()

    for i in range(n):
        if deadline is not None and (i & 255) == 0:
            deadline.check()
        if i in keep:
            _flush()
            out.append(raw[i])
        else:
            run.append(i)
    _flush()
    if not folded_any:
        return ([path] + raw) if had_header else raw
    return [header] + out


def group_search_hits(
    text: str,
    owner: str | None = None,
    deadline: Any | None = None,
) -> tuple[str, int]:
    """Collapse multi-file search hits into file-grouped blocks."""
    try:
        if not looks_search_shaped(text):
            return text, 0
        lines = text.split("\n")
        out: list[str] = []
        seg_path: str | None = None
        seg_had_header = False
        seg_hits: list[tuple[int, str, str]] = []

        def _flush_seg() -> None:
            nonlocal seg_path, seg_had_header, seg_hits
            if seg_path is not None:
                out.extend(_render_segment(seg_path, seg_hits, owner, deadline, had_header=seg_had_header))
            seg_path = None
            seg_had_header = False
            seg_hits = []

        for ln in lines:
            m = _HIT_RE.match(ln)
            if m:
                path = m.group(1)
                if seg_path is not None and path != seg_path:
                    _flush_seg()
                seg_path = path
                seg_hits.append((int(m.group(2)), m.group(3), ln))
                continue
            if _PATH_LINE_RE.match(ln):
                _flush_seg()
                seg_path = ln
                seg_had_header = True
                continue
            if seg_path is not None:
                m_ind = _INDENT_HIT_RE.match(ln)
                if m_ind:
                    seg_hits.append((int(m_ind.group(1)), m_ind.group(2), ln))
                    continue
            _flush_seg()
            out.append(ln)
        _flush_seg()
        new_text = "\n".join(out)
        saved = len(text) - len(new_text)
        if saved <= 0:
            return text, 0
        return new_text, saved
    except Exception:
        return text, 0
