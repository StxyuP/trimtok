<p align="center">
  <img src="assets/hero-banner.svg" alt="trimtok — Deterministic, lossless-retrievable context shield for AI coding agents" width="100%" />
</p>

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10+-blue?style=flat-square" alt="Python 3.10+" /></a>
  <a href="#benchmarks"><img src="https://img.shields.io/badge/version-6.1.0-22d3ee?style=flat-square" alt="Version 6.1.0" /></a>
  <a href="#architecture"><img src="https://img.shields.io/badge/core-Rust_%2B_PyO3-f97316?style=flat-square" alt="Rust Core" /></a>
  <a href="#benchmarks"><img src="https://img.shields.io/badge/tests-480_Py_%2B_51_Rust-22c55e?style=flat-square" alt="Tests" /></a>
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
      <sub><strong>Read Gate (live)</strong> — <code>report.py</code> <code>35,818 B → 641 B</code> (<strong>-98.2%</strong>) + <code>#cq8</code></sub>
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
      <sub><strong>Context &amp; Idle TTL Guard</strong> — <code>0</code>-model-token tips for <code>/trimtok-handoff</code> &amp; <code>/compact</code> at <code>5m</code> cache expiry</sub>
    </td>
  </tr>
</table>
<p align="center"><sub>Cards rendered from exact <code>trimtok-hook</code> / CLI outputs and local <code>usage.jsonl</code> timings (paths redacted).</sub></p>

Coding agents waste most of their context window on passing logs, repeated reads, and verbose JSON. **trimtok** intercepts noisy output in-process with Rust + Python, folds it to structural signal, and keeps every original byte locally in SQLite WAL + Zstandard (or opt-in `.trimtok/spill/` files). Zero LLMs in the hot path, zero open ports, fail-open on timeout or secrets.

<a id="quick-start"></a>
## Quick Start

```bash
git clone https://github.com/StxyuP/trimtok.git trimtok && cd trimtok && python scripts/install.py
python -m trimtok doctor --json
```

`scripts/install.py` installs Python deps, fetches prebuilt `abi3` Rust binaries (`trimtok_fast`, `trimtok-hook`; falls back to Cargo), and wires `./agy-plugin` when `agy` is on `PATH`.

```bash
# Optional: Tree-sitter AST skeletons beyond Python (TS/JS, Rust, Go, Java, C/C++, Bash, YAML, TOML, JSON)
python -m pip install tree-sitter tree-sitter-language-pack

# Manual local Rust build (requires cargo)
python scripts/build_fast.py && python scripts/build_hook.py
```

### Host Integrations & Env Flags

| Host | Surface | Setup |
| :--- | :--- | :--- |
| **Antigravity** | Native Rust hook (`bin/trimtok-hook`) + stdio MCP (`batch_search`, `ccr_exec`) | `python scripts/install.py` or `agy plugin install ./agy-plugin` ([agy-plugin/README.md](agy-plugin/README.md)) |
| **Hermes Agent** | Native plugin hooks + optional `context.engine: "trimtok"` | Clone into `~/.hermes/plugins/trimtok`, `hermes plugins enable trimtok` ([docs/INSTALL.md](docs/INSTALL.md)) |
| **Universal CLI** | Claude Code, Cursor, Codex CLI, Gemini CLI, OpenCode, Cline, Windsurf, Copilot | `python -m trimtok` (`compress`, `wrap`, `retrieve`, `exec`, `rewrite`) ([docs/INSTALL.md](docs/INSTALL.md)) |

Flags: `TRIMTOK_DELTA=1` (collapse unchanged test failures), `TRIMTOK_SPILL=0` (`1` writes `.trimtok/spill/*.log` footers), `TRIMTOK_EXACT_TOKENS=0` (`1` enables cold `tiktoken` counting).

<a id="real-output"></a>
## Real Output: Before and After

**AST Read-Gate** — reading `trimtok/report.py` whole (`814L`, `35,818 B`) returns a 16-line skeleton (`641 B`, **-98.2%**) backed by `#cq8`:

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

Query only what you need from `#cq8` via `ccr_exec` (MCP) or `trimtok exec` (CLI) — 76 chars enter context while all 35,818 B stay on disk:

```text
[tt:ccr_exec #cq8 custom payload=35818B exit=0 122.6ms]
L406: _check_agy_plugin_health() | L486: run_doctor()
lines=814 bytes=35818
```

**Delta + Native Spill** — repeated `pytest` runs collapse pre-existing failures so new regressions stand out, while refusing to spill secrets:

