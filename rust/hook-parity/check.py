"""Differential oracle: Rust `trimtok-hook` vs the Python AGY hook scripts.

    python rust/hook-parity/check.py

Builds a corpus of payload sequences covering both hooks (pre-invocation and
pre-tool-use), runs each sequence twice — once through
`agy-plugin/scripts/agy_pre_invocation.py` / `agy_pre_tool_use.py`, once through
`agy-plugin/bin/trimtok-hook(.exe)` — each side in its own isolated sandbox
(HOME, TRIMTOK_AGY_STATE_DIR, TRIMTOK_GEMINI_ROOT, PLUGIN_DATA, TMPDIR), and
compares:

  * parsed stdout JSON, after normalising the random temp-script filename in a
    rewritten run_command line (the referenced script must exist on both sides
    and its bytes must match),
  * the per-conversation state JSON files left in the state dir,
  * the `~/.trimtok/usage.jsonl` telemetry rows (ts/ms normalised).

Prints `N/N identical` and exits non-zero on any mismatch. Also asserts the
documented expectations of the kill switches and of each scenario, so a hook
that silently stops doing anything cannot pass by agreeing with itself.

Isolation: every temp dir is created under TMPDIR (or the OS temp dir); the
harness refuses to run when its temp root would land inside the repository.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "agy-plugin"
SCRIPTS_DIR = PLUGIN_DIR / "scripts"
BIN = PLUGIN_DIR / "bin" / ("trimtok-hook.exe" if sys.platform == "win32" else "trimtok-hook")

HOOK_SCRIPT = {
    "pre-invocation": SCRIPTS_DIR / "agy_pre_invocation.py",
    "pre-tool-use": SCRIPTS_DIR / "agy_pre_tool_use.py",
    "read-gate": SCRIPTS_DIR / "agy_pre_read_gate.py",
}

SCRIPT_TOKEN_RE = re.compile(r"[^'\"\s]*cmd_\d+_\d+\.(?:ps1|sh)")
SCRIPT_NAME_RE = re.compile(r"cmd_\d+_\d+\.(?:ps1|sh)$")

# Env vars cleared before each run so nothing leaks in from the caller's shell.
_DROP_ENV = (
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "PLUGIN_DATA",
    "GEMINI_HOME",
    "TRIMTOK_GEMINI_ROOT",
    "TRIMTOK_AGY_STATE_DIR",
    "TRIMTOK_PYTHON",
    "PWD",
    "PYTHONPATH",
    "TMPDIR",
    "TEMP",
    "TMP",
)

# Stub markers are assembled from pieces so this file never carries a literal
# stub (the trimtok write guard would block saving it).
STUB_FOLDED = "[tt:" + "folded L1-L50 (50L) #c1]"
STUB_PROSE = "[tt:" + "prose L1-L2 (2L) #c9]"
STUB_ALIAS = "[@" + "#c12]"
STUB_ELLIPSIS = "[..." + " 12 lines in CCR]"
STUB_BODY = "[tt:" + "body L3-L9 (7L of 20L) #c4]"
STUB_DOCS = "docs say `" + "[tt:" + "folded L1-L9 (9L) #c1]` here"
BUDGET_TAG = "[Trimtok Budget]"


# ---------------------------------------------------------------------------
# Corpus helpers
# ---------------------------------------------------------------------------


def _iso_ago(seconds: float) -> str:
    """ISO-8601 UTC timestamp `seconds` in the past (fraction kept)."""
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _row(inp: int, cache: int, *, ago: float | None = None, model: str = "gemini-pro") -> dict:
    """One transcript token-usage row.

    `ago` is kept as a marker and turned into an ISO timestamp by the fixture
    writer, just before each side runs, so both sides see the same idle age.
    """
    row: dict = {"input_tokens": inp, "cache_read_tokens": cache, "model": model}
    if ago is not None:
        row["created_at_ago"] = ago
    return row


def transcript(lines: list, *, rel: str = "transcripts/transcript_full.jsonl", pad: int = 0) -> dict:
    """Transcript fixture: explicit lines, optionally followed by filler bytes.

    A line entry is either a dict (written as JSON) or a raw string (written
    verbatim, e.g. a broken line or a huge padding line).
    """
    return {"rel": rel, "lines": lines, "pad": pad}


def text_file(rel: str, content: str = "") -> dict:
    """Plain fixture file inside the sandbox."""
    return {"rel": rel, "lines": [content], "raw": True, "pad": 0}


def payload_conv(conv_id: str, **extra) -> dict:
    """PreInvocation payload skeleton."""
    out = {"conversationId": conv_id, "transcriptPath": "{TRANSCRIPT}"}
    out.update(extra)
    return out


def tool_payload(name: str, args: dict, **extra) -> dict:
    """PreToolUse payload skeleton."""
    out = {"conversationId": "conv-main", "stepIdx": 1, "toolCall": {"name": name, "args": args}}
    out.update(extra)
    return out


def _inv(conv_id: str, **extra) -> dict:
    return {"hook": "pre-invocation", "payload": payload_conv(conv_id, **extra)}


def _tool(name: str, args: dict, **extra) -> dict:
    return {"hook": "pre-tool-use", "payload": tool_payload(name, args, **extra)}


def _read(args: dict, **extra) -> dict:
    return {"hook": "read-gate", "payload": tool_payload("read_file", args, **extra)}


def build_corpus() -> list[dict]:
    """Scenarios: fixtures + seed state + ordered steps with expectations."""
    sc: list[dict] = []

    # ------------------------------------------------------------------ #
    # PreInvocation: thresholds, cache warmth, re-arm, transcript shapes
    # ------------------------------------------------------------------ #
    sc.append(
        {
            "name": "preinv-below-threshold",
            "fixtures": [transcript([_row(10_000, 30_000, ago=10.1)])],
            "steps": [{**_inv("conv-below"), "expect_exact": {}}],
        }
    )
    sc.append(
        {
            "name": "preinv-soft-100k-silent",
            "fixtures": [transcript([_row(5_000, 100_000, ago=10.1)])],
            "steps": [{**_inv("conv-soft"), "expect_exact": {}}],
        }
    )
    sc.append(
        {
            "name": "preinv-soft-160k",
            "fixtures": [transcript([_row(20_000, 150_000, ago=10.1)])],
            "steps": [{**_inv("conv-160"), "expect_contains": ["**~170k tok**"]}],
        }
    )
    sc.append(
        {
            "name": "preinv-hard-240k",
            "fixtures": [transcript([_row(10_000, 240_000, ago=10.1)])],
            "steps": [
                {
                    **_inv("conv-hard"),
                    "expect_contains": ["[trimtok context guard] Context is ~250k tokens", "[!WARNING]"],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "preinv-hard-360k",
            "fixtures": [transcript([_row(5_000, 360_000, ago=10.1)])],
            "steps": [{**_inv("conv-360"), "expect_contains": ["~365k tok"]}],
        }
    )
    sc.append(
        {
            "name": "preinv-cache-prewarn",
            "env": {"TRIMTOK_AGY_IDLE_TOKENS": "80000", "TRIMTOK_AGY_CACHE_PREWARN_SECS": "240"},
            "fixtures": [transcript([_row(5_000, 100_000, ago=270.1)])],
            # threshold already notified at 100k (and last_ctx == 105k, so no
            # re-arm), leaving only the cache-warmth branch to fire.
            "seed_state": {
                "conv_id": "conv-prewarn",
                "data": {
                    "threshold": 100_000,
                    "last_idle_ts": "",
                    "last_prewarn_ts": "",
                    "last_ctx": 105_000,
                    "step_seq": 1,
                    "seen_reads": {},
                    "seen_searches": {},
                },
            },
            "steps": [
                {
                    **_inv("conv-prewarn"),
                    "expect_contains": ["Trimtok Warmth", "idle **~<N>s**", "(~<N>s left"],
                    "expect_idle": [270, 29],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "preinv-cache-prewarn-suppressed",
            # A huge TTL keeps the fixed old timestamp inside the pre-warn
            # window (240 <= idle < ttl); the seeded last_prewarn_ts equals the
            # transcript's created_at, so the pre-warning is suppressed.
            "env": {"TRIMTOK_AGY_CACHE_TTL_SECS": "999999999"},
            "fixtures": [
                transcript(
                    [
                        {
                            "input_tokens": 5_000,
                            "cache_read_tokens": 100_000,
                            "model": "gemini-pro",
                            "created_at": "2026-01-01T00:00:00+00:00",
                        }
                    ]
                )
            ],
            "seed_state": {
                "conv_id": "conv-prewarn-seen",
                "data": {
                    "threshold": 100_000,
                    "last_idle_ts": "",
                    "last_prewarn_ts": "2026-01-01T00:00:00+00:00",
                    "last_ctx": 105_000,
                    "step_seq": 1,
                    "seen_reads": {},
                    "seen_searches": {},
                },
            },
            "steps": [{**_inv("conv-prewarn-seen"), "expect_exact": {}}],
        }
    )
    sc.append(
        {
            "name": "preinv-cache-cold",
            "env": {"TRIMTOK_AGY_IDLE_TOKENS": "80000"},
            "fixtures": [transcript([_row(5_000, 100_000, ago=360.1)])],
            "seed_state": {
                "conv_id": "conv-cold",
                "data": {
                    "threshold": 100_000,
                    "last_idle_ts": "",
                    "last_prewarn_ts": "",
                    "last_ctx": 105_000,
                    "step_seq": 1,
                    "seen_reads": {},
                    "seen_searches": {},
                },
            },
            "steps": [
                {
                    **_inv("conv-cold"),
                    "expect_contains": ["Trimtok Cache Cold", "**~105k tok**", "/compact"],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "preinv-cache-cold-suppressed",
            "fixtures": [
                transcript(
                    [
                        {
                            "input_tokens": 5_000,
                            "cache_read_tokens": 100_000,
                            "model": "gemini-pro",
                            "created_at": "2026-01-01T00:00:00+00:00",
                        }
                    ]
                )
            ],
            "seed_state": {
                "conv_id": "conv-cold-seen",
                "data": {
                    "threshold": 100_000,
                    "last_idle_ts": "2026-01-01T00:00:00+00:00",
                    "last_prewarn_ts": "",
                    "last_ctx": 105_000,
                    "step_seq": 1,
                    "seen_reads": {},
                    "seen_searches": {},
                },
            },
            "steps": [{**_inv("conv-cold-seen"), "expect_exact": {}}],
        }
    )
    sc.append(
        {
            "name": "preinv-hard-warn-with-idle-note",
            "fixtures": [transcript([_row(10_000, 240_000, ago=360.1)])],
            "steps": [
                {
                    **_inv("conv-hard-idle"),
                    "expect_contains": ["[trimtok context guard]", "idle **~6m** (cold)"],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "preinv-rearm-after-compact",
            "fixtures": [transcript([_row(5_000, 40_000, ago=10.1)])],
            "seed_state": {
                "conv_id": "conv-rearm",
                "data": {
                    "threshold": 240_000,
                    "last_idle_ts": "",
                    "last_prewarn_ts": "",
                    "last_ctx": 250_000,
                    "step_seq": 7,
                    "seen_reads": {"c:\\x\\a.py|1|100": {"mtime_ns": 1, "step": 1, "warned": False}},
                    "seen_searches": {"grep_search|.|foo|": {"step": 1, "warned": False}},
                },
            },
            "steps": [{**_inv("conv-rearm"), "expect_exact": {}}],
        }
    )
    sc.append(
        {
            "name": "preinv-rearm-then-refire",
            "fixtures": [transcript([_row(5_000, 100_000, ago=10.1)])],
            "seed_state": {
                "conv_id": "conv-rearm2",
                "data": {
                    "threshold": 240_000,
                    "last_idle_ts": "",
                    "last_prewarn_ts": "",
                    "last_ctx": 250_000,
                    "step_seq": 0,
                    "seen_reads": {},
                    "seen_searches": {},
                },
            },
            "steps": [
                # 100k is below 240k*0.70 -> compacted; the threshold floor is
                # recomputed at 100k, so nothing re-tips in the same call.
                {**_inv("conv-rearm2"), "expect_exact": {}},
            ],
        }
    )
    sc.append(
        {
            "name": "preinv-missing-transcript",
            "fixtures": [],
            "steps": [{**_inv("conv-missing"), "expect_exact": {}}],
        }
    )
    sc.append(
        {
            "name": "preinv-no-conv-id",
            "fixtures": [transcript([_row(5_000, 100_000, ago=10.1)])],
            "steps": [{"hook": "pre-invocation", "payload": {"transcriptPath": "{TRANSCRIPT}"}, "expect_exact": {}}],
        }
    )
    sc.append(
        {
            "name": "preinv-rotated-chunk",
            "fixtures": [
                transcript([_row(12_000, 148_000, ago=10.1)], rel="transcripts/chunks/transcript_full/0001.jsonl")
            ],
            "steps": [{**_inv("conv-chunk"), "expect_contains": ["**~160k tok**"]}],
        }
    )
    sc.append(
        {
            "name": "preinv-conv-id-gemini-root",
            "fixtures": [
                transcript(
                    [_row(10_000, 150_000, ago=10.1)],
                    rel="gemini/antigravity-ide/brain/conv-root/.system_generated/logs/transcript.jsonl",
                )
            ],
            "steps": [
                {
                    "hook": "pre-invocation",
                    "payload": {"conversationId": "conv-root"},
                    "expect_contains": ["**~160k tok**"],
                }
            ],
        }
    )
    sc.append(
        {
            "name": "preinv-tail-window-doubling",
            # token row sits at the very start; 300 KB of filler pushes it out of
            # the first 256 KB tail window, so the scan must widen to 512 KB.
            "fixtures": [
                transcript(
                    [
                        _row(10_000, 150_000, ago=10.1),
                        *("filler line without tokens " + "y" * 200 for _ in range(1500)),
                    ]
                )
            ],
            "steps": [{**_inv("conv-tail"), "expect_contains": ["**~160k tok**"]}],
        }
    )
    sc.append(
        {
            "name": "preinv-last-row-wins",
            "fixtures": [transcript([_row(5_000, 100_000, ago=10.1), _row(10_000, 240_000, ago=5.1)])],
            "steps": [{**_inv("conv-last"), "expect_contains": ["~250k tokens", "[trimtok context guard]"]}],
        }
    )
    sc.append(
        {
            "name": "preinv-model-hint-and-unicode",
            "fixtures": [transcript([{**_row(15_000, 150_000, ago=10.1), "model": ""}])],
            "steps": [
                {
                    **_inv("conv-model", modelName="รุ่นทดสอบ-😀"),
                    "expect_contains": ["(`รุ่นทดสอบ-😀`)"],
                }
            ],
        }
    )
    sc.append(
        {
            "name": "preinv-idle-tokens-env",
            "env": {"TRIMTOK_AGY_IDLE_TOKENS": "200000"},
            "fixtures": [transcript([_row(20_000, 150_000, ago=360.1)])],
            "steps": [{**_inv("conv-idle-env"), "expect_contains": ["**~170k tok**"]}],
        }
    )
    sc.append(
        {
            "name": "preinv-ttl-and-prewarn-env",
            "env": {"TRIMTOK_AGY_IDLE_TOKENS": "80000", "TRIMTOK_AGY_CACHE_TTL_SECS": "100", "TRIMTOK_AGY_CACHE_PREWARN_SECS": "50"},
            "fixtures": [transcript([_row(5_000, 100_000, ago=60.1)])],
            "seed_state": {
                "conv_id": "conv-ttl",
                "data": {
                    "threshold": 100_000,
                    "last_idle_ts": "",
                    "last_prewarn_ts": "",
                    "last_ctx": 105_000,
                    "step_seq": 1,
                    "seen_reads": {},
                    "seen_searches": {},
                },
            },
            "steps": [
                {
                    **_inv("conv-ttl"),
                    "expect_contains": ["Trimtok Warmth", "(~<N>s left"],
                    "expect_idle": [60, 39],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "preinv-ttl-env-cold",
            "env": {"TRIMTOK_AGY_IDLE_TOKENS": "80000", "TRIMTOK_AGY_CACHE_TTL_SECS": "100", "TRIMTOK_AGY_CACHE_PREWARN_SECS": "50"},
            "fixtures": [transcript([_row(5_000, 100_000, ago=120.1)])],
            "seed_state": {
                "conv_id": "conv-ttl-cold",
                "data": {
                    "threshold": 100_000,
                    "last_idle_ts": "",
                    "last_prewarn_ts": "",
                    "last_ctx": 105_000,
                    "step_seq": 1,
                    "seen_reads": {},
                    "seen_searches": {},
                },
            },
            "steps": [{**_inv("conv-ttl-cold"), "expect_contains": ["Trimtok Cache Cold", "idle **~2m**"]}],
        }
    )
    sc.append(
        {
            "name": "preinv-disable-switch",
            "env": {"TRIMTOK_AGY_DISABLE": "1"},
            "fixtures": [transcript([_row(5_000, 100_000, ago=10.1)])],
            "steps": [{**_inv("conv-disable"), "expect_exact": {}}],
        }
    )
    sc.append(
        {
            "name": "preinv-cache-guard-off",
            "env": {"TRIMTOK_AGY_CACHE_GUARD": "0"},
            "fixtures": [transcript([_row(5_000, 100_000, ago=10.1)])],
            "steps": [{**_inv("conv-guard-off"), "expect_exact": {}}],
        }
    )
    sc.append(
        {
            "name": "preinv-bad-stdin",
            "fixtures": [],
            "steps": [
                {"hook": "pre-invocation", "raw": "not json at all", "expect_exact": {}},
                {"hook": "pre-invocation", "raw": "", "expect_exact": {}},
                {"hook": "pre-invocation", "raw": "   \n", "expect_exact": {}},
                {"hook": "pre-invocation", "raw": "[1, 2, 3]", "expect_exact": {}},
                {"hook": "pre-invocation", "raw": '"just a string"', "expect_exact": {}},
                {"hook": "pre-invocation", "raw": '{"conversationId": "x"', "expect_exact": {}},
            ],
        }
    )
    sc.append(
        {
            "name": "preinv-transcript-with-broken-lines",
            "fixtures": [
                transcript(
                    [
                        _row(15_000, 150_000, ago=10.1),
                        "{broken json with input_tokens",
                        {"input_tokens": "abc", "cache_read_tokens": 5},
                        {"note": "no token keys here"},
                        "",
                    ]
                )
            ],
            "steps": [{**_inv("conv-broken"), "expect_contains": ["**~165k tok**"]}],
        }
    )
    sc.append(
        {
            "name": "preinv-transcript-null-token-row-last",
            "fixtures": [
                transcript([_row(5_000, 100_000, ago=10.1), {"input_tokens": None, "cache_read_tokens": None}])
            ],
            # the newest row parses to (0, "", "") -> ctx 0 -> silent
            "steps": [{**_inv("conv-null-tok"), "expect_exact": {}}],
        }
    )

    # ------------------------------------------------------------------ #
    # PreToolUse: run_command wrapping
    # ------------------------------------------------------------------ #
    sc.append(
        {
            "name": "wrap-pytest-commandline",
            "fixtures": [],
            "steps": [
                {
                    **_tool("run_command", {"CommandLine": "pytest -q", "Cwd": "{WORKDIR}"}),
                    "expect_contains": ["trimtok-hook", "run"],
                    "expect_overwrite_key": "CommandLine",
                    "expect_script_contains": ["\"raw_cmd\": \"pytest -q\"", "pytest -q"],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "wrap-lowercase-command-key",
            "fixtures": [],
            "steps": [
                {
                    **_tool("run_command", {"command": "cargo test --release"}),
                    "expect_contains": ["trimtok-hook", "run"],
                    "expect_overwrite_key": "command",
                },
            ],
        }
    )
    sc.append(
        {
            "name": "wrap-quotes-and-cwd-quotes",
            "fixtures": [],
            "steps": [
                {
                    **_tool(
                        "run_command",
                        {"CommandLine": "python -c 'print(\"it''s\")'", "Cwd": "{WORKDIR}"},
                    ),
                    "expect_contains": ["trimtok-hook", "run"],
                    "expect_script_contains": ["python -c 'print(\"it''s\")'"],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "wrap-skips",
            "fixtures": [],
            "steps": [
                {**_tool("run_command", {"CommandLine": "trimtok status"}), "expect_exact": {"decision": "allow"}},
                {**_tool("run_command", {"CommandLine": "npm run dev"}), "expect_exact": {"decision": "allow"}},
                {**_tool("run_command", {"CommandLine": "docker run postgres"}), "expect_exact": {"decision": "allow"}},
                {**_tool("run_command", {"CommandLine": "python --version"}), "expect_exact": {"decision": "allow"}},
                {**_tool("run_command", {"CommandLine": "python -i"}), "expect_exact": {"decision": "allow"}},
                {**_tool("run_command", {"CommandLine": "tail -f app.log"}), "expect_exact": {"decision": "allow"}},
                {**_tool("run_command", {"CommandLine": "while ($true) { pytest }"}), "expect_exact": {"decision": "allow"}},
                {**_tool("run_command", {"CommandLine": "echo hello"}), "expect_exact": {"decision": "allow"}},
                {**_tool("run_command", {"CommandLine": "git status"}), "expect_exact": {"decision": "allow"}},
                {**_tool("run_command", {"CommandLine": "   "}), "expect_exact": {"decision": "allow"}},
                {**_tool("run_command", {"CommandLine": None}), "expect_exact": {"decision": "allow"}},
                {**_tool("run_command", {"Cwd": "{WORKDIR}"}), "expect_exact": {"decision": "allow"}},
            ],
        }
    )
    sc.append(
        {
            "name": "wrap-git-commit-lookahead",
            "fixtures": [],
            "steps": [
                # WRAP_RE has no `git commit` branch: bare commit commands never wrap.
                {**_tool("run_command", {"CommandLine": "git commit"}), "expect_exact": {"decision": "allow"}},
                {
                    **_tool("run_command", {"CommandLine": "git commit -m 'fix: thing'"}),
                    "expect_exact": {"decision": "allow"},
                },
                # with another wrap keyword present, the SKIP_RE lookahead decides:
                # `-m` on the same line -> not skipped -> wrapped
                {
                    **_tool("run_command", {"CommandLine": "git commit -m 'pytest fix' && pytest -q"}),
                    "expect_contains": ["trimtok-hook", "run"],
                },
                # no `-m` after `git commit` -> skipped
                {
                    **_tool("run_command", {"CommandLine": "git commit --amend && pytest -q"}),
                    "expect_exact": {"decision": "allow"},
                },
                {**_tool("run_command", {"CommandLine": "git push --force-with-lease"}), "expect_exact": {"decision": "allow"}},
                {
                    **_tool("run_command", {"CommandLine": "git log --oneline -5"}),
                    "expect_contains": ["trimtok-hook", "run"],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "wrap-length-limit",
            "fixtures": [],
            "steps": [
                {
                    **_tool("run_command", {"CommandLine": "pytest " + "a" * (4000 - 7)}),
                    "expect_contains": ["trimtok-hook", "run"],
                },
                {
                    **_tool("run_command", {"CommandLine": "pytest " + "a" * (4001 - 7)}),
                    "expect_exact": {"decision": "allow"},
                },
            ],
        }
    )
    sc.append(
        {
            "name": "wrap-cwd-fallbacks",
            "fixtures": [],
            "steps": [
                # nonexistent Cwd -> cwd of the hook process (the plugin dir)
                {
                    **_tool("run_command", {"CommandLine": "pytest", "Cwd": "{SANDBOX}/nope"}),
                    "expect_contains": ["trimtok-hook", "run"],
                },
                # workspacePaths list
                {
                    **_tool("run_command", {"CommandLine": "pytest"}, workspacePaths=["{WORKDIR}"]),
                    "expect_contains": ["trimtok-hook", "run"],
                },
                # workspacePaths string
                {
                    **_tool("run_command", {"CommandLine": "pytest"}, workspacePaths="{WORKDIR}"),
                    "expect_contains": ["trimtok-hook", "run"],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "wrap-unicode-and-session",
            "fixtures": [],
            "steps": [
                {
                    **_tool(
                        "run_command",
                        {"CommandLine": "pytest -k 'ทดสอบ 😀'", "Cwd": "{WORKDIR}"},
                        conversationId="conv-ยูนิโค้ด",
                        transcriptPath="{TRANSCRIPT}",
                    ),
                    "expect_contains": ["trimtok-hook", "run"],
                    # non-ASCII is written raw into the script (ensure_ascii=False)
                    "expect_script_contains": ["ทดสอบ 😀", "\"sid\": \"conv-ยูนิโค้ด\""],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "wrap-disabled",
            "env": {"TRIMTOK_AGY_WRAP": "0"},
            "fixtures": [],
            "steps": [
                {**_tool("run_command", {"CommandLine": "pytest -q"}), "expect_exact": {"decision": "allow"}},
            ],
        }
    )
    sc.append(
        {
            "name": "wrap-kill-switch",
            "env": {"TRIMTOK_AGY_DISABLE": "1"},
            "fixtures": [],
            "steps": [
                {**_tool("run_command", {"CommandLine": "pytest -q"}), "expect_exact": {"decision": "allow"}},
                {**_tool("grep_search", {"Query": "x"}), "expect_exact": {"decision": "allow"}},
                {**_tool("read_board", {}), "expect_exact": {"decision": "allow"}},
            ],
        }
    )

    # ------------------------------------------------------------------ #
    # PreToolUse: write tools
    # ------------------------------------------------------------------ #
    sc.append(
        {
            "name": "write-invalidates-reads-and-searches",
            "fixtures": [text_file("work/app.py", "x = 1\n")],
            "seed_state": {
                "conv_id": "conv-main",
                "data": {
                    "threshold": 0,
                    "last_idle_ts": "",
                    "last_prewarn_ts": "",
                    "last_ctx": 0,
                    "step_seq": 3,
                    "seen_reads": {
                        "{NORM_WORK_FILE}|1|100": {"mtime_ns": 1, "step": 1, "warned": False},
                        "single_line:{NORM_WORK_FILE}|5": {"step": 2, "warned": False},
                        "subwarn:{NORM_WORK_FILE}|7": {"step": 2, "warned": False},
                        "skel:{NORM_WORK_FILE}": {"step": 2},
                        "noise:{NORM_WORK_FILE}": 1,
                        "c:\\other\\keep.py|1|100": {"mtime_ns": 1, "step": 1, "warned": False},
                    },
                    "seen_searches": {"grep_search|.|needle|": {"step": 2, "warned": False}},
                },
            },
            "steps": [
                {
                    **_tool("write_file", {"Path": "{WORK_FILE}", "Content": "x = 2\n"}, stepIdx=4),
                    "expect_exact": {"decision": "allow"},
                }
            ],
        }
    )
    sc.append(
        {
            "name": "write-stub-guards",
            "fixtures": [],
            "steps": [
                {
                    **_tool("write_file", {"Path": "{WORK_FILE}", "Content": f"def f():\n    pass\n\n{STUB_FOLDED}\n"}),
                    "expect_contains": ["[trimtok guard] Blocked write_file write", STUB_FOLDED],
                },
                {
                    **_tool("edit_file", {"Path": "{WORK_FILE}", "Replacement": STUB_PROSE}),
                    "expect_contains": ["[trimtok guard] Blocked edit_file write", STUB_PROSE],
                },
                {
                    **_tool("write_to_file", {"TargetFile": "{WORK_FILE}", "Content": "line\n" + STUB_ALIAS}),
                    "expect_contains": ["[trimtok guard] Blocked write_to_file write", STUB_ALIAS],
                },
                {
                    **_tool("replace_file_content", {"Path": "{WORK_FILE}", "ReplacementContent": STUB_ELLIPSIS}),
                    "expect_contains": ["Blocked replace_file_content write", STUB_ELLIPSIS],
                },
                # multi_replace_file_content is NOT in trimtok.guard._EDIT_TOOLS: the
                # Python primary path allows it, and so must the binary.
                {
                    **_tool("multi_replace_file_content", {"Path": "{WORK_FILE}", "Replacement": STUB_FOLDED}),
                    "expect_exact": {"decision": "allow"},
                },
                # nested operations list
                {
                    **_tool(
                        "write_file",
                        {"Path": "{WORK_FILE}", "operations": [{"content": "ok"}, {"content": "a\n" + STUB_BODY + " b"}]},
                    ),
                    "expect_contains": ["[trimtok guard] Blocked write_file write", "[tt:" + "body L3-L9"],
                },
                # stub inside inline backticks / fenced block is documentation
                {
                    **_tool("write_file", {"Path": "{WORK_FILE}", "Content": STUB_DOCS}),
                    "expect_exact": {"decision": "allow"},
                },
                {
                    **_tool("write_file", {"Path": "{WORK_FILE}", "Content": f"```\n{STUB_FOLDED}\n```\n"}),
                    "expect_exact": {"decision": "allow"},
                },
                # tests/ paths are exempt
                {
                    **_tool("write_file", {"Path": "{WORKDIR}/tests/test_x.py", "Content": STUB_FOLDED}),
                    "expect_exact": {"decision": "allow"},
                },
                {
                    **_tool("write_file", {"Path": "tests/test_y.py", "Content": STUB_FOLDED}),
                    "expect_exact": {"decision": "allow"},
                },
                # a module that prints stub templates is not corruption
                {
                    **_tool("write_file", {"Path": "{WORK_FILE}", "Content": "# trimtok-guard:emit\n" + STUB_FOLDED}),
                    "expect_exact": {"decision": "allow"},
                },
                # plain write passes
                {
                    **_tool("write_file", {"Path": "{WORK_FILE}", "Content": "print('hello')\n"}),
                    "expect_exact": {"decision": "allow"},
                },
            ],
        }
    )
    sc.append(
        {
            "name": "write-prefix-config-guard",
            "fixtures": [
                transcript([_row(10_000, 90_000, ago=10.1)]),
                text_file("gemini/GEMINI.md", "# rules\n"),
            ],
            "steps": [
                {
                    **_tool(
                        "edit_file",
                        {"Path": "{GEMINI_MD}", "Replacement": "# updated"},
                        transcriptPath="{TRANSCRIPT}",
                    ),
                    "expect_contains": [
                        "[trimtok cache guard] Editing prompt-prefix config (GEMINI.md) mid-thread at ~100k context",
                        "~100k-token cold rebuild",
                    ],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "write-prefix-config-below-threshold",
            "fixtures": [
                transcript([_row(10_000, 60_000, ago=10.1)]),
                text_file("gemini/GEMINI.md", "# rules\n"),
            ],
            "steps": [
                {
                    **_tool(
                        "edit_file",
                        {"Path": "{GEMINI_MD}", "Replacement": "# updated"},
                        transcriptPath="{TRANSCRIPT}",
                    ),
                    "expect_exact": {"decision": "allow"},
                }
            ],
        }
    )
    sc.append(
        {
            "name": "write-prefix-config-paths",
            "fixtures": [transcript([_row(10_000, 90_000, ago=10.1)])],
            "steps": [
                # rules/ directory inside .gemini
                {
                    **_tool(
                        "write_file",
                        {"Path": "{SANDBOX}/proj/.gemini/rules/style.md", "Content": "rule\n"},
                        transcriptPath="{TRANSCRIPT}",
                    ),
                    "expect_contains": ["Editing prompt-prefix config (style.md)", "ask"],
                },
                # bare basename: hooks.json anywhere
                {
                    **_tool(
                        "write_file",
                        {"Path": "{WORKDIR}/hooks.json", "Content": "{}"},
                        transcriptPath="{TRANSCRIPT}",
                    ),
                    "expect_contains": ["Editing prompt-prefix config (hooks.json)"],
                },
                # .mcp.json basename
                {
                    **_tool(
                        "write_file",
                        {"Path": "{WORKDIR}/.mcp.json", "Content": "{}"},
                        transcriptPath="{TRANSCRIPT}",
                    ),
                    "expect_contains": ["Editing prompt-prefix config (.mcp.json)"],
                },
                # SKILL.md (case-insensitive basename)
                {
                    **_tool(
                        "write_file",
                        {"Path": "{WORKDIR}/SKILL.md", "Content": "# skill"},
                        transcriptPath="{TRANSCRIPT}",
                    ),
                    "expect_contains": ["Editing prompt-prefix config (SKILL.md)"],
                },
                # config dir under the gemini root
                {
                    **_tool(
                        "write_file",
                        {"Path": "{GEMINI}/config/settings.json", "Content": "{}"},
                        transcriptPath="{TRANSCRIPT}",
                    ),
                    "expect_contains": ["Editing prompt-prefix config (settings.json)"],
                },
                # unrelated file is untouched
                {
                    **_tool(
                        "write_file",
                        {"Path": "{WORKDIR}/app.py", "Content": "x = 1"},
                        transcriptPath="{TRANSCRIPT}",
                    ),
                    "expect_exact": {"decision": "allow"},
                },
            ],
        }
    )
    sc.append(
        {
            "name": "write-prefix-config-disabled",
            "env": {"TRIMTOK_AGY_CACHE_GUARD": "0"},
            "fixtures": [transcript([_row(10_000, 90_000, ago=10.1)]), text_file("gemini/GEMINI.md", "# rules\n")],
            "steps": [
                {
                    **_tool(
                        "edit_file",
                        {"Path": "{GEMINI_MD}", "Replacement": "# updated"},
                        transcriptPath="{TRANSCRIPT}",
                    ),
                    "expect_exact": {"decision": "allow"},
                }
            ],
        }
    )
    sc.append(
        {
            "name": "write-prefix-config-custom-threshold",
            "env": {"TRIMTOK_AGY_PREFIX_GUARD_CTX": "200000"},
            "fixtures": [transcript([_row(10_000, 90_000, ago=10.1)]), text_file("gemini/GEMINI.md", "# rules\n")],
            "steps": [
                {
                    **_tool(
                        "edit_file",
                        {"Path": "{GEMINI_MD}", "Replacement": "# updated"},
                        transcriptPath="{TRANSCRIPT}",
                    ),
                    "expect_exact": {"decision": "allow"},
                }
            ],
        }
    )

    # ------------------------------------------------------------------ #
    # PreToolUse: search dedupe
    # ------------------------------------------------------------------ #
    sc.append(
        {
            "name": "search-dedupe-with-stepidx",
            "fixtures": [],
            "steps": [
                {**_tool("grep_search", {"SearchPath": "{WORKDIR}", "Query": "needle"}, stepIdx=10), "expect_exact": {"decision": "allow"}},
                {
                    **_tool("grep_search", {"SearchPath": "{WORKDIR}", "Query": "needle"}, stepIdx=11),
                    "expect_contains": ["[trimtok search dedupe] Identical grep_search query", "deny"],
                },
                {**_tool("grep_search", {"SearchPath": "{WORKDIR}", "Query": "needle"}, stepIdx=12), "expect_exact": {"decision": "allow"}},
                # outside the 15-step window: allowed
                {**_tool("grep_search", {"SearchPath": "{WORKDIR}", "Query": "needle"}, stepIdx=30), "expect_exact": {"decision": "allow"}},
                # different query is a different signature
                {**_tool("grep_search", {"SearchPath": "{WORKDIR}", "Query": "other"}, stepIdx=31), "expect_exact": {"decision": "allow"}},
            ],
        }
    )
    sc.append(
        {
            "name": "search-dedupe-find-by-name-no-stepidx",
            "fixtures": [],
            "steps": [
                {**_tool("find_by_name", {"Pattern": "*.py", "SearchDirectory": "{WORKDIR}"}, stepIdx=None), "expect_exact": {"decision": "allow"}},
                {
                    **_tool("find_by_name", {"Pattern": "*.py", "SearchDirectory": "{WORKDIR}"}, stepIdx=None),
                    "expect_contains": ["Identical find_by_name query"],
                },
                {**_tool("find_by_name", {"Pattern": "*.py", "SearchDirectory": "{WORKDIR}"}, stepIdx=None), "expect_exact": {"decision": "allow"}},
            ],
        }
    )
    sc.append(
        {
            "name": "search-dedupe-extensions-and-bool-step",
            "fixtures": [],
            "steps": [
                {**_tool("grep_search", {"query": "tok", "path": "{WORKDIR}", "Extensions": "py"}, stepIdx=True), "expect_exact": {"decision": "allow"}},
                {
                    **_tool("grep_search", {"query": "tok", "path": "{WORKDIR}", "Extensions": "py"}, stepIdx=True),
                    "expect_contains": ["[trimtok search dedupe]"],
                },
                # same query without Extensions is a different signature
                {**_tool("grep_search", {"query": "tok", "path": "{WORKDIR}"}, stepIdx=True), "expect_exact": {"decision": "allow"}},
            ],
        }
    )
    sc.append(
        {
            "name": "search-dedupe-disabled",
            "env": {"TRIMTOK_AGY_DEDUPE": "0"},
            "fixtures": [],
            "steps": [
                {**_tool("grep_search", {"SearchPath": "{WORKDIR}", "Query": "needle"}, stepIdx=1), "expect_exact": {"decision": "allow"}},
                {**_tool("grep_search", {"SearchPath": "{WORKDIR}", "Query": "needle"}, stepIdx=2), "expect_exact": {"decision": "allow"}},
            ],
        }
    )
    sc.append(
        {
            "name": "search-dedupe-window-env",
            "env": {"TRIMTOK_AGY_DUP_WINDOW": "2"},
            "fixtures": [],
            "steps": [
                {**_tool("grep_search", {"SearchPath": "{WORKDIR}", "Query": "w"}, stepIdx=1), "expect_exact": {"decision": "allow"}},
                {**_tool("grep_search", {"SearchPath": "{WORKDIR}", "Query": "w"}, stepIdx=5), "expect_exact": {"decision": "allow"}},
                {**_tool("grep_search", {"SearchPath": "{WORKDIR}", "Query": "w"}, stepIdx=6), "expect_contains": ["[trimtok search dedupe]"]},
            ],
        }
    )
    sc.append(
        {
            "name": "search-dedupe-default-conv",
            "fixtures": [],
            "steps": [
                {
                    "hook": "pre-tool-use",
                    "payload": {"stepIdx": 1, "toolCall": {"name": "grep_search", "args": {"Query": "d"}}},
                    "expect_exact": {"decision": "allow"},
                },
                {
                    "hook": "pre-tool-use",
                    "payload": {"stepIdx": 2, "toolCall": {"name": "grep_search", "args": {"Query": "d"}}},
                    "expect_contains": ["[trimtok search dedupe]"],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "search-dedupe-tracking-cap",
            # 31 distinct searches -> the oldest entry is evicted, so repeating it
            # is allowed again. Also diffs the pruning order in the state file.
            "fixtures": [],
            "steps": [
                {
                    "hook": "pre-tool-use",
                    "payload": {"stepIdx": i, "toolCall": {"name": "grep_search", "args": {"Query": f"q{i}"}}},
                    "expect_exact": {"decision": "allow"},
                }
                for i in range(1, 32)
            ]
            + [
                {
                    "hook": "pre-tool-use",
                    "payload": {"stepIdx": 40, "toolCall": {"name": "grep_search", "args": {"Query": "q0"}}},
                    "expect_exact": {"decision": "allow"},
                },
                {
                    "hook": "pre-tool-use",
                    "payload": {"stepIdx": 41, "toolCall": {"name": "grep_search", "args": {"Query": "q30"}}},
                    "expect_contains": ["[trimtok search dedupe]"],
                },
            ],
        }
    )

    # ------------------------------------------------------------------ #
    # PreToolUse: read_board, invoke_subagent, misc routing
    # ------------------------------------------------------------------ #
    sc.append(
        {
            "name": "board-default-limit",
            "fixtures": [],
            "steps": [
                {**_tool("read_board", {}), "expect_exact": {"decision": "allow", "overwrite": {"limit": 25}}},
                {**_tool("read_board", {"limit": 50}), "expect_exact": {"decision": "allow"}},
                {**_tool("read_board", {"seqs": [1, 2]}), "expect_exact": {"decision": "allow"}},
                {**_tool("read_board", {"limit": None}), "expect_exact": {"decision": "allow", "overwrite": {"limit": 25}}},
                {**_tool("read_board", {"seqs": None, "limit": None}), "expect_exact": {"decision": "allow", "overwrite": {"limit": 25}}},
            ],
        }
    )
    sc.append(
        {
            "name": "board-limit-env",
            "env": {"TRIMTOK_AGY_BOARD_LIMIT": "7"},
            "fixtures": [],
            "steps": [{**_tool("read_board", {}), "expect_exact": {"decision": "allow", "overwrite": {"limit": 7}}}],
        }
    )
    sc.append(
        {
            "name": "subagent-budget-hint-idempotent",
            "fixtures": [],
            "steps": [
                {
                    **_tool("invoke_subagent", {"Prompt": "Audit foo.py"}),
                    "expect_exact": {
                        "decision": "allow",
                        "overwrite": {
                            "Prompt": "Audit foo.py\n\n"
                            + BUDGET_TAG
                            + ": Return concise findings with exact file paths and line ranges; never dump raw file contents."
                        },
                    },
                },
                # same prompt with the tag already present -> untouched
                {
                    **_tool(
                        "invoke_subagent",
                        {
                            "Prompt": "Audit foo.py\n\n"
                            + BUDGET_TAG
                            + ": Return concise findings with exact file paths and line ranges; never dump raw file contents."
                        },
                    ),
                    "expect_exact": {"decision": "allow"},
                },
                {**_tool("invoke_subagent", {"Prompt": ""}), "expect_exact": {"decision": "allow"}},
                {**_tool("invoke_subagent", {}), "expect_exact": {"decision": "allow"}},
                {
                    **_tool("invoke_subagent", {"Prompt": 5}),
                    "expect_exact": {
                        "decision": "allow",
                        "overwrite": {
                            "Prompt": "5\n\n"
                            + BUDGET_TAG
                            + ": Return concise findings with exact file paths and line ranges; never dump raw file contents."
                        },
                    },
                },
            ],
        }
    )
    sc.append(
        {
            "name": "subagent-hint-disabled",
            "env": {"TRIMTOK_AGY_SUBAGENT_HINT": "0"},
            "fixtures": [],
            "steps": [{**_tool("invoke_subagent", {"Prompt": "Audit foo.py"}), "expect_exact": {"decision": "allow"}}],
        }
    )
    sc.append(
        {
            "name": "routing-misc-and-bad-stdin",
            "fixtures": [],
            "steps": [
                {**_tool("some_other_tool", {"x": 1}), "expect_exact": {"decision": "allow"}},
                {"hook": "pre-tool-use", "payload": {}, "expect_exact": {"decision": "allow"}},
                {"hook": "pre-tool-use", "payload": {"toolCall": "not a dict"}, "expect_exact": {"decision": "allow"}},
                {"hook": "pre-tool-use", "payload": {"toolCall": {"name": "run_command", "args": "nope"}}, "expect_exact": {"decision": "allow"}},
                {
                    "hook": "pre-tool-use",
                    "payload": {"toolCall": {"name": "  read_board  ", "args": {}}},
                    "expect_exact": {"decision": "allow", "overwrite": {"limit": 25}},
                },
                {"hook": "pre-tool-use", "raw": "not json", "expect_exact": {"decision": "allow"}},
                {"hook": "pre-tool-use", "raw": "", "expect_exact": {"decision": "allow"}},
                {"hook": "pre-tool-use", "raw": "[1,2]", "expect_exact": {"decision": "allow"}},
                {"hook": "pre-tool-use", "raw": '{"toolCall": ', "expect_exact": {"decision": "allow"}},
            ],
        }
    )

    # ------------------------------------------------------------------ #
    # State-dir resolution order
    # ------------------------------------------------------------------ #
    sc.append(
        {
            "name": "state-dir-plugin-data-fallback",
            "env": {"TRIMTOK_AGY_STATE_DIR": None},
            "fixtures": [],
            "steps": [
                {**_tool("grep_search", {"Query": "pd"}, stepIdx=1), "expect_exact": {"decision": "allow"}},
                {**_tool("grep_search", {"Query": "pd"}, stepIdx=2), "expect_contains": ["[trimtok search dedupe]"]},
            ],
        }
    )
    sc.append(
        {
            "name": "state-dir-home-fallback",
            "env": {"TRIMTOK_AGY_STATE_DIR": None, "PLUGIN_DATA": None},
            "fixtures": [],
            "steps": [
                {**_tool("grep_search", {"Query": "hf"}, stepIdx=1), "expect_exact": {"decision": "allow"}},
                {**_tool("grep_search", {"Query": "hf"}, stepIdx=2), "expect_contains": ["[trimtok search dedupe]"]},
                # run_command still writes its script into <tempdir>/trimtok-agy-hooks
                {
                    **_tool("run_command", {"CommandLine": "pytest -q", "Cwd": "{WORKDIR}"}),
                    "expect_contains": ["trimtok-hook", "run"],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "state-dir-unwritable-override-falls-through",
            # TRIMTOK_AGY_STATE_DIR points at a *file*: is_writable_dir fails and
            # the next candidate (PLUGIN_DATA/trimtok-agy-state) takes over.
            "env": {"TRIMTOK_AGY_STATE_DIR": "{SANDBOX}/blocker"},
            "fixtures": [text_file("blocker", "not a dir")],
            "steps": [
                {**_tool("grep_search", {"Query": "blk"}, stepIdx=1), "expect_exact": {"decision": "allow"}},
                {**_tool("grep_search", {"Query": "blk"}, stepIdx=2), "expect_contains": ["[trimtok search dedupe]"]},
            ],
        }
    )

    # ------------------------------------------------------------------ #
    # Read Gate: small dedupe, lockfile retry, <800L allow, followup
    # ------------------------------------------------------------------ #
    sc.append(
        {
            "name": "read-gate-small-whole-file-dedupe",
            "fixtures": [
                text_file("work/small.py", "".join(f"x_{i} = {i}\n" for i in range(40))),
            ],
            "steps": [
                {**_read({"Path": "{SANDBOX}/work/small.py"}, stepIdx=1), "expect_exact": {"decision": "allow"}},
                {**_read({"Path": "{SANDBOX}/work/small.py"}, stepIdx=2), "expect_contains": ["[trimtok read dedupe]"]},
                {**_read({"Path": "{SANDBOX}/work/small.py"}, stepIdx=3), "expect_exact": {"decision": "allow"}},
            ],
        }
    )
    sc.append(
        {
            "name": "read-gate-lockfile-retry-no-double-deny",
            "fixtures": [
                text_file(
                    "work/package-lock.json",
                    "{\n"
                    + ',\n'.join(f'  "pkg_{i}": {{"version": "1.0.{i}", "integrity": "sha512-{"a" * 80}"}}' for i in range(360))
                    + "\n}\n",
                ),
            ],
            "steps": [
                {
                    **_read({"Path": "{SANDBOX}/work/package-lock.json"}, stepIdx=1),
                    "expect_contains": ["[trimtok lockfile gate]"],
                },
                {
                    **_read({"Path": "{SANDBOX}/work/package-lock.json"}, stepIdx=2),
                    "expect_exact": {"decision": "allow"},
                },
            ],
        }
    )
    sc.append(
        {
            "name": "read-gate-short-code-under-800-lines-allow",
            "fixtures": [
                text_file(
                    "work/short_wide.py",
                    "".join(f"VAR_{i} = '{'z' * 190}'\n" for i in range(200)),
                ),
            ],
            "steps": [
                {**_read({"Path": "{SANDBOX}/work/short_wide.py"}, stepIdx=1), "expect_exact": {"decision": "allow"}},
                {
                    **_read({"Path": "{SANDBOX}/work/short_wide.py"}, stepIdx=2),
                    "expect_contains": ["[trimtok read dedupe]"],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "read-gate-bounded-slice-followup-chars",
            "fixtures": [
                text_file(
                    "work/app.py",
                    "".join(f"# \u0e2a\u0e27\u0e31\u0e2a\u0e14\u0e35 {i}\n" for i in range(50)),
                ),
            ],
            "seed_state": {
                "conv_id": "conv-main",
                "data": {
                    "threshold": 0,
                    "last_idle_ts": "",
                    "last_prewarn_ts": "",
                    "last_ctx": 0,
                    "step_seq": 1,
                    "seen_reads": {
                        "skel:{NORM_WORK_FILE}": {
                            "mtime_ns": "{MTIME_NS:work/app.py}",
                            "step": 1,
                            "ts": "{NOW_TS}",
                        }
                    },
                    "seen_searches": {},
                },
            },
            "steps": [
                {
                    **_read({"Path": "{WORK_FILE}", "StartLine": 1, "EndLine": 10}, stepIdx=2),
                    "expect_exact": {"decision": "allow"},
                },
            ],
        }
    )
    sc.append(
        {
            "name": "read-gate-contiguous-union-cover",
            "fixtures": [
                text_file("work/app.py", "".join(f"line_{i} = {i}\n" for i in range(60))),
            ],
            "steps": [
                {**_read({"Path": "{WORK_FILE}", "StartLine": 1, "EndLine": 20}, stepIdx=1), "expect_exact": {"decision": "allow"}},
                {**_read({"Path": "{WORK_FILE}", "StartLine": 21, "EndLine": 40}, stepIdx=2), "expect_exact": {"decision": "allow"}},
                {
                    **_read({"Path": "{WORK_FILE}", "StartLine": 10, "EndLine": 30}, stepIdx=3),
                    "expect_contains": ["[trimtok read dedupe]"],
                },
            ],
        }
    )
    sc.append(
        {
            "name": "read-gate-single-line-json-retry-allows",
            "fixtures": [
                {
                    "rel": "work/huge_one_line.json",
                    "raw": True,
                    "lines": ['{"blob":"' + ("a" * 40_000) + '"}\n'],
                },
                {
                    "rel": "state.json",
                    "lines": [
                        json.dumps(
                            {
                                "step_seq": 1,
                                "seen_reads": {
                                    "single_line:{NORM:work/huge_one_line.json}|1": {
                                        "mtime_ns": "{MTIME_NS:work/huge_one_line.json}",
                                        "step": 1,
                                        "warned": True,
                                    }
                                },
                            }
                        )
                    ],
                },
            ],
            "steps": [
                {
                    "hook": "read-gate",
                    **_read({"Path": "{WORK_DIR}/huge_one_line.json"}, stepIdx=2),
                    "expect_decision": "allow",
                },
            ],
        }
    )
    sc.append(
        {
            "name": "read-gate-single-line-spill-deny-and-retry",
            "fixtures": [
                {
                    "rel": "work/spill.json",
                    "raw": True,
                    "lines": ['{"blob":"' + ("x" * 28_000) + '"}\n'],
                },
            ],
            "steps": [
                {
                    **_read({"Path": "{SANDBOX}/work/spill.json"}, stepIdx=1),
                    "expect_contains": ["[trimtok spill guard]", "CCR ref: #c"],
                },
                {
                    **_read({"Path": "{SANDBOX}/work/spill.json"}, stepIdx=2),
                    "expect_exact": {"decision": "allow"},
                },
            ],
        }
    )
    sc.append(
        {
            "name": "read-gate-structured-md-outline",
            "fixtures": [
                text_file(
                    "work/guide.md",
                    "\n".join(
                        f"## Section {i}\n" + ("body line content here\n" * 35)
                        for i in range(1, 45)
                    ),
                ),
            ],
            "steps": [
                {
                    **_read({"Path": "{SANDBOX}/work/guide.md"}, stepIdx=1),
                    "expect_contains": ["[trimtok auto-skeleton]", "## Section 1", "CCR ref: #c"],
                },
                {
                    **_read({"Path": "{SANDBOX}/work/guide.md"}, stepIdx=2),
                    "expect_exact": {"decision": "allow"},
                },
            ],
        }
    )
    sc.append(
        {
            "name": "read-gate-generic-rust-outline",
            "fixtures": [
                text_file(
                    "work/big.rs",
                    "\n".join(
                        f"pub fn func_{i}(x: i32) -> i32 {{\n"
                        + "".join(
                            f"    let val_{j} = x + {j}; // computation step detail\n"
                            for j in range(18)
                        )
                        + "    val_0\n}\n"
                        for i in range(45)
                    ),
                ),
            ],
            "steps": [
                {
                    **_read({"Path": "{SANDBOX}/work/big.rs"}, stepIdx=1),
                    "expect_contains": ["[trimtok auto-skeleton]", "pub fn func_0", "CCR ref: #c"],
                },
                {
                    **_read({"Path": "{SANDBOX}/work/big.rs"}, stepIdx=2),
                    "expect_exact": {"decision": "allow"},
                },
            ],
        }
    )
    return sc


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _scrub_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRIMTOK_")}
    for key in _DROP_ENV:
        env.pop(key, None)
    return env


def _subst(value, mapping: dict):
    if isinstance(value, str):
        if value in mapping:
            return mapping[value]
        for key, repl in mapping.items():
            if isinstance(repl, str):
                value = value.replace(key, repl)
        return value
    if isinstance(value, list):
        return [_subst(v, mapping) for v in value]
    if isinstance(value, dict):
        return {k: _subst(v, mapping) for k, v in value.items()}
    return value


def fixture_texts(scenario: dict, *, only_dynamic: bool = False) -> dict[str, str]:
    """Build every fixture file's text with one shared `now`.

    When `only_dynamic=True`, return only fixtures whose content contains a
    `created_at_ago` timestamp so static file fixtures keep their `st_mtime_ns`
    across multi-step read-gate scenarios.
    """
    texts: dict[str, str] = {}
    for fx in scenario.get("fixtures", []):
        if fx.get("raw"):
            if not only_dynamic:
                texts[fx["rel"]] = "".join(fx["lines"])
            continue
        has_dynamic = any(isinstance(e, dict) and "created_at_ago" in e for e in fx["lines"])
        if only_dynamic and not has_dynamic:
            continue
        out_lines = []
        for entry in fx["lines"]:
            if isinstance(entry, str):
                out_lines.append(entry)
            else:
                row = dict(entry)
                if "created_at_ago" in row:
                    # whole seconds: idle age is then N + run time, so a slow
                    # run cannot drift the displayed seconds by a whole unit
                    row["created_at"] = _iso_ago(int(row.pop("created_at_ago")))
                out_lines.append(json.dumps(row))
        body = "\n".join(out_lines) + "\n"
        if fx.get("pad"):
            body += ("x" * 199 + "\n") * (fx["pad"] // 200)
        texts[fx["rel"]] = body
    return texts


class Side:
    """One isolated sandbox + env for a side (python or rust)."""

    def __init__(self, root: Path, kind: str) -> None:
        self.kind = kind
        self.root = root
        self.home = root / "home"
        self.state = root / "state"
        self.gemini = root / "gemini"
        self.plugin_data = root / "plugin_data"
        self.tmp = root / "tmp"
        self.work = root / "work"
        self.transcript = root / "transcripts" / "transcript_full.jsonl"
        for d in (self.home, self.state, self.gemini, self.plugin_data, self.tmp, self.work, root / "transcripts"):
            d.mkdir(parents=True, exist_ok=True)
        self.root_posix = str(root).replace("\\", "/")
        self.root_bs = str(root)
        self.mapping = {
            "{SANDBOX}": self.root_posix,
            "{SANDBOX_BS}": self.root_bs,
            "{HOME}": str(self.home).replace("\\", "/"),
            "{GEMINI}": str(self.gemini).replace("\\", "/"),
            "{GEMINI_MD}": str(self.gemini / "GEMINI.md").replace("\\", "/"),
            "{STATE}": str(self.state).replace("\\", "/"),
            "{TRANSCRIPT}": str(self.transcript).replace("\\", "/"),
            "{WORKDIR}": str(self.work).replace("\\", "/"),
            "{WORK_FILE}": str(self.work / "app.py").replace("\\", "/"),
            "{PLUGIN_DATA}": str(self.plugin_data).replace("\\", "/"),
        }
        self.scripts: dict[str, bytes] = {}

    def base_env(self, scenario_env: dict | None) -> dict:
        env = _scrub_env()
        env.update(
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "TRIMTOK_AGY_STATE_DIR": str(self.state),
                "TRIMTOK_GEMINI_ROOT": str(self.gemini),
                "PLUGIN_DATA": str(self.plugin_data),
                "TMPDIR": str(self.tmp),
                "TEMP": str(self.tmp),
                "TMP": str(self.tmp),
            }
        )
        if self.kind == "rust":
            # Decision (a): the binary takes the interpreter for the rewritten
            # command from TRIMTOK_PYTHON; the Python script used sys.executable.
            env["TRIMTOK_PYTHON"] = sys.executable
        for key, val in (scenario_env or {}).items():
            if val is None:
                env.pop(key, None)
            else:
                text = str(val)
                for k, repl in self.mapping.items():
                    text = text.replace(k, repl)
                env[key] = text
        return env

    def norm_work_file(self) -> str:
        """os.path.normcase(os.path.abspath(work/app.py)) as the hooks compute it."""
        p = str(self.work / "app.py")
        if sys.platform == "win32":
            return p.replace("/", "\\").lower()
        return p

    def write_fixture_texts(self, texts: dict[str, str]) -> None:
        for rel, text in texts.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def write_fixtures(self, scenario: dict, *, seed: bool = True, now_ts: float | None = None) -> None:
        """Write the scenario's fixture files and (optionally) the seed state."""
        self.write_fixture_texts(fixture_texts(scenario))
        if not seed:
            return
        seed_state = scenario.get("seed_state")
        if not seed_state:
            return
        mapping: dict = dict(self.mapping)
        mapping["{NORM_WORK_FILE}"] = self.norm_work_file()
        mapping["{NOW_TS}"] = time.time() if now_ts is None else now_ts
        for fx in scenario.get("fixtures", []):
            fx_path = self.root / fx["rel"]
            if fx_path.is_file():
                mapping[f"{{MTIME_NS:{fx['rel']}}}"] = fx_path.stat().st_mtime_ns
        data = _subst(seed_state["data"], mapping)
        digest = hashlib.sha256(seed_state["conv_id"].encode("utf-8")).hexdigest()[:16]
        target = self.state / f"conv_{digest}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def command(self, hook: str) -> list[str]:
        if self.kind == "python":
            return [sys.executable, str(HOOK_SCRIPT[hook])]
        return [str(BIN), hook]

    def run_step(self, hook: str, stdin_text: str, env: dict) -> str:
        proc = subprocess.run(
            self.command(hook),
            input=stdin_text.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(PLUGIN_DIR),
            env=env,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"{self.kind} {hook} exited {proc.returncode}: {proc.stderr.decode('utf-8', 'replace')[:400]}"
            )
        return proc.stdout.decode("utf-8", "replace")

    def state_snapshot(self) -> dict:
        """Conversation state files from every dir the resolution order can pick."""
        out = {}
        candidates = [
            ("state", self.state),
            ("plugin_data", self.plugin_data / "trimtok-agy-state"),
            ("home", self.home / ".trimtok" / "agy_state"),
        ]
        for label, d in candidates:
            if d.is_dir():
                for p in sorted(d.glob("conv_*.json")):
                    out[f"{label}/{p.name}"] = json.loads(p.read_text(encoding="utf-8"))
        return out

    def usage_rows(self) -> list:
        path = self.home / ".trimtok" / "usage.jsonl"
        if not path.is_file():
            return []
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                row.pop("ts", None)
                row.pop("ms", None)
                rows.append(row)
        return rows


