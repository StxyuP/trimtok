# Known Pitfalls — Context Compression Pipeline

Distilled rules from auditing trimtok. Each: rule + mechanism.

## Deploying to the live Hermes install (the part that is easy to get wrong)
- There are **two** copies and a rebuild uses neither of them predictably: the running code comes from `installs/<id>/environments/<env>/workspace/plugin-sources/<name>-<hash>/`, and `~/.hermes/plugins/<name>/` is the source a workspace rebuild copies from. Sync both, then confirm with `importlib.util.find_spec("trimtok").origin` from a cwd **outside** the repo (from inside the repo, cwd wins on `sys.path` and you will happily "verify" the checkout instead of the snapshot).
- Sync by file, not by directory: copy every `*.py` the repo owns plus root `__init__.py`/`pyproject.toml`/`CHANGELOG.md`, and print target-only files instead of deleting them. A `shutil.copytree` over the snapshot wipes `plugin.yaml` and the built `egg-info`.
- Bump the version before deploying. Telemetry rows carry `version`, so leaving it unchanged means the pre-fix and post-fix rows are indistinguishable and no A/B on `usage.jsonl` is possible afterwards.
- Verify behaviour, not just the origin path: import from the snapshot and assert one fix per lane (`is_important("PASS log-keeps-error") is False`, `"trimtok.lanes" in sys.modules`, a web_extract payload reaching `web_intake`). An import error in a new module shows up as a silently disabled plugin, not as a crash.

## Polarity (detection)
- Loose substring matching for fault words ("error", "warn", "assert", "fail") locks benign lines → compression defeated (reverted_gate, 0 saved). Mechanism: "no error", "error-handling", "assertions passed" all contain the keyword. Fix: word boundaries + strip negated/concept phrases before the check. Real error signals on the same line survive.
- `warn` alone matches benign WARN lines ("WARN cache: miss"); reporting "N error line(s) recovered" from such matches misleads. Fix: report "flagged line(s)" or separate by severity; require a hard failure token (Traceback, FAILED, ERROR:, panic:, AssertionError) when counting recovered errors.
- **A pass verdict outranks its test name.** The boundary class `[A-Za-z0-9_]` does not cover `-` or `.`, so `PASS log-keeps-error` and `test_x_allows_honest_failure ... ok` match `fail`/`error` and get classified as faults. Downstream the delta lane prints `STILL FAILING / ACTIVE ERRORS (N)` over a fully green run — the agent then reports a failure that never happened and re-runs passing tests. Fix: in `_compute_fault`, reject a line whose own verdict is a pass (`^PASS`, `^OK$`, `^ok  pkg  1.2s`, `... ok`) unless the same line carries a hard failure token (`FAILED`, `FAIL:`, `ERROR:`, `Traceback`, `AssertionError`). Do NOT try to fix this by widening the word-boundary class: `error-code` / `ERR_X` are real faults.
- Order matters when several gates can answer: a *cache* that says "this payload is incompressible" must not run before the *delta* lane. An identical repeat is the one case a delta describes perfectly ("nothing changed"), and the dead-range cache was short-circuiting it back to full output. Defer the cache lookup until after the delta attempt, and keep the secret/policy check ahead of both.
- HTTP 5xx never detected if the hint pre-filter lacks "http" — the regex never runs. Fix: add "http" to the hint list; the regex filters to 5xx.
- "assert" anywhere locks "assertions passed" lines → fold disabled. Fix: require assertion-error context.

## Slot normalization
- `(?<!\d)\d+` collapses distinct ports/config values into one template → hides meaningful differences. Fix: exempt port-like tokens (`port N`, `:N`).

