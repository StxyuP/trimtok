"""Test-runner pruning; Rust implementation is exposed through this facade.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

from ..signals import _FAST


def prune_test_runner(text: str) -> tuple[str, int]:
    """Collapse passing test lines and return the folded text plus hidden count."""
    return _FAST.prune_test_runner(text)
