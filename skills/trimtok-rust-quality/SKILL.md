---
name: trimtok-rust-quality
description: Quality-phase work on the Trimtok Rust port
---

Use when doing quality-phase work on the Trimtok Rust port: measuring before/after, retiring dead adapter surface, lazy package root, loop-guard fixes, with hard verification gates.

## Always-on rules

- Measure before and after every change. Report real token/char/time numbers from gain/eval/doctor, rust/parity/check.py, rust/hook-parity/check.py, and pytest never estimates or feelings. If a change does not improve the measured number, do not land it.
- Rebuild the .pyd after every Rust change. Run scripts/build_fast.py and confirm output at trimtok/trimtok_fast.cp314-win_amd64.pyd before running Python tests.
- Run `cargo fmt --all` then `cargo clippy --fix --workspace --all-targets --allow-dirty --allow-no-vcs` before every commit; re-run every gate after — style-only changes still require a full rebuild and all gates pass.
- Rebuild both `trimtok_fast` .pyd AND `trimtok-hook` exe after any Rust change; run rust/hook-parity/check.py too.
- Leave intentionally-unfixed clippy warnings (`type_complexity`, identical blocks, loop-index) when logic is parity-frozen — do not force style edits that risk behavior.
- Clean scratch dirs and ignored junk under workspace root before commit; never delete root `__init__.py` (Hermes plugin entry point) — dead-module scan first.
- MSYS terminal runs bash: export `TMPDIR/TEMP/TMP` to the scratch dir before `.venv/Scripts/python.exe` scripts.
- Gate after every change: cargo build must pass, rust/parity/check.py must say gate PASSED, rust/hook-parity/check.py must pass, and pytest -q must be green.
- Restart Hermes after touching trimtok Python or Rust code. The running Hermes process caches the old trimtok module; loop-guard, fingerprint, and lazy-init fixes do not take effect until Hermes restarts.
- Never touch ~/.gemini/config/plugins/trimtok. That is a deployed copy for AGY, not the development source. The dev repo is Workspace/trimtok; the runtime data dir is ~/.trimtok.
- If it does not work, do not force it. Roll back, reconsider the concept, or cut it. Do not land a change that fails its verification gate.
- Archive-before-delete. Before removing old telemetry/jsonl history, archive it to .hark/backups/ first.

## Verification commands

- cd C:/Users/gugmn/Workspace/trimtok && .venv/Scripts/python.exe -m pytest -q
- .venv/Scripts/python.exe rust/parity/check.py
- .venv/Scripts/python.exe rust/hook-parity/check.py
- .venv/Scripts/python.exe scripts/build_fast.py
- cd C:/Users/gugmn/Workspace/trimtok/rust && cargo fmt --all -- --check   -> expect 0 diffs
- cd C:/Users/gugmn/Workspace/trimtok/rust && cargo clippy --workspace --all-targets   -> review remaining style warnings only
- .venv/Scripts/python.exe scripts/build_hook.py   -> confirm agy-plugin/bin/trimtok-hook.exe rebuilt

## Verify a restart took effect

- `python -c "import sys, trimtok; print(sorted(m for m in sys.modules if m.startswith('trimtok.')))"` must print only `['trimtok._version']` (lazy root live).
- Call `skill_view` once, then read the newest `~/.trimtok/usage.jsonl` row: it must be `tool=skill_view kind=skill_clean gate=ok` with `rerun_pointer` absent. A `kind=skill_cache_hit` or a `[tt:rerun #...]` tool result means the old module is still loaded.
- Rows written before the restart stay in the file; filter by timestamp (ts) before judging the loop guard.

## Pitfalls

- Do not grep the Python test tree for a symbol before widening a helper signature hand-rolled mocks reimplement the old shape and fail on shards you did not run. Check tests/ for direct symbol users first.
- Removing a pyo3 function from the adapter also requires removing its m.add_function(...) registration and any trimtok-core source it calls, or the build will fail with unresolved symbols.
- trimtok.signals stays at ~248 ms even after lazy init because it needs the compiled extension; do not expect lazy package root to speed it up.
- Do not force clippy style fixes (`type_complexity`, identical blocks, loop-index) on parity-frozen logic — the parity gate is the behavior contract, not clippy; a style edit that changes diff structure risks breaking byte-identical output.

## Rust Optimization Benchmark & Revert Criteria

When changing a Rust hot path in `trimtok-core/src/lib.rs` (e.g. `fold_repeats` Levenshtein loop):

**Procedure**
1. Build experimental `.pyd`: `cd rust && cargo build --release -p trimtok_fast`, then `scripts/build_fast.py` copies it to `trimtok/trimtok_fast.cp314-win_amd64.pyd`.
2. Save HEAD pyd aside (`cp trimtok/trimtok_fast.cp314-win_amd64.pyd <scratch>/head.pyd`), then overwrite with the experimental build.
3. Probe both builds with the same Python script in the scratch dir: measure `fold_repeats` and `fault_batch` (FFI floor) on two payload shapes — mixed-length (short status lines interleaved with long traces) and uniform-length (all lines same length). Use `best` of 5 runs per payload.
4. **Revert if**: gain is within noise of the `fault_batch` floor, or the optimization skips only pairs where the expensive work was already cheap. Measure real before/after; do not land on estimates or feelings.

**Prefilter rule learned**
A length prefilter before `lev_normalized_similarity` (e.g. skip when `(hi - lo) * 20 > hi * 3 + 1`) proves `sim < 0.85` via `dist ≥ |len_a - len_b|`, but it only fires on short×long pairs — Levenshtein is O(n·m) and cheap when one string is short. It does not touch same-length long lines, which is where wall time sits. Do not land a prefilter whose measured win is within noise; revert and take a different approach (e.g. char-multiset L1 bound `dist ≥ L1(count_a, count_b)/2`, which catches same-length different-content pairs).

**Differential fuzz proof**
Before reverting or landing, run ≥20,000 differential cases against the Python implementation (LCG-generated, include non-ASCII such as Thai). Require 0 mismatches, and include at least one mutant that fails to prove the harness discriminates.

## References

- references/measurement-gates.md which check runs for which change type and what pass criteria mean.
- references/lazy-package-root.md PEP 562 front-door pattern for trimtok/__init__.py.
