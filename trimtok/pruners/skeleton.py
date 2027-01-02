"""Code skeletonization: line-based and line-anchored AST skeletonizers.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

import ast
import re
from collections import deque
from typing import Any

_CODE_DEF_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<decl>(?:async\s+)?(?:def|class|function|fn|pub\s+fn|func|interface|struct|type)\s+[A-Za-z0-9_$]+[^{:]*[:{])"
)
_IMPORT_RE = re.compile(r"^[ \t]*(?:import|from|require|use|package|include)\b")


def skeletonize_code(code: str, max_body_lines: int = 5) -> str:
    """Extract signatures, docstrings, and imports while folding deep bodies."""
    if not code or len(code) < 2048:
        return code
    lines = code.split("\n")
    if len(lines) < 50:
        return code

    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if _IMPORT_RE.match(line) or line.strip().startswith(("@", "#", "//", "/*")):
            out.append(line)
            i += 1
            continue

        m = _CODE_DEF_RE.match(line)
        if m:
            out.append(line)
            indent = len(m.group("indent"))
            i += 1
            body_count = 0
            while i < n:
                cur = lines[i]
                cur_indent = len(cur) - len(cur.lstrip(" \t")) if cur.strip() else indent + 4
                if cur.strip() and cur_indent <= indent:
                    break
                if body_count < max_body_lines:
                    out.append(cur)
                    body_count += 1
                elif body_count == max_body_lines:
                    out.append(" " * (indent + 4) + "[... implementation body folded ...]")
                    body_count += 1
                i += 1
            continue

        out.append(line)
        i += 1

    res = "\n".join(out)
    return res if len(res) < len(code) else code


# ---------------------------------------------------------------------------
# 5. Line-Anchored Smart AST Skeletonizer (v4.2)
# ---------------------------------------------------------------------------
_MIN_FOLD_BODY_LINES = 15  # functions of 15 lines or fewer are never folded


def _iter_stmt_nodes(tree: ast.AST):
    """BFS over statement containers only, in ast.walk's exact order.

    The fold scan below only acts on FunctionDef/AsyncFunctionDef. A def is a
    statement, so it can only sit in a statement list (body/orelse/finalbody/
    handlers/cases) -- never inside an expression subtree. Skipping those
    subtrees visits 8.2% of the nodes ast.walk does on the eval corpus.

    Order is preserved by filtering ast.iter_child_nodes, the same enumeration
    ast.walk uses, rather than reading a fixed field tuple: ast.Try._fields is
    (body, handlers, orelse, finalbody), so a fixed ("body", "orelse",
    "finalbody", "handlers") order permutes same-depth defs -- verified, e.g.
    a def in a handler vs one nested two levels in orelse.

    ExceptHandler and match_case are not ast.stmt subclasses but hold statement
    lists, so they are kept explicitly.
    """
    queue = deque([tree])
    while queue:
        node = queue.popleft()
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case)):
                queue.append(child)


def smart_skeletonize_code(
    text: str,
    ref: str = "",
    *,
    min_body_lines: int = _MIN_FOLD_BODY_LINES,
    line_prefixes: list[str] | None = None,
    line_nos: list[int] | None = None,
    focus_lines: set[int] | list[int] | None = None,
    deadline: Any | None = None,
    arg_style: str = "hermes",
) -> tuple[str, int, int]:
    """Line-anchored AST skeleton: keeps every signature, type and decorator.

    Long function bodies become a line-range marker; LINE| prefixes are kept.
    """
    try:
        if deadline is not None:
            deadline.check()
        # No `def` token anywhere means no FunctionDef/AsyncFunctionDef can
        # exist, so the fold scan below can only come back empty. Bail before
        # building an AST: data payloads (JSONL, logs) paid a full parse for a
        # guaranteed-zero result.
        if "def" not in text:
            return text, 0, 0
        tree = ast.parse(text)
    except TimeoutError:
        raise
    except Exception:
        return text, 0, 0

    lines = text.split("\n")
    total_lines = len(lines)
    use_prefixes = (
        line_prefixes is not None
        and line_nos is not None
        and len(line_prefixes) == total_lines
        and len(line_nos) == total_lines
    )
    # Ranges to fold: (fold_start_1idx, fold_end_1idx, indent_str, func_name)
    fold_ranges: list[tuple[int, int, str, str]] = []
    focus_set = set(focus_lines) if focus_lines else None

    for idx, node in enumerate(_iter_stmt_nodes(tree)):
        if deadline is not None and (idx & 255) == 0:
            deadline.check()
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not getattr(node, "body", None) or not hasattr(node, "end_lineno"):
            continue
        # Hotspot focus protection: if this function contains any focus line, preserve verbatim!
        fn_node_start = getattr(node, "lineno", 0)
        fn_node_end = getattr(node, "end_lineno", 0)
        if focus_set and fn_node_start and fn_node_end:
            if use_prefixes and line_nos:
                r_s = line_nos[fn_node_start - 1] if 0 <= fn_node_start - 1 < len(line_nos) else fn_node_start
                r_e = line_nos[fn_node_end - 1] if 0 <= fn_node_end - 1 < len(line_nos) else fn_node_end
            else:
                r_s, r_e = fn_node_start, fn_node_end
            if any(r_s <= fl <= r_e for fl in focus_set):
                continue
        # Skip folding nested functions inside a parent that is itself folded.
        first_stmt = node.body[0]
        first_fold_stmt = first_stmt
        body_start = first_stmt.lineno  # 1-indexed

        # If the first statement is a docstring, keep the docstring lines and start
        # folding right after it -- the range must stay contiguous or the retrieval
        # coordinates in the marker no longer match the file.
        if (
            isinstance(first_stmt, ast.Expr)
            and isinstance(getattr(first_stmt, "value", None), ast.Constant)
            and isinstance(first_stmt.value.value, str)
        ):
            if len(node.body) <= 1:
                continue  # docstring only -> nothing to fold
            doc_end = getattr(first_stmt, "end_lineno", first_stmt.lineno) or first_stmt.lineno
            first_fold_stmt = node.body[1]
            body_start = doc_end + 1

        # A nested decorated def has its decorator on the line ABOVE stmt.lineno,
        # so folding from stmt.lineno would leave "@decorator" above the `pass`
        # -> SyntaxError. Start the fold at the decorator instead.
        decs = getattr(first_fold_stmt, "decorator_list", None)
        if decs:
            body_start = min(body_start, min(getattr(d, "lineno", first_fold_stmt.lineno) for d in decs))

        body_end = node.end_lineno or body_start

        # If the last statement is a short return/raise, keep it (return-type clarity).
        last_stmt = node.body[-1]
        if (
            last_stmt is not first_fold_stmt
            and isinstance(last_stmt, (ast.Return, ast.Raise))
            and hasattr(last_stmt, "lineno")
        ):
            last_span = (getattr(last_stmt, "end_lineno", last_stmt.lineno) or last_stmt.lineno) - last_stmt.lineno + 1
            if last_span <= 2 and last_stmt.lineno > body_start:
                body_end = last_stmt.lineno - 1

        span_lines = body_end - body_start + 1
        if span_lines < min_body_lines:
            continue

        # Indent from the first folded STATEMENT's own line. Reading it from the
        # line after a docstring hit the blank line -> indent 0 -> the `pass`
        # dedented out of the method -> IndentationError.
        stmt_line = lines[first_fold_stmt.lineno - 1] if 1 <= first_fold_stmt.lineno <= total_lines else ""
        indent_len = len(stmt_line) - len(stmt_line.lstrip(" \t"))
        if indent_len > 0:
            indent = stmt_line[:indent_len]
        else:
            indent = " " * (getattr(first_fold_stmt, "col_offset", None)
                            or getattr(node, "col_offset", 0) + 4)
        fold_ranges.append((body_start, body_end, indent, node.name))

    if not fold_ranges:
        return text, 0, 0

    # Sort and drop overlapping ranges (keep the outermost).
    fold_ranges.sort(key=lambda r: (r[0], -(r[1] - r[0])))
    merged_ranges: list[tuple[int, int, str, str]] = []
    last_end = 0
    for s, e, ind, fn in fold_ranges:
        if s <= last_end:
            continue
        merged_ranges.append((s, e, ind, fn))
        last_end = e

    ref_tag = f" {ref}" if ref else ""
    out: list[str] = []
    cur = 1  # 1-indexed line pointer
    for s, e, ind, fn in merged_ranges:
        while cur < s and cur <= total_lines:
            prefix = line_prefixes[cur - 1] if use_prefixes else ""  # type: ignore[index]
            out.append(f"{prefix}{lines[cur - 1]}")
            cur += 1
        # Markers and hints must carry the REAL file line numbers, not the
        # position inside the payload (Hermes `LINE|CONTENT` numbers are the
        # file's own line numbers).
        file_s = line_nos[s - 1] if use_prefixes else s  # type: ignore[index]
        file_e = line_nos[e - 1] if use_prefixes else e  # type: ignore[index]
        omitted = file_e - file_s + 1
        marker_prefix = line_prefixes[s - 1] if use_prefixes else ""  # type: ignore[index]
        nav_hint = (
            f"read_file(StartLine={file_s}, EndLine={file_e})"
            if arg_style == "agy"
            else f"read_file(offset={file_s}, limit={omitted})"
        )
        # The marker must remain a valid Python statement: a bare comment line
        # would be an IndentationError when it is the only statement of a body.
        marker = (
            f"{marker_prefix}{ind}pass  # [tt:body L{file_s}-L{file_e} ({omitted}L of {fn}){ref_tag} "
            f"-> use {nav_hint} or trimtok_retrieve]"
        )
        out.append(marker)
        cur = e + 1

    while cur <= total_lines:
        prefix = line_prefixes[cur - 1] if use_prefixes else ""  # type: ignore[index]
        out.append(f"{prefix}{lines[cur - 1]}")
        cur += 1

    new_text = "\n".join(out)
    if use_prefixes:
        orig_len = sum(len(line_prefixes[i]) + len(lines[i]) + 1 for i in range(total_lines)) - 1  # type: ignore[index]
    else:
        orig_len = len(text)
    saved = orig_len - len(new_text)
    if saved <= 0:
        return text, 0, 0
    return new_text, saved, len(merged_ranges)
