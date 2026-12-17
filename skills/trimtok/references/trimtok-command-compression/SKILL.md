---
name: trimtok-command-compression
category: software-development
description: Compress CLI command output via agent PreToolUse hooks.
version: 1.0.0
author: mika
license: private
metadata:
  hermes:
    tags: [trimtok, agy, pretooluse, hook, compression, cli]
    related_skills: [context-compression-maintenance]
---

# Trimtok command compression via agent hooks

## When to use

An external CLI agent (agy, Codex, or similar) has tool execution (`run_command`) but does not call trimtok itself. You want its terminal output compressed before it enters context, deterministically and without relying on the model to remember to compress.

Use this when the agent's `PreToolUse` hook can intercept `run_command` and emit an `overwrite` that replaces the raw command with one piped through trimtok.

## Always-on rules

- **Fail-open, never fail-closed.** Any hook error, bad stdin, unknown tool, or trimtok failure must emit `{"decision": "allow"}` and exit 0. If the hook throws, the agent blocks the tool call — so the hook must never throw.
- **Preserve exit codes verbatim.** The wrapped command must surface the original process exit code, not trimtok's or PowerShell's. Do not swallow nonzero exits.
- **Skip interactive / streaming / long-running commands.** Do not wrap `npm run dev`, `* --watch`, `Start-Process`, `Read-Host`, `tail -f`, `git commit` without `-m`, `git rebase -i`, `python -i`, or anything that never returns or needs stdin. Return `{"decision": "allow"}` unchanged.
- **Skip anything already mentioning trimtok.** Prevents double wrapping.
- **PowerShell single-quote call operator.** When agy wraps your rewritten string into `powershell -Command "..."`, use `& 'exe' 'arg'` (single-quoted) so the call operator survives without quote-escaping hell. Never interpolate the command string inside double quotes.
- **One overwrite per hook invocation.** Emit exactly one `overwrite` decision; do not chain.
- **Log telemetry after compression succeeds.** Write a `usage.jsonl` row with `surface`, `cmd`, `gate`, `before`, `after`, `saved`, `hash`, `ms`, `version`. Do not log probe/test rows as production workload.
- **Do not compress under the min-chars threshold.** Default `TRIMTOK_AGY_MIN_CHARS=2048`. Below it, passthrough unchanged.
- **Align trimtok head-tail threshold with host spill budget.** Hermes spills terminal tool output at `clamp(ctx×4×0.15, 8,000, 100,000)` chars (boundary: 100,001) and `mcp_` tools at 50,001 chars. Since 5.13.0 trimtok no longer hardcodes this: `dedup.host_result_chars()` resolves explicit `host_result_chars` config > `TRIMTOK_HOST_RESULT_CHARS` env > Hermes `budget_for_context_window().default_result_size` > 100,000 default, and `_apply_host_budget()` in `trimtok/__init__.py` injects the host value on every tool result. If you fork an older build, port that chain — do not reintroduce a magic constant.

## Procedure

### Step 1 — Author the hook entry point

Create `scripts/agy_pre_tool_use.py` (or equivalent for the target agent). It reads the raw `PreToolUse` payload from stdin, decides whether to wrap, and emits one JSON decision to stdout:

```json
{"decision": "allow", "overwrite": {"CommandLine": "<rewritten>"}}
```

or, when skipping:

```json
{"decision": "allow"}
```

### Step 2 — Write the runner

Create `scripts/agy_run_compressed.py`. It receives the original command, cwd, and a temp script path, runs the command via PowerShell, captures stdout+stderr, compresses through `compress_terminal(cmd_stem, raw, min_chars)`, writes the uncompressed original to CCR, prints the compressed result, and exits with the original process's exit code.

### Step 3 — Register the hook

Create `hooks.json` mapping `PreToolUse:run_command` to the hook script, and a `plugin.json` manifest. Validate with the agent's plugin validator before installing:

