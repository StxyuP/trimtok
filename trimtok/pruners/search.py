"""Scoped search grouping; Rust implementation is exposed through this facade.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

from typing import Any

from ..signals import _FAST


def looks_search_shaped(text: str) -> bool:
    """Classify a payload as a multi-file path/line search result."""
    return _FAST.looks_search_shaped(text)


def group_search_hits(
    text: str,
    owner: str | None = None,
    deadline: Any | None = None,
) -> tuple[str, int]:
    """Group repeated file search hits and return the folded text plus savings."""
    return _FAST.group_search_hits(text, owner=owner, deadline=deadline)