```text
[tt:delta +1 NEW | 0 FIXED | 12 PRE-EXISTING]
[tt:pre_existing collapsed (12): test_old_1, test_old_2, test_old_3, test_old_4, test_old_5, test_old_6, +6 more]
____ test_new_regression ____
tests/test_new.py:42: in test_new_regression
E   ValueError: boom_regression
[full output: .trimtok/spill/pytest_a1b2c3d4e5.log (102L, 2.8KB) — use read_file/grep only if needed]
```

<a id="architecture"></a>
## Architecture

Thin host adapters talk to a shared Rust + Python core and a single local data directory (`~/.trimtok`):

<p align="center">
  <img src="docs/architecture-dark.svg" width="100%" alt="trimtok v6.1 architecture: thin host adapters, universal Rust core, local SQLite WAL + Zstd vault, guards, and zero-LLM handoff" />
</p>

Every fold writes the lossless original before emitting a `#ref`. Credentials (`.env`, private keys, `AKIA`, `gh*`, `sk-`, `AIza`, `xox*`, `eyJ`, `Bearer`, key/value secrets via **full linear scan** in Rust), edit patches, and instruction playbooks (`SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`) pass through verbatim. `guard-check` stops agents from writing `[tt:...]` stubs back into source files; `prefix_guard` warns before mid-thread edits to prompt-prefix configs at `>=80k` ctx.

## What It Compresses

| Workload | Mechanism | Kept Intact |
| :--- | :--- | :--- |
| **Repeated test runs** | Delta-Against-Last-Green (SQLite WAL) + duplicate-root traceback clustering | New regressions, representative trace, assertion diffs |
| **Large source files** | AST skeleton (`>=32 KB / 800L` in `read-gate`), lockfile gate, dedupe (`slice_bytes` telemetry) | Targeted slices, imports, signatures, `LINE|` anchors |
| **Tracebacks & error logs** | Framework frame pruning + fault-signature & `[template ×N]` folding | Entry point, user frames, crash site, raw C2 log faults |
| **Search output** | File-grouped hit folding, shared `@prefix`, `<=8.8 KB` cap | First/last hits, definitions, errors, exact paths, `#ref` |
| **JSON & envelopes** | Lossless TOON v2, envelope unwrapping, valid-JSON noise pruning | Round-trip parsed equality and sibling metadata |
| **Web pages & CLI noise** | Markdown de-bloat, tracking-URL strip, `cmd_filter` (`git`, `npm`, `docker`, `ls`, ...) | Headings, tables, code fences, diffs, errors, `#ref` |
| **Spill & Vault** | Atomic `.trimtok/spill/` (auto `.git/info/exclude`, secret refusal) + SQLite WAL/Zstd `#ref` | Byte-exact local recall (`read_file`, `retrieve`, `exec`) |
| **Prefixes & handoffs** | `kv-lock`, `prefix_guard`, zero-LLM secret-redacted `handoff` (`<=4.8 KB`) | Constraints, open/resolved errors, file/line anchors, live `#refs` |

<a id="benchmarks"></a>
## Verified Benchmarks

Measured locally on 2027-01-02 (`v6.1.0`, Windows 11, CPython 3.14, Rust `trimtok-core` + `trimtok-hook`):

| Suite | Command | Result |
| :--- | :--- | :--- |
| **32-payload honesty audit** | `python eval/audit_honesty.py` | **72.53% proven** (`823,488 / 1,135,441 chars`), **0 unproven** |
| **Live latency guard** | `python eval/eval_real.py` | **72.53%** reduction, `0` gate fails (`5` policy files verbatim at 0%) |
| **Bug-locate accuracy** | `python eval/fix_accuracy.py` | **8 / 8 (100.0%)** at **67.3% saved** (`69,105 → 22,572 tok`) |
| **Decision equivalence** | `python eval/decision_eval.py` | **PASS**: `3 / 3` scenarios, `9 / 9` critical tokens (`91.2%` mean reduction) |
| **Hook parity oracle** | `python rust/hook-parity/check.py` | **183 / 183 identical** across `68` scenarios |
| **Rust workspace tests** | `cargo test --manifest-path rust/Cargo.toml` | **51 passed, 0 failed** (`31 trimtok-core`, `20 trimtok-hook`) |
| **Python regression suite** | `python -m pytest tests/ -q` | **480 passed, 1 skipped** |

