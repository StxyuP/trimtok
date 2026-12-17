# Telemetry & Audit Doctrine

How to measure a context compressor honestly before, during, and after a change. Every rule here
exists because a number was wrong in a way that looked right.

## Telemetry hygiene (do this before any optimisation claim)
- Take a read-only telemetry snapshot before investigation and do not count tool calls made by the current investigation as clean production workload; the live log may append your own inspection payloads and skew per-lane volumes.
- Treat `(hook, tool)` as the telemetry stream identity; `hook=terminal` and `hook=tool, tool=terminal` are different pipelines with different inputs and available context. Never aggregate or compare them under the tool name alone.
- Cross-check every distinct `gate` and `kind` value in the log against the source tree. A value that exists only under `tests/` (mocked stats dicts) is test traffic that leaked into production usage.jsonl; fixture-shaped commands in the log confirm it. Exclude test-only gates from every aggregate. CCR-backed direct test scripts must set `TRIMTOK_DATA_DIR` to a temporary directory before importing the plugin when the caller has not set it; use `setdefault` so an explicit caller-provided test store is respected. Tests must not mutate the user's `~/.trimtok` store — polluted telemetry invalidates exactly the before/after comparison you need to prove an improvement.
- Bind each gate to one cause, or record a `reason`. One gate name covering four return sites (file below min_chars, targeted slice, anti-poisoning rail, cold-read fallback) makes a deliberate rule indistinguishable from a dead branch, and you will guess for an hour. Add a one-word `reason` to any gate with more than one return site before drawing conclusions from counts.
- Shape classifier invariant: when adding new compaction kinds (e.g. `json_toon`, `json_toon_buckets`), update `_terminal_shape` and `_tool_shape` to classify them under their semantic parent category (`json`). Unhandled kinds fall into `mixed` or generic buckets, masking whether the new format is firing or saving tokens in production.
- A retrieve counter is not evidence of retrieval value: count DISTINCT refs and their inter-arrival gaps. Thousands of `hook=retrieve` rows collapsing to a handful of distinct hashes with a ~0s median gap is a test loop hammering one alias, not agent behaviour. Real agents resolve under ~1% of emitted #refs, so fold-induced information loss is invisible in the retrieve log — judge folds by whether the agent re-reads or repairs afterwards, never by retrieve hit rate.
- Latency guard must clear the real p99 with margin. A 50ms guard against a measured p99 of 63ms / max 145ms dumps whole payloads into passthrough_timeout and quietly costs ~2% of all tokens; 150-250ms is imperceptible inside a tool call and buys that traffic back.
- A telemetry flag computed in stats but absent from the usage/audit entry whitelist never reaches usage.jsonl. `surrogate_clean` was counted in `stats` but `_usage_terminal` / `_usage_tool` build entries from a fixed whitelist — an unlisted key is silently dropped, so `gain` reading `r.get("surrogate_clean")` returns `0` forever. Before declaring a metric "surfaced," add it to the entry dict in both telemetry writers and assert it appears in a real row. A field that is always zero in the log is a dead metric, not proof the underlying condition is clean.
- A fail-open gate is not a defect and must never be reported as one without a denominator. `passthrough_timeout` means the fold bailed at the guard and shipped verbatim — designed behaviour. Doctor listed it under "failure gates seen" whenever the count was non-zero, which pinned WARN on 6 rows out of 3,356 (0.18%) and read like a bug. Report `N/total folds (rate, chars shipped raw)` as information and warn only when the rate crosses a threshold ~10x the measured baseline; keep `passthrough_storage_failure` / `passthrough_exception` as unconditional warnings because those are always defects.
- Before blaming a latency gate on a mechanism, falsify the mechanism. Six `passthrough_timeout` rows all shared `shape=mixed`, which looked causal until the per-shape latency table showed `mixed` is the *fastest* lane (p50 4ms, p95 24ms) and the timeouts are the tail of a heavy-tailed distribution, not a slow lane. Four candidate mechanisms were measured and rejected on this machine: AST skeletonize cost (36ms solo, real but bounded), CCR store size (15-23ms against the real 28MB store), WAL autocheckpoint 100 vs 1000 (100 was strictly better: max 112ms vs 361ms, and no sample reached 900ms either way), thread contention on the hook path (n=1 37ms → n=4 72ms). When every mechanism comes back clean, the answer is "tail of the distribution" — ship the honest report, not a fix.

## Cross-surface telemetry verification

Before trusting a telemetry baseline, confirm which agent surfaces are actually firing compression events. A registered MCP server ≠ a surface using compression.

