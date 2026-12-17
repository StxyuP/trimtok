# Install and wiring

trimtok is a local Python package distributed by `git clone` only — there is
no PyPI package, no wheel, and no installer to maintain. The code runs
in-process through two native integration paths and as a plain CLI everywhere
else. There is no server, no daemon, and no per-client registration step.

## 1. Clone and install the deps

```bash
git clone https://github.com/Stxyu-p/trimtok trimtok
cd trimtok
python -m venv .venv                    # optional but recommended on multi-Python boxes
# Windows: .venv\Scripts\activate   POSIX: source .venv/bin/activate
python -m pip install -r requirements.txt
```

That is all — on Windows + CPython 3.14 x86_64. `requirements.txt` carries the four runtime deps (`msgspec`,
`rapidfuzz`, `tiktoken`, `zstandard`) with the same floors the PyPI-era
`pyproject.toml` had.

### The Rust extension (`trimtok_fast`)

The extension owns Rust-only implementations for the selected hot paths and the six
ported pruner APIs: `group_directory_siblings`, `prune_unified_diff`, traceback pruning,
test-runner pruning, search-hit grouping, and structural folding. Those APIs have no
Python implementation fallback. Python remains the orchestrator, policy and guard layer;
`skeleton.py` deliberately uses CPython `ast`. `trimtok/signals.py` also retains functional
backend choices: `_BPE_PAT` when `tiktoken` is unavailable and stdlib `json` when
`msgspec` is unavailable or rejects the input. These are not fallbacks for Rust-owned
pruners.

The repo vendors exactly one prebuilt binary, `trimtok_fast.cp314-win_amd64.pyd`
(CPython 3.14, Windows x86_64). On another CPython version or platform the first import
fails with:

```text
ImportError: trimtok_fast extension missing for this CPython/platform.
Build it: python scripts/build_fast.py  (needs cargo: https://rustup.rs)
— is_exempt/value-line/slot-sub have no Python fallback.
```

