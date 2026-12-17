---
name: trimtok
description: Trimtok operate audit maintain and port hot paths to Rust.
license: MIT
metadata:
  version: "2.2.0"
proof_contract:
  {
    "schema_version": "skill-proof.contract.v1",
    "skill": "trimtok",
    "requirements": [
      {
        "id": "REAL_EVIDENCE",
        "description": "Real evidence observed this turn: a terminal command exited 0 (test run, doctor, or telemetry read). A bare exit 0 does not by itself prove telemetry rows exist — read usage.jsonl/audit rows when claiming telemetry.",
        "verifier": "tool_result",
        "tool": "terminal",
        "expected": {
          "exit_code": 0
        },
        "must_pass": true
      }
    ]
  }
---

# Trimtok — Context Compression & Section Retrieval Hub

Version authority: `C:\Users\gugmn\Workspace\trimtok\pyproject.toml` (`version`) resolved by `trimtok/core.py` `_resolve_version()` → `VERSION` (5.13.0 at last repo read). The `metadata.version` above is this skill's revision, not the binary version — never quote it as the trimtok release.

Tools surface depends on host lane — do not collapse them:

- **Hermes plugin lane** (`trimtok/__init__.py` `register()`): hooks do the folding in-path (`transform_terminal_output`, `transform_tool_result`, `post_llm_call`, `pre_llm_call`, `on_session_start/end`) and only two tools are registered: `trimtok_retrieve` and `trimtok_exec`. The ContextEngine (`register_context_engine`) compacts history and stashes oversized payloads behind `#ref`s.
- **MCP / non-Hermes lane** (`trimtok/mcp_server.py` `TOOLS`): five model-called tools — `trimtok_compress_terminal`, `trimtok_compress_tool`, `trimtok_retrieve`, `trimtok_exec`, `trimtok_status` (`status`, `usage`, `doctor`, `gain`, `discover`, `purge`). No hook fires; compression happens only when the model calls a tool. Pass `file_path` to fold a log/JSON/source file on disk without loading it raw, and `section` (`errors`, `diff`, `summary`, `tail`) / `grep` / `intent` / `offset`+`limit` to retrieve exact slices.

Host-budget note (5.13.0): HEAD_TAIL folding starts at `dedup.host_result_chars()` — explicit `host_result_chars` config > `TRIMTOK_HOST_RESULT_CHARS` env > Hermes `budget_for_context_window().default_result_size` > 100,000 default. There is no hardcoded `_HT_MIN_CHARS` anymore.

## Reference Routing (Load On Demand)

| Task | Read First |
| :--- | :--- |
| Auditing pipeline, fixing polarity/detection/CCR bugs, real-corpus eval, release & docs | `references/context-compression-maintenance/SKILL.md` |
| Compressing CLI output via agent PreToolUse hooks (PowerShell quoting, skip-list, safety) | `references/trimtok-command-compression/SKILL.md` |
| Evaluating and comparing context token compression ecosystems | `references/context-compression-ecosystem/SKILL.md` |

## Shared Invariants

- **Fail-open under deadline or error:** Compression must return raw input if `guard_ms` expires or any exception occurs — never drop content silently.
- **Fault polarity preservation:** Error rails, stack traces, exit codes, and non-English diagnostics are never folded away.
- **CCR integrity before alias:** Emit a `[tt:... #cN]` marker only after the raw payload is confirmed persisted in SQLite WAL CCR.

## Loop Guard & Content-Tool Folding Policy (always-on)

Content-delivery tools — any tool whose result IS the answer the model asked for — must never be folded. Set `Policy(verbatim=True, reason="content_tool")` on: `trimtok_retrieve`, `trimtok_exec`, `skill_view`, `skills_list`, `brain_read`, `session_search`, `todo_list`. A repeat call ships the body verbatim, not a stub.

When a rerun follows a lossy fold, ship the body verbatim plus one `[tt:loop_break]` line (gate `rerun_verbatim`, `loop_break=1`, saved 0) — never a `[tt:rerun #ref]` pointer, which makes the model blind to what it asked for and provokes re-calls.

Lossless cleanups (tier0 micro, `skill_clean`) do not count as folds.

**Fingerprint:** `_fold_fingerprint` must hash every non-volatile arg. Volatile keys (`tool_call_id`, `call_id`, `session_id`, `task_id`, `turn_id`, `message_id`, `id`) are excluded. Never use an arg whitelist — dropping `hash`, `name`, or `code` collapses different requests into one fingerprint and fires false rerun flags on unrelated calls.

