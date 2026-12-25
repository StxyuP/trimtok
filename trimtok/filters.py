"""Command-specific terminal output filters backed by Rust `trimtok_core.try_command_filter_impl`."""

from __future__ import annotations

from . import trimtok_fast as _FAST


def try_command_filter(command: str, output: str) -> str | None:
    """Try registered Rust command filters and return a summary string, or None."""
    if not command or not isinstance(output, str):
        return None
    return _FAST.try_command_filter(command, output)
