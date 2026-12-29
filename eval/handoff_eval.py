"""3-probe evaluator (Recall / Artifact / Continuation) for `trimtok.handoff`.

Inspired by Factory AI's probe-based context-compression evaluation: measures
real local Antigravity transcripts (no synthetic fluff) without emitting raw
transcript contents or secrets.
"""

from __future__ import annotations

import pathlib
import re
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from trimtok.handoff import MAX_HANDOFF_BYTES, build_handoff  # noqa: E402

_SECRET_CHECK_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{20,})"
)
_FAKE_REF_RE = re.compile(r"#(comparison|cli|cbd5e1|faq|benchmarks)\b")
_BAD_PATH_RE = re.compile(r"(img\.sh|s://img|hooks\.js\b|plugin\.js\b)")


def evaluate_transcript(path: pathlib.Path, *, goal: str = "Continue verified work") -> dict[str, object]:
    """Score one real transcript across Recall, Artifact, Continuation, and Safety probes."""
    res = build_handoff(path, goal=goal, include_git=True)
    md = str(res["markdown"])
    active = md.split("## Active Files")[1].split("## ")[0] if "## Active Files" in md else ""
    refs_sec = md.split("## Live CCR Refs")[1].split("## ")[0] if "## Live CCR Refs" in md else ""

    recall_ok = (
        ("Verified Checks" in md or "Active Errors" in md or "Recent Non-Zero Exits" in md or res["liveRefs"] == [])
        and not _FAKE_REF_RE.search(refs_sec)
    )
    artifact_ok = (
        res["filesCount"] > 0
        and not _BAD_PATH_RE.search(active)
        and "file:///" not in md
    )
    continuation_ok = (
        f"## Next Goal\n- {goal}" in md
        and "Verify live files" in md
        and res["handoffBytes"] <= MAX_HANDOFF_BYTES
    )
    safety_ok = not _SECRET_CHECK_RE.search(md)
    score = sum([recall_ok, artifact_ok, continuation_ok, safety_ok])
    return {
        "id": path.parts[-4][:8],
        "rawBytes": res["rawBytes"],
        "handoffBytes": res["handoffBytes"],
        "savedPct": res["savedPct"],
        "ms": res["ms"],
        "passed": res["passedCount"],
        "errors": res["errorsCount"],
        "refs": len(res["liveRefs"]),
        "files": res["filesCount"],
        "carried": bool(res["carriedOver"]),
        "recall": recall_ok,
        "artifact": artifact_ok,
        "continuation": continuation_ok,
        "safety": safety_ok,
        "score": f"{score}/4",
    }


def main() -> int:
    """Evaluate up to 5 most recent local AGY transcripts."""
    sys.stdout.reconfigure(encoding="utf-8")
    brain = pathlib.Path.home() / ".gemini" / "antigravity" / "brain"
    txs = sorted(
        brain.glob("*/.system_generated/logs/transcript.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )[:5]
    if not txs:
        print("No local AGY transcripts found.")
        return 0
    all_ok = True
    for p in txs:
        r = evaluate_transcript(p)
        print(
            f"{r['id']} | {r['rawBytes']:>9,} -> {r['handoffBytes']:>4,} B (-{r['savedPct']:>4}%) "
            f"| {r['ms']:>5} ms | pass={r['passed']} err={r['errors']} ref={r['refs']} file={r['files']} "
            f"carry={int(bool(r['carried']))} | R={int(bool(r['recall']))} A={int(bool(r['artifact']))} "
            f"C={int(bool(r['continuation']))} S={int(bool(r['safety']))} ({r['score']})"
        )
        if r["score"] != "4/4":
            all_ok = False
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