> Run `python -m trimtok cost --days 7` for end-to-end net tokens (including follow-up reads and `ccr_exec` output) or `python -m trimtok gain --days 7` for per-shape breakdowns. Instruction playbooks deliberately pass through at 0% (`gate=passthrough_policy`).

<a id="comparison"></a>
## How trimtok Compares

| Tool | Layer | No LLM in Hot Path | Lossless `#ref` Recall | Compute Over Vault |
| :--- | :--- | :---: | :---: | :---: |
| **trimtok** | Rust core + host hooks + CLI + stdio MCP | Yes | Yes (SQLite WAL + Zstd) | Yes (`ccr_exec` / `exec`) |
| **RTK** | Rust CLI proxy for shell commands | Yes | No (one-way filter) | No |
| **Headroom** | Local API proxy / library | Mixed | Partial | No |
| **Context-Mode** | Sandboxed exec + session search plugin | Yes | Session index | Sandboxed exec |
| **Caveman** | Output-terseness skill + input reducers | Yes | No | No |
| **LLMLingua** | Small-LM prompt compressor | No | No | No |

Full trade-offs (including where learned compressors beat trimtok on dense prose): **[docs/COMPARISON.md](docs/COMPARISON.md)**.

<a id="cli--mcp"></a>
## CLI & MCP Toolbelt

```bash
# Recall & search from ~/.trimtok vault (accepts '#c1' or bare 'c1' in ccr_exec)
python -m trimtok retrieve "#c1" errors
python -m trimtok retrieve "#c1" --grep "Timeout"
python -m trimtok retrieve "#c1" --offset 120 --limit 40
python -m trimtok search "AssertionError in auth"
python -m trimtok exec "#c1" --code "import json, os; print(len(json.load(open(os.environ['TRIMTOK_PAYLOAD']))))"

# Session handoff, wrapping, compression & prefix locking
python -m trimtok handoff --last --goal "Ship next milestone"
python -m trimtok wrap -- pytest tests/
python -m trimtok compress build.log --command "cargo build"
python -m trimtok kv-lock system_prompt.md

# Health, accounting, write-safety guard & retention
python -m trimtok doctor --json
python -m trimtok guard-check ~/.agents/skills --json
python -m trimtok gain --days 7
python -m trimtok cost --days 7
python -m trimtok purge --older-than 168 --max-mb 50
```

Stdio MCP (`agy-plugin/mcp_config.json`) exposes two stdlib-only tools over `~/.trimtok`: `batch_search` (up to 20 concurrent queries, 8.8 KB cap + `#ref`) and `ccr_exec` (recipes `json-peek`, `jsonl-stats`, `first-error`, `test-summary` or custom Python over `$TRIMTOK_PAYLOAD`).

<a id="faq"></a>
## FAQ

**Is trimtok lossy?** No. Originals are stored byte-for-byte in `~/.trimtok/trimtok_ccr_v2.sqlite3` (7-day default TTL) before any `#ref` is emitted, and optionally in `.trimtok/spill/`.

**Does it need an API key, daemon, or internet?** No — everything runs in-process with zero network calls and zero open ports.

**What if a payload is slow to parse?** Monotonic 200 ms guard inside regex/AST loops plus a 1.5 s fail-open timeout in `trimtok-hook`'s `read-gate` fallback — on expiry, raw bytes pass through untouched.

**Is it safe with credentials?** Yes. Rust performs a full linear scan (no head/tail blind spots) for `.env`, private keys, `AKIA`, `gh*`, `sk-`, `AIza`, `xox*`, `eyJ`, `Bearer`, and key/value secrets. Matched payloads stay verbatim and are never written to spill files.

## Documentation & Ecosystem

- **[docs/INSTALL.md](docs/INSTALL.md)** · **[agy-plugin/README.md](agy-plugin/README.md)** · **[docs/COMPARISON.md](docs/COMPARISON.md)** · **[CHANGELOG.md](CHANGELOG.md)** · **[llms.txt](llms.txt)**

| Tool | Hub | Role |
| :--- | :--- | :--- |
| **[trimtok](https://github.com/StxyuP/trimtok)** | `~/.trimtok` | In-process context shield, write-safety guard, lossless `#ref` vault |
| **[MemCore](https://github.com/StxyuP/memcore)** | `~/.memcore` | Markdown + Git personal brain, SQLite FTS5 trigram index, 3-tool MCP |
| **[Skill Proof](https://github.com/StxyuP/skill-proof)** | `~/.agents/skills` | Deterministic stdlib skill router and canonical vault |

## License

MIT — see [LICENSE](LICENSE).
