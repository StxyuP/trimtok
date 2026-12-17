"""Stack-trace pruning for Python and JavaScript traces.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

from ..signals import _FAST


def prune_python_traceback(lines: list[str]) -> list[str]:
    """Prune framework frames from Python traceback lines."""
    return _FAST.prune_python_traceback(lines)


def prune_js_traceback(lines: list[str]) -> list[str]:
    """Prune framework frames from JavaScript stack lines."""
    return _FAST.prune_js_traceback(lines)


def prune_traceback(text: str) -> str:
    """Prune recognized framework frames from Python or JavaScript trace text."""
    return _FAST.prune_traceback(text)
