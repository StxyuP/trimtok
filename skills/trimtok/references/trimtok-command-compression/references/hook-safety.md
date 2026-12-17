# Fail-open hook skeleton

## The contract

The agent's `PreToolUse` hook must emit exactly one JSON decision to stdout and exit 0. If the hook
throws, exits nonzero, or emits invalid JSON, the agent treats it as a hard block and refuses the
tool call.

## Skeleton

```python
import json, sys

def _emit(decision):
    print(json.dumps(decision))
    sys.exit(0)

def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        _emit({"decision": "allow"})
        return

    try:
        tool_call = payload.get("toolCall", {})
        name = tool_call.get("name", "")
        args = tool_call.get("args", {})

        # Only intercept run_command
        if name != "run_command":
            _emit({"decision": "allow"})
            return

        command = args.get("CommandLine", "")
        cwd = args.get("Cwd", ".")

        # Skip rules
        if _should_skip(command):
            _emit({"decision": "allow"})
            return

        # Rewrite
        rewritten = _rewrite(command, cwd)
        _emit({"decision": "allow", "overwrite": {"CommandLine": rewritten}})

    except Exception:
        # Fail-open: never block the agent on our bug
        _emit({"decision": "allow"})

if __name__ == "__main__":
    main()
```

## Rules

1. **Every code path exits via `_emit`.** No fall-through, no unhandled exceptions.
2. **`try/except` wraps the entire body.** Any unexpected error returns `allow`.
3. **Never emit `deny` or `modify` without `overwrite`.** If you want to change behavior, always pair it with an `overwrite`.
4. **Do not log to stderr in production.** Diagnostic output on stderr can corrupt the agent's JSON parse of stdout.
5. **One decision per invocation.** Do not emit multiple JSON objects.

## _should_skip

Delegate to `references/skip-list.md` patterns. Return `True` for any command that is
interactive, streaming, long-running, or already mentions trimtok.

## _rewrite

Delegate to `references/powershell-quoting.md` for the PowerShell call-operator format. The
rewritten command must:

- Start with `& ` (call operator)
- Single-quote every path and argument
- Preserve the original working directory as the final argument

