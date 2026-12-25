# eval — the real-payload scoreboard

No mocks, no synthetic text. Every payload in `corpus/` records its `origin` (the file
path it was read from or the exact command that produced it), so any number here can be
traced back and re-derived.

```
python eval/eval_real.py --label x     # measure, writes eval/result-x.json
python eval/audit_honesty.py           # claimed vs proven chars (announce + recover + patch-safe)
python eval/fix_accuracy.py            # 8-task bug-locate accuracy over real modules
python eval/decision_eval.py           # critical action-token retention across 3 failures
```

`eval_real.py` calls the same entry points Hermes calls (`compress_terminal`,
`compress_tool_result`) with a real `Deadline(200)` per payload, and points
`HOME` at a throwaway dir so the store (`~/.trimtok`) never touches real telemetry.

## What the numbers mean

**Reduction** = `sum(saved)/sum(before)` over the corpus. This corpus is deliberately
compressible-only (every payload >= 2KB, real logs and real source), so it reads much
higher than blended production traffic (9.5%). Use it for *deltas*, never as a headline.

## Accuracy gates (a payload with any failure is a defect, not a trade-off)

| gate | invariant |
|---|---|
| C1 | every line missing from the output is recoverable through a `#ref` that resolves |
| C2 | an error line may be hidden only if the header says `errors_hidden=N` and all N are retrievable |
| C3 | when both parse as JSON, they parse equal |
| C4 | every top-level `def`/`class` name survives (code outline invariant) |
| C5 | a read_file payload is byte-identical or replaced by content whose refs restore it |

Baseline at `v5.15.0` (32 payloads, 1,135,441 chars, 2026-12-25): **72.53%**
reduction (`823,487` chars saved), `19/32` touched, `0` gate failures, `5`
policy/instruction files kept verbatim at 0%. Every folded line is resolvable
through a `#ref`, patch-safe (`LINE|` ordering checked), and announced in the
output.

## Honesty audit & accuracy checks

```
python eval/audit_honesty.py      # claimed vs proven reduction (announce + recover + patch-safe)
python eval/fix_accuracy.py       # 8/8 (100%) locate accuracy at 65.3% token reduction
python eval/decision_eval.py      # 3/3 scenarios visible, 9/9 critical action tokens retained
```

- **SILENT LINE LOSS:** every hidden line must resolve via `#ref` (currently 0).
- **UNPROVEN REDUCTION:** claimed chars that fail announce, recovery, or
  patch-order checks (currently `0`).
- **PROVEN REDUCTION (`v5.15.0`):** `72.53%` claimed = `72.53%` proven
  (`823,487 / 1,135,441` chars).
