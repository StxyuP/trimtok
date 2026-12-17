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

## Q7 — loop guard (landed 2026-12-17, before Q1)

Measured two ways:

1. **Hermes session store** (`state.db`, 43,457 assistant messages with tool calls): a call counts
   as a loop when the same (tool, args) is issued again within the next 5 calls. Real rate:
   terminal 1% (309/25,227), skill_view 1% (21/1,674), read_file 0% (40/12,049), tool_call 2%
   (52/2,108). Tight identical loops are rare.
2. **Trimtok telemetry** (`usage.jsonl`): the `rerun_after_fold` counts (trimtok_retrieve 82/105,
   skill_view 55/81, ...) were **inflated by a fingerprint bug** — `_fold_fingerprint` kept only a
   whitelist of arg keys (command/file_path/query/...), so `hash`, `name`, `code` were dropped and
   every call of those tools in a session shared one fingerprint. Fixed: all non-volatile args count.

What still justifies the change: the fold made the model blind to what it asked for — the A/B probe
shows the old path shipped a 50-char `[tt:rerun #ref]` pointer on the second identical call and a
124-char `[tt:skill_cached]` stub for a repeated skill_view. Landed: `_CONTENT_TOOLS` verbatim policy;
skill stub removed; rerun after a lossy fold ships the body + `[tt:loop_break]`; lossless cleanups do
not count as folds; fingerprint fixed.

A/B probe (3 identical calls, old -> new): skill_view [2774, 50, 50] -> [2774, 2774, 2774],
trimtok_retrieve [8781, 50, 50] -> [8901, 8901, 8901]; 0 `[tt:rerun` on all 7 tools.
Open: the general >=3-identical-calls hint (layer 3) is NOT implemented — wait for honest
post-fix telemetry (`loop_break` count, rerun count) before adding another marker.

## Q1 — lazy package root (landed 2026-12-17)

`trimtok/__init__.py` became a PEP 562 front door; the module body moved to `trimtok/_plugin.py`.
Measured: `import trimtok` 170.9 -> 4.9 ms in-process (2 modules instead of 20);
`from trimtok import ccr` 278 -> 169 ms subprocess (stdlib gate baseline 106 ms); `trimtok.signals`
248 ms stays (it needs the extension). Version string now lives in `trimtok/_version.py`.
Tests that patched internals patch `trimtok._plugin.<name>`; `tests/test_lazy_init.py` pins the
laziness. Suite 410 passed, 1 skipped; gate 32/32; hook parity 166/166.

## Q6 — dead glue retired (landed 2026-12-17)

Removed the `fuzzy_batch` pyfunction (no Python caller since `signals._fuzzy_batch` went with the
fold-loop port) and `trimtok-core::fuzzy_batch_pairs`; `trimtok_fast` exposes 20 entry points.
`lev_normalized_similarity` stays (fold_repeats uses it). Gate 32/32; suite 410 passed, 1 skipped.

## Q3 — dialect module + contract tests (landed 2026-12-17)

`rust/trimtok-core/src/dialect.rs` documents the four CPython-vs-`regex` gaps (`\s` adds
U+001C..U+001F; `\w` excludes marks; `(?i)` folds U+0130/U+0131, U+017F, U+212A; `$` matches before
a trailing `\n`) and exports `WS`, `WS_COMPACT`, `WORD`, `CI_I`, `CI_S`, `CI_K`.
`cargo test -p trimtok-core` (4 passed) proves: both whitespace spellings equal Python
`str.isspace()` over all 0x110000 code points; the word class rejects the Thai mark U+0E35 while
`regex`'s `\w` accepts it; the three case folds match; and a source scan rejects a third
whitespace spelling (31 classes in lib.rs). Gate 32/32; suite 410 passed, 1 skipped.

## Q2 — error model (landed 2026-12-17, part 1)

`trimtok-core/src/error.rs`: `TtError { Deadline, BadInput(&'static str), Io(io::Error) }`.
The deadline-aware entry points and `deadline_tick` take `Option<&dyn Fn() -> Result<(), TtError>>`
instead of a generic `E`; the adapter maps `TtError` in one place (`tt_err_to_pyerr`) and stashes
the original Python TimeoutError so `Deadline` re-raises it unchanged. `group_search_hits` keeps its
explicit fail-open on `Deadline`. `cargo test -p trimtok-core`: 7 passed (3 new);
`tests/test_tt_error_deadline.py`: 4 passed; gate 32/32; suite 414 passed, 1 skipped.

**Config / Engine: deferred, not built.** No real consumer exists until the CLI verbs (blocked on
CCR in Rust, which the Phase 5 gate measured as not justified), and a placeholder `Config`/`Engine`
with no consumer is clutter. Revisit only if a CLI lands.

## Q4 — byte vs code-point cost model (landed 2026-12-17)

`char_len`'s doc in `trimtok-core` states the rule: bytes inside (slicing, hashing, storage), code
points for every threshold and every shipped "chars saved" number, never `str::len()` for a contract
number. Audit of the length gates found no byte-count bug (10 Thai chars = 30 bytes -> 0 groups in
`fold_templates`; 70 Thai chars = 210 bytes still a "short" line in `fold_repeats`; `fault_sig`'s
20-char gate counts characters). `tests/test_char_len_cost_model.py` (3 passed) pins the boundaries.

## Q5 — fuzzy-fold prefilter (landed 2026-12-17; rayon still deferred)

Rayon is still deferred (see below). Instead, `fold_repeats`'s fuzzy compare got two **exact**
lower bounds on Levenshtein, so it skips pairs that cannot reach 0.85:
- length gap: `dist >= |len_a - len_b|`;
- character multiset: `dist >= L1(count_a, count_b) / 2` (ASCII array + small non-ASCII map).

`lev_cannot_reach_085` is pinned by 2 Rust tests (20,000 deterministic pairs, no false skips).
Measured, 12,000 uniform-length lines / 766 KB: `fold_repeats` 165.31 -> 88.17 ms (1.9x) with
`fault_batch` (FFI floor) 25.0/26.1 ms. Mixed-length payload ~24 ms before and after (already at
the floor). Trade-off: one O(len) counting pass per line instead of an O(n*m) edit matrix; the
extra code is one helper + 2 tests. `cargo test -p trimtok-core`: 9 passed.

A length-only prefilter was tried first and **reverted**: it only skipped short×long pairs whose
Levenshtein was already cheap, so the number did not move beyond noise. Lesson: measure against
the FFI floor as the noise gauge; revert when the gain is inside the noise.

Rayon itself: 0.77 MB / 12k lines -> `fold_repeats` 85 ms vs 12 ms FFI floor at that time, but the
24.5k-line eval corpus averages 2.8 ms/call. Deferred until a real >= 0.75 MB payload is measured.

## Suggested order

Q1 (biggest measured win, smallest surface) -> Q6 (cheap cleanup while the code is fresh) ->
Q3 (dialect freeze before any pattern work) -> Q2 (error model, then Q4 rides on it) -> Q5 (last:
it needs Q2's Result to fail deterministically).

## Non-goals (stay as they are unless measured)

- `skeleton.py` / CPython `ast` (design decision: do not port).
- `context_engine`, `dedup` state machines, guard/skill rails (no measured hot path).
- CCR storage in Rust (Phase 5 gate: 0.3–14.5 ms ops, the cost is the import, not SQLite).
- `read_file` gate in Rust (needs `ast`; Q1 removes its import cost instead).
