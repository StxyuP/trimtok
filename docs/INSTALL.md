# Install and wiring

trimtok is a local Python 3.10+ package backed by Rust binaries (`trimtok_fast`
`abi3` PyO3 extension and `trimtok-hook` native hook binary). It ships from
GitHub (`git clone` + `scripts/install.py`) with prebuilt cross-OS release
binaries — there is no PyPI package, no background daemon, and no open port.

## 1. Quick install (recommended)

```bash
git clone https://github.com/StxyuP/trimtok.git trimtok
cd trimtok
python scripts/install.py
```

`scripts/install.py` runs four steps:
1. Detects your OS/arch (`windows-x86_64`, `macos-arm64`, `macos-x86_64`, or
   `linux-x86_64`) and downloads matching prebuilt `abi3` `trimtok_fast` and
   `trimtok-hook` binaries from GitHub Releases (no Rust toolchain needed when
   a matching release asset exists).
2. Falls back to local Cargo builds (`scripts/build_fast.py` and
   `scripts/build_hook.py`) if no prebuilt asset matches your platform.
3. Installs the Python runtime dependencies from `requirements.txt`
   (`msgspec`, `rapidfuzz`, `tiktoken`, `zstandard`).
4. Registers `./agy-plugin` when `agy` is on `PATH` (skip with `--no-agy`).

Useful flags:

```bash
python scripts/install.py --tag v5.15.0        # Pin a specific release tag
python scripts/install.py --no-agy             # Skip Antigravity plugin install
python scripts/install.py --force-download     # Re-fetch release binaries
```

### Manual build from source

If you prefer building locally (requires Rust from <https://rustup.rs> and a C
linker — MSVC on Windows, `cc` on POSIX):

```bash
python -m pip install -r requirements.txt
python scripts/build_fast.py                   # builds trimtok/trimtok_fast.{pyd,abi3.so}
python scripts/build_hook.py                   # builds agy-plugin/bin/trimtok-hook[.exe]
python -c "from trimtok import trimtok_fast; print(trimtok_fast.is_exempt('port 8080'))"
```

The Rust extension owns Rust-only implementations for hot paths and the six
ported pruner APIs (`group_directory_siblings`, `prune_unified_diff`,
traceback pruning, test-runner pruning, search-hit grouping, and structural
folding). Python remains the orchestrator, policy, and guard layer;
`skeleton.py` uses CPython `ast`.

For running the test suite, install `requirements-dev.txt`.

