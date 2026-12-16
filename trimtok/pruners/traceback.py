"""Stack-trace pruning: drop framework frames and repetition from Python/JS traces.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

from ..signals import _FAST


def prune_python_traceback(lines: list[str]) -> list[str]:
    """Parse and prune Python traceback blocks within a line list.

    Rust-only (Phase 1d): the body lives in ``trimtok_fast``. There is no
    Python fallback — build the extension with ``python scripts/build_fast.py``.
    """
    return _FAST.prune_python_traceback(lines)


def prune_js_traceback(lines: list[str]) -> list[str]:
    """Parse and prune Node/JS traceback lines.

    Rust-only (Phase 1d): the body lives in ``trimtok_fast``. There is no
    Python fallback — build the extension with ``python scripts/build_fast.py``.
    """
    return _FAST.prune_js_traceback(lines)


def prune_traceback(text: str) -> str:
    """Entry point: inspect text and prune recognized framework frames.

    Rust-only (Phase 1d): the body lives in ``trimtok_fast``. There is no
    Python fallback — build the extension with ``python scripts/build_fast.py``.
    """
    return _FAST.prune_traceback(text)
