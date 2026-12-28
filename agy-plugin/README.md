# trimtok — Antigravity plugin

Makes Antigravity CLI actually use [trimtok](../README.md) via deterministic
hooks instead of going through the CLI by hand.

## What it does

| Lever | Deterministic? | What happens |
| --- | --- | --- |
| `PreInvocation` context & cache guard (`bin/trimtok-hook pre-invocation`, port of `agy_pre_invocation.py`) | **yes** | Emits 0-model-token inline copy-ready command cards (`user_markdown`: `/trimtok-handoff` & `/compact`) at 100k/160k context, 4m–5m cache-TTL pre-warning, and >=5m cold-cache alerts; auto-rearms after `/compact` |
| `PreToolUse` read gate (`bin/trimtok-hook read-gate`, port of `agy_pre_read_gate.py`) | **yes** | Full-res Vision/media bypass; lockfile & giant single-line (>20 KB) CCR gates; contiguous-union & sub-slice read dedupe; whole-file Auto-Skeleton (code + Markdown/JSON/YAML/TOML) with CCR ref |
| `PreToolUse` router (`bin/trimtok-hook pre-tool-use`, port of `agy_pre_tool_use.py`) | **yes** | Cross-platform `run_command` compression wrapper (incl. `Get-ChildItem`/`gci`/`Select-String`/`sls`), ANSI/CR cleanup, hard `<=8.8 KB` UTF-8 inline cap with CCR ref, default `CI=1`; write-invalidation, `[tt:...]` stub write-back guard, and prefix-edit cache guard (>=80k); search dedupe; `read_board` default cap (`limit=25`); idempotent subagent budget rule |
| `MCP batch_search` & `ccr_exec` (`mcp_config.json` → `scripts/agy_batch_mcp.py`) | **yes** *(model-invoked)* | `batch_search` runs up to 20 read-only queries (`text`, `regex`, `glob`, allowlisted `git`) concurrently under `<=8.8 KB` UTF-8 cap + CCR `#ref`; `ccr_exec` runs built-in recipes (`json-peek`, `jsonl-stats`, `first-error`, `test-summary`) or custom Python over `$TRIMTOK_PAYLOAD` |
| `skills/trimtok-compress` & `skills/trimtok-handoff` | model-driven | Compress big files / tool results first with CCR `#ref`, or hand off into a fresh chat using the anchored zero-LLM spine (optional 1-shot semantic note, no tool loop) |

Antigravity hooks cannot rewrite a tool result *after* it ran (`PostToolUse`
returns `{}`), so `PreToolUse.overwrite` is the only deterministic lever — that
is what the hook uses.

## Install

Recommended (downloads prebuilt binaries for Windows x86_64, macOS arm64/x86_64, or Linux x86_64, installs Python deps, and registers the plugin):

```bash
python scripts/install.py
```

Manual plugin registration (if binaries are already present or built from source):

```bash
agy plugin validate --strict ./agy-plugin
agy plugin install ./agy-plugin
agy plugin list
```

The compressor core is the `trimtok` package/CLI (`python -m trimtok` from a
git clone; see `docs/INSTALL.md`); this plugin adds the Antigravity lifecycle
hooks below.

To build the native hook binary from source instead of using a prebuilt release,
run `python scripts/build_hook.py` (needs Rust). It copies the binary to
`agy-plugin/bin/trimtok-hook.exe` on Windows (`bin/trimtok-hook` elsewhere);
`hooks.json` runs `bin/trimtok-hook pre-invocation`, `bin/trimtok-hook pre-tool-use`,
and `bin/trimtok-hook read-gate` with paths relative to the plugin directory.

## Verify it is working

```bash
# 1. hook is loaded
agy -p "run: git status"        # then inside the TUI: /hooks

# 2. telemetry proves the hook fired (surface must be "agy-hook")
tail -3 ~/.trimtok/usage.jsonl

# 3. savings
trimtok gain --days 1
```

A wrapped command writes a row like:

```json
{"hook":"terminal","surface":"agy-hook","cmd":"git","gate":"ok",
 "before":48120,"after":3120,"saved":45000,"shape":"repeat","version":"5.15.0"}
```

## Safety

- Fails open: any hook error, bad stdin or unknown tool emits
  `{"decision":"allow"}` and exits 0. (Antigravity blocks a tool call when a
  hook fails, so this matters.)
- Skips interactive / long-running / streaming commands: `npm run dev`,
  `* --watch`, `Start-Process`, `Read-Host`, `tail -f`, `git commit` without
  `-m`, `git rebase -i`, `python -i`, …
- Skips anything already mentioning `trimtok` (no double wrapping).
- Kill switches: `TRIMTOK_AGY_DISABLE=1` (all), `TRIMTOK_AGY_WRAP=0` (command wrap), `TRIMTOK_AGY_READ_GATE=0` (read gate), `TRIMTOK_AGY_DEDUPE=0` (read/search dedupe), `TRIMTOK_AGY_CACHE_GUARD=0` (PreInvocation + prefix guard), `TRIMTOK_AGY_SUBAGENT_HINT=0` (subagent prompt rule), `TRIMTOK_AGY_NO_CI=1` (disable default `CI=1`).
- Tune thresholds: `TRIMTOK_AGY_MIN_CHARS` (default `8192`), `TRIMTOK_AGY_COMPRESS_TIMEOUT_MS` (default `1500` ms fail-open cap), `TRIMTOK_AGY_READ_MIN_BYTES` (default `32768`), `TRIMTOK_AGY_READ_MIN_LINES` (default `800`), `TRIMTOK_AGY_MAX_BYTES` (default `8800`, `0` disables inline cap), `TRIMTOK_AGY_BATCH_MAX_BYTES` (default `8800`, `0` disables batch cap), `TRIMTOK_AGY_DUP_WINDOW` (default `15`), `TRIMTOK_AGY_PREFIX_GUARD_CTX` (default `80000`).

## Known limits

- Output is buffered until the command finishes (needed to compress it), so
  long builds lose live streaming — that is why they are skipped by default.
- The nested PowerShell adds ~0.5–1s of startup per wrapped command.
- PowerShell-native exit codes survive; PowerShell *cmdlet* failures inside a
  successful script are reported as `exit 0` (same as Antigravity itself).
