# How trimtok compares

Every tool in this space publishes a percentage. Almost none of them can be
ranked against each other, and this page explains why before it shows any number.

If you are choosing a token-reduction tool, the useful question is not "which
percentage is biggest" but **"what does it do to my context, and can I get the
original back"**. That is the axis this comparison is built on.

## The comparison table

Saving figures are each project's own published claim, quoted as they state it —
see [Why these numbers are not comparable](#why-these-numbers-are-not-comparable)
before using them to rank anything.

| Project | Layer it works on | Reversible | Model in the hot path | Compute over vault | Claimed saving (as published) |
| --- | --- | --- | --- | --- | --- |
| **trimtok** (`v5.15.0`) | Rust core (`trimtok-core` / `trimtok-hook`) + Antigravity & Hermes hooks + CLI + stdio MCP | **Yes** — SQLite WAL + Zstd (`~/.trimtok`, 16 KB-capped FTS5), `#ref` recall | **No** — deterministic rules (200 ms guard) | **Yes** (`ccr_exec` / `python -m trimtok exec`) | 72.53% proven chars on 32-payload corpus (0 unproven chars); see [telemetry](#what-trimtok-actually-measures) |
| [RTK](https://github.com/rtk-ai/rtk) | Single Rust binary CLI proxy for shell commands | **No** (one-way filter) | **No** | No | 60–90% on common dev commands |
| [Headroom](https://www.headroomlabs.ai/) | Local HTTP API proxy, wrapper, SDK, or MCP | Partial (via MCP retrieve) | Mixed | No | Up to ~77% input tokens on wrapped traces |
| [Context-Mode](https://github.com/mksglu/context-mode) | Local sandbox execution + SQLite FTS5 session index plugin | **Yes** (session SQLite index) | **No** | Sandboxed exec | Up to 99% fewer raw bytes in context |
| **Caveman** | Output-terseness prompt skill + input reducers | **No** | **No** | No | ~65% output tokens (prompt-level) |
| [LLMLingua](https://github.com/microsoft/LLMLingua) | Prompt text, as a library | **No** (drops tokens; recovery not guaranteed) | **Yes** — small LM classifier (GPT-2 / phi-2) | No | "up to 20x compression" |

## Why these numbers are not comparable

A percentage only means something together with the population it was measured on
and the unit it was measured in. In this space they rarely match:

- **Population.** trimtok's 72.53% is a fixed 32-payload corpus of test output,
  source files, JSON, logs, and web pages. Shell-only proxies measure only the
  commands they intercept and miss native `read_file` / search tool traffic.
  Averaging a per-command figure with a full-session or corpus figure produces a
  number that describes nothing.
- **Unit.** Characters are not tokens. Every model tokenizes differently, so a
  character reduction is a general property while a token percentage is
  model-specific. trimtok reports characters from telemetry for exactly this
  reason, and reports net tokens separately via `python -m trimtok cost`.
- **Denominator & follow-up turns.** A one-way filter that drops a line the
  model needed can trigger extra re-reads or follow-up turns, making the total
  session bill higher even while the per-command diff looks impressive.
  trimtok's largest single telemetry bucket is a deliberate 0% passthrough
  (targeted slices, secrets, and instruction playbooks).

## Where trimtok is the same as the field

- Hooks on tool output, ANSI/JSON noise removal, and dedup of repeated reads are
  table stakes here. So are fail-open behaviour and a header telling the model
  what happened.
- Every serious tool in this space keeps error output intact. If a tool drops
  active failures, treat that as a bug report.

## Where trimtok differs

1. **Retrieval and compute-over-vault are the product, not an afterthought.**
   Every transform writes the lossless original to a durable SQLite WAL + Zstd
   store (`~/.trimtok/trimtok_ccr_v2.sqlite3`, with a 16 KB-capped FTS5 BM25
   index) before shipping a `#ref`. `python -m trimtok retrieve` returns exact
   slices (`errors`, `diff`, `tail`, `--grep`) and `ccr_exec` / `python -m trimtok exec`
   runs Python over `$TRIMTOK_PAYLOAD` without re-inflating the prompt — across
   turns, across processes, after a crash.
2. **Intercepts `read_file` as well as shell output, with zero LLM in the hot path.**
   Large whole-file reads (`>= 32 KB` / `800L` in `read-gate`) fold to
   line-anchored AST skeletons instead of bypassing the compressor. Compression
   uses deterministic Rust (`trimtok-core` / `trimtok-hook`) + Python orchestration
   under a monotonic 200 ms guard (and a 1.5 s fail-open cap in `trimtok-hook`).
   Credentials and instruction playbooks (`SKILL.md`, `AGENTS.md`, `CLAUDE.md`,
   `GEMINI.md`) pass through byte-exact.
3. **Honesty audit and net-cost accounting.** `eval/audit_honesty.py` recomputes
   what the pipeline claims against what it can prove from the stored originals,
   and `python -m trimtok cost` subtracts tool schema overhead and retrieval
   bytes from gross savings while tracking `rerun_after_fold` loops.
4. **Native Antigravity & Hermes surfaces.** Ships a native Rust hook binary
   (`agy-plugin/bin/trimtok-hook`) plus zero-dep stdio MCP (`batch_search`,
   `ccr_exec`) for Antigravity, and a native plugin + deterministic
   `context.engine: "trimtok"` for Hermes Agent.

## Where trimtok is weaker — say it plainly

- **Prose compression.** Learned compressors (LLMLingua and friends) beat
  deterministic rules on dense natural-language text. trimtok deliberately does
  not drop semantic content it cannot prove is redundant.
- **No large-scale paired A/B agent-bill benchmark yet.** Current suites prove
  payload honesty (`72.53%`, `0` unproven chars), bug-locate accuracy (`8/8`),
  decision equivalence (`9/9`), and per-session net accounting (`trimtok cost`),
  but have not yet been run as a paired on/off total-bill benchmark over an
  external coding-agent task suite.
- **Runtime & host coverage.** Native hooks cover Antigravity and Hermes; other
  agents use CLI/shell wrappers (`python -m trimtok`). Prebuilt `abi3` binaries
  ship via GitHub Releases (`python scripts/install.py`), but trimtok still
  requires Python 3.10+ alongside the Rust binaries rather than a single
  standalone executable like RTK.
- **Wrapped shell latency & streaming on Windows.** Command wrapping buffers
  until completion (long-running/streaming commands are skipped by default) and
  nested PowerShell adds ~0.5–1 s per wrapped command.
- **System-prompt prose rewriting.** `trimtok kv-lock` stabilizes dynamic prompt
  prefixes for KV-cache hits, but trimtok does not rewrite your instruction
  prose into a compressed dialect.

## What trimtok actually measures

Synthetic evals and production telemetry are never mixed:

| Source | What it is | Verified Result |
| --- | --- | --- |
| `eval/audit_honesty.py` (`v5.15.0`, 2026-12-25) | 32 fixed payloads, 1,135,441 chars, reproducible | **72.53%** proven char reduction (`823,487` chars), **0** unproven chars |
| `eval/eval_real.py` (`v5.15.0`, 2026-12-25) | Live 200 ms latency guard over corpus | **72.53%** reduction, `0 / 32` guard trips, `5` policy files verbatim at 0% |
| `eval/fix_accuracy.py` (`v5.15.0`, 2026-12-25) | Bug-locate accuracy over 8 real modules (no LLM) | **8 / 8 (100.0%)**, **65.3%** token reduction (`69,305 → 24,017 tok`) |
| `eval/decision_eval.py` (`v5.15.0`, 2026-12-25) | Critical action tokens retained | **3 / 3** failure scenarios visible, **9 / 9** tokens retained (`91.2%` mean reduction) |
| `rust/hook-parity/check.py` (`v5.15.0`, 2026-12-25) | Rust `trimtok-hook` vs Python hook scripts | **166 / 166 identical** across `59` scenarios |
| `cargo test --manifest-path rust/Cargo.toml` (`v5.15.0`) | Rust workspace unit & contract tests | **27 passed, 0 failed** (`21` `trimtok-core`, `6` `trimtok-hook`) |
| `python -m pytest tests/ -q` (`v5.15.0`) | Full Python regression suite | **433 passed, 1 skipped** |
| `usage.jsonl` (historical `5.9.8` cohort, 2026-12-01) | Real hook traffic, chars delivered | **19.4%** on 4,008 events |
| `usage.jsonl` (historical `5.9.4` cohort, 2026-11-15) | Real hook traffic, same method | **33.2%** on 414 events |

Production telemetry records characters, not model tokens, and a lane that
reports 0% is usually a deliberate passthrough (a targeted line-range read,
secret file, or cold SOP skill view must stay verbatim) rather than a failure.
Run `python -m trimtok cost --days 7` and `python -m trimtok gain --days 7` to
measure net savings on your own workload.

## Reproduce it

```bash
git clone https://github.com/StxyuP/trimtok.git trimtok && cd trimtok
python scripts/install.py
python -m pip install -r requirements-dev.txt
python -m pytest tests/ -q
cargo test --manifest-path rust/Cargo.toml
python rust/hook-parity/check.py
python eval/eval_real.py
python eval/audit_honesty.py
python eval/decision_eval.py
python -m trimtok gain --days 7
python -m trimtok cost --days 7
```

To check a competitor's number the same way, ask for its corpus, its unit, and
its denominator. If a project cannot answer all three, its percentage is
marketing.
