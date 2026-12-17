# trimtok → Rust: port plan

## Why — and why not speed

The motive is quality: one authoritative implementation, type-checked structures, and
regex semantics pinned in one place. Today Python `re` and Rust `regex` disagree on
Unicode case folding. Proof from 2026-12-16: `(?i)apikey` matches `apİkey` (U+0130),
while `"apİkey".casefold()` is `api̇key`, which contains no keyword literal — a
casefold-based prefilter would call that payload clean and leak the credential.

Speed is not the argument. A profiled pass over the 32-payload corpus costs 565 ms:
`re.search` 171 ms + `re.match` 73 ms = 43%, and the Rust batches that already exist
account for 73 ms. Porting buys correctness and one source of truth, not a multiple.

## Gate (Phase 0 — done)

```
python rust/parity/oracle.py   # freeze; only on an intended behavior change
python rust/parity/check.py    # gate; must print "32/32 identical", exit 0
```

- Goldens: 32 corpus payloads, sha256 of compressed output + stats (`ms` dropped),
  `deadline=None` so output never depends on machine speed. Frozen at `10dcdc2`, 231 KB.
- `check.py` verifies both directions: implementation ↔ manifest, and stored
  `.out.gz`/`.stats.json` ↔ manifest.
- Proven to fail: 1-char corruption of a golden file → exit 1; 1-char behavior drift
  → `31/32 identical`, exit 1.
- Per ported unit, additionally: differential fuzz ≥ 20,000 cases, 0 mismatches.

## Inventory (measured from current `trimtok/**.py` source)

30 modules · 12,961 lines · 120 `re.compile` calls (105 constant-string args + 15
runtime-built), counted with `ast` after removing the test-summary spec from production.
Rust's `regex` crate has no lookaround or backreferences; a source scan found 9
lookaround patterns and 0 backreferences. The list below corrects the earlier count of
8: `_FAMILY_BOUNDARY_RES` is assembled at runtime in `policy.py:197-200` and is a ninth
blocker.

| module | line(s) | feature / current disposition |
|---|---:|---|
| `signals.py` | 126 | `_BPE_PAT` has `(?!\S)`; retained in Python only for the no-`tiktoken` estimator path |
| `signals.py` | 209, 247-249, 296 | Fault regexes are implemented in the Rust batch path; scalar `_compute_fault` remains Python |
| `context_engine.py` | 65 | lookbehind + `\b`; Python |
| `dedup.py` | 125 | trailing-whitespace lookahead; Python |
| `policy.py` | 196-199 | runtime-built lookbehind + lookahead; Python |

The t13 batch already hand-rewrites the fault-pattern lookarounds on the plain `regex`
crate. Research also verified guard-character rewrites for the CCR-ref boundary and
trailing-whitespace rules. No backreference needs support. `fancy-regex` was measured
and rejected: it was 30–120x slower on hot lookaround patterns, adds a runtime
`BacktrackLimitExceeded` failure absent from Python, and does not fix Python's U+0130
case-folding difference. Keep the plain `regex` crate and prove each rewrite by fuzz.

## Phases

1. **`pruners/` package — COMPLETE.** Six of seven logic modules are Rust-only wrappers;
   the Python implementations were removed in the same changes. `skeleton.py` stays in
   Python by decision: it depends on CPython 3.14 `ast` ordering, node types, positions,
   docstrings and parse-failure semantics; no candidate parser matches those contracts
   at acceptable cost. Measured skeletonization is 135.9 ms / 1,992.1 ms (6.82%) of the
   32-payload parity run, so speed does not justify semantic drift. `__init__.py` remains
   the Python public facade, not a duplicate implementation.

   | order | module | baseline lines | regexes | state |
   |---|---|---:|---:|---|
   | 1a | `listing.py` | 43 | 0 | **done** — Rust-only; 20,000 fuzz / 0 mismatches, narrow-whitespace mutant caught, gate 32/32 |
   | 1b | `diff.py` | 73 | 2 | **done** — Rust-only; 20,000 fuzz / 0 mismatches, byte-length mutant caught, gate 32/32 |
   | 1c | `test_runner.py` | 104 | 8 | **done** — Rust-only; 20,000 fuzz / 0 mismatches, marks-as-word mutant caught 504/20,000 |
   | 1d | `traceback.py` | 181 | 4 | **done** — Rust-only; 20,000 fuzz / 0 mismatches, byte-length mutant caught 30/4,000 |
   | 1e | `search.py` | 187 | 4 | **done** — Rust-only; 20,000 fuzz / 0 mismatches, mutant caught 239/20,000 |
   | 1f | `fold.py` | 225 | 2 | **done** — Rust-only; 20,000 fuzz / 0 mismatches, byte-length mutant caught 2,816/20,000 |
   | — | `skeleton.py` | 261 | 2 | **stays Python** — preserve CPython `ast` semantics; do not port |

   (`__init__.py` facade: 30 lines, 0 regexes, intentionally Python.)
