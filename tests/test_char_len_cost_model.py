"""Q4: the length contract counts code points (Python len), never UTF-8 bytes.

A Thai character is 3 bytes, so any byte-count gate flips the verdict at the
threshold. These cases pin the boundary: 10 chars (30 bytes) must NOT pass a
20-character gate, 20 chars (60 bytes) must.
"""

from __future__ import annotations

from trimtok.signals import _FAST

THAI = "ก"


def test_fold_templates_gate_counts_characters_not_bytes() -> None:
    ten = THAI * 10                      # 10 chars, 30 bytes
    assert len(ten) == 10 and len(ten.encode("utf-8")) == 30
    _out, hidden, groups = _FAST.fold_templates([(ten, False)] * 4, None)
    assert (hidden, groups) == (0, 0)

    twenty = THAI * 20                   # 20 chars, 60 bytes
    _out, hidden, groups = _FAST.fold_templates([(twenty, False)] * 4, None)
    assert (hidden, groups) == (3, 1)


def test_fold_repeats_short_line_gate_counts_characters() -> None:
    line = THAI * 70                     # 70 chars, 210 bytes: still a "short" line
    assert len(line) == 70 and len(line.encode("utf-8")) == 210
    _out, hidden = _FAST.fold_repeats([(line, False)] * 4, None)
    assert hidden == 3


def test_fault_sig_length_gate_counts_characters() -> None:
    short = THAI * 10 + " error"         # 16 chars -> below the 20-char gate
    long = THAI * 20 + " error"          # 26 chars -> passes
    sig_short, sig_long = _FAST.fault_sig_batch([short, long])
    assert sig_short == ""
    assert len(sig_long) >= 20