**Sweet-spot decision:** token reduction must not cost model confidence. If folding makes the model re-call because it cannot see what it asked for, back off — do not keep token reduction at the expense of quality. Measure before/after (A/B probe: 3 identical calls per tool), and if a change does not work, revert and take a different approach rather than forcing it. Tight identical-call loops are rare (~1% in production store); the real target is folds on *different-args* calls that blind the model, not deduplicating identical repeats.

## Verification

- The `proof_contract` above (`REAL_EVIDENCE`, verifier `tool_result`, tool `terminal`, `exit_code: 0`) only records that a terminal command succeeded this turn. It does not prove telemetry exists and it is deliberately not pinned with `command_contains` — trimtok has two valid evidence paths (test run, or doctor/telemetry read), so pinning one would false-flag the other. Before claiming telemetry-backed savings, read real `~/.trimtok/usage.jsonl` rows (production `version`, `surface`, `gate`) plus `audit.jsonl`; a passing test suite alone is build health, not production evidence. Never use synthetic ceiling benchmarks.

## Real-Production Evaluation (before any 1.0 claim)

Do not quote README corpus numbers as production truth. Run the full evaluation path and record real evidence:

1. `python3 -m trimtok gain` — production savings across real usage events (e.g. 23.9% saved), not just the curated corpus ratio (72.53%). Record `gate_fail_payloads`, passthrough counts, and shapes with <10% savings.
2. `python3 -m trimtok doctor` — CCR SQLite integrity, chunk/FT sync, telemetry health, plugin health. All checks must return `[OK]`.
3. `uv run --extra dev pytest tests/` — record real pass/fail count; do not trust README if it lags the codebase.
4. `python eval/eval_real.py --json <path>` — inspect `gate_fail_payloads`, `ms_p95`, `pct` per row; confirm `gate_fail_payloads == 0` and latency p95 under the 200 ms guard.
5. Read real telemetry rows in `~/.trimtok/usage.jsonl` + `audit.jsonl` (production `version`, `surface`, `gate`). A passing test suite is build health, not production evidence.
6. Version/release consistency: `pyproject.toml` version must match git tags and GitHub releases. Backfill missing tags before tagging a new major version.

## Blockers Before Tagging 1.0

Clear every item before a 1.0 tag:

- **skill_view verbatim vs telemetry conflict:** The policy says skill_view bodies pass through verbatim at 0%, but telemetry shows skill_view is the #1 saver at 46%. Resolve the contract (verbosity-by-design vs compression-by-default) and encode it in a test before tagging.
- **Retention contract:** CCR chunks expire (998/1054 expired at last read). A 1.0 tag must state the retention TTL and announce dead refs explicitly; "lossless" must not mean "forever."
- **README sync:** Update README to match real test count and to separate curated-corpus ratio (72.53%) from production savings (23.9%).
- **Backfill release tags:** Releases 5.11–5.13 exist in `pyproject.toml` but have no git tags or GitHub releases. Backfill before tagging 1.0.

## Pitfalls Observed (Generalizable)

- **Reduction overclaim via passthrough math:** Computing `1 - sum(after)/sum(before)` scores passthrough rows as 100% saved and overclaims ~3.5x. Assert `saved ≈ before - after` on `gate=ok` rows only.
- **ref-verbatim is 0% by design:** 916 production events (25% of volume) save 0%. Do not average corpus ratios over production volume without weighting by shape.
- **Version/release drift:** `pyproject.toml` can say 5.13.0 while the latest GitHub release is v5.10.0 with no tags for intermediate releases. Verify all three surfaces before claiming "latest."
- **God-module drift:** `dedup.py`, `context_engine.py`, `__init__.py`, `ccr.py` are 60–75 KB each. Treat new lanes as opt-in plugins, not core additions, to keep the 1.0 surface reviewable.
- **Fingerprint whitelist collapse:** `_fold_fingerprint` that keeps only an arg whitelist (e.g. `command`/`file_path`/`query`) drops `hash`, `name`, and `code`, so every call of those tools in a session shares one fingerprint and the rerun flag fires on *different* requests. Hash every non-volatile arg; exclude only volatile keys (`tool_call_id`, `call_id`, `session_id`, `task_id`, `turn_id`, `message_id`, `id`).
- **Content-tool folding blinds the model:** folding `trimtok_retrieve`, `skill_view`, `skills_list`, `brain_read`, `session_search`, `todo_list`, or `trimtok_exec` strips the answer the model asked for, so it re-calls with different args and never converges. Mark these `verbatim=True, reason="content_tool"`; never ship a `[tt:rerun #ref]` pointer on a rerun — ship the body plus one `[tt:loop_break]` line.

