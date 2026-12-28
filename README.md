<p align="center">
  <img src="assets/hero-banner.svg" alt="trimtok — Deterministic, lossless-retrievable context shield for AI coding agents" width="100%" />
</p>

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10+-blue?style=flat-square" alt="Python 3.10+" /></a>
  <a href="#benchmarks"><img src="https://img.shields.io/badge/version-5.15.0-22d3ee?style=flat-square" alt="Version 5.15.0" /></a>
  <a href="#architecture"><img src="https://img.shields.io/badge/core-Rust_%2B_PyO3-f97316?style=flat-square" alt="Rust Core" /></a>
  <a href="#benchmarks"><img src="https://img.shields.io/badge/tests-447_Py_%2B_27_Rust-22c55e?style=flat-square" alt="Tests" /></a>
  <a href="#architecture"><img src="https://img.shields.io/badge/vault-SQLite_WAL_%2B_Zstd-07405E?style=flat-square" alt="SQLite WAL + Zstd" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-slate?style=flat-square" alt="MIT License" /></a>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#showcase">Showcase</a> ·
  <a href="#real-output">Real Output</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#benchmarks">Benchmarks</a> ·
  <a href="#comparison">Compare</a> ·
  <a href="#cli--mcp">CLI &amp; MCP</a> ·
  <a href="#faq">FAQ</a>
</p>

<a id="showcase"></a>
<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <a href="assets/demo.gif"><img src="assets/demo.gif" width="100%" alt="trimtok read-gate demo: 35,818 B file folded to 641 B AST skeleton with #cq8 vault ref" /></a><br />
      <sub><strong>Read Gate (live capture)</strong> — <code>report.py</code> <code>35,818 B → 641 B</code> (<strong>-98.2%</strong>) + <code>#cq8</code></sub>
    </td>
    <td width="50%" align="center" valign="top">
      <a href="assets/showcase-ref.svg"><img src="assets/showcase-ref.svg" width="100%" alt="trimtok #ref and ccr_exec recall: 26,832 B JSON folded to 1,958 B, row 142 queried in 100.2 ms" /></a><br />
      <sub><strong><code>#ref</code> + Recall</strong> — <code>26,832 B → 1,958 B</code> (<strong>-92.7%</strong>), <code>exec</code> returns <code>110 B</code> in <code>100.2 ms</code></sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <a href="assets/showcase-cache-guard.svg"><img src="assets/showcase-cache-guard.svg" width="100%" alt="trimtok prefix cache guard: edit_file on SKILL.md intercepted at ~243k context" /></a><br />
      <sub><strong>Prefix Cache Guard</strong> — intercepts <code>SKILL.md</code> / <code>hooks.json</code> edits at <code>≥80k</code> ctx (<code>5.1–5.6 ms</code>)</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <a href="assets/showcase-ctx-guard.svg"><img src="assets/showcase-ctx-guard.svg" width="100%" alt="trimtok PreInvocation context and idle TTL guard: 0-model-token UI tips and /compact warning" /></a><br />
      <sub><strong>Context &amp; Idle TTL Guard</strong> — <code>0</code>-model-token inline copy card for <code>/trimtok-handoff</code> &amp; <code>/compact</code> at <code>5m</code> cache expiry</sub>
    </td>
  </tr>
</table>
<p align="center"><sub>Guard and <code>#ref</code> cards are rendered from exact <code>trimtok-hook</code> / CLI outputs and local <code>usage.jsonl</code> timings (neutral fixture, paths redacted).</sub></p>

Coding agents burn most of their context window on passing test logs, repeated whole-file reads, verbose JSON, and scraped web pages. **trimtok** intercepts noisy tool and terminal output in-process, folds it to structural signal, and writes every original byte to a local SQLite WAL + Zstandard vault before returning a `#ref`. No LLM runs in the hot path. Nothing opens a network port. If a transform hits its monotonic 200 ms guard or encounters a secret or playbook file, trimtok fails open and passes the original bytes untouched.

