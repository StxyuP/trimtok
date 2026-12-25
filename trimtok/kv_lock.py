"""KV-cache prompt stabilization backed by Rust `trimtok_core.kv_lock`."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib

from . import trimtok_fast as _FAST

APPENDIX_START = "<!-- kv-lock: dynamic context -->"
APPENDIX_END = "<!-- end kv-lock -->"
APPENDIX_SEP = "---"


@dataclass(frozen=True)
class DynamicFragment:
    """An extracted dynamic token from prompt text."""

    name: str
    original: str
    placeholder: str


def extract_dynamic(content: str) -> list[DynamicFragment]:
    """Extract dynamic tokens outside fenced code blocks via Rust `trimtok_fast`."""
    if not isinstance(content, str) or not content:
        return []
    return [
        DynamicFragment(name=name, original=orig, placeholder=ph)
        for name, orig, ph in _FAST.extract_dynamic(content)
    ]


def stabilize_prompt(content: str) -> str:
    """Stabilize prompt text for KV-cache alignment via Rust `trimtok_fast`."""
    if not isinstance(content, str) or not content:
        return content
    return _FAST.stabilize_prompt(content)


def get_prefix_hash(content: str) -> str:
    """Compute SHA-256 hash of the stable prefix before the dynamic appendix."""
    if not isinstance(content, str):
        return ""
    stabilized = stabilize_prompt(content)
    sep_marker = f"\n{APPENDIX_SEP}\n{APPENDIX_START}"
    idx = stabilized.find(sep_marker)
    prefix = stabilized[:idx] if idx != -1 else stabilized
    return hashlib.sha256(prefix.encode("utf-8", "replace")).hexdigest()