- Check the `surface` field in `~/.trimtok/usage.jsonl` to attribute rows to specific agents (Hermes vs agy vs manual). Rows without `surface` predate the surface field and cannot be surface-attributed — exclude them from surface-specific aggregates.
- If an agent surface is expected to use compression but shows no `surface:"mcp"` rows, probe it directly: run `python -m trimtok.mcp_server` with JSON-RPC `tools/call` (`trimtok_compress_terminal` / `trimtok_retrieve`) and confirm a `surface:"mcp"` row appears in usage.jsonl within seconds. Absence of rows means zero compression events on that surface.
- Check `~/.gemini/antigravity-cli/log/cli-*.log` for `trimtok_compress_*` invocations and `MCP server connection closed unexpectedly for trimtok` errors to confirm whether an agent is actually reaching the tool or merely discovering it.
- Remove probe/test rows (e.g. `surface:"manual"` or distinctive probe commands) before aggregating production telemetry — do not count your own investigation payloads as clean workload.
- The `version` field on the newest usage.jsonl row is the only proof of what is running; a fresh `python -c "import trimtok"` loads new bytes but the live process keeps the old version until restart.

### Pitfall: assuming surface attribution from an all-versions aggregate

A cohort fixed mid-history keeps its old rows and dominates the total (5.9.1–5.9.3 at 24–28% while 5.9.4 was at 41%). Never mix surfaces or versions in one percentage — report per-version, per-surface cohorts side by side, and lead with the unflattering number.

## Audit order (token value, not event count)
1. Honest metric + metric self-check (above). Without it every later decision is measuring the wrong thing.
2. Zero-bucket inventory: sum `before` tokens per gate, sorted descending. The largest bucket with 0% saving is the work item — a name that says "passthrough_small" may still be carrying 8% of all tokens.
3. Anything the pipeline is CAPABLE of but never does in production: reproduce it in-process (import the compressor, feed a real payload of the real shape) before touching a threshold. A capability that scores 60% in-process and 0% in the log is a routing bug or a rule that excludes the median input — not a ratio problem.
4. Reverts and timeouts: audit whether the guard is correct or merely paranoid, and whether the guard budget is the binding constraint, before widening anything.
5. Only then structural passes, chosen by token weight of the biggest `shape`, never by the most frequent event type. Event count and token weight diverge hard: most events save <50 tokens each (~1% of savings) while a small minority of long outputs carries ~92%. Optimise top-N long outputs and report concentration plus peak context, not the mean.

## Honest scoreboard (scripts/noise_report.py)

When you need to know what noise actually exists — not just how much trimtok saved — run `scripts/noise_report.py` instead of hand-rolling a fresh script. It measures three populations, never mixed:

1. **NOISE inventory** (state.db) — chars per noise class: reasoning share, mechanical redundancy (duplicate/template lines, JSON indentation, repeated keys), install noise, ANSI/progress, tool errors, tiny results.
2. **BEHAVIOUR** (state.db) — exact repeats, re-calls after a stub / marked / plain result, near-duplicate replies, error rate, stubs by tool.
3. **TRIMTOK** (usage.jsonl) — gates, savings, per-version cohort.

Metric polarity: savings come from `saved` only (`sum(saved)/sum(before)`). `after` is written only for rewritten rows, so `1 - after/before` scores every passthrough as 100% saved. Never use it. Self-check: for `gate=ok` rows assert `saved ≈ before - after`.

Read `audit_usage.py` for per-gate buckets and retrieve analysis; read `noise_report.py` for behaviour and noise-class breakdown. They complement each other — never merge their percentages into one number.

- Retrieval dependency: every compressed output that emits a #ref relies on CCR retrievability. If retrieval fails (TTL expiry, process restart, DB corruption), intelligence is permanently lost. Treat retrieval as a correctness requirement, not an optimization.
- Do not pre-empt the full compression pipeline with early-skip heuristics on text kind — the noise-drop (windowing) still reduces size even when there are no folds. The reverted_gate cascade (nano header → lossless strip → revert) already handles non-compressible payloads correctly. Pre-empting it bypasses the noise-drop and produces identical-or-worse output. Let the pipeline run and revert naturally.
- Fuzzy fold via rapidfuzz is implemented in `_fold_repeats` (similarity ≥ 0.85, digit normalization, length guard < 200 chars, adjacent-only). Do not extend to `_fold_templates` (Drain) without real-telemetry verification — Drain relies on exact tokenization.
## Ref-resolution correctness audit

Every compressed output that emits a `#c…` ref relies on CCR retrievability. If retrieval fails — TTL expiry, process restart, DB corruption — intelligence is permanently lost. Treat retrieval as a correctness requirement, not an optimization. The audit procedure below is the recipe.

