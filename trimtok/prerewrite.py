"""Pre-execution command rewriting backed by Rust `trimtok_core.rewrite_argv_impl`."""

from __future__ import annotations

import os
import shlex

from . import trimtok_fast as _FAST


def rewrite_argv(argv: list[str]) -> list[str]:
    """Append noise-reducing flags to an argv list via Rust `trimtok_fast.rewrite_argv`."""
    return list(_FAST.rewrite_argv(list(argv)))


def rewrite_command(cmd: str) -> str:
    """Rewrite a single shell command string via `rewrite_argv`, skipping Windows backslash paths."""
    raw = cmd.strip()
    if not raw:
        return cmd
    if os.name == "nt" and "\\" in raw:
        return cmd
    try:
        parts = shlex.split(raw)
    except Exception:
        return cmd
    if not parts:
        return cmd
    out = rewrite_argv(parts)
    return cmd if out == parts else shlex.join(out)