Optional extra for Tree-sitter AST skeletons beyond Python (TS/JS, Go, Rust,
Java, C/C++, C#, Bash, YAML, TOML, JSON):

```bash
python -m pip install tree-sitter tree-sitter-language-pack
```

### Upgrading

```bash
cd trimtok
git pull
python scripts/install.py
```

If an old PyPI install is still on your `PATH`, remove it
(`pip uninstall trimtok` / `pipx uninstall trimtok` /
`uv tool uninstall trimtok`) so it does not shadow `python -m trimtok`.

## 2. What running trimtok creates

| What | Where |
| --- | --- |
| The CCR vault (SQLite WAL + Zstd + 16 KB-capped FTS5 BM25) | `~/.trimtok/trimtok_ccr_v2.sqlite3` |
| Usage / audit telemetry (JSONL) | `~/.trimtok/usage.jsonl`, `~/.trimtok/audit.jsonl` |
| Nothing else | No service, no background daemon, no open ports |

Check health any time with `python -m trimtok doctor --json` (SQLite
integrity, FTS5 sync, Antigravity hook binary checks, and telemetry health).

## 3. Native host integrations

| Host | Integration | What you get |
| --- | --- | --- |
| **Antigravity** | Bundled plugin in `agy-plugin/` (`python scripts/install.py` or `agy plugin install ./agy-plugin`) | Native Rust `bin/trimtok-hook` (`pre-invocation`, `pre-tool-use`, `read-gate` at `32 KB / 800L`, `MIN_CHARS=8192`, `1.5s` fail-open cap), write-back stub guard, plus zero-dep stdio MCP (`batch_search`, `ccr_exec`). See [agy-plugin/README.md](../agy-plugin/README.md). |
| **Hermes Agent** | Plugin in `~/.hermes/plugins/trimtok` | Hooks on terminal/tool results, write-safety `pre_tool_call` guard, native `trimtok_retrieve` / `trimtok_exec` tools, and optional deterministic `context.engine: "trimtok"`. |

Hermes plugin setup:

```bash
git clone https://github.com/StxyuP/trimtok.git ~/.hermes/plugins/trimtok
hermes plugins enable trimtok
```

Optional Hermes settings live under `plugins.entries.trimtok.settings` in
`~/.hermes/config.yaml` (keys mirror `plugin.yaml`: `guard_ms`, `min_chars`,
`toon_mode`, `ccr_ttl_hours`, `ccr_max_entries`, `ccr_max_bytes`, ...). Set
`context.engine: "trimtok"` to replace lossy LLM history summarization with the
deterministic 3-tier CCR compaction engine.

Hermes loads plugin code from its own snapshot, so after pulling or editing
rebuild/reinstall the plugin before changes go live, and confirm the running
version from the newest `~/.trimtok/usage.jsonl` row (`"version"` field).

## 4. Everywhere else: the CLI

Claude Code, Cursor, Codex CLI, Gemini CLI, OpenCode, Cline, Windsurf, and VS
Code Copilot use the same CLI (`python -m trimtok` from the clone, or add the
clone root to `PYTHONPATH`):

```bash
python -m trimtok compress build.log --command "cargo build"   # file or stdin
python -m trimtok wrap -- pytest -q                            # run + compress output
python -m trimtok retrieve "#c1" errors                        # pull a slice back
python -m trimtok exec "#c1" --code "import json,os;print(len(json.load(open(os.environ['TRIMTOK_PAYLOAD']))))"
python -m trimtok gain --days 7                                # savings by shape/tool/cmd
python -m trimtok cost --days 7                                # net tokens + est. runway multiplier
```

Shell aliases built on `python -m trimtok rewrite -- <cmd>` give pre-execution
flag rewriting on hosts without a pre-exec hook.

## 5. Verify

```bash
python -m trimtok doctor --json     # store integrity, FTS sync, hook paths, telemetry
python -m trimtok status            # store path, chunk count, savings
python -m trimtok compress README.md
python -m trimtok gain --days 1     # savings from your own telemetry
python -m trimtok cost --days 7     # net tokens after overhead, follow-ups, and exec output
```

## 6. Uninstall / cleanup

Delete the store and telemetry, then remove the clone:

```bash
python -m trimtok purge --older-than 24   # or bare `python -m trimtok purge` to clear the store
rm -rf ~/.trimtok                          # optional: store + telemetry
rm -rf trimtok                             # the clone itself
```

For the Hermes plugin, remove `~/.hermes/plugins/trimtok` and disable it in
config; for Antigravity, run `agy plugin uninstall` (or remove the plugin
directory).

## 7. Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| Savings are 0 on this host | No native hook registered (Antigravity/Hermes only) | Use `python -m trimtok wrap`, or install `agy-plugin` / Hermes plugin |
| `#ref` resolves to `(expired)` | Entry cap evicted it before TTL | Raise `ccr_max_entries` (default 5000); `python -m trimtok doctor` warns with the measured retention window |
| Store grows without bound | Nothing purges it automatically | `python -m trimtok purge --older-than <hours>` or `--max-mb` |
| Doctor reports corrupt payloads | Legacy blob-as-text rows | `python -m trimtok purge --corrupt` |
| `ImportError: trimtok_fast extension missing...` | Prebuilt `abi3` binary not downloaded or built for this OS/arch | Run `python scripts/install.py` (or install Rust from <https://rustup.rs> and run `python scripts/build_fast.py`) |
| Windows `cmd /c` hook fails with `'bin' is not recognized` | Forward slash `bin/trimtok-hook` in `agy-plugin/hooks.json` | Use backslash `bin\trimtok-hook` on Windows (checked by `trimtok doctor`) |
