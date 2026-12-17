"""trimtok keeps its data in exactly one directory: ~/.trimtok."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from trimtok import ccr


def test_default_dir_is_home_dot_trimtok(monkeypatch) -> None:
    monkeypatch.setenv("TRIMTOK_DATA_DIR", str(Path(os.getcwd()) / "elsewhere"))
    assert ccr.default_dir() == Path.home() / ".trimtok"


def test_default_dir_follows_home(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert ccr.default_dir() == tmp_path / ".trimtok"


def test_agy_hook_uses_the_same_dir() -> None:
    scripts = Path(__file__).resolve().parents[1] / "agy-plugin" / "scripts"
    sys.path.insert(0, str(scripts))
    try:
        import agy_common
    finally:
        sys.path.remove(str(scripts))
    assert agy_common.resolve_ccr_dir() == Path.home() / ".trimtok"
