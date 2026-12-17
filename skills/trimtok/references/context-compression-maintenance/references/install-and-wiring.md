# Install and cross-client wiring — trimtok

Context-compression maintainers set trimtok up on hosts and register its stdio MCP server on client apps. This file is the install/wiring procedure; the audit/fix loop lives in SKILL.md.

## Channel decision (pick one)

| Channel | Command | When to use | What it pins |
|---|---|---|---|
| pip | `pip install trimtok` | Existing project venv | The venv's Python
| pipx | `pipx install trimtok` | Standalone CLI on PATH, no venv pollution | pipx tool venv
| uv tool | `uv tool install trimtok` | Same as pipx, faster | uv tool venv
| uvx zero-install | `uvx --from trimtok trimtok-mcp` | MCP `command` entry that survives venv rebuilds; no install step | Nothing pinned — re-resolves per start
| git clone | `git clone ... && pip install -e .` | Development or Hermes plugin | The checkout interpreter

Deliberately absent: no Docker image, no Homebrew, no npm package. Trimtok compresses in-process inside the agent hook — no daemon, no port, nothing to containerise.

## `trimtok install` — what it actually writes

`trimtok install` writes exactly five things and nothing else. It does **not** touch PATH, install services, or set env vars:

1. MCP server entry per detected client (each client's own config file — see table below)
2. Skill file at `~/.skill-proof/skills/trimtok/SKILL.md`
3. Antigravity CLI schema cache at `~/.gemini/antigravity-cli/mcp/trimtok/*.json` (only if that directory exists)
4. CCR store at `~/.trimtok/trimtok_ccr_v2.sqlite3` (created on first run)
5. Nothing else

Run `trimtok install --dry-run` to preview writes without changing anything; `trimtok install --print` to print a generic `mcpServers` snippet and exit.

## The interpreter trap (the #1 broken-entry cause)

`trimtok install` writes `command` as `sys.executable` — the Python that ran the install command, e.g. an absolute path into a venv.

- If that venv is later deleted, rebuilt, or moved, every client's trimtok entry dies (`command not found`) and the agent silently loses the tools.
- `pipx upgrade` / `uv tool upgrade` can also rotate the venv path.
- Fix: use the uvx zero-install form as `command` so no absolute interpreter path is pinned:

```json
{ "mcpServers": { "trimtok": { "command": "uvx", "args": ["--from", "trimtok", "trimtok-mcp"] } } }
```

Cost: startup latency the first time after an upgrade (uvx re-resolves the package).

## Per-client config table

Root is `%APPDATA%` on Windows, `~/Library/Application Support` on macOS, `~/.config` on Linux.

| Client key | Config file | Key under root | Entry format |
|---|---|---|---|
| claude-code | `~/.claude.json` | `mcpServers` | JSON, typed (`"type": "stdio"`)
| claude-desktop | `%APPDATA%\Claude\claude_desktop_config.json` | `mcpServers` | JSON
| cursor | `~/.cursor/mcp.json` | `mcpServers` | JSON
| windsurf | `~/.codeium/windsurf/mcp_config.json` | `mcpServers` | JSON
| gemini-cli | `~/.gemini/settings.json` | `mcpServers` | JSON
| antigravity | `~/.gemini/config/mcp_config.json` | `mcpServers` | JSON
| antigravity-ide | `~/.gemini/antigravity/mcp_config.json` | `mcpServers` | JSON
| vscode | `%APPDATA%\Code\User\mcp.json` | **`servers`** | JSON, typed
| cline | `%APPDATA%\Code\User\globalStorage\saoudrizwan.claude-dev\settings\cline_mcp_settings.json` | `mcpServers` | JSON
| codex | `~/.codex/config.toml` | **`[mcp_servers.trimtok]`** | TOML
| opencode | `~/.config/opencode/opencode.json` | **`mcp`** | JSON, `command` is an **array**

### Three non-standard clients

**vscode** — key is `servers`, not `mcpServers`, and entries are typed.

**codex** (`config.toml`) — append:

```toml
[mcp_servers.trimtok]
command = "uvx"
args = ["--from", "trimtok", "trimtok-mcp"]
```

**opencode** (`opencode.json`) — `command` is a single array, not `command` + `args`:

```json
{ "mcp": { "trimtok": { "type": "local", "command": ["uvx", "--from", "trimtok", "trimtok-mcp"], "enabled": true } } }
```

### Claude Code special case

The running app rewrites `~/.claude.json`, so writing that file behind its back gets lost. Register via the CLI instead:

```bash
claude mcp add-json --scope user trimtok '{"type":"stdio","command":"uvx","args":["--from","trimtok","trimtok-mcp"]}'
claude mcp get trimtok   # verify
```

## Hooks vs MCP — what actually compresses where

| Host | Automatic in-path compression | What `install` gives |
|---|---|---|
| Hermes | **Yes** — plugin hooks fire on every tool result | `trimtok_retrieve`, `trimtok_exec`
| Every other client | **No hook** — compression only when the model calls a tool | `trimtok_compress_terminal`, `trimtok_compress_tool`, `trimtok_retrieve`, `trimtok_exec`, `trimtok_status`

On non-Hermes hosts, use `trimtok wrap -- <cmd>` or `trimtok mcp-proxy -- <server>` for in-path compression without hooks.

## Verify (run every command below before declaring success)

```bash
trimtok clients        # registered / not registered / not detected per client
trimtok status         # store path, chunk count, savings
ttrimtok compress README.md   # one-shot compression on a real file
printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  | uvx --from trimtok trimtok-mcp   # answers initialize with version field
python -c "import importlib.util; print(importlib.util.find_spec('trimtok').origin)"   # from cwd outside repo: must point at the checkout, not site-packages
```

## Uninstall

`trimtok uninstall` removes the MCP registration from every client. It leaves the CCR store (`~/.trimtok/`) and the skill file (`~/.skill-proof/skills/trimtok/`) in place — delete those two paths yourself for a clean machine.

## Troubleshooting (distilled)

| Symptom | Cause | Fix |
|---|---|---|
| `trimtok clients` says `not detected` | Client config dir does not exist yet | Start the client once, or pass `--client <key>` explicitly
| Client shows server but no tools | `command` points at a deleted venv | Rewrite with uvx zero-install form above
| Claude Code loses entry after restart | Edited `~/.claude.json` by hand while app running | Use `claude mcp add-json`
| Tools present but savings are 0 | No hook installed on this host (§ Hooks vs MCP) | Use `trimtok wrap`, or install the Hermes plugin
| Store grows without bound | Nothing purges it automatically | `trimtok purge --older-than <hours>` or `--max-mb` |
| Fixes don't reach production / import resolves to wrong copy | A real `trimtok/` directory in site-packages shadows `__editable__.pth`; Python's import system always picks the real directory over the editable finder | Delete `site-packages/trimtok/` and its dist-info; keep the `.pth` finder. Verify from a cwd **outside** the repo: `find_spec('trimtok').origin` must point at the checkout |

## Hermes plugin (automatic path, Hermes only)

```bash
git clone https://github.com/Stxyu-p/trimtok ~/.hermes/plugins/trimtok
```

Hermes loads plugin code from its own snapshot (`installs/<id>/environments/<id>/workspace/plugin-sources/<name>-<hash>/`), not from `~/.hermes/plugins/<name>/`. After editing or pulling, rebuild the workspace (or reinstall the plugin) before the change is live. Confirm which bytes are running:

```bash
python -c "import importlib.util; print(importlib.util.find_spec('trimtok').origin)"
```

Run from a cwd **outside** the repo — from inside, `sys.path` resolves to the checkout and you verify the wrong copy. The live process keeps its imported version in memory until restart; `importlib.util.find_spec` from a fresh subprocess is the only authority, and `version` in the newest `usage.jsonl` row is the only proof of what is actually serving.