### Audit procedure (real traffic, not fixtures)
1. Extract distinct `#c…` refs from active messages in the live session DB (`~/.hermes/state.db` or the `TRIMTOK_DATA_DIR` store), using the repo's sentinel parser, not substring search. Subtract refs already present in raw payloads, docstrings, or legends to avoid phantom failures.
2. For each distinct ref, call `ccr_get(ref)` against the same store the compressor writes to. Report resolvable count / total distinct refs.
3. If resolvable < ~80%, treat as a correctness bug: stubs the model pays tokens to follow but can never retrieve.
4. Check the store's TTL: `ccr.ttl_hours()` (default 168). Compare against `chunks.created_at` min/max and `meta.alias_seq` — if the store holds only one day's entries while the counter is in the tens of thousands, TTL sweep is deleting refs faster than sessions consume them.
5. Fix: raise `ccr_ttl_hours` (config knob, range 1–720, default 168) to cover the session lifespan. A 7-day TTL costs roughly 2KB × entries/day — well under the 52MB `ccr_max_bytes` cap. During compaction, rewrite dead refs as `#cXXX(expired)` so the model stops paying to follow them.
6. Re-measure resolvable % after the change against the same corpus; claim the fix only when the rate rises on identical inputs.

### Real-session compression probe (measurement, not fixture)
1. Point `TRIMTOK_DATA_DIR` at an isolated temp dir so test calls never write production telemetry.
2. Load real sessions from `state.db` (messages ordered by id, dedupe by `message_uid`).
3. Run `TrimtokContextEngine.compress()` on the real message list with `current_tokens` from the engine's own estimator, `force=False`.
4. Report before→after tokens, % saved, latency, and whether any ref was stashed (`[tt:stashed]` present).
5. Run on ≥3 sessions spanning different cohorts; report per-session numbers, never an all-versions aggregate.

## Experiment record
For long-running optimizer work, keep one durable cumulative log in the user's persistent central documentation workspace, not in an expiring scratch directory, plugin checkout, or home-folder root. For each tested or rejected method record its source, target lane, corpus/revision, tokenizer, baseline, savings, fidelity checks, latency, portfolio interaction, and decision; label untested ideas as hypotheses. Never combine unlike benchmark populations into one percentage.

## Reporting an audit
Quote the per-version cohort, never the all-versions aggregate: buckets fixed mid-history keep their old rows and dominate the total (5.9.1–5.9.3 sat at 24–28% while 5.9.4 was at 41%). `scripts/audit_usage.py` prints that cohort table plus each version's top-3 zero-saving buckets by chars, so a fix shows up as the bucket leaving the newest version's top-3. Tag every shipped version (annotated, `vX.Y.Z`) — untagged releases make `git bisect` unable to answer which build broke.
Lead with the honest number and the inflated one side by side, then a table of buckets by token weight (gate, before tokens, % of all tokens, saved %), then levers ranked by tokens-at-stake per unit of effort. State which claims are measured, which are inferred from a code read, and which are still hypotheses ("skeleton never fires in production could be the size threshold OR the targeted-slice rule") — never dress a code-read inference as a trace. Name explicitly what you did not read or did not verify at the end. This user wants the unflattering number first and the disagreement stated on technical grounds, not a summary that makes the tool look good.

## Net Cost Accounting (trimtok cost)

Measure trimtok's own cost before claiming any saving. trimtok is not free: it pays schema+map chars per active session, retrieval chars on every original pulled back, and CPU/storage that are not tokens. A gross saved number that ignores these charges overstates value.

### Formula (net, in tokens)
- `saved` comes from `usage.jsonl` per-event `saved` field (chars), never `1 - after/before` (passthrough rows with `after=0` score 100% saved under that formula).
- `overhead` = schema + map chars × active sessions from `state.db`. Charge once per session, even if a session folded zero chars.
- `retrieved` = sum of `hook=retrieve_out` char counts from `trimtok_retrieve` logs. A model pulling an original back is costed, not invisible.
- `net_tokens = saved/chars_per_token − overhead/chars_per_token − retrieved/chars_per_token`
- Report CPU seconds and CCR storage bytes as separate "NOT IN NET" lines — they are not tokens, never subtract them from net.

### Always-on rules
- Without a `state.db`, label overhead "not counted" rather than inventing a session count. A missing database is unverifiable overhead, not zero overhead.
- Charge overhead per active session from `state.db` (group by session_id, intersect with the measurement window). Never assume one session = one row.
- `retrieved` must be logged at the source: `trimtok_retrieve` writes `hook=retrieve_out` with the returned char count. If the field is absent, report "chars not logged" rather than zero.
- Net can be negative. A negative net means trimtok cost more than it saved that window — report it honestly, do not clamp to zero.
- Boundary tests must cover: overhead subtraction per session, retrieval subtraction, negative net, and no-state-db (overhead not counted). Test against real telemetry rows, not synthetic fixtures.

### Verification
- Run `python -m trimtok cost --days 7` against real `usage.jsonl` + `state.db` and confirm the net number matches an independent hand recompute of saved − overhead − retrieved.
- Before claiming any release saved tokens, state the net number alongside the gross number and the overhead/retrieval breakdown.
- If net goes negative across consecutive windows, treat it as a signal to investigate Execution Intelligence (batching) — the only lever large enough to restore positive net.
