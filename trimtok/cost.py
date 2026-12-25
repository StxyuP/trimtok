"""Net cost: what trimtok saved minus what it charged.

Everything in NET_TOKENS is a token number, so the arithmetic is honest:
  + saved chars / cpt                     (fresh input never sent)
  - schema chars * sessions / cpt         (fixed overhead, once per session)
  - retrieved chars / cpt                 (the model pulling an original back)

Storage and CPU are not tokens; they are reported as cost lines, never subtracted.
"""
from __future__ import annotations

import json
import sqlite3
from functools import lru_cache
from pathlib import Path

CPT = 4.0
DEFAULT_SCHEMA_CHARS = 2_150


def _rows(path: Path) -> list[dict]:
    out: list[dict] = []
    for f in (path.with_name(path.name + ".1"), path):
        if not f.is_file():
            continue
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    return out


@lru_cache(maxsize=1)
def _overhead_chars() -> int:
    """Chars Hermes ships per session: the two registered tool schemas."""
    try:
        from . import RETRIEVE_SCHEMA, EXEC_SCHEMA
        return len(json.dumps([RETRIEVE_SCHEMA, EXEC_SCHEMA], ensure_ascii=False))
    except Exception:
        return DEFAULT_SCHEMA_CHARS


def _sessions_active(db: Path | None, rows: list[dict]) -> int | None:
    """Sessions whose window overlaps any usage row; None when there is no state.db."""
    if db is None or not db.is_file():
        return None
    ts = [float(r.get("ts") or 0) for r in rows if r.get("ts")]
    if not ts:
        return 0
    lo, hi = min(ts) - 300, max(ts) + 300
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            wins = con.execute(
                "select min(first_seen), max(last_seen) from session_model_usage group by session_id"
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return None
    return sum(1 for a, b in wins if a and b and a <= hi and b >= lo)


def _ccr_bytes() -> int:
    try:
        from . import ccr
        db = Path(ccr.default_dir()) / "trimtok_ccr_v2.sqlite3"
        return db.stat().st_size if db.is_file() else 0
    except Exception:
        return 0


def _capacity_multiplier(reduction: float, tool_share: float) -> float:
    """Compute context-runway multiplier 1 / (1 - w * s) for tool share w and net saving s."""
    eff = max(-0.5, min(0.95, tool_share * reduction))
    return 1.0 / (1.0 - eff)


def net_report(usage_path: str | Path, db_path: str | Path | None = None,
               cpt: float = CPT, days: int = 0) -> dict:
    """Compute honest net token savings and estimated capacity multiplier across all surfaces."""
    rows = _rows(Path(usage_path))
    if days and rows:
        newest = max(float(r.get("ts") or 0) for r in rows)
        rows = [r for r in rows if float(r.get("ts") or 0) >= newest - days * 86400]

    # Exclude kind=="exec" from saved folds so ccr_exec does not double-count
    # payloads already folded by read-gate or inline_cap; charge its output instead.
    folds = [r for r in rows if r.get("gate") == "ok" and r.get("kind") != "exec"]
    saved_chars = sum(int(r.get("saved") or 0) for r in folds)
    ms = sum(float(r.get("ms") or 0) for r in folds)

    hermes_ret_chars = sum(
        int(r.get("chars") or 0)
        for r in rows
        if r.get("hook") == "retrieve_out" and r.get("kind") != "skeleton_followup"
    )
    hermes_ret_calls = sum(1 for r in rows if r.get("hook") == "retrieve")

    followup_rows = [
        r for r in rows
        if r.get("kind") == "skeleton_followup" or r.get("gate") == "followup"
    ]
    followup_chars = sum(int(r.get("after") or r.get("before") or 0) for r in followup_rows)
    followup_calls = len(followup_rows)

    override_rows = [r for r in rows if r.get("gate") == "override_repeat"]
    override_chars = sum(int(r.get("after") or r.get("before") or 0) for r in override_rows)
    override_calls = len(override_rows)

    exec_rows = [r for r in rows if r.get("kind") == "exec"]
    exec_out_chars = sum(int(r.get("after") or 0) for r in exec_rows)
    exec_calls = len(exec_rows)

    retrieved = hermes_ret_chars + followup_chars + override_chars + exec_out_chars
    retrieves = hermes_ret_calls + followup_calls + override_calls + exec_calls

    all_before_chars = sum(
        int(r.get("before") or 0)
        for r in rows
        if r.get("kind") != "exec" and r.get("gate") not in ("override_repeat", "followup")
    )

    overhead_chars = _overhead_chars()
    sessions = _sessions_active(Path(db_path) if db_path else None, rows)

    saved_tok = saved_chars / cpt
    retrieved_tok = retrieved / cpt
    overhead_tok = (overhead_chars * sessions / cpt) if sessions else 0.0
    net_tok = saved_tok - overhead_tok - retrieved_tok
    net_chars = net_tok * cpt

    reduction_ratio = (net_chars / all_before_chars) if all_before_chars > 0 else 0.0
    mult_low = _capacity_multiplier(reduction_ratio, 0.60) if all_before_chars > 0 else 1.0
    mult_high = _capacity_multiplier(reduction_ratio, 0.87) if all_before_chars > 0 else 1.0

    by_surface: dict[str, dict] = {}
    for r in rows:
        surf = str(r.get("surface") or "hermes")
        d = by_surface.setdefault(surf, {"events": 0, "all_before": 0, "saved": 0, "charged": 0})
        d["events"] += 1
        kind = r.get("kind")
        gate = r.get("gate")
        if kind != "exec" and gate not in ("override_repeat", "followup"):
            d["all_before"] += int(r.get("before") or 0)
        if gate == "ok" and kind != "exec":
            d["saved"] += int(r.get("saved") or 0)
        if r.get("hook") == "retrieve_out" and kind != "skeleton_followup":
            d["charged"] += int(r.get("chars") or 0)
        elif kind == "skeleton_followup" or gate in ("followup", "override_repeat"):
            d["charged"] += int(r.get("after") or r.get("before") or 0)
        elif kind == "exec":
            d["charged"] += int(r.get("after") or 0)
    for d in by_surface.values():
        d["net_chars"] = d["saved"] - d["charged"]
        d["net_pct"] = (100.0 * d["net_chars"] / d["all_before"]) if d["all_before"] > 0 else 0.0

    return {
        "events": len(rows), "folds": len(folds),
        "saved_chars": saved_chars, "saved_tok": saved_tok,
        "all_before_chars": all_before_chars,
        "overhead_chars_per_session": overhead_chars,
        "sessions_active": sessions,
        "overhead_tok": overhead_tok,
        "retrieves": retrieves, "retrieved_chars": retrieved, "retrieved_tok": retrieved_tok,
        "hermes_retrieves": hermes_ret_calls, "hermes_retrieved_chars": hermes_ret_chars,
        "followup_calls": followup_calls, "followup_chars": followup_chars,
        "override_calls": override_calls, "override_chars": override_chars,
        "exec_calls": exec_calls, "exec_out_chars": exec_out_chars,
        "net_tok": net_tok,
        "net_reduction_pct": reduction_ratio * 100.0,
        "multiplier_low": mult_low,
        "multiplier_high": mult_high,
        "by_surface": by_surface,
        "net_tok_per_active_session": (net_tok / sessions) if sessions else None,
        "cpu_seconds": ms / 1000.0,
        "ccr_bytes": _ccr_bytes(),
        "cpt": cpt,
    }


def render(r: dict) -> str:
    """Format net cost report, charge breakdown, surface split, and runway multiplier."""
    s = r["sessions_active"]
    charge_parts = []
    if r.get("hermes_retrieved_chars"):
        charge_parts.append(f"retrieve {r['hermes_retrieves']:,}/{r['hermes_retrieved_chars']:,}c")
    if r.get("followup_calls"):
        charge_parts.append(f"followup {r['followup_calls']:,}/{r['followup_chars']:,}c")
    if r.get("override_calls"):
        charge_parts.append(f"override {r['override_calls']:,}/{r['override_chars']:,}c")
    if r.get("exec_calls"):
        charge_parts.append(f"exec {r['exec_calls']:,}/{r['exec_out_chars']:,}c")
    ret_detail = (
        f"({', '.join(charge_parts)})"
        if charge_parts
        else f"({r['retrieves']:,} calls, chars not logged)"
    )

    out = [
        "trimtok cost — net savings after trimtok's own charges",
        f"events {r['events']:,}  folds {r['folds']:,}  cpt {r['cpt']:g}",
        "",
        "  IN NET (tokens)",
        f"    + saved            {r['saved_tok']:>14,.0f}",
        f"    - overhead         {r['overhead_tok']:>14,.0f}   "
        + (f"({r['overhead_chars_per_session']:,} chars x {s:,} sessions)" if s is not None
           else "(no state.db: not counted)"),
        f"    - retrieval        {r['retrieved_tok']:>14,.0f}   {ret_detail}",
        f"    = NET              {r['net_tok']:>14,.0f}",
    ]
    if s:
        out.append(f"      per active session {r['net_tok_per_active_session']:>10,.0f}")
    if r.get("all_before_chars"):
        out += [
            "",
            "  REAL HEADROOM (all_before incl. passthroughs, exec not double-counted)",
            f"    net reduction      {r['net_reduction_pct']:>13.1f}%   "
            f"({r['net_tok'] * r['cpt']:,.0f} / {r['all_before_chars']:,} chars)",
            f"    est. runway        {r['multiplier_low']:.2f}x - {r['multiplier_high']:.2f}x   "
            f"(at 60%-87% tool-output share)",
        ]
    by_surface = r.get("by_surface") or {}
    if by_surface:
        out += ["", "  BY SURFACE (net chars / all_before)"]
        for surf, d in sorted(by_surface.items()):
            out.append(
                f"    {surf:<14} {d['net_chars']:>12,} / {d['all_before']:>12,} "
                f"({d['net_pct']:>5.1f}%)  events={d['events']:,}"
            )
    out += [
        "",
        "  NOT IN NET (not tokens)",
        f"    CPU    {r['cpu_seconds']:>10,.1f} s total",
        f"    storage {r['ccr_bytes'] / 1048576:>10,.1f} MB CCR",
    ]
    return "\n".join(out)