<a id="quick-start"></a>
## Quick Start

```bash
git clone https://github.com/StxyuP/trimtok.git trimtok && cd trimtok && python scripts/install.py
```

`scripts/install.py` installs Python runtime dependencies, downloads prebuilt `abi3` (Python 3.10+) `trimtok_fast` and `trimtok-hook` binaries from GitHub Releases for Windows x86_64, macOS (arm64/x86_64), and Linux x86_64 (falling back to a local Cargo build if needed), and installs `./agy-plugin` when `agy` is on `PATH`. Verify with `python -m trimtok doctor --json`.

Optional extras and manual local builds:

```bash
# Tree-sitter AST skeletons beyond Python (TS/JS, Rust, Go, Java, C/C++, Bash, YAML, TOML, JSON)
python -m pip install tree-sitter tree-sitter-language-pack

# Build native binaries from source manually (requires cargo):
python scripts/build_fast.py && python scripts/build_hook.py
```

### Host Integrations

| Host | Surface | Setup |
| :--- | :--- | :--- |
| **Antigravity** | Native Rust hook (`bin/trimtok-hook`) + stdio MCP (`batch_search`, `ccr_exec`) | `python scripts/install.py` or `agy plugin install ./agy-plugin` ([agy-plugin/README.md](agy-plugin/README.md)) |
| **Hermes Agent** | Native plugin hooks + optional 3-layer deterministic `context.engine: "trimtok"` | Clone into `~/.hermes/plugins/trimtok`, then `hermes plugins enable trimtok` ([docs/INSTALL.md](docs/INSTALL.md)) |
| **Claude Code, Cursor, Codex CLI, Gemini CLI, OpenCode, Cline, Windsurf, Copilot** | Universal CLI + shell wrappers (`compress`, `wrap`, `retrieve`, `exec`, `rewrite`) | Run `python -m trimtok` or alias commands via `rewrite` ([docs/INSTALL.md](docs/INSTALL.md)) |

<a id="real-output"></a>
## Real Output: Before and After

Reading `trimtok/report.py` whole (`814 lines`, `35,818 bytes`, ~8,953 tokens) through the Antigravity `read-gate` produces a 16-line AST skeleton (`641 bytes`, ~160 tokens, **-98.2%**) while stashing the exact original in `~/.trimtok/trimtok_ccr_v2.sqlite3`:

```text
[trimtok auto-skeleton] report.py (814 lines, 35.0 KB, ~8,953 tokens)
Whole-file read intercepted to save context. Use read_file(StartLine=..., EndLine=...) for exact sections, or repeat the same read_file call once to read raw.

L32-47: def iter_usage_rows(...)
L95-164: def discover_summary(...)
L167-316: def gain_summary(...)
L406-483: def _check_agy_plugin_health(...)
L486-813: def run_doctor(...)
CCR ref: #cq8
```

To pull a specific fact from the raw 35 KB file without loading it back into context, run `ccr_exec` (MCP) or `trimtok exec` (CLI) directly over `#cq8`:

```text
[tt:ccr_exec #cq8 custom payload=35818B exit=0 122.6ms]
L406: _check_agy_plugin_health() | L486: run_doctor()
lines=814 bytes=35818
```

76 characters enter the context window. All 35,818 raw bytes remain retrievable on disk.

<a id="architecture"></a>
## Architecture

trimtok separates the universal Rust compression core from thin host adapters and a shared local vault under `~/.trimtok`:

<p align="center">
  <img src="docs/architecture-dark.svg" width="100%" alt="trimtok v5.15 architecture: thin host adapters, universal Rust core, local SQLite WAL + Zstd vault, guards, and zero-LLM handoff" />
</p>

