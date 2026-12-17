# Real-payload benchmark (`eval/`)

Every optimisation claim must come from real captures, not hand-built fixtures. trimtok
ships that harness; treat it as a shared scoreboard.

## Files and their contract
- `eval/corpus/*.json` — one captured input per file: `id`, `kind` (`terminal` | `tool`),
  `tool`, `args`, `content`, `origin`, `chars`. **Read-only.** Adding a payload is the
  owner's call, not the optimiser's. A capture is not automatically production-representative:
  inspect `origin` and classify generated/deterministic fixtures as regression probes, not
  evidence for a production savings claim.
- `eval/eval_real.py` — the runner and the accuracy gates. **Read-only** (it is the
  thing that judges you).
- `eval/build_corpus.py` — corpus builder. **Read-only.**
- `eval/result-<label>.json` — output per run; keep the previous one so you can diff.

## Run
```bash
python tests/test_real_corpus.py  # standalone script; run directly, not unittest discover
TRIMTOK_DATA_DIR=<isolated-dir> python eval/eval_real.py --json <scratch-result.json> --quiet
```

Keep result artifacts outside the repo when tracked/protected eval files must remain
untouched. A standalone script may print its own check count while `unittest discover`
reports `Ran 0 tests`; the latter is not verification.

## Verify emitted output and latency

For any format-changing reducer, exercise the real public hook and inspect the final string. A successful encoder round-trip is insufficient if the callback prepends a CCR marker, legend, bucket header, or literal escape. Assert the marker's physical framing, decode only the body after the actual preamble, resolve every added ref to the exact original, and recompute token cost on the complete emitted string. Update both terminal and tool telemetry classifiers when introducing a new stats `kind`, then write/read a scratch `usage.jsonl` row to prove the value lands in the expected shape bucket.

For a micro path, compare fresh unique payloads (forcing distinct CCR writes) with repeated identical payloads (cache hit) and with the opt-out baseline. Report batch p50/p95 against the declared lane budget; do not use a warm repeated payload to claim the write path meets a latency target.

## Read the delta, not just the total
Diff per payload against the previous result, listing only what moved. A total that
rises while one large payload fell into `passthrough_timeout` is not an improvement.
```python
import json
new = {r['id']: r for r in json.load(open('eval/result-stepN.json'))['rows']}
old = {r['id']: r for r in json.load(open('eval/result-baseline.json'))['rows']}
for pid, r in new.items():
    o = old[pid]
    if r['saved'] != o['saved'] or r['fails'] or r['gate'] != o['gate']:
        print(f"{pid:28} {o['pct']:6.1f} -> {r['pct']:6.1f}  {o['gate']} -> {r['gate']}  {r['fails']}")
```

## Accuracy gates (all must be zero-fail before you report a number)
- C1 — every `#ref` the compressor *added* resolves in the CCR. Compare against refs
  already present in the raw payload (`refs_in(out) - refs_in(content)`) and only inside
  the emitted marker, or prose that legitimately contains `#` scores as a dead ref.
  A successful CCR write by itself is insufficient: extract the alias from the accepted
  sentinel grammar and assert the public `get`/`ccr_get` returns the exact original.
- C2 — any dropped fault line is announced (`errors_hidden=K` in the header) or kept.
- C3 — JSON payloads equal after decode/encode round-trip.
- C4 — Python payloads keep top-level def/class names.
- C5 — verbatim-or-ref: a payload is either untouched or fully recoverable.

## Semantic JSON equality versus source recoverability

C3 and C1/C5 answer different questions. A JSON→TOON→JSON round-trip can preserve every value while changing the original byte/line representation; that does **not** satisfy C1/C5 when the eval contract expects the original payload or every omitted source line to be recoverable through CCR. For terminal JSON strings that are emitted as a changed representation, either store the exact original in CCR and emit a resolver-supported ref, or leave the original unchanged. A TOON legend alone is not a retrieval reference.

After a candidate run, treat any `gate_fail_payloads > 0` as a blocked result even when aggregate savings rose and all unit tests pass. Inspect each failing row's `id`, `gate`, and `fails`; then use the named accuracy invariant to decide whether the transform or the evaluator contract is wrong. Never waive a recoverability failure merely because semantic decoding succeeds.

## Rules that keep the scoreboard honest
- One fresh `Deadline` per payload; a shared deadline expires after the first payload and
  makes every later row look like a timeout.
- Compare corpus reduction against `tests/test_real_corpus.py`, which walks the same corpus
  through the same entry points. Two independent paths agreeing (e.g. both 72.45%) is the
  check that the harness has not drifted; disagreement means one of them is lying.
- Run the harness after the plugin version bump too — `VERSION` in `core.py`,
  `pyproject.toml` and `plugin.yaml` moving together is verified by import, and the eval
  run proves the bumped tree still loads and compresses.

## Cross-model compression A/B (`eval/multimodel_ab.py`)

Run the same tasks, temp 0, fixed `max_tokens`, across model sizes on the local 9router proxy (0 CU):

```
python eval/multimodel_ab.py \
  --models "oc/subq-savant-1.4-free,oc/nemotron-3.5-lightning-free,oc/flint-40b-free" \
  --base-url http://localhost:20128/v1 --pause 1 --json eval/out/matrix.json
```

Read the table: `ok/raw` / `ok/comp` / `regr` / `gain` / `tok raw` / `tok comp` / `saved`. Token savings are real prompt-side reduction; correctness deltas must be traced to completion-budget exhaustion (see model-facing pitfalls) before blaming compression.

Always-on:
- The `comp` arm is "compressed + one retrieve turn" (`narrow()` greps `retrieve_grep` into a ≤40-line view) — report savings as end-to-end cost, not compression alone.
- `multimodel_ab.render()` prints `PASS` when `ok=0/0` for every model; fail when `tasks == 0`.
- A reasoning model that empties `content` after burning `max_tokens` on hidden reasoning is `budget_exhausted`, not a regression — probe the raw response before attributing any delta to compression.
- Keep code comments one line stating "why", never restating what the code obviously does; no long docstrings or decorative divider lines (this user's standing style rule).
- Before launching any cross-host eval that clones from GitHub (Colab), confirm `git status --porcelain` is clean so the run measures live code, not a stale checkout.