## Repository Trimming & Dead-Artifact Cleanup (always-on)

Run this before cutting anything in the trimtok repo:

1. **Inventory first, cut second.** `git ls-files` gives tracked files; `git status --porcelain` gives untracked. List root directories outside the protected set (`.git`, `.venv`, `.github`, `agy-plugin`, `assets`, `docs`, `eval`, `scripts`, `tests`, `trimtok`, `.superpowers`). Split them into empty-tree dirs and non-empty-tree dirs; never delete a non-empty stray dir without proving its contents are dead.

2. **Empty untracked directories are always safe to delete.** Git does not track directories, so an untracked empty root dir is reproducible debris from test/eval runs. Delete bottom-up (`os.walk(topdown=False)`, `os.rmdir`), then confirm `git status --porcelain` stays clean.

3. **Fix the temp root cause, not the symptom.** `tempfile.mkdtemp()` without `dir=` writes throwaway stores into the repo root when `TMPDIR` is unset. Grep `mkdtemp` across `tests`, `trimtok`, `eval`; any hit without `dir=` will recreate the debris on the next run. Pin temp to `tempfile.gettempdir()` (`%TEMP%` on Windows) or an explicit external path before running tests again.

4. **Zero test references is not enough to delete tracked code.** `tests=0` hits only means pytest does not import it; eval runners and one-off probes run manually outside pytest. Grep `tests/`, `eval/`, tracked docs, and `.github/workflows` for the symbol or filename. Require zero references everywhere before deleting; last-commit age is supporting signal only, never the delete criterion.

5. **Cut in layers, get approval between layers.**
   - Layer A: delete empty untracked dirs — reversible, no snapshot needed.
   - Layer B: delete one-off tracked probes/builders with zero references — commit or snapshot first; there is no rollback path otherwise.
   - Layer C: wide cut of Colab/sadist runners — requires a doc + workflow reference sweep; highest risk.
   Execute only the layer the user approves; never auto-escalate.

6. **Verify after every test run.** Recount stray root dirs after pytest/eval completes. If a new untracked dir appears, fix the `mkdtemp` call that created it instead of deleting the symptom repeatedly.

## Single Data Directory: `~/.trimtok` Only (always-on)

Trimtok must write to exactly one directory: `~/.trimtok`. When consolidating:

1. **Remove all data-dir overrides.** Delete `TRIMTOK_DATA_DIR`, `TRIMTOK_AGY_DIR`, and any gemini-brain or temp-fallback resolution paths from `ccr.default_dir()` and from every helper that resolves the store dir (e.g. `agy_common.resolve_ccr_dir()` must return `Path.home() / ".trimtok"` identically).
2. **Kill legacy auto-migration.** If `~/.trimtok` does not exist, do not copy from `LOCALAPPDATA/hermes/plugin-data/trimtok` or `~/.hermes/plugin-data/trimtok`. The directory is created on first write.
3. **Isolate tests and eval via `HOME`, not `TRIMTOK_DATA_DIR`.** Eval scripts, step runners, and parity harnesses must set `HOME` (and `USERPROFILE` on Windows) to a throwaway dir so `~/.trimtok` lands there. Never point `TRIMTOK_DATA_DIR` at a repo-relative path — when `TMPDIR` is unset, `tempfile.mkdtemp()` without `dir=` writes debris into the repo root.
4. **Add a lock-in test.** A test that asserts `ccr.default_dir() == Path.home() / ".trimtok"` even when `TRIMTOK_DATA_DIR` is set, plus tests that `HOME` follows a temp dir and that agy hooks resolve to the same dir.

## Change Review Before Commit — GO / ITERATE / KILL Verdict (always-on)

Run this before any trimtok commit. Give exactly one verdict — **GO**, **ITERATE**, or **KILL** — never hedge or soften.