```bash
agy plugin validate --strict ./my-plugin
agy plugin install ./my-plugin
agy plugin list
```

### Step 4 — Probe end-to-end

Run a noisy command through the hook (e.g. `python -m pip list`, `git log --stat -40`). Confirm:

1. The hook emits an `overwrite` decision.
2. The wrapped command runs and exits with the original code.
3. Output contains `[tt:terminal ...]` markers and a `#ref`.
4. A `usage.jsonl` row appears with `surface:"agy-hook"` and `gate:"ok"`.

### Step 5 — Clean probe rows

Remove synthetic probe rows from `~/.trimtok/usage.jsonl` before aggregating production telemetry. Do not count your own investigation payloads as clean workload.

## Pitfalls

| Pitfall | Why |
|---------|-----|
| `PostToolUse` returns `{}` only | The agent's `PostToolUse` schema returns an empty JSON object; you cannot modify a tool result after it ran. `PreToolUse.overwrite` is the only deterministic lever for rewriting command execution.
| Hook throws → agent blocks the call | agy (and similar agents) treat a hook exception as a hard block. Wrap the entire hook body in `try/except` and fail-open to `{"decision": "allow"}`.
| Double-quoted PowerShell string breaks | agy wraps `CommandLine` into `powershell -Command "<your string>"`. Double quotes inside your string terminate the PowerShell command early. Use `& 'path\to\exe' 'arg'` single-quoted call operator instead.
| Wrapping a streaming command hangs forever | `npm run dev`, `tail -f`, `git commit` (interactive) never exit. The hook buffers output until completion, so a never-returning command deadlocks the agent. Skip them.
| `npm run dev` with `--watch` looks like a build | Detect `--watch`, `dev`, `serve`, `Start-Process`, `Read-Host` in the command string before wrapping.
| Telemetry `after=0` on passthrough rows | `saved` must be `before - after`, not `1 - sum(after)/sum(before)`. Passthrough rows have `after=0`; the latter formula falsely scores them as 100% saved.
| Installed plugin copy is stale | agy copies the plugin into `~/.gemini/config/plugins/<name>/`. Reinstall after every edit; `plugin validate --strict` alone does not redeploy.
| Agent hooks/instruction files to force trimtok adoption | Do not rely on agent.md, rules/AGENTS.md, or hook mandates to make trimtok usable. If the compressor must be instructed in an agent instruction file to be used, it has not proven its value yet — improve trimtok's own compaction instead of leaning on the agent. |
| Two hooks both wrapping `run_command` | A second PreToolUse hook rewriting to `trimtok wrap` can win in a real AGY session; that CLI path stores CCR but never writes `usage.jsonl`, so telemetry stays empty. Let exactly one hook own `run_command` (remove it from the other hook's matcher) or route both through a runner that calls `_usage`. |
| Runner without `TRIMTOK_DATA_DIR` | A plugin hook process does not inherit MCP server env. `setdefault("TRIMTOK_DATA_DIR", <AGY vault>)` at module import keeps CCR + `usage.jsonl` out of Hermes's `~/.trimtok`. |
| `str(workspacePaths)[0]` as cwd fallback | That yields `"["`, not a path; PowerShell then fails with `WinError 267` and the runner logs nothing. Take `paths[0]` from the list and verify `Path(cwd).is_dir()` before use. |
| Windows plugin reinstall "Access is denied" | `agy plugin install` cannot move the installed copy aside while a file is locked. `agy plugin uninstall <name>` then reinstall; verify the installed script contains the patch. |
|| `agy --print-timeout 120` | The flag needs a duration unit (`120s`); a bare integer prints help and exits 2. |
|| `trimtok status` reads audit.jsonl (all-time, gate=ok only) but labels it "recent window" | FIXED — `status` now prints two separate lines: a usage-window line from `usage.jsonl`+`.1` (passthrough rows included, `after == before`) and an all-time audit line from `audit.jsonl`. Read `usage.jsonl` + `.1` for recent-window telemetry; `status`'s second line is the all-time audit. |
| Editing the workspace repo or `plugins/<name>/` does not change live behaviour | Hermes imports trimtok from a **snapshot** at `installs/<id>/environments/<env>/workspace/plugin-sources/trimtok-<hash>/`, not from `plugins/trimtok`. Copying into `plugins/` alone leaves every snapshot on the old bytes (verified: 3 snapshots still 5.9.8 after a plugins/ copy). Deploy = copy the changed `trimtok/*.py` + `pyproject.toml` into each snapshot, purge its `__pycache__`, and expect the new bytes only in a new session; `usage.jsonl`'s `version` field is the only proof of which build ran. |
| `state.db` stores each message ~17x (micro-compaction snapshots) | Querying intake or duplicate counts without deduping by `message_uid` inflates totals ~17x. Always `group by message_uid` or `select distinct message_uid` before counting or summing chars — otherwise phantom duplicates look like a leak.
| ~~`_HT_MIN_CHARS` hardcoded at 100,000 ignores host spill budget~~ FIXED in 5.12.0/5.13.0 | The old magic number is gone: `dedup.host_result_chars()` (explicit config > `TRIMTOK_HOST_RESULT_CHARS` > Hermes `budget_for_context_window().default_result_size`) feeds `_fold_headtail`, injected by `_apply_host_budget()` on every tool result. Keeps the failure mode on record so a fork does not regress to a constant: at ctx 128k Hermes spills at 76,800 chars, so any threshold above that passes output through to spill. |

## Intake measurement & duplicate verification

Before concluding that context is being re-read or that trimtok isn't catching duplicates, measure against ground truth:

1. **state.db (intake ground truth)** — Query `messages` where `role='tool'`, dedupe by `message_uid`, and sum `length(content)` per tool. Micro-compaction stores each message ~17x; without dedup you will see phantom duplicates and inflated intake.
   ```sql
   select message_uid, tool_name, max(length(content)) chars
   from messages
   where role='tool' and length(content) >= 200
   group by message_uid
   order by chars desc;
   ```

2. **usage.jsonl (compression ground truth)** — Read `~/.trimtok/usage.jsonl` + `.1`, group by `hash`, and count duplicates. Compare duplicate chars against total intake chars to get the real duplicate rate.

3. **Decision threshold** — If duplicate chars are under ~5% of intake, there is no intake leak to fix. Do not build dedup infrastructure for sub-5% noise.

4. **Cross-check** — state.db intake should roughly match usage.jsonl `before` sums for compressed surfaces. Large gaps mean a surface isn't being logged, not that it's being duplicated.

## Verification

- Run `agy plugin validate --strict ./<plugin>` — must report all skills/hooks/rules with no errors.
- `agy plugin list` must show the plugin `enabled: true`.
- End-to-end probe: compressed output shorter than input, `#ref` resolvable via `trimtok_retrieve`, exit code preserved.
- Telemetry row: `gate != "passthrough_small"` for inputs above threshold; `saved > 0`; `surface` identifies the agent.
- Read `usage.jsonl` + `.1` for production telemetry volume — `status` now prints the usage-window line and the all-time audit line separately; use the first for recent-window telemetry.

## Support files

- `references/powershell-quoting.md` — Single-quoted call operator rules and escaping edge cases for PowerShell `-Command` wrapping.
- `references/skip-list.md` — Command patterns that must never be wrapped (interactive, streaming, long-running, git write-without-message).
- `references/hook-safety.md` — Fail-open hook templates and `try/except` skeletons for PreToolUse entries.
- `references/intake-measurement.md` — state.db dedup queries and duplicate-rate decision threshold for verifying intake leaks.

*This skill governs the hook-and-runner integration layer. The trimtok compressor internals (lanes, detection, folding, CCR) live in `context-compression-maintenance`; do not duplicate that material here.*