## Storage (CCR)
- Real agents barely retrieve: count DISTINCT refs in the retrieve log, not rows. Thousands of retrieve rows collapsing to a handful of hashes with ~0s inter-arrival gaps is a test loop on one alias, not usage. Consequence: fold-induced information loss is INVISIBLE in the retrieve log, so "every original is retrievable" is not evidence that nothing was lost — measure whether the agent re-reads or repairs the same content afterwards.
- `trimtok recall` returns a JSON envelope `{"original_content": ...}`, not raw text. Parse `original_content` before diffing against the source; comparing the envelope to the file reports a false diff.
- Truncated hash (48-bit) as primary key → collision risk at scale → silent overwrite → wrong content restored. Fix: full SHA-256 PK.
- WAL bloat when auto-checkpoint doesn't trigger on long-lived connections. Fix: lower wal_autocheckpoint or checkpoint on close/purge.
- In-memory-only aliases (when DB unwritable) die with the process → dead #refs in context. Fix: don't emit #refs unless resolvable.
- Digest-based #ref markers (`retrieve(hash="#digest")`) are not retrievable unless (a) the original content is stored in CCR under the digest's full sha, and (b) `get` resolves a digest by sha prefix. Otherwise `retrieve(hash=digest)` silently returns None while the compressed output claims retrievability. Fix: call `ccr_put(original)` whenever a digest ref is emitted, and make `get` do a `substr(sha,1,n)=digest` lookup when the ref is hex (not an alias). Verify with an end-to-end test: compress → retrieve(hash=digest) must equal the original.

## Surrogate safety at retrieve boundary (open)

`utf8_clean()` strips lone surrogates at the compressor exit before UTF-8 encoding downstream — but `retrieve` must return byte-exact originals for zero-loss CCR recovery. The MCP server writes `json.dumps(..., ensure_ascii=False)` to stdout, so a lone surrogate in a retrieved payload hits `UnicodeEncodeError`. Sanitizing at `retrieve` would break the byte-exact contract and destroy `#ref` resolvability. Fix belongs in the serializer: when `ensure_ascii=False` cannot encode, fall back to `ensure_ascii=True` (escapes surrogates as \ud800 — JSON-valid). Do not patch retrieve; patch the JSON emitter. Open — not yet deployed.

## Guard deadline vs indexing on large read_file payloads
`read_file` of large source files returns `passthrough_reference reason=below_skeleton_min saved=0` while `compress_tool_result` on the same payload skeletons fine. Mechanism: `remember()` + `_index_json_inners()` index every payload line before skeletonization, burning the `guard_ms` budget (~40ms); `deadline.check()` fires first and the hook ships verbatim text fail-open. Bisect: call `compress_tool_result` directly vs via hook; if the hook dies at low guard but the direct call does not, indexing overhead—not the skeleton algorithm—is the consumer. Fix: move `deadline.check()` after indexing or scale `guard_ms` with payload size (terminal lane already scales above 100KB).

## Classification
- Timestamped lines (`12:30:`) misclassified as "search"; brace-wrapped heredocs as "json" → TOON attempt. Fix: validate JSON before classifying; require path-like prefix for search.

## Dependencies
- tiktoken/msgspec/jiter/zstd are required deps (not optional). Fallback regex mis-gates token decisions. Install size tradeoff (~10MB) is worth accurate token-gating — reverted_gate count drops. Do not disable the BPE gate when tiktoken is present; make tiktoken required rather than optional.

## README & public claims
- README reduction numbers must cite real telemetry (usage.jsonl), never synthetic stress tests, and must be computed from the per-event `saved` field. Synthetic cases are best-case ceilings — label them "ceiling reference only." The 38.7% tool / 48.5% terminal figures that circulated in this project were NOT real: they came from `1 - sum(after)/sum(before)`, which counts every passthrough row's absent `after` as a 100% win. Honest recompute on the same log: 7.0% tool / 13.7% terminal (8.8% overall). Treat any reduction number whose derivation you did not see as false.
- A corpus figure that **falls** after a fix is usually the fix working, not a regression — but only if you say what caused the fall. When cold `read_file` stopped folding helpers of 15 lines or fewer, the corpus went 76.07% -> 74.79% while 77 of 386 real `read_file(offset=...)` re-reads disappeared. Publish the drop together with its cause and the trade it bought; a silently corrected number reads as either sloppiness or spin.