1. **Diff stat vs claimed scope.** `git diff --stat HEAD` — if the message says "split files / break along seams" but line counts grew and `def` counts are unchanged (e.g. `core.py` 914→953, `context_engine.py` 1508→1519, 21→21 defs), the scope claim is drift. Fix the commit message to match the real scope, or do the split in a separate change first.
2. **Full suite, not a subset.** `python -m pytest -q` — record the real pass/fail count. A green subset does not prove the whole tree.
3. **Timing changes need baselines.** Softening a threshold (e.g. 100 ms → 250 ms) without printing real 3-run medians before/after is threshold laundering, not optimization. Record medians or revert.
4. **Untracked test files.** `git status --porcelain` shows `??` entries — add them before commit or they vanish on checkout.
5. **Verdict rules.** GO = all checks pass, real evidence attached. ITERATE = fix the listed issues, then re-review. KILL = revert the change and take a different approach.

## Dead-Code Detection Patterns (trimtok-specific)

- **Unread accumulator:** a variable assigned in 2+ branches but never returned, never written to stats, and never read downstream (e.g. `pair_scale` assigned at four sites in `core.py`, never consumed). Grep assignments vs reads; if reads == 0, delete.
- **Imported-but-uncalled:** a symbol imported but all callers route through a replacement (e.g. `estimate_tokens` imported at `core.py:71,91` but every caller goes through `tok_pair` in `signals.py:100-110`). Grep the symbol across `trimtok/`; zero hits outside the import line = remove the import.
- **Unused parameter:** a parameter accepted but never referenced in the function body (e.g. `strict` in `_run_corpus`). Remove the parameter or actually use it.

## Test Discipline for Trimtok Changes

- **One behavior per test method.** A single method carrying ~190 asserts fails at the first assert and hides the rest. Split monolithic methods into per-behavior test methods so one failure isolates the broken behavior instead of masking the rest.
- **No silent test files.** Revived or new test files must be discoverable (unittest `TestCase` subclass with `def test_` methods) or explicitly skipped with a reason — never left silent. Check `git status --porcelain` for `??` test files before committing.
- **Corpus test timing flake.** `test_real_corpus.py` can turn red under CPU contention without a logic failure. Re-run before treating a red corpus run as a regression.

## Git History Surgery & Per-Commit Verification (always-on)

Before reshaping Trimtok commit history, follow these rules. Exact command syntax and templates are in `references/git-history-surgery/SKILL.md`.

1. **Cherry-pick pathspec is not portable on old Git.** Check `git --version` first. Git builds at or below 2.56 on Windows reject `git cherry-pick <sha> -- <path>` with "bad revision". Fallback: `git checkout <sha> -- <path>` then `git add` + `git commit` — same net effect for single-file recovery, no editor required.
2. **Bisect-safe commit ordering.** When a refactor removes a symbol that old tests mock, carry the mock fix in the SAME commit as the removal — never a later commit. Otherwise the refactor commit fails its own targeted suite and violates "each commit passes on its own."
3. **Verify each commit independently.** After every commit, `git checkout <sha>` and run `python -m pytest -q <targeted test files>`. A green full suite on HEAD does not prove each intermediate commit is self-consistent; `git bisect` breaks on red intermediate commits.
4. **Rebase editor stall → abort, switch method.** If `git rebase -i` stops at an editor with a clean todo (no file edits pending), `git rebase --abort` and use `git checkout <sha> -- <paths>` + `git commit` instead.
5. **Commit message must match real diff stat.** Run `git diff --stat HEAD` before writing the message. If the message claims "split files / break along seams" but `def` counts and line growth show no structural change, rewrite the message to match real scope or do the split first. Do not claim work not done.
6. **Untracked test files vanish on checkout.** `git status --porcelain` shows `??` entries — `git add` them before checkout or commit, or they disappear when switching commits.
7. **Smoke-test behavior changes with a real probe.** When changing an error/header path, write a standalone script in the scratch dir (not the repo), run it against the real code, and assert the exact output line before declaring done.

## Rust Port Phase Workflow (always-on)

When porting Trimtok hot paths from Python to Rust (phase map in `rust/PORT_PLAN.md`), run this sequence per API before declaring a port complete:

