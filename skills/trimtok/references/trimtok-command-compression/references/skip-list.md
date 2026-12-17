# Commands that must never be wrapped

## Detection patterns

Skip wrapping (return {"decision": "allow"} unchanged) when the command string contains any of:

| Pattern | Reason |
|---------|--------|
| npm run dev | Long-running dev server; never exits. |
| --watch | File watcher; never exits. |
| Start-Process | Spawns a detached process; caller does not wait. |
| Read-Host | Reads interactive stdin; deadlocks. |
| tail -f / tail --follow | Streams forever; never exits. |
| git commit without -m / --message | Opens an editor; interactive. |
| git rebase -i | Interactive rebase; needs stdin. |
| python -i | Interactive REPL; never exits. |
| trimtok | Already mentioning trimtok; prevents double wrapping. |
| | (pipe) with downstream consumer expecting raw output | Compression alters byte stream; downstream tools may break. |
| > / >> (redirection) | Compression output goes to stdout, not the redirect target. |
| && / ; (compound commands) | Only the first verb is extracted; the rest is lost. |

## Extraction order

1. Strip leading VAR=$(...), VAR="...", VAR=... chains before extracting the command verb.
2. Skip -C and its path argument (e.g. git -C <path>), then extract the first non-flag token as the verb.
3. Reject shell grammar tokens ({, }, (, [[, if, for, while, case, do, then) as programs.

## Example

npm run dev --watch → matches npm run dev AND --watch → skip.
git -C C:/repo commit → skip because git commit without -m.
git -C C:/repo log --oneline -5 → safe to wrap (read-only, exits).

