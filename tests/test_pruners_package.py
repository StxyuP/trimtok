"""Contract tests for the trimtok.pruners package.

The package was split out of a single 1,017-line module. These tests lock the
properties the split depends on: one owner per public pruner, no sibling
imports, no module that trips the stub-corruption guard, and the fast path in
test_runner provably equal to the regex it replaces.
"""

from __future__ import annotations

import ast
import random
import re
from pathlib import Path

from trimtok import guard, pruners
from trimtok.pruners.test_runner import prune_test_runner

PKG = Path(pruners.__file__).parent
_TEST_SUMMARY_RE = re.compile(
    r"(?:^Ran \d+ tests? in |\b\d+ passed\b|^FAILED\b|^FAIL:|^ERROR:)", re.M
)
MODULES = ("diff", "traceback", "search", "skeleton", "fold", "listing", "test_runner")
PUBLIC = (
    "fold_sections",
    "fold_text_structure",
    "group_directory_siblings",
    "group_search_hits",
    "looks_search_shaped",
    "prune_js_traceback",
    "prune_python_traceback",
    "prune_test_runner",
    "prune_traceback",
    "prune_unified_diff",
    "skeletonize_code",
    "smart_skeletonize_code",
)


def _tree(mod: str) -> ast.Module:
    return ast.parse((PKG / f"{mod}.py").read_text(encoding="utf-8"))


def test_facade_exports_every_public_pruner() -> None:
    assert set(pruners.__all__) == set(PUBLIC)
    for name in PUBLIC:
        assert callable(getattr(pruners, name)), name


def test_each_public_pruner_has_exactly_one_owner() -> None:
    owners: dict[str, list[str]] = {}
    for mod in MODULES:
        for node in _tree(mod).body:
            if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
                owners.setdefault(node.name, []).append(mod)
    duplicated = {name: mods for name, mods in owners.items() if len(mods) > 1}
    assert duplicated == {}, f"defined in more than one module: {duplicated}"
    assert set(PUBLIC) <= set(owners), f"missing from submodules: {set(PUBLIC) - set(owners)}"


def test_modules_do_not_import_each_other() -> None:
    """One concern per module: a submodule may reach trimtok.signals, never a sibling."""
    siblings = set(MODULES)
    for mod in MODULES:
        for node in ast.walk(_tree(mod)):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module not in siblings, f"{mod}.py imports sibling {node.module}"
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name not in siblings, f"{mod}.py imports sibling {alias.name}"


def test_no_module_trips_the_stub_guard() -> None:
    for mod in (*MODULES, "__init__"):
        text = (PKG / f"{mod}.py").read_text(encoding="utf-8")
        assert guard.find_stub_markers(text) == [], f"{mod}.py reads as stub-corrupted"


def test_stub_emitting_modules_declare_the_escape_hatch() -> None:
    for mod in MODULES:
        text = (PKG / f"{mod}.py").read_text(encoding="utf-8")
        if "[..." in text or "[tt:" in text:
            assert "trimtok-guard:emit" in text[:600], (
                f"{mod}.py builds stub templates but does not declare trimtok-guard:emit"
            )


def test_prune_test_runner_summary_gate_matches_spec_regex() -> None:
    """Check the Rust pruning gate against the regex specification."""
    explicit = [
        "3 passed",
        "a3 passed",
        "3 passedx",
        "3 passed_",
        "1 2 passed",
        "٣ passed",
        "x٣ passed",
        "0 passed",
        "  5 passed  ",
        "12 passed\n",
        "\nFAILED",
        " FAILED",
        "XFAILED",
        "FAIL:",
        " ERROR:",
        "ERRORS:",
        "\nRan 4 tests in 2s",
        "Ran 4 tests in 2s",
        "Ran 4 test in 2s",
        "Ran  tests in ",
        "Ranx 3 tests in 1s",
        "",
    ]
    passes = "\n".join(f"tests/test_x.py::test_{i} PASSED" for i in range(8))
    for text in explicit:
        payload = f"{passes}\n{text}"
        expected = 8 if _TEST_SUMMARY_RE.search(text) else 0
        assert prune_test_runner(payload)[1] == expected, repr(text)

    fragments = explicit + [
        "Ran 12 tests in 0.31s",
        "passed",
        "1passed",
        "apassed",
        "FAIL: tests/test_x.py::test_y",
        "PASSED",
        "\n",
        " ",
        "a",
        "_",
        "9",
        "tests",
        "in ",
        "ok",
    ]
    rng = random.Random(20261216)
    for _ in range(20_000):
        text = "".join(rng.choice(fragments) for _ in range(rng.randint(1, 6)))
        payload = f"{passes}\n{text}"
        expected = 8 if _TEST_SUMMARY_RE.search(text) else 0
        assert prune_test_runner(payload)[1] == expected, repr(text)
