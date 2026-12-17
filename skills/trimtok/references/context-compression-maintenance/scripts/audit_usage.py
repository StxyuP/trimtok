#!/usr/bin/env python3
"""Honest audit of trimtok telemetry (usage.jsonl + rotated .1).

Reduction is computed from the per-event `saved` field ONLY. `before`/`saved` are
CHARACTERS (`len()` of the payload in trimtok/__init__.py), never tokens. The tempting
`1 - sum(after)/sum(before)` counts every passthrough row's missing `after` as
100% saved and overclaims ~3.5x. This script prints both side by side so the
divergence is visible, and self-checks that `saved == before - after`.

Usage:
    python audit_usage.py [--home DIR] [--source PKG_DIR] [--exclude GATE ...]

--source   package dir: flags gate/kind values that appear in the telemetry but
           NOT as literals in the source (test-mocked values = polluted rows).
--exclude  drop a known test-only gate from every aggregate.

Stdlib only. Exit code 1 if the log is unreadable or the metric self-check
fails badly (>1% of ok-gate rows disagree). The per-version cohort table is
always printed: an all-versions aggregate overstates the current build, because
buckets fixed mid-history keep their old rows.
"""
import collections
import json
import os
import re
import statistics
import sys

HOOKS = ("tool", "terminal")

def pct(num, den):
    return 100.0 * num / den if den else 0.0

def load(home):
    rows = []
    for name in ("usage.jsonl.1", "usage.jsonl"):
        path = os.path.join(home, name)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    return rows

def source_literals(pkg_dir):
    found = set()
    for root, _dirs, files in os.walk(pkg_dir):
        if "__pycache__" in root or "egg-info" in root:
            continue
        for name in files:
            if not name.endswith(".py"):
                continue
            with open(os.path.join(root, name), encoding="utf-8", errors="replace") as fh:
                for lit in re.findall(r'["\']([a-z0-9_]{3,40})["\']', fh.read()):
                    found.add(lit)
    return found

def cohort(rows):
    """Honest %% inside each version, plus that version's biggest zero-saving buckets.

    The all-versions aggregate hides which fixes are already shipped: three of the
    top four zero-saving buckets were fixed mid-history and still dominate the
    total. Never quote one number across versions.
    """
    versions = {r.get("version") for r in rows}
    key = lambda v: [int(x) for x in re.findall(r"\d+", str(v))] or [0]
    print("\n== per-version cohort (honest % within each version) ==")
    for ver in sorted(versions, key=key):
        sel = [r for r in rows if r.get("version") == ver]
        before = sum(r.get("before", 0) for r in sel)
        saved = sum(r.get("saved", 0) for r in sel)
        print("  %-8s n=%5d before=%9d saved=%8d %6.1f%%"
              % (ver, len(sel), before, saved, pct(saved, before)))
        zero = collections.defaultdict(int)
        for row in sel:
            if not row.get("saved"):
                zero[(row.get("gate"), row.get("reason"))] += row.get("before", 0) or 0
        for (gate, reason), chars in sorted(zero.items(), key=lambda kv: -kv[1])[:3]:
            print("      zero: %-22s %-18s %8d chars %5.1f%% of version"
                  % (gate, reason, chars, pct(chars, before)))

def table(title, rows, key, comp_total):
    buckets = collections.defaultdict(lambda: [0, 0, 0])
    for row in rows:
        slot = buckets[row.get(key)]
        slot[0] += 1
        slot[1] += row.get("before", 0)
        slot[2] += row.get("saved", 0)
    print("\n== %s (n, before_chars, saved_chars, save%%, share_of_all_chars) ==" % title)
    for name, (count, before, saved) in sorted(buckets.items(), key=lambda kv: -kv[1][1]):
        print("  %-24s n=%5d before=%9d saved=%8d %6.1f%%  %5.1f%%"
              % (name, count, before, saved, pct(saved, before), pct(before, comp_total)))

