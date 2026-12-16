"""Parity gate: the current implementation must reproduce the frozen goldens.

    python rust/parity/check.py

Exit 0 only when every payload's compressed output and stats are byte-identical
to `golden/`. A port that changes one byte fails here, before it can reach the
CCR vault or a real session.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sys
from pathlib import Path

from harness import run_all

GOLDEN = Path(__file__).resolve().parent / "golden"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_golden_files(expected: dict) -> list[str]:
    """The stored vectors must match the manifest they were frozen with.

    Without this, a hand-edited or stale .out.gz would pass the gate unnoticed
    and mislead the next person debugging a mismatch.
    """
    problems: list[str] = []
    for pid, exp in sorted(expected.items()):
        out_path = GOLDEN / f"{pid}.out.gz"
        stats_path = GOLDEN / f"{pid}.stats.json"
        if not out_path.exists() or not stats_path.exists():
            problems.append(f"{pid}: golden file missing")
            continue
        if sha(gzip.decompress(out_path.read_bytes())) != exp["sha256_out"]:
            problems.append(f"{pid}: golden .out.gz does not match manifest")
        # Normalize line endings: core.autocrlf=true hands out CRLF on checkout,
        # and a hash over raw bytes would call that drift.
        stats_raw = stats_path.read_bytes().replace(b"\r\n", b"\n")
        if sha(stats_raw) != exp["sha256_stats"]:
            problems.append(f"{pid}: golden .stats.json does not match manifest")
    return problems


def main() -> int:
    manifest_path = GOLDEN / "manifest.json"
    if not manifest_path.exists():
        print("no golden manifest -- run: python rust/parity/oracle.py")
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected = manifest["payloads"]
    results = run_all()

    identical = 0
    failures: list[str] = verify_golden_files(expected)
    for pid in sorted(set(expected) | set(results)):
        if pid not in expected:
            failures.append(f"{pid}: new payload, no golden")
            continue
        if pid not in results:
            failures.append(f"{pid}: golden exists, payload missing from corpus")
            continue
        out, stats = results[pid]
        raw = out.encode("utf-8")
        stats_json = json.dumps(stats, ensure_ascii=False, sort_keys=True, indent=1)
        exp = expected[pid]
        problems = []
        if sha(raw) != exp["sha256_out"]:
            problems.append(f"output differs ({len(out)} chars vs golden {exp['chars']})")
        if sha(stats_json.encode("utf-8")) != exp["sha256_stats"]:
            problems.append("stats differ")
        if problems:
            failures.append(f"{pid}: " + "; ".join(problems))
        else:
            identical += 1

    total = len(set(expected) | set(results))
    print(f"{identical}/{total} identical")
    for f in failures:
        print(f"  MISMATCH {f}")
    if failures:
        print(f"\ngate FAILED -- {len(failures)} payload(s) drifted from golden {manifest['meta']['rev'][:7]}")
        return 1
    print(f"gate PASSED -- byte-identical to golden {manifest['meta']['rev'][:7]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
