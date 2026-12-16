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

## Inventory (measured over `trimtok/**.py`)

30 modules · 13,601 lines · 140 `re.compile` calls (125 literal patterns + 15 built at
runtime). Counted by walking every module with `ast`: a grep for `re.compile` also
returns 140, but it cannot tell a literal pattern from one assembled at runtime, and
only the 125 literals can be classified automatically.

Blockers — Rust's `regex` crate has no lookaround or backref. All 8 are lookaround;
**no pattern in the package uses a backreference**:

| module | line | features |
|---|---|---|
| `signals.py` | 210 | lookbehind + lookahead + `\b` |
| `signals.py` | 127, 248, 249, 250, 297 | lookahead / lookbehind |
| `context_engine.py` | 65 | lookbehind + `\b` |
| `dedup.py` | 125 | lookahead |

The 15 runtime-built patterns (`filters.py` 228–239, `policy.py` 197, `context_engine.py`
60, `__init__.py` 489) are invisible to the AST walk and must be read before Phase 2.
One pattern uses named groups (`pruners/skeleton.py:14`, `(?P<indent>…)`), which Rust's
`regex` supports — not a blocker.

Every other module is blocker-free. `(?i)` appears in 7 patterns (`ccr`, `core`,
`pruners`, `dedup_file_lane`, `policy`, `tiered_shave`, `lossless_min`) — portable, but
case-folding semantics must be pinned by fuzz, with the U+0130 case as a required test.

## Phases

1. **`pruners/` package** — 7 modules, 1,084 lines, 22 regexes, no regex blockers.
   Largest regex surface and on the hot path. `skeleton.py` additionally depends on
   Python's `ast`, so `smart_skeletonize_code` needs a parser decision before it can
   move; the other six modules port as-is.

   | order | module | lines | regexes | state |
   |---|---|---|---|---|
   | 1a | `listing.py` | 23 | 0 | **done** — Rust-only; 20,000 fuzz cases / 0 mismatches, gate 32/32 |
   | 1b | `diff.py` | 73 | 2 | **done** — Rust-only; 20,000 fuzz cases / 0 mismatches, byte-length mutant caught, gate 32/32 |
   | 1c | `test_runner.py` | 104 | 8 | queued |
   | 1d | `traceback.py` | 181 | 4 | **done** — Rust-only; 20,000 fuzz cases / 0 mismatches, byte-length mutant caught (30/4,000), gate 32/32 |
   | 1e | `search.py` | 187 | 4 | queued (already calls Rust `fault_batch`) |
   | 1f | `fold.py` | 225 | 2 | queued |
   | 1g | `skeleton.py` | 261 | 2 | blocked on the `ast`/parser decision |

   (`__init__.py` facade: 30 lines, 0 regexes, not ported.)
2. **`policy.py` + `guard.py` + `filters.py`** — security boundary and guards. The
   literal-prefilter idea is sound only for the six case-sensitive secret rules; the
   `(?i)` keyword rule keeps the full regex.
3. **Engine decision** for the 8 blocker patterns, then `signals.py`,
   `context_engine.py`, `dedup.py`.
4. **`ccr.py`** — vault correctness.
5. **Cold modules** (`report.py`, `cost.py`, `__main__.py`) — review whether to port at
   all; Rust buys nothing there.

Each phase: port → per-unit differential fuzz (≥ 20,000 cases, 0 mismatches, plus a
mutation check proving the harness can actually fail) → `check.py` green → delete the
Python path in the same commit. No fallback by design, matching `_load_fast`. The fuzz
harness itself is not committed — the durable gate is `rust/parity/golden` plus the
suite — so each phase records its fuzz result in `CHANGELOG.md`.

Latency note (measured 2026-12-16): four tests assert wall-clock caps — `under-guard`
in `tests/test_real_corpus.py:103` (`elapsed_ms < GUARD_MS * 3` = 600 ms), plus
`test_sprint3_hardening`, `test_torture` and `test_dedup`. On a saturated box they go
red regardless of the port: with parallel `cargo` builds on 4 CPUs the same four failed
on the pre-1b clone `75be947` as on the 1b tree, and all 386 non-timing tests passed.
Run the suite on a quiet machine before reading a red as a regression.

## Open decision

Engine for lookaround/backref:

- **(a) hand-written matching in Rust** — exact control, fastest, more code to prove.
- **(b) `fancy-regex` crate** — supports lookaround and backref, slower, extra dependency.

## Build

`python scripts/build_fast.py` (cargo build --release, then copy the `.pyd`).
CPython 3.14 / win_amd64; a missing or mismatched extension raises an actionable
`ImportError`. Distribution is git-clone only.
