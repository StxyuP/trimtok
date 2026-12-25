---
name: trimtok-compress
description: >-
  Compress large tool results, files and terminal output with trimtok and pull
  the raw original back from CCR only when needed. Use before reading big files,
  after any tool result that looks like hundreds of lines, when the context is
  filling up, or when the user asks about token savings.
---

# Trimtok compression protocol

trimtok is a deterministic compressor with a lossless escape hatch: it shrinks
text and stores the untouched original in CCR (content-addressed store) under a
`#ref`. Markers in compressed text mean:

| Marker | Meaning |
| --- | --- |
| `[tt:terminal kind=… hidden=N #c2Ab]` | N lines were folded away; raw text is `#c2Ab` |
| `[repeated 1998x]` | 1998 identical lines collapsed |
| `[template ×12]` | 12 lines differed only in numbers/ids |
| `[@#ref] (xN = N lines)` | pointer to a folded block |

## Do this, in this order

1. **Big file, no question yet** → `trimtok compress <path> --tool read_file --min-chars 0`.
   The reply is a skeleton (signatures, headings, keys) plus a `#ref`. Then read
   only the line ranges you actually need.
2. **Huge tool result already in context** →
   `trimtok compress - --tool grep_search` (paste via stdin). JSON
   becomes a TOON table, grep hits become grouped-by-file, code becomes an AST
   skeleton.
3. **Noisy command you are about to run** → `trimtok wrap -- pytest -q` (or just
   run it: allowlisted commands are compressed by the plugin hook).
4. **Need a specific answer from a `#ref`** →
   `trimtok exec "#c2Ab" --code "import os,json;print(json.load(open(os.environ['TRIMTOK_PAYLOAD'])).keys())"`
   — only stdout returns.
5. **Need the raw lines** → `trimtok retrieve "#c2Ab" errors`, or
   `trimtok retrieve "#c2Ab" --grep "Traceback"`, or `--intent "<question>"`
   for ranked lines.

## Automatic Antigravity Plugin Hooks

When the Trimtok Antigravity plugin is enabled, deterministic lifecycle hooks run automatically:
- **PreInvocation:** emits 0-model-token UI tips (`user_markdown`) at 100k/160k context, 4m–5m cache-TTL pre-warnings, and >=5m cold-cache alerts; auto-rearms after `/compact`.
- **PreToolUse (`read_file` / `view_file`):** 100% full-res Vision/media bypass; CCR-backed lockfile & giant single-line (`>20 KB`) gates; contiguous-union read dedupe; whole-file Auto-Skeleton (code + Markdown/JSON/YAML/TOML). Repeat the same call once to override.
- **PreToolUse (`run_command`, writes, searches, `read_board`, `invoke_subagent`):** cross-platform noisy command wrapping; write cache-invalidation, `[tt:...]` stub write-back guard, and prefix-edit cache guard (`>=80k`); search dedupe; `read_board` default `limit=25`; concise subagent budget rule.
- **MCP `batch_search` & `ccr_exec` (`mcp_config.json`):** prefer `batch_search` over serial `Get-ChildItem`/`Select-String`/read-only `git` commands (up to 20 queries, concurrent, `<=8.8 KB` UTF-8 cap with lossless CCR `#ref`), and use `ccr_exec` (`json-peek`, `jsonl-stats`, `first-error`, `test-summary`, or custom `code`) to query huge `#ref` payloads without loading raw text back into context.
- **Kill switches:** `TRIMTOK_AGY_DISABLE=1` (all), `TRIMTOK_AGY_CACHE_GUARD=0`, `TRIMTOK_AGY_READ_GATE=0`, `TRIMTOK_AGY_DEDUPE=0`, `TRIMTOK_AGY_WRAP=0`, `TRIMTOK_AGY_SUBAGENT_HINT=0`.

## Rules

- Never compress a payload under 2KB — there is nothing to win.
- Never re-run a command or re-read a file to recover content you already have
  in a `#ref`.
- Never paste `[tt:...]` markers into files or commits; run `trimtok guard-check`
  before finishing a task that involved compression.
- `trimtok gain --days 7` answers "how much did this save?".
