"""Unified-diff pruning: collapse long unchanged runs and oversized hunks.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

from ..signals import _FAST


def prune_unified_diff(text: str, budget: int = 200) -> str:
    """Compress unified diff text semantically without breaking hunk structures.

    Rust-only (Phase 1b): the body lives in ``trimtok_fast``. There is no
    Python fallback — build the extension with ``python scripts/build_fast.py``.
    """
    return _FAST.prune_unified_diff(text, budget)