Every transform writes the lossless original before emitting a `#ref`. If the store write fails, trimtok returns the raw payload rather than a broken pointer. Credentials (`.env`, `*.pem`, `*.key`, cloud tokens scanned at head and tail), edit patches, and instruction playbooks (`SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`) pass through byte-exact. A write-safety guard (`trimtok guard-check` plus host `pre_tool_use` / `pre_tool_call` hooks) stops agents from writing `[tt:...]` compression stubs back into source files, while `prefix_guard` prompts before mid-thread edits to prompt-prefix configs at `>= 80k` context.

## What It Compresses

| Workload | Mechanism | Kept Intact |
| :--- | :--- | :--- |
| **Test runs & builds** (`pytest`, `cargo test`, `unittest`) | Passing-test folding and failure preservation | Every failure, active error, and summary line |
| **Large source files** (`read_file`) | Line-anchored AST skeleton (`>= 32 KB / 800L` in `read-gate`), 512 KB `file_large_pointer`, lockfile gate | Targeted slices, imports, classes, signatures, docstrings, causal hotspot functions, and `LINE|` anchors |
| **Tracebacks & error logs** | Framework frame pruning and fault-signature folding | Entry point, user frames, crash site, and `[template ×N]` counts |
| **Search output** (`grep`, `rg`, `batch_search`) | File-grouped hit folding, shared `@prefix` paths, <=8.8 KB UTF-8 cap | First/last hits, definitions, error lines, exact paths, and `#ref` |
| **JSON arrays & envelopes** | Lossless TOON v2 (`uniform` / `merged` / `buckets`) and envelope unwrapping | Round-trip parsed equality and sibling metadata keys |
| **Web pages & snippets** | Tiered markdown de-bloating and tracking-URL stripping | Headings, tables, code fences, titles, clean URLs, and `#ref` |
| **CLI noise** (`git`, `ls`, `npm`, `pnpm`, `pip`, `docker`, `find`) | Command-family filters (`cmd_filter`) and flag rewrites (`rewrite`) | Counts, diffs, errors, and full original behind `#ref` |
| **Prompt prefixes** | `trimtok kv-lock` + `prefix_guard` (`ask` at `>= 80k` ctx) | KV-cache-stable prefix; prevents accidental mid-thread cache busts |
| **Session handoffs** | `trimtok handoff` / `/trimtok-handoff` (`<= 4.8 KB`, zero-LLM, priority-budgeted, secret-redacted) | Pinned negative constraints, AGY text exit-code & background `task_id` reconciliation (`open` vs `resolved`), freq+recency modified/read files (disambiguated basenames, symbol & `Lstart-Lend` anchors), live `#refs` + FTS5-linked refs, SQLite pin on `--new-chat`, optional 1-shot semantic note in skill (no tool loop) |

<a id="benchmarks"></a>
## Verified Benchmarks

Every number below was run locally on 2026-12-25 (Windows 11, CPython 3.14, Rust `trimtok-core` + `trimtok-hook`) and never mixes synthetic benchmarks with production traffic:

