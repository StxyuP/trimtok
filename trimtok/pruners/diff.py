"""Unified-diff pruning; Rust implementation is exposed through this facade.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

from ..signals import _FAST


def prune_unified_diff(text: str, budget: int = 200) -> str:
    """Compress unified diff text semantically without breaking hunk structures."""
    return _FAST.prune_unified_diff(text, budget)