## Dependency evaluation (before adding any new dep)
- Check whether an existing dependency is underutilized before proposing a new one. rapidfuzz was already a dep but only used in delta_engine — extending it to fold_repeats/fold_templates is higher ROI than adding a new library.
- Reject: sentence-transformers/numpy/logparser/python-minifier — install size (50MB-500MB) and latency (10-50ms) contradict zero-model, deterministic philosophy; marginal benefit on real data.
- Accept only if: (a) it's already a dep being underutilized, or (b) benefit is measurable on real telemetry AND install size < 20MB AND latency < 1ms per call.
- Zero-model philosophy: trimtok must stay deterministic with no model weights. Semantic similarity via embedding models is out of scope.

## Efficiency
- `reverted_quality` reverts entire output (0 saved) when errors exceed window but forced_total <= budget. Fix: emit partial + #ref instead of full revert.
- Importing a storage module (ccr) inside the hot path costs ~700ms per call (one-time module load billed every invocation). Fix: move the import to module level; profile latency 2-3x after every change — a regression that persists (not just noise) is real.
- `ccr_put` per compress call adds ~0.5ms (DB write) but is required for digest-based #ref retrievability. Acceptable cost; do not remove to chase latency.
- Early-skip on text kind with no adjacent repeats is COUNTERPRODUCTIVE: it bypasses the noise-drop (windowing) that still reduces size even without folds. The full pipeline already handles this via the reverted_gate cascade (nano header → lossless strip → revert). Do not pre-empt the pipeline; let it run and revert naturally. Verified: reverting the early-skip restored all test passes and identical output.
## Model-facing evaluation pitfalls

- **Reasoning-model budget exhaustion misclassified as regression.** A model that burns `max_tokens` on hidden reasoning returns `content=''`, `finish_reason=length`, `completion_tokens_details.reasoning_tokens==max_tokens` on both raw and compressed arms. Scoring this as "incorrect" on the compressed arm is a false regression: the answer was never generated, not lost by compression. Fix: treat `finish_reason=length` + `reasoning_tokens==max_tokens` as `budget_exhausted`, not incorrect; probe the raw response (`message keys`, `usage.completion_tokens_details`) before attributing any delta to compression.
- **Anchor retention "lost" from JSON minification.** Exact-substring classification scores minified JSON (same data, different whitespace) as `lost`. Fix: before returning `lost`, re-test whitespace-insensitively; whitespace-only differences are not information loss.
- **`multimodel_ab.render()` prints `PASS` when every model errored.** With `ok=0/0` and `regressions=0`, the report still says `PASS`. Fix: fail when `tasks == 0` for every model; never declare pass on zero answered tasks.
- **Cross-host eval on a stale checkout.** `eval/colab_multimodel.py` clones from GitHub; if the working tree has uncommitted changes, a Colab run measures stale code. Fix: `git status --porcelain` must be clean (or changes committed/pushed) before launching any cross-host eval that pulls from the remote.

## Fuzzy fold (implemented in this session)
- `_fold_repeats` extended from exact-match to fuzzy similarity ≥ 0.85 via rapidfuzz (already a dep, previously only used in delta_engine). Benefit: text kind 15.8% → 25-35% on adjacent lines that differ in non-digit ways.
- Guards: (a) normalize digits to `N` before fuzzy (so "request 123" and "request 124" are similar but "ok" and "warn" are not), (b) similarity ≥ 0.85, (c) never fold lines matching important patterns (error/traceback/exit code — handled by `_classify` flagging before fold), (d) O(n²) pairs on large outputs → cap to adjacent windows only (the while loop only extends while similarity holds), (e) length guard: only fuzzy on lines < 200 chars to limit cost; long lines use exact match only.
- Fallback: difflib.SequenceMatcher when rapidfuzz unavailable (stdlib, slower but functional).
- Verified: error lines preserved (quality gate), retrieval round-trip lossless, all tests pass.
- Do not fold non-adjacent lines — only adjacent repeats are folded (same as before). Non-adjacent dedup is handled by cross-turn fold in dedup.py.
- Do not extend fuzzy to `_fold_templates` (Drain) yet — Drain relies on exact tokenization for template extraction; fuzzy templates would produce incorrect slot masks. Verify from real telemetry first.