| Suite | Command | Verified Result |
| :--- | :--- | :--- |
| **32-payload honesty audit** | `python eval/audit_honesty.py` | **72.53% proven** (`823,487 / 1,135,441 chars`), **0 unproven chars**, 0 silent line loss |
| **Live 200 ms latency guard** | `python eval/eval_real.py` | **72.53%** reduction, `0 / 32` guard trips on idle run, `0` gate failures, `5` policy files verbatim at 0% |
| **Bug-locate accuracy** | `python eval/fix_accuracy.py` | **8 / 8 (100.0%)** locate accuracy at **65.3%** token reduction (`69,305 → 24,017 tok`) |
| **Decision equivalence** | `python eval/decision_eval.py` | **PASS**: `3 / 3` failure scenarios visible, `9 / 9` critical action tokens retained (`91.2%` mean reduction) |
| **Rust vs Python hook parity** | `python rust/hook-parity/check.py` | **166 / 166 identical** across `59` scenarios (`trimtok-hook` vs Python scripts) |
| **Rust workspace tests** | `cargo test --manifest-path rust/Cargo.toml` | **27 passed, 0 failed** (`21` `trimtok-core`, `6` `trimtok-hook`) |
| **Handoff 3-probe eval** | `python eval/handoff_eval.py` | **5 / 5 real transcripts scored 4 / 4** (`Recall`, `Artifact`, `Continuation`, `Safety`; `-93.0%` to `-99.9%` bytes) |
| **Anchored handoff vs native `/compact` (offline replay, `n=23`, 4 KB)** | Local replay on real `transcript_full.jsonl` checkpoints (`3be6235`) | **3,760 B vs 27,647 B (-86.4%)**, constraints **90.4% vs 66.7%**, mod files **58.0% vs 51.8%**, live `#refs` **100.0% vs 18.0%**, `0` hard truncations, `66` open / `204` resolved errors |
| **Post-compact re-read replay (`n=18`, `139` re-reads, 4.8 KB)** | Local replay (`960ba9c`, freq+recency + basenames + read line anchors) | **4,441 B vs 28,379 B (-84.3%)**, re-read cover **76.3%** (`34.0%` w/ symbol/line hints) vs native **88.5%** at 6.4x size, anchor density **5.5x** (`1.33` vs `0.24 hits/KB`), constraints **84.5% vs 75.7%** |
| **Handoff unit tests** | `python -m pytest tests/test_handoff.py -q` | **11 passed, 0 failed** |
| **Python regression suite** | `python -m pytest tests/ -q` | **447 passed, 1 skipped** |

> Measured end-to-end including follow-up reads, `ccr_exec` output (never double-counted), and schema overhead: run `python -m trimtok cost --days 7` to see net tokens and estimated runway multiplier (`1 / (1 - w·s)`), or `python -m trimtok gain --days 7` for shape/tool breakdowns. Instruction playbooks (`SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`) deliberately pass through at 0% (`gate=passthrough_policy`).

<a id="comparison"></a>
## How trimtok Compares

| Tool | Layer | No LLM in Hot Path | Lossless `#ref` Recall | Compute Over Vault |
| :--- | :--- | :---: | :---: | :---: |
| **trimtok** | Rust core + host hooks + CLI + stdio MCP | Yes | Yes (SQLite WAL + Zstd) | Yes (`ccr_exec` / `exec`) |
| **RTK** | Rust CLI proxy for shell commands | Yes | No (one-way filter) | No |
| **Headroom** | Local API proxy / library between agent and model | Mixed | Partial | No |
| **Context-Mode** | Sandboxed execution + session search plugin | Yes | Session index | Sandboxed exec |
| **Caveman** | Output-terseness prompt skill + input reducers | Yes | No | No |
| **LLMLingua** | Prompt-compression library (small LM classifier) | No | No | No |

Full trade-off table, including where learned compressors beat trimtok on dense natural-language prose: **[docs/COMPARISON.md](docs/COMPARISON.md)**.

<a id="cli--mcp"></a>
## CLI & MCP Toolbelt

