"""Section and text-structure folding for long prose and JSON-shaped payloads.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

from ..signals import _FAST


def fold_sections(
    text: str,
    *,
    head_keep: int = 8,
    tail_keep: int = 4,
    min_lines: int = 10,
) -> tuple[list[str], int, int] | None:
    """Fold long sections while returning kept lines and hidden/omitted counts."""
    return _FAST.fold_sections(text, head_keep=head_keep, tail_keep=tail_keep, min_lines=min_lines)


def fold_text_structure(
    text: str,
    ref: str = "",
    *,
    line_prefixes: list[str] | None = None,
    line_nos: list[int] | None = None,
    allow_read_file_hint: bool = True,
) -> tuple[str, int]:
    """Fold structured prose while preserving headings and key lines."""
    return _FAST.fold_text_structure(
        text,
        ref,
        line_prefixes=line_prefixes,
        line_nos=line_nos,
        allow_read_file_hint=allow_read_file_hint,
    )