2. **Python hot paths — in progress (Phase 2).** Warm-corpus attribution (32 payloads,
   359.5 ms best of 5, `perf_counter` wrappers, no profiler) ranked: `policy.looks_secret`
   61.4 ms (17.1%) > `core._fold_repeats` 31.0 ms > `signals.is_fault_line` 27.2 ms
   (`_compute_fault` 26.0 ms) > `core._fold_templates` 23.5 ms >
   `dedup_file_lane._unwrap_numbered_lines` 15.0 ms > `signals._surrogate_safe` 8.3 ms.

   | order | target | state |
   |---|---|---|
   | 2a | `policy.looks_secret` | **done** — Rust-only; 20,000 fuzz / 0 mismatches, mutants caught 134 / 153 / 3,006; gate 32/32; isolated 56.98 -> 4.34 ms (13.1x), pipeline min 420.1 -> 308.9 ms |
   | 2b | scalar `signals.is_fault_line` / `_compute_fault` | **done** — Rust-only; 20,000 fuzz / 0 mismatches, mutants 1,460 / 959 / 2,445; verdict 0/12,053 corpus lines; isolated 170.54 -> 24.52 ms (7.0x) |
   | 2c | `core._fold_repeats` / `_fold_templates` Python glue | **done** — both loops are Rust-only (Python wrapper + deadline callback); `signals._fuzzy_batch` deleted; 20,000 fuzz / 0 mismatches; vectors `eval/vectors/fold_templates_repeats.json`; wall 233.3 -> 193.0 ms (`_fold_templates` 3.6x) |
   | 2d | `dedup_file_lane._unwrap_numbered_lines` | **done** — Rust-only; 20,000 fuzz / 0 mismatches; vectors `eval/vectors/unwrap_numbered.json`; measured 13.13 -> 13.39 ms (0.9x, kept for one implementation) |
   | 2e | `signals._surrogate_safe` | **done** — deleted; batch entry points decode 1:1 (`?` per surrogate); 20,000 fuzz / 0 mismatches, mutant 15,368/20,000; vectors `eval/vectors/surrogate_boundary.json`; wall 248.6 -> 233.3 ms |
   | — | `guard.py`, `filters.py`, `context_engine.py`, `dedup.py` | measure before selecting |

   Phase 2e froze the first golden-vector file (`eval/vectors/surrogate_boundary.json`):
   freeze vectors from CPython, iterate on a probe, run the full 20,000-case fuzz once per
   phase before commit.
   The old-era suites that patched `core.is_important` / `is_exempt` / `_FUZZY_AVAILABLE`
   / `tok_pair` were deleted, so the batch fast paths' identity checks against those
   callables are now dead and can be retired.
3. **`ccr.py`** — review vault boundaries only if a measured correctness/type-safety case
   justifies porting; do not port for language uniformity.
4. **Cold modules** (`report.py`, `cost.py`, `__main__.py`) — stay Python unless a measured
   need appears.

Each actual port: differential fuzz ≥20,000 cases with 0 mismatches + a mutant that
fails, parity gate green, then remove the Python implementation in the same change.
The fuzz harness is scratch-only; record measured results here and in `CHANGELOG.md`.

**Scope note:** “Rust-only” means no Python implementation fallback for that API, not
that all of Trimtok is Rust. Python remains the orchestrator and public facade. Optional
backend choices are intentionally separate: `estimate_bpe_tokens` uses `_BPE_PAT` when
`tiktoken` is unavailable; `fast_json_loads` uses stdlib `json` when `msgspec` is absent
or rejects the input. Those are deliberate functionality paths, not hidden fallbacks for
the six Rust-owned pruners.

Latency note (measured 2026-12-16): four tests assert wall-clock caps — `under-guard`
in `tests/test_real_corpus.py:103` (`elapsed_ms < GUARD_MS * 3` = 600 ms), plus
`test_sprint3_hardening`, `test_torture` and `test_dedup`. On a saturated box they go
red regardless of the port: with parallel `cargo` builds on 4 CPUs the same four failed
on the pre-1b clone `75be947` as on the 1b tree, and all 386 non-timing tests passed.
Run the suite on a quiet machine before reading a red as a regression.

## Phase 3 — workspace split (done)