1. **Differential fuzz first.** Exercise ≥20,000 differential cases against the Python implementation. Require 0 mismatches, and include at least one mutant that fails to prove the harness discriminates.
2. **Parity gate green.** Run `rust/parity/check.py`. On Windows, set `TMPDIR` to an external writable path first — the Hermes scratch dir can reject `mkdtemp` with WinError 5 and land debris in the repo root. Expect `N/N identical` and `gate PASSED -- byte-identical to golden <hash>`.
3. **Remove the Python implementation in the same change.** "Rust-only" means no Python implementation fallback for that API. Delete the Python module alongside the Rust binding in one commit.
4. **Record measured results.** Log fuzz counts, mismatch counts, and parity gate output in `CHANGELOG.md`. Record real `python -m pytest -q` pass/fail counts; do not trust README if it lags the codebase.
5. **Engine decision is closed.** Use explicit guard-character/scanner rewrites on the plain `regex` crate. Do not add `fancy-regex` (measured slowdown, new runtime error mode, unchanged U+0130 case-folding gap). `skeleton.py` stays in Python unless a parser proves byte-identical CPython 3.14 `ast` behavior on all eight parity goldens plus a 20,000-case oracle.
6. **Fuzz pitfalls from shipped ports (generalizable rules).** Guard intersection: `(?![0-9])` followed by group tail `(?![A-Za-z0-9_])` matches nothing when both must hold at the same position — merge into one consuming guard before shipping. `looks_suspicious` prefilter cannot be dropped: CPython `str.lower()` expands `İ` to `i̇`, so lines the case-insensitive regex alone would match are rejected by the prefilter — dropping it breaks parity on `faİlureſ`-style input. Rust `` counts Mn marks as word chars; CPython `str.split()` counts U+001C–U+001F as whitespace but Rust `char::is_whitespace` does not — carry `py_is_space` in the port.
7. **Verdict before commit.** Give exactly one verdict — GO, ITERATE, or KILL — on the port change. GO = fuzz green + parity green + Python impl removed + suite passes. ITERATE = fix the listed gap. KILL = revert the port and keep the Python implementation.

## AGY Hook Porting to Rust (Phase 4a, always-on)

When porting AGY hook scripts to a native Rust binary (workspace member `rust/trimtok-hook`, package + bin name `trimtok-hook`), follow these rules:

1. **Port only hooks with no trimtok/ccr or CPython `ast` dependency.** `agy_pre_invocation` + `agy_pre_tool_use` (and the `agy_common` helpers they use) → Rust. `agy_pre_read_gate` stays Python until CCR lands in Rust (Phase 5) because it imports `trimtok.ccr` and runs CPython `ast`.
2. **Never panic on bad input.** Malformed or empty stdin must fail-open like the Python mains (emit `{}` or `{"decision": "allow"}`). Deps: `serde_json`, `regex`, optionally `trimtok-core`; std only otherwise; NO pyo3.
3. **Subcommands:** `trimtok-hook pre-invocation` and `trimtok-hook pre-tool-use`. stdin = AGY JSON payload; stdout = exactly one JSON line + `\n`, non-ASCII kept raw (equivalent to Python `json.dumps(ensure_ascii=False)`).
4. **Interpreter resolution:** `TRIMTOK_PYTHON` env if set; else resolve `python` on PATH to an absolute path; else fall back to the literal `python`. The rewritten run_command line needs an interpreter the Python script took from `sys.executable`.
5. **Runner path:** resolve `agy_run_compressed.py` as `exe_dir/../scripts/agy_run_compressed.py` when it exists (binary ships at `agy-plugin/bin/`), canonicalised to an absolute path so the rewritten command matches the Python script.
6. **Build script `scripts/build_hook.py`:** `cargo build --release -p trimtok-hook` from `rust/`; copy binary to `agy-plugin/bin/trimtok-hook.exe` (win32) / `trimtok-hook` elsewhere; print the copied path. Rebuild the `.pyd` too only if `trimtok-core` changed (`scripts/build_fast.py` + parity gate).
7. **`agy-plugin/hooks.json`:** switch only the PreInvocation entry → `bin/trimtok-hook pre-invocation` and the PreToolUse (run_command|...) entry → `bin/trimtok-hook pre-tool-use`; keep timeouts. Leave read_file|view_file on Python.
8. **Oracle `rust/hook-parity/check.py`:** differential harness with ≥60 payload sequences covering both hooks (run_command wrap yes/no/skip/long, write tools with a persisted [tt:] stub and a prompt-prefix config path, repeated grep_search/find_by_name, read_board with/without seqs, invoke_subagent twice for idempotency, pre-invocation transcripts below/at/above each threshold, stale/fresh created_at, /compact rearm, missing transcript). Run Python script and Rust binary each in an isolated temp HOME/state dir. Compare parsed stdout JSON equality (normalise the random temp-script filename but assert the referenced script file exists and bytes match) and resulting conversation state semantically. Prints `N/N identical`; exit non-zero on any mismatch. Verify kill switches (`TRIMTOK_AGY_DISABLE=1`, `TRIMTOK_AGY_WRAP=0`) behave the same on both.
9. **`tests/test_agy_hook_rust.py`:** pytest runs the oracle (subprocess, TMPDIR-safe), asserts exit 0 / `N/N identical`; skips cleanly if the binary is absent.
10. **Measure hook wall time before vs after** as real subprocesses (isolated HOME/TRIMTOK_AGY_STATE_DIR/TRIMTOK_GEMINI_ROOT); report best + median over 5 runs per payload. Do not substitute estimates.
11. **Smoke test the deployed binary** before removing the Python hook. From the plugin install dir (`agy-plugin/`), echo JSON payloads into `bin/trimtok-hook pre-tool-use` (run_command with CommandLine → `{"decision":"allow","overwrite":{...}}`; read_board → `{"overwrite":{"limit":25}}`) and `pre-invocation` (missing transcriptPath → `{}`). Each must print exactly one JSON line + `\n`. The read_file gate stays Python (`scripts/agy_pre_read_gate.py`) returning deny+skeleton — do not expect the binary to handle it.

