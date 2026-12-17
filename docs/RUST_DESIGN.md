# trimtok → Rust: target design

Status: decided 2026-12-17. Supersedes the "Rust leaves inside a Python pipeline"
shape of `PORT_PLAN.md` once the phases below land. `PORT_PLAN.md` stays as the
migration ledger until then.

## Goal

One engine, written in Rust, is the source of truth. Python stops being the
orchestrator and becomes a host adapter only. Two seams must keep working:

| Host | Seam | Shell |
|---|---|---|
| Hermes plugin | `plugin.yaml` → `register(ctx)` → `ctx.register_hook/register_tool/register_command` (Python API) | `trimtok-py` (pyo3, in-process) behind the existing `trimtok/__init__.py` glue |
| Antigravity (agy) hooks | `hooks.json` runs a command per event (`timeout` 5–15 s) | `trimtok-cli` binary: `trimtok-hook pre-tool-use`, `pre-read-gate`, `pre-invocation` (stdin JSON → stdout JSON) |
| CLI | `python -m trimtok` | same `trimtok-cli` binary (`compress`, `wrap`, `retrieve`, `exec`, `kv-lock`, `doctor`) |

The agy hook is a subprocess per event, so a native binary removes interpreter
startup and the venv dependency. Hermes' plugin API is Python, so that adapter
stays Python; it must hold no logic of its own.

## Why Rust (and not C++, Go, Java, Zig)

Criteria come from the seams above, not from benchmarks:

| Criterion | Rust | C++ | Go | Java |
|---|---|---|---|---|
| Python extension in-process | pyo3 (proven: 17 entry points, one `.pyd`) | CPython C API by hand, ABI per interpreter version | cgo + CPython C API by hand; GC across the boundary | JNI + JVM startup |
| Native hook binary, fast start | ~2–5 ms, single static binary | fast, but toolchain per OS | ~2–5 ms, single binary | JVM 100 ms+ |
| Regex/sqlite/zstd without new burden | `regex`, `rusqlite`, `zstd` crates (same C libs) | vcpkg/CMake per platform | `regexp` has no lookaround or backrefs; sqlite/zstd via cgo | mature, but runtime burden |
| Memory safety in string/byte surgery | compile-time | manual | GC, but unsafe in cgo | GC |
| Parallel chunks, deterministic order | rayon `par_iter` + `collect` | threads by hand | goroutines | streams |

C++ can match Rust on speed but not on build/ABI burden for the two seams; Go's
regexp dialect and cgo boundary lose the binding seam; Java adds a runtime to a
hook that must answer in milliseconds. Rust stays. The real speed in this
pipeline is already in C libraries (SQLite, zstd, the regex engine); Rust's
value here is one implementation, typed errors, and the native binary seam.

## Workspace layout

```
rust/
  trimtok-core/   pure Rust library, no pyo3: lines/fold, pruners, fault, policy, config, engine state
  trimtok_fast/   pyo3 adapter: boundary decoder, fail-open once, telemetry counters
  trimtok-hook/   `trimtok-hook` bin (agy PreInvocation / PreToolUse); Phase 4a, std + serde_json + regex
  trimtok-cli/    (planned) binaries: `trimtok`, CLI verbs — lands with Phase 4b/5
```

`trimtok-core` never sees Python types. Everything crossing a seam is decoded
once at the adapter.

## Design decisions that change from the Python era

| Python-era habit | Rust-native rule | Quality it buys |
|---|---|---|
| Rust emulates CPython per pattern (hand-translated `\b`, `\s`, `(?i)`, `$`) | one dialect module in `trimtok-core` with a recorded decision per quirk; new patterns are written once in that dialect | no translation ritual, no silent drift |
| `_surrogate_safe` before every batch (3,876 calls / 10 ms on the corpus) | one boundary decoder at the adapter: lone surrogates become `?` (CPython `encode(..., "replace")`), one char per code point | removes a per-call tax and index bugs |
| `try/except: return original` inside every function | internal functions return `Result<T, TtError>`; fail-open happens once at the adapter and increments `fail_open{reason}` | contract holds, real failures become visible |
| module globals, `lru_cache`, monkeypatched seams (the identity checks) | `Engine`/`Session` values own their caches; tests build a fresh one | tests stop pinning replaced implementations |
| env vars read inside functions | `Config` resolved at the boundary and passed in | no hidden coupling |
| single-threaded chunk loops | chunk work parallel where a chunk is independent, order-preserving | better p99 on big payloads, same bytes |
| `len()` counts code points everywhere | bytes inside; code points only where the contract says characters (`char_len`) | explicit cost model |

## Semantics dialect (the decisions the gate will freeze)

- Word char = `[\p{L}\p{N}_]` (Python `\w`); marks (`\p{M}`) are not word chars.
- Space = Unicode White_Space plus U+001C..U+001F; negated form is the complement.
- Case-insensitive matching: the `regex` crate's simple folding plus the three
  CPython folds (U+0130/U+0131 for `i`, U+017F for `s`, U+212A for `k`).
- `$` matches end of input or before a single trailing newline.
- Lookaround is not used in the core; patterns are written with guard classes.
- Surrogates never enter the core; the adapter decodes them 1:1 to `?`.
- "Shorter than" and budget cuts compare code points, never UTF-8 bytes.

## Error model

- `TtError { Deadline, BadInput(&'static str), Io(std::io::Error) }`.
- The adapter converts `Err` into the old contract (return the original text)
  and records a counter per reason. No function swallows an error silently.

