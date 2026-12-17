"""Directory listing grouping; Rust implementation is exposed through this facade.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

from ..signals import _FAST


def group_directory_siblings(lines: list[str], threshold: int = 5) -> list[str]:
    """Collapse sibling files that share a directory into one grouped anchor."""
    return _FAST.group_directory_siblings(lines, threshold)