def main(argv):
    home = os.environ.get("TRIMTOK_HOME") or os.path.expanduser("~/.trimtok")
    pkg_dir = None
    exclude = set()
    args = list(argv)
    while args:
        flag = args.pop(0)
        if flag == "--home" and args:
            home = args.pop(0)
        elif flag == "--source" and args:
            pkg_dir = args.pop(0)
        elif flag == "--exclude" and args:
            exclude.add(args.pop(0))
        else:
            print(__doc__)
            return 1

    rows = load(home)
    if not rows:
        print("no telemetry under %s" % home)
        return 1
    comp = [r for r in rows if r.get("hook") in HOOKS and r.get("gate") not in exclude]
    if not comp:
        print("no compress events (after exclusions) under %s" % home)
        return 1

    total_before = sum(r.get("before", 0) for r in comp)
    total_saved = sum(r.get("saved", 0) for r in comp)
    total_after = sum(r.get("after", 0) for r in comp)
    print("telemetry: %s" % home)
    print("events=%d  compress=%d  (excluded gates: %s)"
          % (len(rows), len(comp), sorted(exclude) or "none"))
    print("REAL   saved/before      = %6.2f%%   <- the only honest number" % pct(total_saved, total_before))
    print("BUGGY  1 - after/before  = %6.2f%%   <- overclaims; passthrough rows have after=0"
          % pct(total_before - total_after, total_before))
    for hook in HOOKS:
        sel = [r for r in comp if r.get("hook") == hook]
        if not sel:
            continue
        before = sum(r.get("before", 0) for r in sel)
        saved = sum(r.get("saved", 0) for r in sel)
        after = sum(r.get("after", 0) for r in sel)
        print("  %-9s n=%5d before=%9d  REAL %6.2f%%  buggy %6.2f%%"
              % (hook, len(sel), before, pct(saved, before), pct(before - after, before)))

    # metric self-check: the two fields must agree on rows that were rewritten
    bad = 0
    checked = 0
    for row in comp:
        if row.get("gate") != "ok" or "after" not in row or "saved" not in row:
            continue
        checked += 1
        drift = abs(row.get("before", 0) - row.get("after", 0) - row.get("saved", 0))
        if drift > max(5, 0.02 * max(1, row.get("before", 0))):
            bad += 1
    if checked:
        print("\nself-check: %d/%d ok-gate rows disagree on saved vs before-after (%.1f%%)"
              % (bad, checked, pct(bad, checked)))

    table("gate", comp, "gate", total_before)
    table("shape", comp, "shape", total_before)
    table("version", comp, "version", total_before)
    table("hook/tool", [r for r in comp if r.get("tool")], "tool", total_before)
    cohort(comp)

    ok = sorted(r.get("before", 0) for r in comp if r.get("gate") == "ok")
    if ok:
        print("\n== size of compressed payloads (chars) ==")
        print("  n=%d p50=%d p90=%d p99=%d max=%d"
              % (len(ok), ok[len(ok) // 2], ok[int(len(ok) * 0.9)],
                 ok[int(len(ok) * 0.99)], ok[-1]))

    mech = collections.Counter()
    for row in comp:
        for key in ("minify", "fold", "intra", "skeleton"):
            if row.get(key):
                mech[key] += row[key]
    if mech:
        print("\n== mechanism chars (%d reported of %d saved) ==" % (sum(mech.values()), total_saved))
        for key, value in mech.most_common():
            print("  %-9s %8d" % (key, value))

    ret = [r for r in rows if r.get("hook") == "retrieve"]
    if ret:
        per_ref = collections.defaultdict(list)
        for row in ret:
            per_ref[row.get("hash")].append(row.get("ts", 0))
        print("\n== retrieve: rows=%d distinct_refs=%d (rows/ref=%.1f) =="
              % (len(ret), len(per_ref), len(ret) / max(1, len(per_ref))))
        for ref, stamps in sorted(per_ref.items(), key=lambda kv: -len(kv[1]))[:5]:
            stamps.sort()
            gaps = [b - a for a, b in zip(stamps, stamps[1:])]
            print("  %-14s n=%5d median_gap=%.1fs" % (ref, len(stamps), statistics.median(gaps) if gaps else 0))
        if len(per_ref) < 20:
            print("  NOTE: few distinct refs -> suspect a test loop, not agent usage")

    if pkg_dir:
        literals = source_literals(pkg_dir)
        gates = {str(r.get("gate")) for r in comp}
        suspect = sorted(g for g in gates if g not in literals)
        print("\n== gates not present as literals in %s (test pollution?) ==" % pkg_dir)
        print("  %s" % (", ".join(suspect) or "none"))
        for gate in suspect:
            sel = [r for r in comp if str(r.get("gate")) == gate]
            print("  %-24s n=%4d before=%9d"
                  % (gate, len(sel), sum(r.get("before", 0) for r in sel)))

    return 0 if not checked or bad <= max(1, 0.01 * checked) else 1

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