def _norm_side(obj, side: Side, idle_values: list[int] | None = None):
    """Replace the side's sandbox root (all slash/case spellings) with <SIDE>.

    Also collapses elapsed-time digits (idle seconds / seconds left in the TTL)
    to `<N>`: those come from wall-clock time, not from the implementation. When
    `idle_values` is given the extracted numbers are appended to it.
    """
    if isinstance(obj, str):
        variants = {
            side.root_posix,
            side.root_bs,
            side.root_posix.lower(),
            side.root_bs.lower(),
            side.root_posix.replace("/", "\\\\"),
            side.root_bs.replace("\\", "/"),
            side.root_bs.lower().replace("\\", "/"),
        }
        s = obj
        for v in sorted(variants, key=len, reverse=True):
            if v:
                s = s.replace(v, "<SIDE>")

        def repl(m: re.Match) -> str:
            if idle_values is not None:
                idle_values.append(int(m.group(2)))
            return m.group(1) + "<N>" + m.group(3)

        s = re.sub(r"(idle \*\*~)(\d+)(s\*\*)", repl, s)
        s = re.sub(r"(\(~)(\d+)(s left)", repl, s)
        s = re.sub(r"(idle_)(\d+)(s_)", repl, s)
        return s
    if isinstance(obj, list):
        return [_norm_side(v, side, idle_values) for v in obj]
    if isinstance(obj, dict):
        return {_norm_side(k, side, idle_values): _norm_side(v, side, idle_values) for k, v in obj.items()}
    return obj


