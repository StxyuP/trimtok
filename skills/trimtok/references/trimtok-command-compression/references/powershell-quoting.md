# PowerShell single-quote call operator

## The problem

agy wraps the hook's rewritten `CommandLine` into `powershell -Command "<your string>"`.

Any double quote inside your string terminates the PowerShell command early. A path like
`C:/Users/gugmn/...` is fine, but a flag like `"-v"` or a quoted argument breaks out of the
outer double-quoted string and causes a PowerShell parse error.

## The fix

Use PowerShell's call operator `&` with single-quoted arguments:

```
& 'C:\Path\To\python.exe' 'C:\Path\To\script.py' 'arg1' 'arg2'
```

Single-quoted strings in PowerShell are literal — no interpolation, no escape sequences. The
call operator `&` invokes the command. When agy wraps this whole thing in double quotes, the
single quotes inside are harmless because PowerShell treats them as literal string delimiters.

## Rules

1. **Always single-quote** every path and argument inside the rewritten command.
2. **Never interpolate** the command string inside double quotes.
3. **Never use backtick escaping** inside an already-double-quoted agy wrapper — it is fragile.
4. The rewritten command starts with `& ` followed by single-quoted tokens only.

## Example (correct)

```
& 'C:\Users\gugmn\AppData\Local\Programs\Python\Python314\python.exe' 'C:\...\agy_run_compressed.py' 'C:\...\cmd_....ps1' 'C:/Users/gugmn/Workspace'
```

## Example (broken — do not)

```
& "C:\Users\gugmn\AppData\Local\Programs\Python\Python314\python.exe" "..."
```

This breaks because agy's outer `powershell -Command "..."` sees the inner `"..."` as closing
the outer string.

## Detection

If a wrapped command produces a PowerShell parse error mentioning an unexpected token or a
missing closing quote, the rewritten command used double quotes where single quotes were
required.

