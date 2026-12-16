"""Directory listing grouping: collapse sibling entries that share a prefix.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

from ..signals import _FAST


def group_directory_siblings(lines: list[str], threshold: int = 5) -> list[str]:
    """Collapse sibling files that share a directory into one grouped anchor.

    A directory holding at least ``threshold`` entries is replaced by a single
    ``dir (N files modified) [tt:grouped]`` line at its first entry; every other
    line passes through unchanged. Returns the input list when no directory
    reaches the threshold.

    Rust-only (Phase 1a): the body lives in ``trimtok_fast``. There is no
    Python fallback — build the extension with ``python scripts/build_fast.py``.
    """
    return _FAST.group_directory_siblings(lines, threshold)