Build it for your interpreter (needs a Rust toolchain from
<https://rustup.rs>, then a C linker — MSVC on Windows, cc on POSIX):

```bash
python scripts/build_fast.py
python -c "from trimtok import trimtok_fast; print(trimtok_fast.is_exempt('port 8080'))"
```

The script runs `cargo build --release -p trimtok_fast` in the `rust/` workspace
(`trimtok-core` holds the pure logic, `trimtok_fast` is the pyo3 adapter) and
copies the artifact from `rust/target/release/` into `trimtok/` under your
interpreter's `EXT_SUFFIX` name
(e.g. `trimtok_fast.cpython-313-x86_64-linux-gnu.so`). Until it exists,
`import trimtok` raises — that is deliberate, not a bug to work around by
deleting the import.

For the test suite add `requirements-dev.txt` (it includes `requirements.txt` plus `pytest`).

Optional extra: `python -m pip install tree-sitter tree-sitter-language-pack`
enables AST skeletonization for JS/TS, Go, Rust, Java, C/C++, C#, Bash,
YAML, TOML and JSON beyond Python. There is deliberately no Docker image,
Homebrew formula, or npm package: compression runs in-process inside the
agent's own hook or CLI invocation, so there is no daemon and no port to
containerise or wrap.

### Upgrading

```bash
cd trimtok
git pull
python -m pip install -r requirements.txt   # no-op when nothing changed
```

There is no `pip install trimtok` anymore. If an old install is on your PATH,
remove it (`pip uninstall trimtok` / `pipx uninstall trimtok` /
`uv tool uninstall trimtok`) so the stale console script does not shadow
`python -m trimtok`.

## 2. What running trimtok creates

| What | Where |
| --- | --- |
| The CCR store (SQLite WAL + Zstd, created on first compress) | `~/.trimtok/trimtok_ccr_v2.sqlite3` |
| Usage / audit telemetry (JSONL) | `~/.trimtok/usage.jsonl`, `~/.trimtok/audit.jsonl` |
| Nothing else | No PATH edit, no service, no environment variables |

Check health any time with `python -m trimtok doctor --json` (SQLite
integrity, FTS5 sync, telemetry, CCR retention cap vs measured put rate).

## 3. Native paths (automatic, in-path compression)

| Host | Integration | What you get |
| --- | --- | --- |
| **Hermes** | Plugin in `~/.hermes/plugins/trimtok` (see guide below) | Hooks on every terminal/tool result, write-safety `pre_tool_call` guard, native `trimtok_retrieve` / `trimtok_exec` tools, optional `context.engine: "trimtok"` compaction. |
| **Antigravity** | Bundled hook plugin in `agy-plugin/` (`agy plugin install ./agy-plugin`) | `PreInvocation` cache/context tips, `PreToolUse` read gate + command wrapping, write-back stub guard. |

Hermes plugin setup:

```bash
git clone https://github.com/Stxyu-p/trimtok ~/.hermes/plugins/trimtok
hermes plugins enable trimtok
```

Set `context.engine: "trimtok"` in `~/.hermes/config.yaml` to replace lossy
LLM history summarization with the deterministic 3-tier CCR compaction
engine. Plugin keys mirror `plugin.yaml` (`guard_ms`, `min_chars`,
`toon_mode`, `ccr_ttl_hours`, `ccr_max_entries`, `ccr_max_bytes`, ...).

Hermes loads plugin code from its own snapshot, not from the plugins
directory, so after editing or pulling you must rebuild/reinstall the
plugin before the change is live. Confirm the running version from the
newest `~/.trimtok/usage.jsonl` row (`"version"` field) — a subprocess
import always re-reads disk and proves nothing about the live process.

## 4. Everywhere else: the CLI

OpenCode, Claude Code, Cursor, Codex, Gemini CLI, Windsurf, VS Code, Cline
and any other host use the same CLI. Run it as `python -m trimtok` from the
clone (or add the clone root to `PYTHONPATH`). Wire whatever your host
supports:

```bash
python -m trimtok compress build.log --command "cargo build"   # file or stdin
python -m trimtok wrap -- pytest -q                            # run + compress output
python -m trimtok retrieve "#c1..." errors                     # pull a slice back
python -m trimtok exec "#c1..." --code "import json,os;print(len(json.load(open(os.environ['TRIMTOK_PAYLOAD']))))"
python -m trimtok gain --days 7                                # what it actually saved
```

-Shell aliases/`python -m trimtok rewrite -- <cmd>` give pre-execution flag
rewriting on hosts without a pre-exec hook.

## 5. Verify

```bash
python -m trimtok doctor --json     # store integrity, FTS sync, telemetry health
python -m trimtok status            # store path, chunk count, savings
python -m trimtok compress README.md
python -m trimtok gain --days 1     # savings from your own telemetry
```

## 6. Uninstall / cleanup

There is no registration to remove. Delete the store and telemetry, then
delete the clone:

```bash
python -m trimtok purge --older-than 24   # or bare `python -m trimtok purge` to clear the store
rm -rf ~/.trimtok                          # optional: store + telemetry
rm -rf trimtok                             # the clone itself
```

For the Hermes plugin, also remove `~/.hermes/plugins/trimtok` and disable
it in config; for Antigravity, `agy plugin uninstall` (or remove the
plugin directory).

## 7. Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| Savings are 0 on this host | No native hook registered (Hermes/Antigravity only) | Use `python -m trimtok wrap`, or install the Hermes plugin / agy-plugin |
| `#ref` resolves to `(expired)` | Entry cap evicted it before TTL | Raise `ccr_max_entries` (default 5000); `python -m trimtok doctor` warns with the measured retention window |
| Store grows without bound | Nothing purges it automatically | `python -m trimtok purge --older-than <hours>` or `--max-mb` |
| Doctor reports corrupt payloads | Legacy blob-as-text rows | `python -m trimtok purge --corrupt` |
| `ImportError: trimtok_fast extension missing...` on import | The vendored `.pyd` is CPython 3.14 / Windows x86_64 only; Rust-owned pruner APIs and selected hot paths have no Python implementation fallback | Install Rust (<https://rustup.rs>) then run `python scripts/build_fast.py` — see "The Rust extension" in section 1 |
