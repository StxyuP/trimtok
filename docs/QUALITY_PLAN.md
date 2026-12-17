# trimtok quality plan (after the Rust port)

Status: proposal, 2026-12-17. The port plan (`RUST_DESIGN.md` phases 2e–5) is closed:
the hot paths are Rust-only, the AGY hook is a native binary, and Phase 5 (CCR in Rust) was
measured and not justified as specified. This plan is what the port left behind.

## Measured baseline (before any Q phase)

| Item | Value | Where |
|---|---|---|
| warm corpus wall (best of 7) | 193.0 ms | `eval` corpus, Python pipeline |
| `import trimtok` in-process | 170.9 ms, pulls 20 modules (ccr, context_engine, core, dedup, dedup_file_lane, filters, lanes, pruners.*, report, signals, toon_codec, trimtok_fast) | `trimtok/__init__.py` imports `core` + `context_engine` eagerly |
| `python -c pass` | 63 ms | interpreter floor |
| read-gate hook (Python) | 223 ms best / 334 median | `agy_pre_read_gate.py` |
| pre-invocation / pre-tool-use (Rust) | 31 ms / 32 ms best | `rust/hook-parity/bench.py` |
| `ccr.put` 20 KB / `ccr.get` | 14.5 ms / 0.44 ms | sqlite + zstd is not the cost |
| `_fold_repeats` (Rust, 8 calls) | 23.55 ms | list[tuple[str,bool]] FFI round trip |
| `unwrap_numbered_lines` (Rust, 14 calls) | 13.4 ms | int() conversion in the wrapper |

## Phases

| # | Change | Why (measured) | Gate | Risk |
|---|---|---|---|---|
| Q1 | Lazy `trimtok/__init__` (PEP 562 `__getattr__`) + `trimtok-hook ccr-put` / `ccr-get` so the read gate stores without importing the package | 170.9 ms import + 63 ms interpreter on every read-gate call; the gate only needs `ccr` (plus `ast`/`skeletonize_code` in a fallback branch) | `import trimtok.ccr` <= 40 ms in-process; read-gate wall before/after; gate 32/32; suite 401; hook parity 166/166 | medium: `__all__`/`dir()`, star-imports, plugin `register()` import order |
| Q2 | `Config` + `Engine` + `TtError { Deadline, BadInput, Io }` in `trimtok-core`; `Result` inside, fail-open once at the adapter with `fail_open{reason}` counters | the design's error model is not landed; today the adapter returns the old contract and a real failure is invisible | `cargo test`; 20k fuzz per entry point; gate 32/32 | medium: every core signature touched |
| Q3 | One dialect module (`trimtok-core/src/dialect.rs`): `\b` = `[\p{L}\p{N}_]`, `\s` = White_Space + U+001C..1F, `(?i)` 3 CPython folds, `$`; pattern builders instead of hand-inlined `\x{...}` runs; a dialect test that scans 0x110000 code points once | 20+ hand-translated patterns are a drift surface; the quirks are currently comments, not a contract | dialect test + vectors + 20k fuzz; byte-identical corpus | medium: any pattern edit can shift a verdict |
| Q4 | Byte vs code-point cost model explicit: bytes inside, `char_len` only where the contract counts characters | `len()` vs byte length was a repeated mutant class in phases 1–2 | vectors + suite + fuzz | low |
| Q5 | Parallel chunks with deterministic order (rayon) where chunks are independent (fold_templates chunk scan, batch entry points over >= 4k lines) | 193 ms wall, 24.5k-line corpus, 4 CPUs | byte-identical output on corpus + 20k fuzz; p50/p95 on a 1 MB payload | medium: order/nondeterminism traps |
| Q6 | Retire glue the port left: dead adapter surface (`fuzzy_batch` pyfunction is unused since `signals._fuzzy_batch` went), single-line FFI wrappers in hot loops (`_normalize_line`, `_fault_sig` lru_cache), `_fault_batch` vs `fault_batch_lines` naming, PORT_PLAN ledger rows | dead code hides the real contract; one crossing per line is a tax | suite + vectors; no behaviour change | low |

## Suggested order

Q1 (biggest measured win, smallest surface) -> Q6 (cheap cleanup while the code is fresh) ->
Q3 (dialect freeze before any pattern work) -> Q2 (error model, then Q4 rides on it) -> Q5 (last:
it needs Q2's Result to fail deterministically).

## Non-goals (stay as they are unless measured)

- `skeleton.py` / CPython `ast` (design decision: do not port).
- `context_engine`, `dedup` state machines, guard/skill rails (no measured hot path).
- CCR storage in Rust (Phase 5 gate: 0.3–14.5 ms ops, the cost is the import, not SQLite).
- `read_file` gate in Rust (needs `ast`; Q1 removes its import cost instead).