def _norm_output(obj, side: Side):
    """Normalise stdout JSON for comparison; returns (normalised, idle values)."""
    values: list[int] = []

    def walk(node):
        if isinstance(node, str):
            return _norm_side(SCRIPT_TOKEN_RE.sub("<SCRIPT>", node), side, values)
        if isinstance(node, list):
            return [walk(v) for v in node]
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        return node

    return walk(obj), values


def _script_paths(obj) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        found.extend(SCRIPT_TOKEN_RE.findall(obj))
    elif isinstance(obj, list):
        for v in obj:
            found.extend(_script_paths(v))
    elif isinstance(obj, dict):
        for v in obj.values():
            found.extend(_script_paths(v))
    return found


def _norm_state(obj):
    """Collapse per-sandbox file mtime_ns and skel timestamps before state diff."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "mtime_ns" and isinstance(v, int) and v > 1000:
                out[k] = "<MTIME>"
            elif isinstance(k, str) and k.startswith("skel:") and isinstance(v, dict):
                nv = _norm_state(v)
                if isinstance(nv.get("ts"), (int, float)):
                    nv["ts"] = "<TS>"
                out[k] = nv
            else:
                out[k] = _norm_state(v)
        return out
    if isinstance(obj, list):
        return [_norm_state(v) for v in obj]
    return obj


def _norm_script_bytes(data: bytes, side: Side) -> bytes:
    text = data.decode("utf-8", "replace")
    text = text.replace(side.root_posix, "<SIDE>").replace(side.root_bs, "<SIDE>")
    return text.encode("utf-8")


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _check_expect(
    step: dict, out: dict, label: str, scripts: dict[str, bytes], idle_values: list[int]
) -> list[str]:
    problems: list[str] = []
    dumped = _dump(out)
    if "expect_exact" in step and out != step["expect_exact"]:
        problems.append(f"{label}: expected exact {_dump(step['expect_exact'])}, got {dumped[:300]}")
    for needle in step.get("expect_contains", []):
        if needle not in dumped:
            problems.append(f"{label}: missing substring {needle!r} in {dumped[:300]}")
    key = step.get("expect_overwrite_key")
    if key:
        ow = out.get("overwrite") if isinstance(out, dict) else None
        if not isinstance(ow, dict) or key not in ow:
            problems.append(f"{label}: expected overwrite key {key!r}, got {dumped[:300]}")
    for needle in step.get("expect_script_contains", []):
        if not any(needle in data.decode("utf-8", "replace") for data in scripts.values()):
            problems.append(f"{label}: no written script contains {needle!r}")
    for i, expected in enumerate(step.get("expect_idle", [])):
        got = idle_values[i] if i < len(idle_values) else None
        if got is None or abs(got - expected) > 2:
            problems.append(f"{label}: idle value #{i + 1} is {got}, expected ~{expected} (+-2s)")
    return problems


def run_scenario(scenario: dict, tmp_root: Path, index: int) -> tuple[int, list[str]]:
    """Run one scenario on both sides; return (steps compared, problems)."""
    problems: list[str] = []
    sides = {
        "python": Side(tmp_root / f"s{index:03d}" / "py", "python"),
        "rust": Side(tmp_root / f"s{index:03d}" / "rust", "rust"),
    }
    shared_now = time.time()
    for side in sides.values():
        side.write_fixtures(scenario, now_ts=shared_now)

    compared = 0
    for step_no, step in enumerate(scenario["steps"], 1):
        hook = step["hook"]
        # refresh transcript timestamps once per step, shared by both sides, so
        # the idle age is measured from the same created_at string on both.
        texts = fixture_texts(scenario, only_dynamic=True)
        if texts:
            for side in sides.values():
                side.write_fixture_texts(texts)
        outputs: dict[str, dict] = {}
        for kind, side in sides.items():
            if "raw" in step:
                stdin_text = step["raw"]
            else:
                payload = _subst(step["payload"], side.mapping)
                stdin_text = json.dumps(payload, ensure_ascii=False)
            env = side.base_env(scenario.get("env"))
            stdout = side.run_step(hook, stdin_text, env)
            lines = [ln for ln in stdout.splitlines() if ln.strip()]
            if len(lines) != 1:
                problems.append(f"{scenario['name']}[{step_no}]: {kind} printed {len(lines)} lines: {stdout[:200]!r}")
                outputs[kind] = {}
                continue
            try:
                parsed = json.loads(lines[0])
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{scenario['name']}[{step_no}]: {kind} stdout not JSON ({exc}): {lines[0][:200]}")
                outputs[kind] = {}
                continue
            outputs[kind] = parsed
            # rewritten scripts must exist and carry identical bytes
            for sp in _script_paths(parsed):
                p = Path(sp)
                if not p.is_file():
                    problems.append(f"{scenario['name']}[{step_no}]: {kind} script missing: {sp}")
                else:
                    name = SCRIPT_NAME_RE.sub("<NAME>", p.name)
                    side.scripts[name] = _norm_script_bytes(p.read_bytes(), side)
            norm_out, idle_vals = _norm_output(parsed, side)
            problems.extend(
                _check_expect(step, norm_out, f"{scenario['name']}[{step_no}]/{kind}", side.scripts, idle_vals)
            )
            outputs.setdefault(kind, parsed)
        py_norm, py_idle = _norm_output(outputs["python"], sides["python"])
        rs_norm, rs_idle = _norm_output(outputs["rust"], sides["rust"])
        if _dump(py_norm) != _dump(rs_norm):
            problems.append(
                f"{scenario['name']}[{step_no}]: stdout differs\n    python: {_dump(py_norm)[:400]}\n    rust:   {_dump(rs_norm)[:400]}"
            )
        if len(py_idle) != len(rs_idle) or any(abs(a - b) > 2 for a, b in zip(py_idle, rs_idle)):
            problems.append(
                f"{scenario['name']}[{step_no}]: elapsed-time values differ: python {py_idle} vs rust {rs_idle}"
            )
        py_scripts = sides["python"].scripts
        rs_scripts = sides["rust"].scripts
        if set(py_scripts) != set(rs_scripts):
            problems.append(f"{scenario['name']}[{step_no}]: script files differ: {sorted(py_scripts)} vs {sorted(rs_scripts)}")
        for name in set(py_scripts) & set(rs_scripts):
            if py_scripts[name] != rs_scripts[name]:
                problems.append(
                    f"{scenario['name']}[{step_no}]: script bytes differ for {name}\n"
                    f"    python: {py_scripts[name][:300]!r}\n    rust:   {rs_scripts[name][:300]!r}"
                )
        compared += 1

    # conversation state files must match semantically
    py_state = _norm_state(_norm_side(sides["python"].state_snapshot(), sides["python"]))
    rs_state = _norm_state(_norm_side(sides["rust"].state_snapshot(), sides["rust"]))
    if set(py_state) != set(rs_state):
        problems.append(f"{scenario['name']}: state files differ: {sorted(py_state)} vs {sorted(rs_state)}")
    for name in sorted(set(py_state) & set(rs_state)):
        if py_state[name] != rs_state[name]:
            problems.append(
                f"{scenario['name']}: state {name} differs\n    python: {_dump(py_state[name])[:500]}\n    rust:   {_dump(rs_state[name])[:500]}"
            )
    # telemetry rows must match (ts/ms already dropped)
    py_usage = _norm_side(sides["python"].usage_rows(), sides["python"])
    rs_usage = _norm_side(sides["rust"].usage_rows(), sides["rust"])
    if py_usage != rs_usage:
        problems.append(
            f"{scenario['name']}: usage.jsonl differs\n    python: {_dump(py_usage)[:500]}\n    rust:   {_dump(rs_usage)[:500]}"
        )
    return compared, problems


def main() -> int:
    # `--quick` runs every 6th scenario so the pytest wrapper stays fast; the
    # full 166-payload pass is the phase gate (`python rust/hook-parity/check.py`).
    quick = "--quick" in sys.argv[1:]
    if not BIN.is_file():
        print(f"missing binary: {BIN} -- run: python scripts/build_hook.py")
        return 2
    for script in HOOK_SCRIPT.values():
        if not script.is_file():
            print(f"missing python hook script: {script}")
            return 2

    tmp_root = Path(tempfile.mkdtemp(prefix="tt-hook-parity-"))
    resolved = tmp_root.resolve()
    if resolved == ROOT or ROOT in resolved.parents:
        print(
            f"temp root landed inside the repo ({tmp_root}).\n"
            'Set TMPDIR to a scratch dir first, e.g. TMPDIR="C:/Users/gugmn/Workspace/.scratch-tmp".'
        )
        return 2

    corpus = build_corpus()
    if quick:
        corpus = [s for i, s in enumerate(corpus) if i % 6 == 0]
    total = 0
    identical = 0
    failures: list[str] = []
    try:
        for idx, scenario in enumerate(corpus):
            try:
                n_steps, problems = run_scenario(scenario, tmp_root, idx)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{scenario['name']}: harness error: {exc}")
                total += len(scenario["steps"])
                continue
            total += n_steps
            if problems:
                failures.extend(problems)
            else:
                identical += n_steps
        # corpus size guard: the oracle is worthless if the corpus shrinks
        floor = 20 if quick else 60
        if total < floor:
            failures.append(f"corpus too small: {total} steps (need >= {floor})")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    print(f"{identical}/{total} identical")
    for f in failures:
        print(f"  MISMATCH {f}")
    if failures:
        print(f"\nhook parity FAILED -- {len(failures)} problem(s)")
        return 1
    print(f"hook parity PASSED -- {len(corpus)} scenarios, {total} payloads")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
