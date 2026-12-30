<p align="center">
  <img src="assets/hero-banner.svg" alt="trimtok — deterministic, lossless-retrievable context shield for AI coding agents" width="100%" />
</p>

<p align="center">
  <strong>Python 3.10+</strong> · <strong>Rust + PyO3 Core</strong> · <strong>Zero-LLM Hot Path</strong> · <strong><a href="LICENSE">MIT License</a></strong>
</p>

Coding agents burn most of their context window on passing test logs, repeated whole-file reads, and verbose tool output. **trimtok** is a deterministic, in-process Rust + Python context shield that strips noise while keeping every error, assertion diff, and line anchor intact — with zero LLMs in the hot path, zero network ports, and lossless local recall.

<p align="center">
  <a href="assets/demo.gif"><img src="assets/demo.gif" alt="trimtok read-gate live demo" width="88%" /></a>
</p>

## Before → After

### 1. Repeated Test Runs — Delta + Traceback Clustering + Native Spill (`2,883 B → 582 B`, `-79.8%`)

**Before** (`pytest` with 12 unchanged failures + 1 new regression):

```text
____ test_old_1 ____
tests/test_suite.py:1: in test_old_1
E   AssertionError: expected ok
... (11 more unchanged pre-existing failure blocks) ...
____ test_new_regression ____
tests/test_new.py:42: in test_new_regression
E   ValueError: boom_regression
```

**After** (unchanged failures collapsed, new regression kept verbatim, lossless full log on disk):

```text
[tt:delta +1 NEW | 0 FIXED | 12 PRE-EXISTING]
[tt:pre_existing collapsed (12): test_old_1, test_old_2, test_old_3, test_old_4, test_old_5, test_old_6, +6 more]
____ test_new_regression ____
tests/test_new.py:42: in test_new_regression
E   ValueError: boom_regression
[full output: .trimtok/spill/pytest_a1b2c3d4e5.log (102L, 2.8KB) — use read_file/grep only if needed]
```

### 2. Whole-File Reads — AST Read-Gate (`35.8 KB → 641 B`, `-98.2%`)

Reading an 814-line source file (`trimtok/report.py`) returns a line-anchored AST skeleton so the agent fetches only the exact lines it needs — or repeats the call once to read raw:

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

## Quick Start

```bash
git clone https://github.com/StxyuP/trimtok.git && cd trimtok && python scripts/install.py
python -m trimtok doctor --json
```

`scripts/install.py` installs Python dependencies, fetches prebuilt `abi3` Rust binaries (`trimtok_fast` and `trimtok-hook`, falling back to Cargo if needed), and wires `./agy-plugin` when `agy` is on `PATH`.

Optional extras and manual local builds:

```bash
# Tree-sitter AST skeletons beyond Python (TS/JS, Rust, Go, Java, C/C++, Bash, YAML, TOML, JSON)
python -m pip install tree-sitter tree-sitter-language-pack

# Build native Rust binaries from source (requires cargo)
python scripts/build_fast.py && python scripts/build_hook.py
```

## How It Works

- **In-process Rust + Python core (`trimtok-core`, `trimtok_fast`, `trimtok-hook`):** No LLM calls, no background daemon, no open ports. A monotonic 200 ms deadline guard ensures slow inputs fail open and pass through untouched.
- **Full linear secret scan (Rust & Python parity):** Scans the entire payload — never truncated at head/tail — for `.env` files, private keys, AWS `AKIA`, GitHub `gh*`, OpenAI/Anthropic `sk-`, Google `AIza`, Slack `xox*`, JWT `eyJ`, `Bearer` tokens, and key/value credentials. Secrets pass through verbatim and are never written to spill files.
- **Safe by default:** Instruction playbooks (`SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`) and edit patches bypass compression untouched. A write-safety guard (`guard-check`) prevents agents from writing `[tt:...]` stubs back into source files.

### Core Pipelines

| Pipeline | What It Does |
| :--- | :--- |
| **Delta-Against-Last-Green** | Tracks repeated test/build runs in SQLite WAL and collapses unchanged pre-existing failures so new regressions stand out. |
| **Traceback Clustering** | Groups duplicate-root pytest and Rust panics while preserving the representative trace and assertion diffs verbatim. |
| **Repeat & Template Folding** | Collapses repetitive log spam and progress bars with exact counts via Rust fast paths. |
| **AST Read-Gate & Dedupe** | Returns line-anchored skeletons for oversized reads and blocks redundant unchanged re-reads in active context. |
| **Native Spill-File & `#ref` Vault** | Offloads lossless originals to `.trimtok/spill/` (auto-added to `.git/info/exclude`) or local SQLite WAL + Zstd (`retrieve`, `exec`). |
| **KV-Cache & Zero-LLM Handoff** | Locks stable prompt prefixes (`kv-lock`, `prefix_guard`) and generates compact secret-redacted session handoffs (`handoff`). |

## Host Integrations

| Host | Surface | Setup |
| :--- | :--- | :--- |
| **Antigravity** | Native Rust hook (`trimtok-hook`) + stdio MCP (`batch_search`, `ccr_exec`) | `python scripts/install.py` or `agy plugin install ./agy-plugin` ([agy-plugin/README.md](agy-plugin/README.md)) |
| **Hermes Agent** | Native plugin hooks | Clone into `~/.hermes/plugins/trimtok`, then `hermes plugins enable trimtok` ([docs/INSTALL.md](docs/INSTALL.md)) |
| **Universal CLI / MCP** | Claude Code, Cursor, Codex CLI, Gemini CLI, OpenCode, Cline, Windsurf, Copilot | `python -m trimtok` (`wrap`, `compress`, `retrieve`, `exec`, `handoff`) ([docs/INSTALL.md](docs/INSTALL.md)) |

## Key Environment Flags

| Variable | Default | Effect |
| :--- | :--- | :--- |
| `TRIMTOK_DELTA` | `1` | Toggle Delta-Against-Last-Green suppression on repeated test/build runs (`0` to disable). |
| `TRIMTOK_SPILL` | `0` | Write lossless `.trimtok/spill/` files and append `[full output: ...]` footers (`1` to enable). |
| `TRIMTOK_EXACT_TOKENS` | `0` | Use `tiktoken` exact BPE counting instead of the sub-millisecond built-in estimator (`1` to enable). |

## Reproduce Benchmarks Locally

Run every audit and test suite directly against your local checkout — no synthetic-only numbers:

```bash
python eval/audit_honesty.py                 # Proven char reduction (0 unproven tolerance)
python eval/eval_real.py                     # Real-world corpus latency & accuracy gates
python eval/fix_accuracy.py                  # Bug-locate accuracy under compression
python eval/decision_eval.py                 # Critical failure-signal retention
python -m pytest tests/ -q                   # Python regression suite
cargo test --manifest-path rust/Cargo.toml   # Rust core & hook unit tests
```

## Docs & Ecosystem

- **Guides:** [docs/INSTALL.md](docs/INSTALL.md) · [agy-plugin/README.md](agy-plugin/README.md) · [docs/COMPARISON.md](docs/COMPARISON.md) · [CHANGELOG.md](CHANGELOG.md) · [llms.txt](llms.txt)
- **Companions:** [MemCore](https://github.com/StxyuP/memcore) (local Markdown + Git agent memory) · [Skill Proof](https://github.com/StxyuP/skill-proof) (deterministic skill router and vault)

## License

MIT — see [LICENSE](LICENSE).