## Phase scope (from `rust/PORT_PLAN.md`; confirm current status before starting):
- Ported (Phase 1): listing.py, diff.py, test_runner.py, traceback.py, search.py, fold.py — into `rust/trimtok_fast/src/lib.rs`.
- Ported Phase 2b: scalar `signals.is_fault_line` — Rust-only, fuzz green (≥20,000 cases, 0 mismatches), parity gate green (32/32 identical), Python implementation removed in the same commit.
- Ported Phase 3: cargo workspace `trimtok-core` (pure Rust, zero pyo3 — verify `cargo tree -p trimtok-core | rg pyo3` yields no match and `rg pyo3|Bound<|PyResult|PyAny rust/trimtok-core/src/lib.rs` yields 0) + `trimtok_fast` pyo3 adapter (403 lines, 21 `#[pyfunction]`). Build via `scripts/build_fast.py` (`cargo build --release -p trimtok_fast`, copies `.pyd` to `trimtok/trimtok_fast.cp314-win_amd64.pyd`). Entry points still resolve via `trimtok/core.py`.
- In progress Phase 4a: AGY hooks `pre-invocation` + `pre-tool-use` → `rust/trimtok-hook` binary (this section above); `pre-read-gate` stays Python until CCR lands in Rust (Phase 5).
- Pending Phase 2: `policy.py`, `guard.py`, `filters.py`, `context_engine.py`, `dedup.py`. Measure real production impact before selecting one; do not port cold CLI/report code (`report.py`, `cost.py`, `__main__.py`) for language uniformity. `ccr.py` — review vault boundaries only if a measured correctness/type-safety case justifies porting.

## Post-Port Quality Plan (docs/QUALITY_PLAN.md)

After the port lands, quality work continues on the Python side. The plan lives in `docs/QUALITY_PLAN.md` (repo `Workspace/trimtok`) with six phases. Run Q1 first — it has the biggest measured win (import overhead) on the smallest surface.

| # | Focus | Measured driver |
|---|---|---|
| Q1 | Lazy `trimtok/__init__` (PEP 562 `__getattr__`) + `trimtok-hook ccr-put/get` | `import trimtok` = 170.9 ms, 20 modules; interpreter floor 63 ms; read gate 223 ms |
| Q2 | `Config`/`Engine`/`TtError{Deadline,BadInput,Io}` + fail-open at adapter | Error model not landed; failures invisible today |
| Q3 | Single `dialect.rs` + decision log + dialect test (0x110000 scan) | 20+ hand-translated patterns = drift surface |
| Q4 | Byte vs code-point cost model explicit | Repeated mutant class in phases 1–2 |
| Q5 | Parallel chunks, deterministic order (rayon), ≥4k-line batches | Wall 193 ms, 24.5k-line corpus, 4 CPUs |
| Q6 | Retire dead glue (`fuzzy_batch` pyfunction, per-line FFI wrappers) | Dead surface hides the real contract |

Suggested order: Q1 → Q6 → Q3 → Q2 → Q4 → Q5. Q5 needs Q2's `Result` to fail deterministically.

Give exactly one verdict before any Trimtok commit — **GO**, **ITERATE**, or **KILL** — never hedge: GO = all checks pass with real evidence; ITERATE = fix listed issues then re-review; KILL = revert and take a different approach.