`rust/Cargo.toml` is a workspace: `trimtok-core` (pure Rust, regex only, zero pyo3,
2,902 lines) + `trimtok_fast` (pyo3 adapter, 403 lines, 21 `#[pyfunction]`, same names,
argument names, defaults, docstrings and boundary decode). Deadline-aware folds are generic
over the error type, so a Python `TimeoutError` still lands in the same except path.
Workspace target dir is `rust/target/`; `scripts/build_fast.py` builds `-p trimtok_fast`
with `PYO3_PYTHON=sys.executable`. `cargo tree -p trimtok-core` shows regex only.
Gate 32/32; suite 400 passed, 1 skipped. `Config`/`Engine`/`TtError` are deferred to
Phase 4 (the CLI is their first real consumer).

## Phase 4a — AGY hook binary (done)

`rust/trimtok-hook` (std + serde_json + regex, no pyo3) implements `pre-invocation` and
`pre-tool-use`; `agy-plugin/hooks.json` runs `bin/trimtok-hook` for those two entries and keeps
`python scripts/agy_pre_read_gate.py` until CCR is in Rust. Oracle `rust/hook-parity/check.py`:
59 scenarios / 166 payloads, `166/166 identical`; `--quick` (every 6th scenario, 8 s) runs in
pytest. Wall time: pre-invocation 269 -> 31 ms, pre-tool-use 278 -> 32 ms (best of 5).
Remaining for Phase 4: the `trimtok-cli` verbs and the read gate, both blocked on CCR in Rust
(Phase 5).

## Phase 5 gate — measured (2026-12-17)

The design makes Phase 5 (CCR storage in Rust) conditional on measurement. Measured:

| Item | Value |
|---|---|
| `ccr.put` 20 KB, cold store | 14.5 ms |
| `ccr.get` 20 KB | 0.44 ms cold / 0.30 ms warm |
| `python -c pass` | 63 ms best |
| `import trimtok` (subprocess) | 254 ms best (the package `__init__` pulls core/signals/pruners) |
| `import sqlite3, json, ast` | 98 ms best |
| read-gate hook (Python) | 223 ms best / 334 median |

So the cost in the remaining Python seams is the interpreter + `import trimtok`, not SQLite:
porting CCR alone would not move the read gate (it also needs CPython `ast` and
`skeletonize_code`, which the design keeps in Python), and the CLI is a cold path for humans.
Two cheaper options were identified instead: (a) lazy `trimtok/__init__` (PEP 562 `__getattr__`)
so `from trimtok import ccr` stops importing the whole package; (b) a `trimtok-hook ccr-put`
subcommand so the gate stores without importing trimtok. Neither is started; both are part of
the quality plan after the port plan closes.

## Decisions and remaining scope

The engine question is closed: use explicit guard-character/scanner rewrites on the plain
`regex` crate. Do not add `fancy-regex`; the measured slowdown, new runtime error mode,
and unchanged U+0130 case-folding gap outweigh its lookaround syntax support.

`skeleton.py` stays in Python. Revisit only if a parser proves byte-identical CPython 3.14
`ast` node order, line/column/end positions, decorator/docstring handling, and parse
accept/reject behavior on both the eight existing parity goldens and a 20,000-case oracle.

The remaining Python hot paths are a separate project, not required to call Phase 1
complete. Before selecting one, measure real production impact and decide if Rust adds
correctness or type-safety value. Do not port cold CLI/report code for language uniformity.

## Observed Phase 1 behavior

- Full suite: `390 passed, 1 skipped` (`python -m pytest -q`).
- Golden parity: `32/32 identical`; corpus invariants: `190/190`, 72.53% reduction of
  1,135,441 chars (`python -m pytest tests/test_real_corpus.py::TestRealCorpus::test_corpus_invariants -q -s`).
- The three full-corpus checks after the 1c/1e/1f wrappers landed all measured 72.53%;
  an earlier isolated run measured 75.26% and is not the baseline.
- Phase 1c/1e/1f each: 20,000 differential fuzz cases, 0 mismatches; mutants killed
  504/20,000, 239/20,000, and 2,816/20,000 respectively. Harnesses remain in scratch.
- Warm single-payload fold probe (t-log-agent): `fold_sections` 2.55→0.42 ms;
  `fold_text_structure` 8.77→1.81 ms. This is directional for that payload only, not a
  pipeline-wide speed claim.

## Cleanup

Scratch copies and fuzz harnesses live outside the repository under the Hermes scratch
cache; the tracked tree has no references to them. Keep them until the local commit is
verified, then remove obsolete phase copies and probes; do not add them to source control.

## Build

`python scripts/build_fast.py` (cargo build --release, then copy the `.pyd`).
CPython 3.14 / win_amd64; a missing or mismatched extension raises an actionable
`ImportError`. Distribution is git-clone only.