## Measurement (real vs synthetic)
- Compute reduction as `sum(saved)/sum(before)`. `after` is only written when a row was actually rewritten, so `1 - sum(after)/sum(before)` scores passthrough as 100% saved and overclaims ~3.5x. Assert `saved ≈ before - after` on `gate=ok` rows as the self-check.
- Synthetic benchmarks massively overstate real-world reduction: synthetic 87.8% log / 65.6% json vs real 8-16%. Cause: real payloads are mostly small, diverse, and already passed through. Never use synthetic reduction % as the headline number.
- Savings are extremely concentrated: on real trimtok telemetry ~92% of saved tokens came from ~12% of events (long tool outputs: whole-file reads, skill/spec dumps, big terminal dumps), while ~74% of events saved 1-50 tokens each for ~1% of the total. Optimise and report the top-N long outputs and peak context; a mean % across all events hides both the win and the waste.
- Shape matters more than kind: in the same log, `repeat` compressed 41.5% and `unique` 20.6% while `mixed` (the largest token class, ~45% of all tokens) compressed 2.4%. Check the shape breakdown before proposing a generic text improvement.

## Where the tokens leak (0%-saved buckets, in audit priority)
- Hermes Desktop JSON envelope: the desktop app wraps every `read_file` result in `{"content": "1|...\n2|...", "file_size": N, "total_lines": M}`. Without unpacking, `splitlines()` sees one giant line, line-counting breaks, and every downstream rule (lockfile filter, session cache, skeletonization) silently no-ops on 100% of desktop traffic. Fix: detect by `result.lstrip().startswith("{")` + JSON parse for `"content"` string key; unpack, process inner content, repack with `json.dumps(dict(envelope, content=stub))`. Store the original full envelope in CCR so retrieval returns the exact original wrapper. Fall back to raw passthrough on parse failure.
- Whole-file read band: a cold-read skeleton threshold of 12,000 chars leaves the median real read (~10.3KB) verbatim by rule, making it the single largest 0% bucket (~15% of all tokens). Before lowering the threshold, verify in-process what the same input would score (a 55KB source file skeletonised to -62%, an identical re-read collapsed to -96% via file-cache stub) — the gap between capable and zero is the bug, not the ratio.
- Revert and sentinel gates: correct by design but still zero; audit a sample before assuming either the revert is wise or the sentinel detection is precise.
- Timeout passthrough: driven by the guard budget, not by content; compare the guard against measured p50/p99/max latency before redesigning anything.
- Small-payload passthrough (<2KB per event) is usually correct — a header costs more than the payload would save. Do not "fix" it by compressing harder; fix the bucket inventory instead.

## Production readiness
- Version sync: VERSION in core.py, pyproject.toml, and plugin.yaml must all match. Bump all three together. A mismatch confuses consumers and breaks plugin loaders that read plugin.yaml. Check with `grep` before committing.
- Cleanup: when user says "verify from real usage only," remove synthetic test files (stress_heavy.py, benchmark_v42.py) and old review/plan reports (reports/). Keep real regression tests as guards. Remove dead shims (ccr_v2, root-level one-liners) only after confirming no test imports them (grep the test tree for the symbol before deleting). Run all tests after cleanup.
- Lossless principle: any optimization must not reduce quality. Early-skip that bypassed noise-drop was reverted because it made quality worse (identical or worse output). The reverted_gate cascade (nano header → lossless strip → revert) already handles non-compressible payloads. Let the pipeline run and revert naturally.
- README truth-only: every reduction claim must cite real telemetry. Synthetic numbers belong only in the stress table with an explicit disclaimer ("synthetic stress cases — ceiling reference only"). The hero/tagline/summary row must use real numbers only.

## Code bugs found by reading the code

Bugs already confirmed on production captures live in `bug-ledger.md` — do not duplicate them here.

