---
name: context-compression-maintenance
description: "Use when maintaining a context compressor project: auditing the pipeline, fixing bugs, deploying, and keeping the project discoverable (package metadata, repository settings, llms.txt, comparison docs)."
version: 1.4.0
author: Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [context-compression, trimtok, audit, polarity, detection, web-intake]
    related_skills: [code-craft]
---

# Context Compression Pipeline Maintenance

## When to use
- Auditing a context/token compression pipeline for correctness or efficiency.
- Investigating why compression is defeated (reverted_gate, 0-saving, over-broad detection).
- Applying a surgical fix to polarity, slot normalization, hashing, or storage.

## Procedure (in order)
1. Translate the request into either a single-lane change or a complementary portfolio. When several methods target different data types, retain them as coexisting lanes; sequence experiments for attribution, never as a forced either/or choice.
2. Before compressing any tool lane, check whether its result is idempotent within the session (skills_list, skill_view with identical args, session_search on the same query). Idempotent re-reads of the same content are pure waste: return a cached pointer instead of recompressing, and never compress the same hash twice within a session.
3. Read repository guidance, the actual detector/core/storage code, every affected caller, and relevant tests before judging a proposed optimization. For prior art, inspect a pinned primary-source revision and map its mechanism, dependencies, runtime layer (local library, learned model, proxy/cache), and required context to the exact trimtok hook. Do not transfer a headline savings percentage across unlike products or workloads.
4. Establish a read-only baseline before editing: snapshot telemetry before your own tool calls are appended; keep `(hook, tool)` streams separate; run the candidate through the correct production entry point (`compress_terminal` versus `compress_tool_result`, for example); record the current tokens, gate, latency, and quality behavior on the exact input bytes.
5. Form one falsifiable hypothesis per method. Run the smallest reversible probe against the paired baseline using the same payload, tokenizer, header/legend cost, and hook. A tracked fixture is not automatically production evidence: synthetic/generated fixtures may prove a regression invariant, but never claim production savings from them. For savings claims, use genuine, representative captured or live traffic and identify the cohort. For threshold hypotheses, sweep process-local overrides on the unchanged corpus before editing; if outcomes do not change, keep the production threshold and record only the tested corpus bound, not a safety claim about unseen inputs. Before adding rare-value/outlier preservation, inspect what the existing classifier/window already preserves and measure only the incremental rows.
6. Require the relevant fidelity checks before accepting a candidate: strict JSON decode/re-assembly (including type, row order, absent-vs-null fields), exact diagnostics/line anchors, and resolvable CCR references whenever information is omitted. Semantic JSON equality does not satisfy byte/line recoverability: if a transform changes the original representation and the corpus contract expects verbatim-or-ref, emit a CCR ref that resolves to the exact original or reject the candidate. A raw `#c…` alias elsewhere in the output is not necessarily a recognized ref: extract refs with the repository's sentinel parser, assert the ref is inside an accepted marker, and verify `ccr_get(ref)` returns the original. Test each public hook independently because terminal and tool paths may have separate helpers. Assert on the final emitted string from the real plugin callback, not only helper stats or a decoder round-trip: verify sentinel framing/newline/escaping, decode after the actual header boundary, resolve refs to the exact original, and count tokens including all marker/legend/header overhead. Update and test telemetry shape classifiers for every affected hook so new mechanism kinds are not silently mis-bucketed. Preserve opt-outs and fail-open behavior. Reject a method if it saves only raw characters but loses to the current hook in tokens, latency, task utility, or usability.
7. Only after a candidate wins independently, apply the smallest shared-code change. Add a test first, observe the expected failure, then implement; do not change unrelated lanes. Keep research/experiments in an isolated worktree, not the live source checkout. When promoting an approved subset from a worktree, inspect both checkouts' branch/status first and transplant only the approved hunks—never copy the whole candidate diff, because exploratory reducers may not have passed production-value gates. Preserve pre-existing untracked eval artifacts, rerun verification in the target checkout, and leave changes uncommitted/unpushed unless explicitly asked.
8. Run focused tests, then any standalone real-corpus regression script directly (for example, `python tests/test_real_corpus.py`; a script with its own `main()` is not necessarily discovered by `unittest`), then the full suite, then `TRIMTOK_DATA_DIR=<isolated-data-dir> python eval/eval_real.py --json <scratch-result.json> --quiet` against the unchanged real corpus. Confirm the standalone script reports a nonzero check count and zero failures; `Ran 0 tests` is not a pass. Never overwrite protected or tracked eval artifacts. Require `gate_fail_payloads == 0`; when nonzero, inspect the exact failing payload `id`, `gate`, and `fails` before claiming success or committing. A green unit suite or higher aggregate reduction does not override a corpus fidelity failure. Then repeat paired real-payload measurements; run latency samples 2–3 times to separate scheduler noise from regressions. Only after each portfolio lane passes on its own, measure the combined portfolio on the identical inputs to expose overlap and interactions.
9. Append every attempted, rejected, or retained method to one durable cumulative experiment log: pinned source, hypothesis, hook, corpus/cohort, tokenizer, before/after tokens, fidelity checks, p50/p95 latency, gate/revert behavior, and decision. Keep unlike datasets separate; do not push plans/reports. When using subagents, give each an isolated sandbox and verify its changed files and result artifacts before integrating.

