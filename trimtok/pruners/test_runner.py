"""Test-runner pruning: fold consecutive passing test lines into one stub.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

import re

try:
    from ..signals import is_important
except ImportError:  # direct module execution outside the package
    from signals import is_important

_PASS_TEST_RE = re.compile(
    r"^(?:[^\n]+\([^)\n]+\)\s+\.\.\.\s+ok|[^\n]+::[^\s]+\s+PASSED(?:\s+\[\s*\d+%\])?)\s*$"
)
_TEST_SUMMARY_RE = re.compile(
    r"(?:^Ran \d+ tests? in |\b\d+ passed\b|^FAILED\b|^FAIL:|^ERROR:)", re.M
)
# Subset prefilter: every regex branch needs at least one of these literals, so
# absence proves no match (regex is case-sensitive).
_TEST_SUMMARY_HINTS = ("Ran ", "passed", "FAILED", "FAIL:", "ERROR:")
# The full-string sweep costs ~44ms on a 436KB log holding ten hint literals, so
# each branch is confirmed at its own literal occurrences instead; _has_test_summary
# answers exactly what _TEST_SUMMARY_RE.search answers.
_SUMMARY_LINE_PROBES = (
    ("Ran ", re.compile(r"^Ran \d+ tests? in ", re.M)),
    ("FAILED", re.compile(r"^FAILED\b", re.M)),
    ("FAIL:", re.compile(r"^FAIL:", re.M)),
    ("ERROR:", re.compile(r"^ERROR:", re.M)),
)
_PASSED_LITERAL = "passed"
_DIGIT_RE = re.compile(r"\d")
_WORD_RE = re.compile(r"\w")


def _passed_summary_at(text: str, i: int) -> bool:
    """True when ``\\b\\d+ passed\\b`` matches with its literal starting at index i."""
    j = i - 1  # the single space the pattern requires before the literal
    if j < 0 or text[j] != " ":
        return False
    j -= 1
    digits = 0
    while j >= 0 and _DIGIT_RE.match(text, j):
        j -= 1
        digits += 1
    if digits == 0 or (j >= 0 and _WORD_RE.match(text, j)):  # \b before the digit run
        return False
    k = i + len(_PASSED_LITERAL)
    return k >= len(text) or not _WORD_RE.match(text, k)  # \b after the literal


def _has_test_summary(text: str) -> bool:
    """True when _TEST_SUMMARY_RE matches text, probing hint occurrences only."""
    for literal, probe in _SUMMARY_LINE_PROBES:
        i = text.find(literal)
        while i != -1:
            if probe.match(text, i):
                return True
            i = text.find(literal, i + 1)
    i = text.find(_PASSED_LITERAL)
    while i != -1:
        if _passed_summary_at(text, i):
            return True
        i = text.find(_PASSED_LITERAL, i + len(_PASSED_LITERAL))
    return False


def prune_test_runner(text: str) -> tuple[str, int]:
    """Collapse verbose passing test lines while preserving all failures and summaries."""
    try:
        if not text or not any(h in text for h in _TEST_SUMMARY_HINTS):
            return text, 0
        if not _has_test_summary(text):
            return text, 0
        lines = text.split("\n")
        pass_idxs = [
            i for i, ln in enumerate(lines)
            if _PASS_TEST_RE.match(ln.rstrip("\r")) and not is_important(ln)
        ]
        if len(pass_idxs) < 8:
            return text, 0
        pass_set = set(pass_idxs)
        out: list[str] = []
        i = 0
        n = len(lines)
        while i < n:
            if i not in pass_set:
                out.append(lines[i])
                i += 1
                continue
            j = i
            while j < n and j in pass_set:
                j += 1
            out.append(f"[tt:tests {j - i} passed folded]")
            i = j
        res = "\n".join(out)
        if len(res) >= len(text):
            return text, 0
        return res, len(pass_idxs)
    except Exception:
        return text, 0