### Idempotent re-reads are pure waste
`skills_list` and `skill_view` with identical args are re-read and re-compressed within a session, wasting ~400k est tokens per session. Mechanism: no per-session cache keyed on (tool, args) exists for metadata tools. Fix: cache per (tool, args) within the session; return a pointer on repeat instead of recompressing.

### `fold_envelope_array` path bug re-includes nested target arrays
`fold_envelope_array` compared `(key,) != path` to decide whether to omit a nested array from `@envelope:{...}`. Since `(key,)` is a 1-tuple and `path` is a list like `['data', 'web']`, the comparison is always true, so the target array stays inside `@envelope:{...}` instead of being folded out. Fix: compare `key` against each element of `path` directly (`key in path`).

### Mixed Windows/MSYS paths break common-prefix fold
`search_files` results can mix `C:/Users/...` and `/c/Users/...` roots. Feeding both into `os.path.commonpath` raises `ValueError`, swallowed into `cp = ""`, losing the fold. Fix: group directory parts by root signature (first 3 chars lowercased) before computing common prefix; only collapse within one root group; pass through any file whose directory does not match the chosen prefix verbatim.


## Rules measured in 4.3.0 (each cost a real regression on `eval/`, do not repeat)

Measured in 4.3.0 (each cost a real regression on `eval/`, don't repeat):

- **Window fault selection must spread, not take the first N.** `sorted(forced)[:budget]` keeps the earliest errors and silently drops the tail — which is where the error that ended the run lives. Sample the fault set evenly and always keep its last `budget//4`. Cost of honesty: −2pt reduction (62.47 → 60.45) because the 62.47 was earned by hiding 644 error lines unannounced.
- **Announce, then count with a multiset.** `errors_hidden=K` must reach even the nano header (force tier ≥ 2 when K > 0). Counting hidden faults with a set reports 0 when 5 identical errors collapse to 1 — count occurrences.
- **Never substring-search a 400KB output to find missing lines** (`needle not in out_txt` blew the 200ms guard and caused timeouts). Track counts while classifying instead.
- **The guard must scale with payload size.** A flat 200ms killed a 435KB log that needs 222ms of honest work and shipped it raw at 0% saved. Scale above 100KB (cap 3x) and, on a genuine timeout, ship the ANSI-stripped text rather than the raw payload.
- **A prose lane must not swallow data files.** Folding every non-structural run turned a 93KB jsonl into 1 line (99.5% \"saved\", zero intelligence). Keep the first record of every distinct JSON key shape (cap ~25) plus the first and last line of each run.
- **Gate the prose lane by extension.** Without an allowlist it folds `.py` files that have no long functions, silently breaking patch-by-offset. Code extensions stay verbatim.
- **Do not template-fold fault lines** (`_fold_templates(include_important=True)`): measured 69.8% → 64.5% on a fault-dense log, and the `[template ×N]` markers themselves get dropped by the later noise filter, so the content vanished with nothing in its place. Reverted.
- **`skill_view` bodies stay verbatim on purpose.** They are instructions the agent must read in full; folding their prose raises the number and lobotomizes the agent. Same for small configs read via read_file (< 12KB) — patch safety wins over saving.
- **Scope the fault contract to terminal/log payloads.** `is_important` matches field *values* inside a jsonl record or a config line, so asserting \"every dropped fault is announced\" over read_file lanes fails on data that was never a fault list. Gate the assertion by payload kind; keep the announcement requirement for logs and tracebacks only.
- **When a count changes by one, rewrite the assertion — do not retune the magic number.** A test asserting `\"hidden=2799\" in header` encodes one windowing implementation, not the contract. Assert the invariant it was proxying: `header count == total lines - kept lines`. Do this for every hand-built payload assertion you touch; the suite must fail when the invariant breaks, not when the sampling order changes.
- **Scope anchor preservation floor to non-log payloads.** Scoring navigation anchors (`file:line`, test names, error types) over a 400KB log tail dump triggers false reverts because past turn logs legitimately drop out of a 2KB active window. Guard anchor floors (`anchor_score >= 0.70`) strictly on code, diff, and test payloads under 50KB.
- **Regex word-boundary trap on non-word characters.** Placing a trailing `\b` after non-word characters (e.g. `\)` in `copyright\s+\(c\)\b`) causes regex matching to fail silently when followed by whitespace. In regex, `\b` asserts a boundary between a word character (`\w`) and non-word (`\W`). If the preceding char is `)` (non-word) and next char is space (non-word), no boundary exists. Keep word boundaries (`\b`) strictly around literal word stems.
- **Structural token floor & Tiered Semantic Shaving for `read_file` and Web Intake.** In agent telemetry, `read_file` frequently represents 15–20% of total payload characters but historically yields ~0% reduction. When optimizing `read_file` and web content, enforce these empirical invariants:
  1. *The RTK Multi-Turn Trap:* Never apply blanket function body stripping (`signatures only`). Stripping all implementations yields ~15% on paper but wipes out 100% of function logic, forcing the agent into expensive multi-turn `read_file` offset/limit loops that inflate total session tokens and turn latency.
  2. *Single-Turn Comprehension:* Retain all short utility/helper functions (<20 lines), types, interfaces, and docstrings inline. Only fold oversized function bodies (>25-30 lines) into CCR-retrievable stubs (`[tt:folded L40-L80]`).
  3. *Patch Safety Line-Prefix Invariant:* Every visible line must retain its original `LINE|` prefix, and folded stubs must never emit a statement's line number prefix that masquerades as original code, or downstream patch tools will fail to locate anchors.
  4. *High-Yield Domain Focus:* Cosmetic minification (licenses, banners) yields <1% reduction, while prose run folding on markdown specs and web extracts yields ~60% reduction with zero patch risk. Prioritize web and document intake lanes.
  5. *3-Stage Tiered Web Intake:* Live web scrapes (Wikipedia, documentation, articles) can be compressed by 75–96% in <5ms through: Stage 1 URL Target De-bloat (`[Anchor](https://...)` -> `Anchor`, saving 35–45% instantly), Stage 2 Noise Purging (cookie notices, breadcrumbs, social share links, citation tags), and Stage 3 Heading + 2-Line Factsheet Digest (preserving headings, tables, code blocks, and the first 2 descriptive lines per section, folding remaining prose into CCR stubs).
  6. *Central Workspace for Plans & Specs:* Never store implementation plans, architecture specs, or design docs inside plugin directories (`~/.hermes/plugins/...`). All design documents and plans must be maintained in the central project workspace (`~/Workspace/docs/superpowers/specs/` and `~/Workspace/docs/superpowers/plans/`). When creating research plans, benchmark multiple prior-art concepts side-by-side and author the plan in the user's requested language.
- **`read_file` Rule 0 vs Identical Re-Read Cache Trap.** In read_file handlers, placing a targeted-slice or small-file rule *before* the session re-read cache causes any slice (`offset > 1` or `limit < 500`) or small file (< 2048 chars) to return verbatim before reaching `file_cache`. Subsequent identical re-reads of the same slice or small file in the active context are never recognized, contributing to ~97% passthrough volume in telemetry. Fix: place Rule 0 *after* the identical re-read check, tagging the cache key with slice bounds (`{norm_path}::L{start}+{count}`) so distinct slices do not collide or trigger false diffs, and store the cold read in `file_cache` and CCR so subsequent identical re-reads can collapse to a sub-millisecond pointer (`[tt:file_unchanged #ref ...]`) saving 58–95% tokens while preserving 100% cold-read patch safety. An anti-poison rail (`stub_hits >= 1`) must immediately fall back to verbatim on the 3rd read to break LLM retry loops.
- **Lockfile bypass of AST skeletonization.** Machine-generated lockfiles (`package-lock.json`, `Cargo.lock`, `pnpm-lock.yaml`) have no classes or functions (`fn_count == 0`), causing smart AST skeletonization to reject folding and pass 10K–100K tokens through 100% verbatim (`below_skeleton_min`). Fast-gate by filename (`_LOCKFILE_NAMES` / `*.lock`) when >=4KB, store the full body in CCR (`_ccr_put`), and emit an 8-line head / 4-line tail preview with a standard `[@#ref]` sentinel (C1/C5 compliant). Never emit unbacked stubs.
- **Test-runner isolation leak outside individual test files.** Relying on per-file `setdefault('TRIMTOK_DATA_DIR', ...)` allows test runners that discover tests in arbitrary order to import un-guarded modules first or run tests that write mock entries into `~/.trimtok/usage.jsonl`. Always place `os.environ.setdefault('TRIMTOK_DATA_DIR', tempfile.mkdtemp(prefix='trimtok-test-suite-'))` in `tests/__init__.py` to guarantee isolation across the entire package before any test module is loaded.

- **Subprocess probes inside a kernel must not use `sys.executable`**: an agent kernel's `sys.executable` may be its own Python without pytest or project dependencies. A subprocess test run via `sys.executable` reports every suite as failed. Use the real project interpreter for any subprocess that must run project tooling or tests.
- **Ref-resolution false positives from source text**: `#ref`, `#c7`, `#digest`, and similar markers may already exist in docstrings, legends, or source comments. Before counting "unresolved refs," subtract refs already present in the raw payload; otherwise you get phantom failures and chase non-existent bugs.
- **Revert no-op changes immediately**: if a probe shows a code change produces zero measurable difference against baseline, revert it. Don't keep code that doesn't help — it's clutter, not safety.

- **Eval script hardcoded deadline contaminates the deterministic ratio.** `eval/eval_real.py` hardcoded `Deadline(200.0)` per payload, so the reported compression ratio moved with machine load (72.53% idle, 64.53% loaded) on an unchanged corpus. The ratio is deadline-independent; only the guard timeout count varies with load. Fix: expose the guard budget as a flag (`--guard-ms 0` disables the deadline; default 200ms) so the ratio can be measured deterministically separate from the latency guard. Never claim a ratio from a script whose deadline can trip on a loaded machine without reporting the guard as a separate metric.

test_core on Windows: `test_core` opens SQLite stores in a `tempfile.TemporaryDirectory`; call `ccr.close(dir)` before the block exits or Windows blocks directory deletion (open SQLite handle).

- **A retrieve path must decode before it returns.** `trimtok_retrieve` handing back raw compressed bytes instead of text makes every downstream reader measure garbage, and the caller cannot tell a bug from a hostile payload. Assert in a test that a retrieve round-trips to the exact original string; a length check passes on compressed bytes.
- **Price a fold in re-sent turns, not in tokens saved once.** A fold that shrinks one tool result by K tokens but stays in history for the next N turns costs N×K in re-sends. Measured: folding a search output lost 8.5× against leaving it verbatim, because the fold marker survived in every later turn while the content it replaced did not. Before shipping a lane, multiply the per-turn saving by expected re-sends and compare against the bytes the folded form still occupies.
- **Measure identification recall, not just size.** Compression that trims a history buffer can drop the exact high-density lines (IDs, names, paths) a later turn must recognise, and the ratio still improves. Keep a fixed probe set of facts that must survive, and score recall on every corpus run; a better ratio with lower recall is a regression, not a win.


## Audit metadata size and test re-pinning

Audit log entries now carry `ts` (timestamp) and `version` metadata fields (~131 bytes per entry). This changes entry-size math for `_MAX_AUDIT_BYTES` caps: a test cap sized for bare JSON entries will overflow and turn every row into an `audit_entry_oversize` stub, silently rotating the log before `status` can count real rows.

**Rule:** When audit entries carry metadata, size the test `_MAX_AUDIT_BYTES` cap to fit at least 3 real entries (e.g., 400B for ~131B entries). Never gut a rotated-log status assertion to a loose substring check (`"transforms logged" in status`) when metadata changes entry size — raise the cap and re-pin exact numbers (`"N transforms logged"`, `"~X chars saved"`). A substring check that passes on stubs does not verify savings reporting.