## Always-on rules
- Never loosen fail-open: compression must never raise or block the original output.
- Measure anchor retention before/after any compaction change on ≥3 real sessions with eval/engine_bench.py; never claim a compaction change is safe from char-count reduction alone. Report per-session cohorts, never an all-versions aggregate.
- Detection polarity must be precise. Loose substring matching (e.g., "error" in "no error") locks benign lines and defeats compression. Use word boundaries + negation handling; real error signals on the same line must survive.
- Keep the expensive detection regex behind a prefilter that is a *strict superset* of it. `is_important` → `_compute_fault` → `looks_suspicious` → one 614-char case-insensitive `_ERROR_RE`. Loose hints ("status", "sig", "memory", "http") let every info log line reach that alternation at ~42µs/line: 1.3s on a 20K-line dump, which then exceeds the fail-open guard and pays nothing. Assert the literal prefix first instead (`_STATUS5_RE`, `_HTTP5_RE`, `_HEX_FRAME_RE`) and prove the superset property by differential test, not by inspection: over ~89K real lines, zero lines may be rejected by the prefilter that the precise regex would match. Fixing this beat every other optimisation available (1206ms → 118ms on 20K lines) and is the concrete reason not to port the compressor to a faster language.
- Profile before blaming the interpreter. `_classify` (one `is_important` per line) is the compressor's dominant cost, not token estimation (`estimate_tokens` 1.8ms vs `_classify` 1206ms on the same 20K-line payload) and not `strip_ansi` (0.4ms). Rewriting in Rust would have preserved the pathological regex at 10x the cost.
- Slot normalization must not collapse distinct values that carry meaning (ports, config values).
- Content-addressed storage keys must be collision-resistant (full hash, not truncated).
- Never emit retrieval markers that cannot be resolved (e.g., in-memory-only aliases). When SQLite write or commit fails in CCR, return "" (fail open) rather than inventing an in-memory alias that dies with the process.
- CCR retrieval alias fastpath: never call legacy filesystem globbing (`_file_get`) on `#c...` Base62 aliases. When `default_dir()` (`~/.trimtok`) exists on disk, checking filesystem `.txt` files before SQLite strips `#c1` to `c1` and globs `c1*.txt`, causing catastrophic cache collisions with old files. Always query `FastCCRStore` (RAM LRU -> SQLite WAL) directly for `#c...` aliases.
- Atomic cross-process alias allocation: never cache an alias sequence counter in Python RAM across calls — parallel subagents sharing the CCR database will read stale values and collide on #cN aliases. Always allocate sequence numbers atomically in SQLite (`INSERT INTO meta ... ON CONFLICT DO UPDATE ... RETURNING`).
- Move storage imports (ccr) to module level — importing inside the hot path bills the one-time module load on every call (~700ms). Profile latency 2-3x after every change; a regression that persists (not just noise) is real.
- For micro-path optimisations, benchmark fresh unique payloads that force CCR writes separately from repeated-payload cache hits; compare against the opt-out baseline and the lane's stated latency budget so a token win does not silently violate its hot-path contract.
- README reduction numbers must cite real telemetry (usage.jsonl) and be computed from `saved` (see Measurement polarity). Label synthetic cases as "ceiling reference only." When the README number and a fresh honest audit disagree, the README is wrong — correct it in the same pass; an inflated claim in the repo is a lie the next session will optimise against.
- Before adding a new dependency, check if an existing dep is underutilized (rapidfuzz was already a dep but only used in delta_engine). Reject deps > 20MB or with model weights. Zero-model, deterministic philosophy must be preserved.
- Single version authority: define version once as `VERSION = "X.Y.Z"` in the central authority file (e.g. `core.py`). All packaging roots (`__init__.py`) alias `__version__ = VERSION`. Never hardcode duplicate literal version strings across multiple files. Tests must assert equality across all entrypoints and `pyproject.toml`.
- Central Workspace for Plans & Specs: Never store implementation plans, architecture specs, or design docs inside plugin directories (`~/.hermes/plugins/...`). All design documents and plans must be maintained in the central project workspace (`~/Workspace/docs/superpowers/specs/` and `~/Workspace/docs/superpowers/plans/`).
- Avoid RTK-style aggressive body stripping: completely stripping function bodies (`signatures only`) creates an extra-turn penalty where agents are forced into repetitive `read_file` offset/limit loops, inflating total turn latency and destroying single-turn comprehension. Instead, enforce Single-Turn Comprehension: retain short utility/helper functions (<15-20 lines), interfaces, and types intact; fold only oversized functions (>25-30 lines) into CCR-retrievable stubs. Preserve `LINE|` prefixes on any line manipulation to maintain 100% patch line alignment.
- Comments and docstrings follow code-craft rule 7 (one docstring line per function; comments explain why, never narrate history, measurements, or rejected hypotheses — those live in CHANGELOG.md or this skill). Extra weight here: every comment line is re-read on each `read_file` and is the first thing a fold compresses, so a narrative block pays for itself twice.
- Surrogate safety at every string exit: text that will be UTF-8 encoded downstream (e.g. json.dumps(ensure_ascii=False).encode("utf-8")) must strip lone surrogates before return. Use utf8_clean() (isascii() fast path + lone-surrogate regex sub with U+FFFD) wrapped via utf8_safe_returns() at the single exit point — never patch each internal return site individually. Count surrogate_clean in stats so telemetry surfaces it; surrogate_clean staying 0 across a session means the leak is closed.
- Head-tail min_chars must never be hardcoded at 100_000. Read the host budget first (env TRIMTOK_HOST_RESULT_CHARS, then an injected host setter), falling back to 100_000 only when nothing is configured. Boundary tests must cover the edges just below, mid-range, and just above the host cap (e.g., 39,321 / 76,800 / 100,001 chars). A threshold below the host cap causes unnecessary folding; above it causes spill (uncompressed text the host cannot accept).
- trimtok gain must report: fixed overhead (per session, before any saving), payback break-even, binary invariants (spill risk vs host cap, surrogate cleans), and sensitivity bands (chars→tokens at 3.0/3.5/4.0 c/t). Sensitivity spread across the band shows why no single char-per-token number should be cited alone.
- Pre-execution command rewriting (`prerewrite`): when injecting concise flags (`pytest -q --tb=short`, `git log --oneline -n 25`, `cargo test -- --quiet`), always bypass piped or redirected commands (`|`, `>`, `&&`, `;`) where downstream tools expect raw output, and respect user-supplied flags (skip `-q` if `-v` or `--verbose` was passed).
- Scope anchor preservation to non-log payloads: score navigation anchors (`file:line`, error classes, test names) on code, diff, and test payloads (< 50KB). Never run anchor preservation on large log tail dumps — a 400KB log contains dozens of historical test names from earlier turns that are legitimately windowed out, triggering false reverts back to 100% uncompressed text.
- Cleanup: when the user says "verify from real usage only," remove synthetic test files (stress_heavy.py, benchmark_v42.py) and old review/plan reports (reports/) that inflate or misrepresent numbers. Keep real regression tests (test_core, test_dedup, etc.) as guards. Remove dead shims (ccr_v2, root-level one-liners) only after confirming no test imports them. Run all tests after cleanup.
- Standalone CLI execution (`trimtok wrap -- <cmd>`): run commands directly via `trimtok wrap -- <cmd>` in terminal/CI without Hermes. The runner captures stdout/stderr, applies `compress_terminal(cmd_stem, raw, min_chars=512)` directly, saves the uncompressed stream to CCR, and preserves the child process exit code verbatim.
- A failure that reproduces once and never again is not a bug report: re-run N times (20 is cheap for a 3s suite) and capture the failing assertion text before writing any fix. Fixing an unreproduced failure is how you add a real regression to a green suite.
- Suite-wide test isolation: ensure `tests/__init__.py` sets `os.environ.setdefault('TRIMTOK_DATA_DIR', tempfile.mkdtemp(prefix='trimtok-test-suite-'))` so all test discovery runners (`python -m unittest discover`, `pytest`) run fully isolated from user telemetry before any individual test module is imported.
- Large machine-generated lockfile collapse: lockfiles (`package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `Cargo.lock`, `*.lock`) have no def/class symbols and pass through AST skeletonizers 100% verbatim, dumping 10K–100K tokens. Fast-gate by filename when >=4KB, store the full body in CCR (`_ccr_put`), and emit an 8-line head / 4-line tail preview backed by a standard `[@#ref]` sentinel (C1/C5 compliant), saving >90% tokens with zero intelligence loss.
- Hermes Desktop JSON envelope: the desktop app wraps every `read_file` tool result in a JSON envelope `{"content": "1|...\n2|...", "file_size": N, "total_lines": M}` before the plugin receives it. Unpack the `"content"` string, run the full pipeline on it, and repack into the same envelope with the original `file_size`/`total_lines` preserved. Without unpacking, `splitlines()` sees one giant line, line-counting breaks, and every downstream rule (lockfile filter, session cache, skeletonization) silently no-ops on 100% of desktop traffic. Detect by `result.lstrip().startswith("{")` + JSON parse for a `"content"` string key; fall back to raw passthrough on parse failure. Always repack with `json.dumps(dict(envelope, content=stub))`. Store the original full envelope in CCR (`_ccr_put(result)`) so retrieval returns the exact original wrapper, not just the inner content.

## Verification
- Empirical: build a benign log containing fault-keywords ("no error", "error-handling") and assert gate == ok and saved > 0.
- Report chars, not tokens: `usage.jsonl`/`audit.jsonl` store `before`/`after`/`saved` in characters. Any "% saved" or "token reduction" claim from those rows is a char metric; say so explicitly.
- `saved` must be computed from the delivered result, not from `stats["saved_chars"]`: an attempted fold whose CCR `put` failed was still counted as saved (the `returned_original` case). Derive `after` as the original length when `gate != "ok"` or the CCR ref is empty, and derive `saved = before - after`.
- Telemetry must never fail silently: `except Exception: pass` around usage/audit writes makes missing `ts`/`version` fields invisible. Log a warning instead, and add `ts`/`version` via `setdefault` so old rows and new rows stay comparable.
- Tests must not write to live telemetry: set `MEMCORE_DATA_DIR` (memcore) or patch the usage/audit path (trimtok) to a temp dir and assert the delta on `~/.trimtok/usage.jsonl` is 0 after a full suite run.
- Real-corpus gate: `tests/test_real_corpus.py` drives every `eval/corpus/*.json` payload through the real entry points (243 assertions: no exception escapes, never inflates, every added `#ref` resolves in the CCR, dropped faults announced, prose line ranges inside the file, headings/top-level symbols survive). It sets `TRIMTOK_DATA_DIR` to a temp dir so tests can never write production telemetry. Use it as the regression net for any lane change; it runs in ~1.4s.
- Regression: real errors (Traceback, RuntimeError, FAILED, ERROR:, HTTP 5xx, exit code, panic, assert) still detected; benign URLs ignored.
- Suite: run all test_*.py; benchmark 2-3x to rule out scheduler noise.
- Latency: calibrate with a 20,000-line unique-line payload (the shape that exposes superlinear detection cost), not with 500-line samples. As of 4.2.6: `_classify` 118ms, full `compress_terminal` on 1.56MB ≈ 163ms, which fits inside the 200ms guard.
- Retrieval: for every digest-based #ref a compressor emits, assert compress → retrieve(hash=digest) == original (end-to-end). A marker that cannot resolve is a bug, not a feature.
- Measurement polarity (the metric that has burned this project): compute reduction from the per-event `saved` field only — `sum(saved)/sum(before)`. NEVER `1 - sum(after)/sum(before)`: `after` is written only for rows that were actually rewritten, so every passthrough row contributes `after=0` and the formula silently scores "nothing happened" as 100% saved. On real trimtok telemetry the buggy formula reported 49.0% terminal / 43.8% tool while the honest number was 13.7% / 7.0% — a 3.5x overclaim that reached the README and the skill itself. Self-check on every audit: for `gate=ok` rows assert `saved ≈ before - after`; a mismatch means the fields disagree and no aggregate built on them is trustworthy.

4.2.6 implemented the rules above: `after == before` on passthrough rows, a `reason` per gate, `guard_ms` 200, `shape="ref-verbatim"` for the read_file band, test doubles with `usage_enabled: False` (mocked `gate="small"` rows purged from usage.jsonl), and the literal-prefix prefilter. Honest post-purge baseline: 4,323 events, 13.7% terminal / 7.5% tool / 9.5% overall. Ground truth is production telemetry (~/.trimtok/usage.jsonl plus the rotated .1). Run `scripts/audit_usage.py` for the honest split, per-gate buckets, size percentiles, mechanism breakdown and retrieve analysis — do not hand-roll a fresh one-off script each session, and do not trust a claimed number you did not recompute.

## Where the detail lives

| Need | Read |
|---|---|
| Measuring honestly: telemetry hygiene, per-surface attribution, audit order, scoreboards, net cost | `references/telemetry-and-audit.md` |
| A bug that production already proved, and whether it is fixed | `references/bug-ledger.md` |
| Distilled traps: polarity, storage, guard deadlines, windowing, lane-specific rules | `references/known-pitfalls.md` |
| Running and reading the `eval/` benchmark | `references/real-corpus-eval.md` |
| Lane feasibility thresholds before writing lane code | the Pitfalls table under "Creating a new lane" below |
| Install channels, per-client config, the interpreter trap | `references/install-and-wiring.md` |
| The pre-release doc sweep | `references/docs-audit-checklist.md` |
| Anchor retention across compaction (tail / checkpoint / ref / lost) | always-on rule 2 above + `eval/engine_bench.py` on ≥3 real sessions |

Load the one that matches the task. The main file is the procedure and the invariants; the references
are the evidence behind them.

## Deploying to the live Hermes install
- Hermes runs plugin code from a snapshot, not from `AppData/Local/hermes/plugins/<name>/`: `installs/<install-id>/environments/<env>/workspace/plugin-sources/<name>-<hash>/`, produced by `shutil.copytree` in `pm.workspace._generate_pyproject` when a venv generation is built. Ask `importlib.util.find_spec("trimtok").origin` which bytes are live — that is the only authority. Diff the snapshot with `diff -rq --strip-trailing-cr` (repo is CRLF, snapshot LF: plain `diff -rq` reports ~12 false differences). A subprocess `import trimtok` always re-reads disk and proves nothing — the live process keeps its imported version in memory until restart, so `version` in the newest `usage.jsonl` row is the only proof of what is running.
- A rebuilt snapshot is **not** live code: the host imports trimtok once at startup, so `VERSION` and every function stay frozen until Hermes restarts. A fresh `python -c "import trimtok"` loads the new file and hides the staleness — the only honest check is the `version` field on the newest `usage.jsonl` row, which the running process wrote. Zero rows carrying the bumped version = the new lanes are not running yet.
- The source that rebuilds feed from is a **git clone** at `AppData/Local/hermes/plugins/<name>/` (not `~/.hermes/plugins/`). Keep it clean and at `origin/main`: hand-copying new files into it leaves a dirty tree on an old HEAD, which makes `hermes plugins update` (a `git pull`) unsafe and makes Hermes nag "updates available". Correct order: push the workspace repo, then `git fetch && git reset --hard origin/main` in the checkout, then verify `diff -r --strip-trailing-cr` against the live snapshot is empty (source differs only by CRLF after a reset).
- Copying into `plugins/<name>/` alone changes nothing at runtime: the snapshot keeps the old bytes and `members_stamp()` keeps hashing the old content, so the install is still reported as in sync. Deploy = copy into `plugins/<name>/` **and** run an explicit venv sync so a new generation copies the new bytes; the code is only reloaded in a new session.
- The memcore memory provider needs no engine copy: `plugins/memcore` is a thin adapter (`provider.py`) that spawns `~/.cargo/bin/memcore.exe mcp` over JSON-RPC; the engine is a single Rust binary installed with `cargo install --path .` from `~/.memcore/repo`. Restart the gateway after changing the adapter.
- A long-lived MCP server pins one generation for its whole life: a server spawned from env X keeps importing X's snapshot even after `facts.json` advances. Every generation on disk must therefore hold the same bytes, or the change is live only in the process that restarts. `find_spec(...).origin` tells you which generation a *new* process would pick; only a process restart tells you which one an existing server holds.
- A bare `.py` newer than its `__pycache__` entry is not enough — the `.pyc` must be invalidated by mtime+size, and a copied file that preserves the old size keeps serving stale bytecode. After any copy into a snapshot, purge `__pycache__` under `plugin-sources/` and re-import in that env's own venv to prove the new bytes load (`'marker' in inspect.getsource(module)`), not just that the file exists.
- Prove a deployment from telemetry, never from a file listing: stamp a probe row (`_usage({'surface': 'manual', ...})` or a one-shot CLI run) into each live log and check for the new schema keys (`version`, `query_sha256`) with a timestamp after the deploy. Old rows keep the old shape forever, so count rows by schema, not by total.

Hermes loads the engine from `plugins/trimtok` via `find_engine_dir` → `user_plugins_dir`; the plugin must define `clone_for_agent()` or Hermes silently falls back to the built-in compressor. Snapshot deploy locations: `C:\Users\gugmn\AppData\Local\hermes\installs/*/environments/*/workspace/plugin-sources/trimtok-*`.

## Creating a new lane (feasibility first)

Before writing any lane code, prove the approach on real data. A prototype that saves 26% on 10 hand-picked files may save 1.5% on 136 production files.

### Step 1 — Feasibility probe (no code yet)
Extract real production payloads for the target tool. For each candidate approach (cross-session cache, fold, index shrink, terminal filter, etc.), measure: input bytes, output bytes, gate decision, ref resolvability. Kill any approach where savings fall below threshold or where data would be lost or corrupted. Record rejection reasons with real numbers — the Pitfalls table below carries the thresholds.

### Step 2 — Implement the surviving lane
Add the lane function with name `<tool>_<purpose>_index`. Wire it into the compressor entry point with a gate check (`min_chars`, success flag, entry count). Keep the lane pure: input raw JSON, output shrunk JSON + optional CCR ref hint. Never fold decision-critical content (names, descriptions, categories the model uses to choose); park payload (paths, tags, linked_files, metadata) behind a CCR ref.

### Step 3 — Write boundary tests
Tests must cover: non-JSON input, failed payload (`success:false`), below-threshold size, missing/empty fields, non-dict entries, wrong tool name, already-marked payloads, and insufficient gain. All must pass before the lane is considered done.

### Step 4 — Verify and sync
Run the full test suite. Sync changed files to the live plugin snapshot. Verify the snapshot loads the new lane (`hasattr(lanes, '<lane_name>')`). Commit as a single change without version bumps unless directed.

### Pitfalls
| Pitfall | Why |
|---------|-----|
| Prototype numbers lie | A prototype on a hand-picked sample can overstate savings 17x (26% vs 1.5%). Always measure on the full real population before building. |
| Fence pairing bugs lose data | Using the same open/close condition for code fences causes unterminated blocks and swallowed lines. CommonMark rule: closing fence must have no info string; unterminated fence → skip the block, don't drop the file. |
| Don't compress decision-critical content | If the model needs it to choose (skill name, trigger, category), folding it breaks the tool's purpose. Keep pickable fields visible. |
| Sync is not optional | Code that passes tests but isn't in the Hermes snapshot is dead code. Verify the snapshot after every lane change. |

## Token-saving lanes (compression stages, in order)
1. **Web-intake shave** (`dedup.py`): unwrap `web_extract`/`web_search` JSON (`results[].content`, `data.web[].{title,url,description}`) into clean text before `shave_tiered(..., domain="web-doc")`. Never route raw JSON (escaped newlines → one line → 0 saved) into terminal windowing. Store the full envelope in CCR with `#ref` so retrieval returns the exact original wrapper.
2. **Test-runner prune** (`pruners.py` / `core.py`): add `prune_test_runner` to collapse `... ok` / `PASSED` blocks (>=8 consecutive passing lines) into `[tt:tests N passed folded]`. Preserve every `FAIL`/`ERROR`/`FAILED` line and the final summary. Run after `prune_traceback`, before line classification.
3. **Session cache-hit** (`dedup.py`): `skills_list` and `skill_view` with identical `(tool, args, digest)` in the same session return a `[tt:*_cached ...]` pointer instead of recompressing. Cache keyed on the tool's result digest + session id.
4. **Path-prefix fold** (`dedup.py`): `search_files` results sharing a common directory prefix collapse to `{"@prefix": "<dir>", "files": [<relative>...]}`. Group paths by root signature (`C:/` vs `/c/`, etc.) before computing common prefix — mixed Windows/MSYS roots break `os.path.commonpath`.
5. **session_search fold** (`dedup.py`): keep `session_id`, `title`, `link`, `snippet`, `matched_role` intact; fold `tool_calls` (>=400 chars) to tool-name refs, and head/tail `bookend_*` / `messages[].content` (>=800 chars) with `#ref` pointers. Never fold below `min_chars`.

6. **skills_list_index lane** (`lanes.py` + `dedup.py`): `skills_list` tool results shrink to name/description (≤80 chars)/category with path/tags/linked_files parked behind a CCR `#ref`. Measured 42,254 → 17,230 chars (59.2%) on 136 skills. Gate: ≥3 skills, ≥512 chars, `success:true`, entries are dicts with names.

## Install and cross-client wiring

Trimtok must be installed and its stdio MCP server registered on each client before the audit pipeline can run. Channel choice, per-client config files, the interpreter trap, uvx zero-install, and the hooks-vs-MCP distinction are in references/install-and-wiring.md.

Key rules distilled there:
- `trimtok install` writes exactly five things (MCP entry per client, skill file, antigravity cache, CCR store, nothing else) — it does not touch PATH or set env vars.
- `trimtok install` writes `command` as `sys.executable`; a deleted/rebuilt venv silently breaks every client. Use `uvx --from trimtok trimtok-mcp` as `command` for an entry that survives venv rebuilds.
- Only Hermes gets automatic in-path compression; every other client gets tools the model must call. On non-Hermes hosts use `trimtok wrap -- <cmd>` or `trimtok mcp-proxy -- <server>`.
- Three clients are non-standard: `vscode` uses key `servers`, `codex` uses TOML `[mcp_servers.trimtok]`, `opencode` uses `mcp` with `command` as an array.

## Releasing a version

Order that leaves every surface consistent, all four verified externally:

1. Re-measure before claiming: `TRIMTOK_DATA_DIR=$(mktemp -d) python eval/audit_honesty.py`, `eval/eval_real.py --quiet`, `eval/fix_accuracy.py`, `eval/decision_eval.py`. Fix every doc number in the same pass and state any drop with its cause.
2. `git tag -a vX.Y.Z -m ...` (untagged releases make `git bisect` blind), then `git push origin main --tags`.
3. `git -C <plugins checkout> fetch && git reset --hard origin/main` so the source tree that rebuilds snapshots is clean and on HEAD; a dirty checkout breaks `hermes plugins update` (a `git pull`) and makes Hermes nag.
4. Copy the changed package files into every `plugin-sources/trimtok-*` snapshot, purge `__pycache__`, and confirm with `diff -q --strip-trailing-cr` plus an import of `VERSION` from the snapshot.
5. Release: `gh release create vX.Y.Z -R <owner>/<repo> --title "vX.Y.Z — <one line>" --notes-file <notes>`. `.github/workflows/release.yml` fires on `release: published` and publishes to PyPI via Trusted Publishing — no token. If `gh` errors with `failed to run git: ... Access is denied`, it is gh's git discovery: run from `C:/` and always pass `-R`.
6. Verify outside the tool: `curl -s https://pypi.org/pypi/<pkg>/json` must show the new version with wheel + sdist, and `git ls-remote --tags origin` must show the tag pointing at the release commit. A workflow "success" and a push's own output are self-reports.
7. `python -m pip install -U <pkg>` so the site-packages CLI reports the new version too, else `trimtok --version` disagrees with the snapshots.

## Documentation freshness audit

Run before any release or on request to keep README.md, llms.txt, docs/*.md and plugin.yaml honest against verified ground truth.

1. Re-run the scoreboard against ground truth: real-corpus eval + audit_honesty + unittest + pytest (see references/real-corpus-eval.md). Record the per-version cohort table — never an all-versions aggregate.
2. Sweep every public number/claim in each doc against live results. Fix stale corpus sizes, saved %, test counts, event counts, telemetry dates, and any number whose derivation you did not personally recompute. Label any number inferred only from a code read as "inferred, not measured."
3. Standardize badges: static badges only. Remove dynamic version badges (PyPI version badge and anything that changes weekly); they advertise a number that rots between releases. Keep static badges (Python version, storage tier, license).
4. Fix honesty claims: do not state the project has capability X on a host where it does not. For trimtok, plugin hooks (automatic in-path compression) exist only on Hermes; every other client gets MCP tools the model must call. Say so explicitly where integrations are listed.
5. Validate every internal anchor and relative link resolves. Broken links read as neglect.
6. Keep plugin.yaml description short — two sentences. Do not enumerate every lane; that list rots with every release and nothing reads it.
7. Push, then verify each changed file is live via `curl ... raw.githubusercontent.com/<user>/<repo>/main/<file>` returning HTTP 200. PyPI renders README from sdist, so the PyPI page lags until the next release — note that instead of re-uploading.

Always-on rules:
- Zero unproven characters: every reduction % and corpus figure cited in docs must tie back to eval_real/audit_honesty output you just re-ran.
- Per-version cohort, never all-versions aggregate: buckets fixed mid-history keep old rows and dominate the total.
- Lead with the unflattering number and the inflated one side by side; state measured vs inferred vs hypotheses explicitly.
- Published drop after a fix: publish the number together with its cause and the trade it bought; a silently corrected number reads as sloppiness or spin.
See references/docs-audit-checklist.md for the full reusable checklist.
