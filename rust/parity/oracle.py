"""Freeze current behavior as golden vectors.

Run this only when a behavior change is intended, then review the diff. Every
other change must keep `check.py` green.

    python rust/parity/oracle.py
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sys
from pathlib import Path

from harness import ROOT, run_all

GOLDEN = Path(__file__).resolve().parent / "golden"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def current_rev() -> str:
    """HEAD sha read from .git directly -- spawning git is blocked on this host."""
    git_dir = ROOT / ".git"
    if git_dir.is_file():
        git_dir = Path(git_dir.read_text(encoding="utf-8").split("gitdir:", 1)[1].strip())
    head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    if not head.startswith("ref: "):
        return head
    ref = head[5:].strip()
    ref_file = git_dir / ref
    if ref_file.exists():
        return ref_file.read_text(encoding="utf-8").strip()
    packed = git_dir / "packed-refs"
    if packed.exists():
        for line in packed.read_text(encoding="utf-8").splitlines():
            if line.endswith(" " + ref):
                return line.split(" ", 1)[0]
    return ref


def main() -> int:
    GOLDEN.mkdir(exist_ok=True)
    results = run_all()
    manifest: dict = {"meta": {}, "payloads": {}}

    for pid, (out, stats) in sorted(results.items()):
        raw = out.encode("utf-8")
        with gzip.GzipFile(GOLDEN / f"{pid}.out.gz", "wb", mtime=0) as fh:
            fh.write(raw)
        stats_json = json.dumps(stats, ensure_ascii=False, sort_keys=True, indent=1)
        (GOLDEN / f"{pid}.stats.json").write_text(stats_json, encoding="utf-8", newline="\n")
        manifest["payloads"][pid] = {
            "chars": len(out),
            "lines": out.count("\n") + 1,
            "sha256_out": sha(raw),
            "sha256_stats": sha(stats_json.encode("utf-8")),
        }

    rev = current_rev()
    manifest["meta"] = {
        "rev": rev,
        "python": sys.version.split()[0],
        "deadline": None,
        "payloads": len(results),
    }
    (GOLDEN / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True),
        encoding="utf-8",
        newline="\n",
    )
    print(f"froze {len(results)} payloads at {rev[:7]} -> {GOLDEN}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