```bash
# Recall originals or targeted slices from the local CCR vault
python -m trimtok retrieve "#c1" errors                   # Error lines + context
python -m trimtok retrieve "#c1" --grep "Timeout"         # Bounded regex filter
python -m trimtok retrieve "#c1" --offset 120 --limit 40  # Line-numbered slice
python -m trimtok search "AssertionError in auth"         # SQLite FTS5 BM25 search

# Compute over a stored payload without loading it into context
python -m trimtok exec "#c1" --code "import json, os; print(len(json.load(open(os.environ['TRIMTOK_PAYLOAD']))))"

# Build an anchored (<=4.8 KB) secret-redacted handoff (or run /trimtok-handoff in AGY)
python -m trimtok handoff --last --goal "Ship next milestone"
python -m trimtok handoff --last --new-chat --title "Continue work"   # also pins checkpoint in ~/.trimtok SQLite

# Host-agnostic wrapping, compression, and KV-cache prefix locking
python -m trimtok wrap -- pytest tests/
python -m trimtok compress build.log --command "cargo build"
python -m trimtok kv-lock system_prompt.md

# Health, net-token accounting, write-safety guard, and retention
python -m trimtok doctor --json                           # SQLite, FTS5, hook path, and telemetry check
python -m trimtok guard-check ~/.agents/skills --json     # Scan for persisted [tt:...] stubs
python -m trimtok gain --days 7                           # Savings by shape, tool, and command
python -m trimtok cost --days 7                           # Net tokens + est. runway multiplier
python -m trimtok purge --older-than 168 --max-mb 50      # 7-day TTL + LRU size cap
```

Over stdio MCP (`agy-plugin/mcp_config.json`), any MCP-capable host shares the same `~/.trimtok` vault through two stdlib-only tools. `batch_search` runs up to 20 concurrent text, regex, glob, or read-only git queries under an 8.8 KB cap with a `#ref`; `ccr_exec` executes built-in recipes (`json-peek`, `jsonl-stats`, `first-error`, `test-summary`) or custom Python over `$TRIMTOK_PAYLOAD`.

<a id="faq"></a>
## FAQ

**Is trimtok lossy?**
No. Every folded payload is stored byte-for-byte in `~/.trimtok/trimtok_ccr_v2.sqlite3` (SQLite WAL + Zstandard, 7-day default TTL) before any `#ref` marker is emitted.

**Does it need an API key, daemon, or internet connection?**
None of the three. Compression runs in-process with zero network calls and zero open ports.

**What happens if a payload is slow to parse?**
A monotonic 200 ms deadline runs inside the regex and AST loops (and a 1.5 s fail-open cap wraps subprocess compression in `trimtok-hook`). On expiry, the raw payload passes through untouched.

**Is it safe on repositories with credentials?**
Yes. Secrets (`.env`, private keys, AWS/GitHub/OpenAI/Slack/JWT tokens scanned at head and tail), security configs, and instruction playbooks stay verbatim by default.

**How do I reproduce the test suites locally?**
Run `python -m pytest tests/ -q`, `cargo test --manifest-path rust/Cargo.toml`, `python rust/hook-parity/check.py`, and the scripts under `eval/` (`audit_honesty.py`, `eval_real.py`, `fix_accuracy.py`, `decision_eval.py`).

## Documentation & Ecosystem

- **[Install & Client Wiring](docs/INSTALL.md)**: clone setup, Rust build steps, Hermes plugin/context-engine config, and uninstall steps.
- **[Antigravity Plugin](agy-plugin/README.md)**: native `trimtok-hook` binary, `read-gate`, and stdio MCP wiring.
- **[Competitive Comparison](docs/COMPARISON.md)**: methodology, numbers, and where trimtok is weaker.
- **[Changelog](CHANGELOG.md)**: per-release engineering notes with measured before/after diffs.
- **[llms.txt](llms.txt)**: compact reference for AI assistants.

Works standalone or alongside two zero-daemon companions:

| Tool | Hub | Role |
| :--- | :--- | :--- |
| **[trimtok](https://github.com/StxyuP/trimtok)** | `~/.trimtok` | In-process context shield, write-safety guard, and lossless `#ref` vault |
| **[MemCore](https://github.com/StxyuP/memcore)** | `~/.memcore` | Plain Markdown + Git Personal Brain, disposable SQLite FTS5 trigram index, 2-way Obsidian wikilinks, and 3-tool MCP (`v4.3.1`) |
| **[Skill Proof](https://github.com/StxyuP/skill-proof)** | `~/.agents/skills` | Deterministic stdlib skill router and canonical vault |

## License

MIT — see [LICENSE](LICENSE).
