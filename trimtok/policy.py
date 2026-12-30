"""Content policy backed by Rust `trimtok_core.policy`."""

from __future__ import annotations

from dataclasses import dataclass

from .signals import _FAST

_EDIT_TOOLS = frozenset({
    "patch",
    "edit_file",
    "write_file",
    "replace_in_file",
    "apply_patch",
    "skill_manage",
    "multi_edit",
    "create_file",
    "str_replace_editor",
    "write_to_file",
    "replace_file_content",
})

_CONTENT_TOOLS = frozenset({
    "trimtok_retrieve",
    "trimtok_exec",
    "skill_view",
    "skills_list",
    "brain_read",
    "session_search",
    "todo_list",
})


@dataclass(frozen=True)
class Policy:
    """Verbatim-vs-compress decision for a single payload."""

    verbatim: bool
    reason: str = ""
    level: str = "normal"
    toon_ok: bool = True

    @property
    def compress(self) -> bool:
        """True when the payload may be compressed."""
        return not self.verbatim and self.level != "off"


def looks_secret(text: str, head_chars: int = 4096) -> str:
    """Return the matching secret shape name via Rust `trimtok_fast` (full linear scan), or '' when clean."""
    if not isinstance(text, str) or not text:
        return ""
    return _FAST.looks_secret(text, head_chars)


def classify(
    text: str,
    *,
    tool: str = "",
    path: str = "",
    pressure: float = 0.0,
    toon_ok: bool = True,
    allow_secret_scan: bool = True,
) -> Policy:
    """Decide verbatim-vs-compress and level via Rust `trimtok_fast.classify_policy`."""
    if not isinstance(text, str):
        return Policy(verbatim=True, reason="non_str", level="off")
    try:
        p = float(pressure)
    except Exception:
        p = 0.0
    verbatim, reason, level, tok = _FAST.classify_policy(
        text, tool or "", path or "", p, bool(toon_ok), bool(allow_secret_scan)
    )
    return Policy(verbatim=verbatim, reason=reason, level=level, toon_ok=tok)


def level_for_pressure(pressure: float) -> str:
    """Map context pressure fraction (0..1) to a compression level via Rust."""
    try:
        p = float(pressure)
    except Exception:
        return "normal"
    return _FAST.level_for_pressure(p)


def budget_for(level: str, default: int) -> int:
    """Scale default budget by the compression level multiplier via Rust."""
    return int(_FAST.budget_for(level, int(default)))


def fold_min_lines(level: str) -> int:
    """Return minimum line count before folding for a compression level via Rust."""
    return int(_FAST.fold_min_lines(level))


def model_family_of(model_name: str) -> str:
    """Return deterministic model family key via Rust `trimtok_fast.model_family_of`."""
    return _FAST.model_family_of(model_name or "")


def toon_allowed_for(family: str, mode: str = "auto") -> bool:
    """Return whether TOON encoding is enabled for a model family via Rust."""
    return bool(_FAST.toon_allowed_for(family or "", mode))
