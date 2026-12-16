"""Section and text-structure folding for long prose and JSON-shaped payloads.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

import json as _json
import re

try:
    from ..signals import is_important
except ImportError:  # direct module execution outside the package
    from signals import is_important

_TEXT_STRUCT_RE = re.compile(
    r"^ {0,3}(?:#{1,6}\s|```|~~~|\|.*\||[-*_]{3,}\s*$)"  # markdown heading/fence/table/rule
    r"|^(?: {0,2})?[A-Za-z_$][\w.$/-]*:[ \t]*(?:\S|$)"    # yaml / ini key
    r"|^\s{0,3}[A-Za-z][\w.-]*::"                          # rst directive
)
_MIN_TEXT_FOLD_RUN = 4
_MIN_TEXT_FOLD_RATIO = 0.12
_MIN_TEXT_KEEP_RATIO = 0.15  # a skeleton that keeps less than this is a deletion
_MAX_SHAPE_SAMPLES = 25

_SECTION_HEAD_RE = re.compile(r"^(?:={3,}|-{3,}|#{2,4})\s*\S.{0,110}$")
_SECTION_MIN_LINES = 10
_SECTION_HEAD_KEEP = 8
_SECTION_TAIL_KEEP = 4
_SECTION_KEEP_RATIO = 0.20


def fold_sections(
    text: str,
    *,
    head_keep: int = _SECTION_HEAD_KEEP,
    tail_keep: int = _SECTION_TAIL_KEEP,
    min_lines: int = _SECTION_MIN_LINES,
) -> tuple[list[str], int, int] | None:
    """Keep head+tail of each `=== label ===` section, fold the middle.

    For mixed multi-section output (`echo "=== a ===" && ...`) the global fold
    has no repeated lines to work with, so it gives up and ships 3 KB verbatim.
    Returns (lines, hidden, omitted) or None.
    """
    try:
        lines = text.split("\n")
        total = len(lines)
        if total < 40:
            return None
        heads = [
            i for i, ln in enumerate(lines)
            if len(ln) <= 120 and _SECTION_HEAD_RE.match(ln.strip())
        ]
        if len(heads) < 2:
            return None
        out: list[str] = []
        omitted = 0
        bounds = list(zip(heads, heads[1:] + [total]))
        for start, end in bounds:
            out.append(lines[start])
            body_start = start + 1
            n = end - body_start
            if n <= min_lines:
                out.extend(lines[body_start:end])
                continue
            keep = set(range(body_start, min(end, body_start + head_keep)))
            keep |= set(range(max(body_start, end - tail_keep), end))
            keep |= {k for k in range(body_start, end) if is_important(lines[k])}
            k = body_start
            while k < end:
                if k in keep:
                    out.append(lines[k])
                    k += 1
                    continue
                m = k
                while m < end and m not in keep:
                    m += 1
                out.append(f"[... {m - k} lines omitted ...]")
                omitted += m - k
                k = m
        if omitted <= 0:
            return None
        new_text = "\n".join(out)
        saved = len(text) - len(new_text)
        if saved < 200 or len(new_text) < int(_SECTION_KEEP_RATIO * len(text)):
            return None
        return out, 0, omitted
    except Exception:
        return None


def _json_shape(line: str):
    """Structural fingerprint of a JSON record line, or None if it is not one."""
    s = line.strip()
    if not s or s[0] not in "{[":
        return None
    try:
        obj = _json.loads(s)
    except Exception:
        return None
    if isinstance(obj, dict):
        return ("{",) + tuple(sorted(obj))
    if isinstance(obj, list):
        head = tuple(sorted(obj[0])) if obj and isinstance(obj[0], dict) else type(obj[0]).__name__ if obj else ""
        return ("[", len(obj), head)
    return None


def fold_text_structure(
    text: str,
    ref: str = "",
    *,
    line_prefixes: list[str] | None = None,
    line_nos: list[int] | None = None,
    allow_read_file_hint: bool = True,
) -> tuple[str, int]:
    """Fold long prose in markdown/yaml/rst/jsonl, keeping structural lines.

    Headings, fences (and their code interiors), tables and the first record
    of each key shape survive.
    """
    try:
        lines = text.split("\n")
        total = len(lines)
        if total < 40:
            return text, 0
        use_p = (
            line_prefixes is not None
            and line_nos is not None
            and len(line_prefixes) == total
            and len(line_nos) == total
        )
        # Track fenced code blocks so commands/code snippets inside docs are never folded as prose.
        struct: list[bool] = []
        fence_char: str | None = None
        for ln in lines:
            stripped = ln.lstrip()
            if fence_char is not None:
                struct.append(True)
                if stripped.startswith(fence_char * 3):
                    fence_char = None
            elif stripped.startswith("```"):
                struct.append(True)
                fence_char = "`"
            elif stripped.startswith("~~~"):
                struct.append(True)
                fence_char = "~"
            else:
                struct.append(bool(_TEXT_STRUCT_RE.match(ln)))
        out: list[str] = []
        ref_tag = f" {ref}" if ref else ""

        def pfx(k: int) -> str:
            return line_prefixes[k] if use_p else ""  # type: ignore[index]

        def emit_kept(start: int, end: int, keep: set[int]) -> None:
            k = start
            while k < end:
                if k in keep:
                    out.append(f"{pfx(k)}{lines[k]}")
                    k += 1
                    continue
                m = k
                while m < end and m not in keep:
                    m += 1
                s = line_nos[k] if use_p else k + 1  # type: ignore[index]
                e = line_nos[m - 1] if use_p else m  # type: ignore[index]
                hint = (
                    f"read_file(offset={s}, limit={e - s + 1}) or trimtok_retrieve"
                    if allow_read_file_hint
                    else "trimtok_retrieve"
                )
                out.append(
                    f"{pfx(k)}[tt:prose L{s}-L{e} ({e - s + 1}L){ref_tag} -> {hint}]"
                )
                k = m

        i = 0
        while i < total:
            if struct[i]:
                out.append(f"{pfx(i)}{lines[i]}")
                i += 1
                continue
            j = i
            while j < total and not struct[j]:
                j += 1
            if j - i <= _MIN_TEXT_FOLD_RUN:
                emit_kept(i, j, set(range(i, j)))
            else:
                # Keep a paragraph opening, not just a heading: two lines of the
                # run plus its tail, so the fold reads like a skimmed document.
                keep = {i, j - 1}
                keep |= {k for k in (i + 1, i + 2) if k < j - 1}
                shapes: dict[tuple, int] = {}
                for k in range(i, j):
                    sh = _json_shape(lines[k])
                    if sh is not None:
                        shapes.setdefault(sh, k)
                keep |= set(list(shapes.values())[:_MAX_SHAPE_SAMPLES])
                emit_kept(i, j, keep)
            i = j

        new_text = "\n".join(out)
        orig_len = (
            sum(len(line_prefixes[i]) + len(lines[i]) + 1 for i in range(total)) - 1
            if use_p
            else len(text)
        )
        saved = orig_len - len(new_text)
        if saved < 200 or saved < int(_MIN_TEXT_FOLD_RATIO * orig_len):
            return text, 0
        # Keep floor: a table of contents is not a document (measured 10,498 -> 404).
        # Data-shaped payloads (jsonl/json) are exempt: shape sampling *is* their
        # summary, and cutting them hard is the point (93 KB jsonl -> 2.4 KB).
        data_like = sum(
            1 for ln in lines
            if ln.lstrip().lstrip("0123456789|").lstrip().startswith(("{", "["))
        )
        if len(new_text) < int(_MIN_TEXT_KEEP_RATIO * orig_len) and data_like < 0.3 * total:
            return text, 0
        return new_text, saved
    except Exception:
        return text, 0