## Migration phases

| Phase | Work | Gate |
|---|---|---|
| 2e | boundary decoder in Rust entry points; delete `signals._surrogate_safe` | 20k fuzz, gate 32/32, suite green |
| 2d | `dedup_file_lane._unwrap_numbered_lines` → core | 20k fuzz, gate 32/32 |
| 2c | `core._fold_templates`, then `_fold_repeats` (run-scan + fuzzy in one crossing) | 20k fuzz, deadline tests, gate 32/32 |
| 3 | extract `trimtok-core` + `trimtok-py` from `trimtok_fast`; `Config`/`Engine` in place | `cargo test` + golden vectors, suite green | **done** (crates split; `Config`/`Engine` moved to Phase 4 with the CLI, their first real consumer) |
| 4 | `trimtok-cli` binary; agy hooks switch to `trimtok-hook`; measure hook startup before/after | hook smoke on both hosts | **4a done**: `trimtok-hook pre-invocation` + `pre-tool-use` live in `hooks.json`; the CLI verbs and the read gate wait for Phase 5 (see below) |
| 5 | optional: `ccr` storage in Rust (`rusqlite` + `zstd`) only if measured | single data dir `~/.trimtok` unchanged | **measured 2026-12-17: not justified as specified** — CCR ops are 0.3-14.5 ms, the cost is `import trimtok` (254 ms) + interpreter (63 ms); the read gate also needs CPython `ast`, so a CCR port alone does not move it. See `PORT_PLAN.md` Phase 5 gate.

Stays Python: Hermes plugin glue (`register`, `ctx` wiring), `context_engine`
and `dedup` state machines, `skeleton.py` (CPython `ast`), guard/skill rails,
cold reporting modules — until a measured reason exists.

## Phase 4a: `trimtok-hook` (the AGY hook binary)

Ships as its own workspace member `rust/trimtok-hook` (package and bin name
`trimtok-hook`; deps `serde_json`, `regex`, std only — no pyo3, no `trimtok-core`
dependency yet) instead of a bin inside `trimtok-cli`: it is the first consumer
that must not link Python, and the CLI verbs can join the same crate later.
`scripts/build_hook.py` builds `-p trimtok-hook` and copies the binary to
`agy-plugin/bin/trimtok-hook.exe` (win32) / `trimtok-hook` (elsewhere).
`hooks.json` runs `bin/trimtok-hook pre-invocation` and `bin/trimtok-hook
pre-tool-use` (relative to the plugin dir, same as the old `scripts/…` paths);
`python scripts/agy_pre_read_gate.py` stays on Python until CCR lands in Rust
(it imports `trimtok.ccr` and CPython `ast`). The Python hook scripts stay as
the oracle and the fallback.

Parity is enforced by `rust/hook-parity/check.py` (differential oracle: same
corpus of 166 payloads run through both implementations, each in its own
isolated sandbox; stdout JSON, written script bytes, conversation state and
telemetry rows compared).

Three decisions the port had to make, because Python had context the binary
does not:

1. **Interpreter for the rewritten `run_command` line.** The Python script
   embedded `sys.executable`. The binary resolves `TRIMTOK_PYTHON` when set and
   non-empty, else `python` on `PATH` resolved to an absolute path, else the
   literal `python`. (Tests/oracle set `TRIMTOK_PYTHON` to the interpreter the
   Python side would have used, so both produce the same line.)
2. **Runner path.** `agy_run_compressed.py` is `exe_dir/../scripts/
   agy_run_compressed.py` (the binary ships at `agy-plugin/bin/`), canonicalised
   to an absolute path with the `\\?\` prefix stripped when it exists, and the
   lexically normalised absolute path otherwise — which is what
   `Path(__file__).resolve().parent / "agy_run_compressed.py"` produced.
3. **Stub write-back guard source of truth.** `agy_pre_tool_use.py` first tries
   `trimtok.guard.check_write_args` and only falls back to its inline patterns
   when `trimtok` is not importable; the shipped layout (plugin inside the
   checkout, or `pip install trimtok`) takes the primary path, so
   `rust/trimtok-hook/src/guard.rs` reproduces `trimtok.guard.check_write_args`
   exactly — same `_EDIT_TOOLS` gate (which does **not** include
   `multi_replace_file_content`, so that tool is not blocked), same content
   keys, same per-line fence/backtick scan, same nine patterns, same 140-char
   marker truncation, same message text. If the inline fallback ever becomes
   the deployed path, the oracle will say so on the first diff.

Other parity notes: state files are written compact (`serde_json`) rather than
with Python's `, ` / `: ` separators, and `parse_conv_state` turns an
unparseable integer into `0` instead of raising (Python fails open and silences
the tip). Both only differ on hand-edited state files and are JSON-equal to the
oracle. Output JSON key order is sorted (serde_json `Map`) rather than insertion
order; the oracle compares parsed JSON.

## Verification workflow

1. Freeze golden vectors from CPython (`eval/vectors/*.json`: input → verdict)
   for the unit being ported.
2. Iterate in a probe without the pyo3 layer (`cargo run -p trimtok-probe` or
   `cargo test`), so a mismatch costs seconds, not a 40 s extension rebuild.
3. Run the full 20,000-case differential fuzz once per phase, before commit.
4. Parity gate (`rust/parity/check.py`) stays green through the move; it becomes
   a regression snapshot once the dialect is frozen.
