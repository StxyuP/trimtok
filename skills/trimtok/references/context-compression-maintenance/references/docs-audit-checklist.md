# Documentation freshness audit checklist — trimtok

Reusable checklist for auditing and refreshing public-facing docs against verified ground truth. Run before any release or on request.

## 1. Re-run the scoreboard (ground truth first)
```bash
# trimtok project root
python tests/test_real_corpus.py        # standalone real-corpus script, not unittest discover
python -m unittest discover -s tests   # 168 tests (2 skipped); 267 with pytest
TRIMTOK_DATA_DIR=<isolated-dir> python eval/eval_real.py --json <result.json> --quiet
python eval/audit_honesty.py           # claimed == proven, 0 unproven chars
```
Record: per-version cohort table, saved %, gate failures, unproven chars. Never count investigation tool calls as clean production workload.

## 2. Sweep public numbers/claims
| Doc | What to check | Fix rule |
|---|---|---|
| README.md | corpus size, saved %, test count, telemetry %, dates, client list | recompute against live results; label inferred numbers |
| llms.txt | hook/MCP claims, reduction %, integrations | only Hermes has hooks; others get MCP tools |
| docs/COMPARISON.md | competitor figures, savings claims | measured vs inferred |
| docs/INSTALL.md | commands, config paths | run each command before declaring success |
| docs/research-token-saver.md | test counts, corpus checks | tie to real-corpus eval output |

## 3. Standardize badges
- Static only. Remove dynamic version badges (PyPI `shields.io/pypi/v/...`) — they advertise a number that changes weekly.
- Keep static badges: Python version, storage tier, latency, license.

## 4. Fix honesty claims (hooks vs MCP)
- Plugin hooks (automatic in-path compression) exist only on Hermes.
- Every other client (Claude Code, Cursor, Codex, Gemini, Windsurf, VS Code, Cline, OpenCode, Claude Desktop, Antigravity) gets MCP tools the model must call.
- `install` registers the MCP server; in-path compression on non-Hermes hosts comes via `trimtok wrap` or `trimtok mcp-proxy`.

## 5. Validate anchors and links
- Every `[](#id)` must resolve to a defined `<a id="id">` or heading.
- Every relative link `](path)` must resolve to an existing file.
- Zero broken anchors/links before push.

## 6. Keep manifest descriptions short
- plugin.yaml description: max two sentences. Do not enumerate every lane — rots with each release, nothing reads it.

## 7. Push and verify live
```bash
git add -A && git commit -m "docs: ..." && git push origin main
curl -s -o /dev/null -w "HTTP %{http_code}\n" https://raw.githubusercontent.com/<user>/<repo>/main/<file>
```
- All changed files must return HTTP 200.
- PyPI renders README from sdist — the PyPI page lags until the next release; do not re-upload just to refresh it.

## Metrics that must stay honest (known stale patterns to reject)
- `1 - sum(after)/sum(before)` scores passthrough as 100% saved (overclaims ~3.5x). Use `sum(saved)/sum(before)`.
- All-versions aggregate reduction is dominated by old buckets; report per-version cohort.
- A corpus figure that falls after a fix is usually the fix working — publish the drop with its cause and the trade bought.

## Verification
After a docs audit, re-run `python -m unittest discover -s tests` and confirm all tests green before declaring the docs refresh complete.
