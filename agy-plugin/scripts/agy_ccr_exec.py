"""CCR Code-Mode runner with reusable `Blocks` recipes for Antigravity.

Wraps `trimtok.exec_lane.run` so agents can answer aggregate questions over
stored `#cN` payloads without loading raw logs or JSON back into context.
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from agy_common import log_agy_event  # noqa: E402

RECIPES: dict[str, str] = {
    "json-peek": (
        "import json, os\n"
        "p = os.environ['TRIMTOK_PAYLOAD']\n"
        "data = json.load(open(p, encoding='utf-8', errors='replace'))\n"
        "if isinstance(data, dict):\n"
        "    print('dict keys:', len(data))\n"
        "    for k in list(data.keys())[:25]:\n"
        "        v = data[k]\n"
        "        desc = f'list[{len(v)}]' if isinstance(v, list) else (f'dict[{len(v)}]' if isinstance(v, dict) else type(v).__name__)\n"
        "        print(f'  {k}: {desc}')\n"
        "elif isinstance(data, list):\n"
        "    print('list len:', len(data))\n"
        "    if data:\n"
        "        x = data[0]\n"
        "        if isinstance(x, dict):\n"
        "            print('  sample[0] keys:', list(x.keys())[:25])\n"
        "        else:\n"
        "            print('  sample[0]:', repr(x)[:200])\n"
        "else:\n"
        "    print(type(data).__name__, repr(data)[:300])\n"
    ),
    "jsonl-stats": (
        "import collections, json, os\n"
        "p = os.environ['TRIMTOK_PAYLOAD']\n"
        "total = bad = 0\n"
        "keys = collections.Counter()\n"
        "types = collections.Counter()\n"
        "with open(p, encoding='utf-8', errors='replace') as fh:\n"
        "    for ln in fh:\n"
        "        s = ln.strip()\n"
        "        if not s: continue\n"
        "        total += 1\n"
        "        try:\n"
        "            obj = json.loads(s)\n"
        "        except Exception:\n"
        "            bad += 1; continue\n"
        "        if isinstance(obj, dict):\n"
        "            for k in obj: keys[k] += 1\n"
        "            if 'type' in obj: types[str(obj['type'])] += 1\n"
        "            elif 'level' in obj: types[str(obj['level'])] += 1\n"
        "print(f'rows={total} bad_json={bad}')\n"
        "if keys: print('top_keys:', dict(keys.most_common(12)))\n"
        "if types: print('top_types_or_levels:', dict(types.most_common(10)))\n"
    ),
    "first-error": (
        "import os, re\n"
        "p = os.environ['TRIMTOK_PAYLOAD']\n"
        "lines = open(p, encoding='utf-8', errors='replace').read().splitlines()\n"
        "rx = re.compile(r'(traceback \\(most recent|error\\[|^error:|fatal|exception:|failed |panic:|assertionerror)', re.I)\n"
        "hit = next((i for i, l in enumerate(lines) if rx.search(l)), None)\n"
        "if hit is None:\n"
        "    print(f'no error pattern found in {len(lines)} lines')\n"
        "else:\n"
        "    lo, hi = max(0, hit - 3), min(len(lines), hit + 25)\n"
        "    print(f'first_error at line {hit + 1}/{len(lines)}:')\n"
        "    for idx in range(lo, hi):\n"
        "        print(f'{idx + 1}: {lines[idx][:240]}')\n"
    ),
    "test-summary": (
        "import os, re\n"
        "p = os.environ['TRIMTOK_PAYLOAD']\n"
        "lines = open(p, encoding='utf-8', errors='replace').read().splitlines()\n"
        "fails = [l[:200] for l in lines if re.match(r'^\\s*(FAILED |ERROR |FAIL:|test .+ \\.\\.\\. FAILED|× |✕ )', l)]\n"
        "sums = [l[:200] for l in lines if re.search(r'(\\d+\\s+(passed|failed|error|skipped)|test result:|Tests:\\s+\\d+)', l, re.I)]\n"
        "print(f'total_lines={len(lines)} fail_lines={len(fails)}')\n"
        "for f in fails[:20]: print('  FAIL:', f)\n"
        "for s in sums[-6:]: print('  SUM:', s)\n"
    ),
}

RECIPE_NAMES = tuple(RECIPES.keys())


def run_ccr_exec(
    ref: Any,
    recipe: Any = None,
    code: Any = None,
    timeout: float = 10.0,
    max_out: int = 4000,
) -> tuple[str, bool]:
    """Execute a recipe or Python snippet against a stored CCR `#ref` via `exec_lane`."""
    if not isinstance(ref, str) or not ref.strip().startswith("#"):
        return "invalid input: 'ref' must be a non-empty CCR ref starting with '#' (e.g. '#c1')", True
    ref_clean = ref.strip()
    recipe_name = recipe.strip().lower() if isinstance(recipe, str) and recipe.strip() else ""
    custom_code = code if isinstance(code, str) and code.strip() else ""

    if recipe_name and custom_code:
        return "invalid input: pass either 'recipe' or 'code', not both", True
    if not recipe_name and not custom_code:
        return f"invalid input: provide 'recipe' ({', '.join(RECIPE_NAMES)}) or 'code'", True
    if recipe_name:
        if recipe_name not in RECIPES:
            return f"invalid input: unknown recipe {recipe_name!r}; expected one of {list(RECIPE_NAMES)}", True
        script = RECIPES[recipe_name]
    else:
        script = custom_code

    started = time.perf_counter()
    try:
        from trimtok import exec_lane

        res = exec_lane.run(ref_clean, script, timeout=timeout, max_out=max_out)
    except Exception as exc:
        return f"ccr_exec failed: {type(exc).__name__}: {exc}", True

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    out_text = str(res.get("output") or "")
    payload_bytes = int(res.get("payload_bytes") or 0)
    ok = bool(res.get("ok"))
    label = f"recipe={recipe_name}" if recipe_name else "custom"
    header = f"[tt:ccr_exec {ref_clean} {label} payload={payload_bytes}B exit={res.get('exit_code')} {elapsed_ms:.1f}ms]"
    rendered = f"{header}\n{out_text}" if out_text else header
    log_agy_event(
        cmd="ccr_exec",
        kind="exec",
        gate="ok" if ok and payload_bytes > len(rendered) else "passthrough_policy",
        before=payload_bytes,
        after=len(rendered),
        shape="exec",
        ms=elapsed_ms,
        hook="tool",
        reason=label,
    )
    return rendered, not ok
