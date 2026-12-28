"""Antigravity PreInvocation context & prompt-cache warmth guard for Trimtok.

Emits zero-model-token UI-only tips (systemMessage="" + metadata.user_markdown)
at soft context thresholds (100k, 160k) and around the 5-minute prompt-cache TTL
window (4m-5m pre-warning and >=5m cold-cache alert). Only injects a concise
model-facing compaction reminder at >=240k context. Automatically re-arms
thresholds and read/search dedupe caches when context shrinks after /compact.

Kill switches: TRIMTOK_AGY_DISABLE=1 or TRIMTOK_AGY_CACHE_GUARD=0.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from agy_common import (  # noqa: E402
    FileLock,
    check_and_rearm_compaction,
    conv_state_path,
    emit_json,
    env_int,
    idle_seconds_since,
    is_disabled,
    load_json_dict,
    log_agy_event,
    parse_conv_state,
    read_latest_context_tokens,
    save_conv_state,
)

SOFT_UI_THRESHOLDS = (160_000,)
MODEL_THRESHOLDS = (240_000, 360_000)
ALL_THRESHOLDS = SOFT_UI_THRESHOLDS + MODEL_THRESHOLDS


def _format_duration(seconds: float) -> str:
    """Format elapsed seconds into a compact human-readable duration."""
    mins = max(1, int(seconds // 60))
    if mins < 60:
        return f"{mins}m"
    hours, rem = divmod(mins, 60)
    return f"{hours}h {rem}m" if rem else f"{hours}h"


def handle_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    """Evaluate context size and cache warmth, returning an optional injectSteps payload."""
    if is_disabled("TRIMTOK_AGY_CACHE_GUARD"):
        return {}

    started = time.perf_counter()
    conv_id = str(payload.get("conversationId") or "").strip()
    transcript_path = str(payload.get("transcriptPath") or "").strip()
    model_hint = str(payload.get("modelName") or "").strip()
    if not conv_id:
        return {}

    idle_ctx_min = env_int("TRIMTOK_AGY_IDLE_TOKENS", 140_000, min_val=1)
    prewarn_secs = env_int("TRIMTOK_AGY_CACHE_PREWARN_SECS", 0, min_val=0)
    ttl_secs = env_int("TRIMTOK_AGY_CACHE_TTL_SECS", 300, min_val=1)
    idle_cooldown_secs = env_int("TRIMTOK_AGY_IDLE_COOLDOWN_SECS", 1800, min_val=0)

    ctx_tokens, model_from_log, last_ts = read_latest_context_tokens(transcript_path, conv_id=conv_id)
    if ctx_tokens <= 0:
        return {}

    cpath = conv_state_path(conv_id)
    crossed = 0
    idle_hit = False
    prewarn_hit = False
    idle_secs = 0.0

    with FileLock(str(cpath) + ".lock"):
        state = parse_conv_state(load_json_dict(cpath))
        dirty = check_and_rearm_compaction(state, ctx_tokens, ALL_THRESHOLDS)
        last_notified = int(state["threshold"])

        if ctx_tokens != int(state["last_ctx"]):
            state["last_ctx"] = ctx_tokens
            dirty = True

        if ctx_tokens >= min(SOFT_UI_THRESHOLDS[0], idle_ctx_min):
            for t in ALL_THRESHOLDS:
                if ctx_tokens >= t and t > last_notified:
                    crossed = t

            idle_secs = idle_seconds_since(last_ts) if ctx_tokens >= idle_ctx_min else 0.0
            last_idle_ts = state["last_idle_ts"]
            cooldown_ok = (
                not last_idle_ts
                or idle_cooldown_secs == 0
                or idle_seconds_since(last_idle_ts) >= idle_cooldown_secs
            )
            idle_hit = (
                ctx_tokens >= idle_ctx_min
                and idle_secs >= ttl_secs
                and bool(last_ts)
                and last_ts != last_idle_ts
                and cooldown_ok
            )
            prewarn_hit = (
                not idle_hit
                and ctx_tokens >= idle_ctx_min
                and prewarn_secs > 0
                and prewarn_secs <= idle_secs < ttl_secs
                and bool(last_ts)
                and last_ts != state["last_prewarn_ts"]
            )

            if crossed:
                state["threshold"] = crossed
                dirty = True
            if idle_hit:
                state["last_idle_ts"] = last_ts
                dirty = True
            elif prewarn_hit:
                state["last_prewarn_ts"] = last_ts
                dirty = True

        if dirty:
            save_conv_state(cpath, state)

    if not crossed and not idle_hit and not prewarn_hit:
        return {}

    ms = (time.perf_counter() - started) * 1000.0
    model_label = model_from_log or model_hint or "current model"
    k_tokens = ctx_tokens // 1000
    est_post_compact_k = max(15, int(k_tokens * 0.28))
    idle_note = f" (idle ~{_format_duration(idle_secs)}; prompt cache likely cold)" if idle_hit else ""

    if not crossed:
        if prewarn_hit:
            rem_s = max(1, int(ttl_secs - idle_secs))
            log_agy_event(
                hook="pre_invocation",
                cmd="cache_prewarn",
                gate="nudge",
                before=0,
                after=0,
                ms=ms,
                kind="ui_tip",
                reason=f"idle_{int(idle_secs)}s_ctx_{k_tokens}k",
            )
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": "",
                            "metadata": {
                                "user_markdown": (
                                    f"> [!TIP] **Trimtok Cache Warmth:** Context is **~{k_tokens}k tokens** "
                                    f"(`{model_label}`) and idle **~{int(idle_secs)}s** (~{rem_s}s left in typical 5m cache TTL). "
                                    f"Send your next turn now to keep cache warm, or compact (~{k_tokens}k → ~{est_post_compact_k}k):\n"
                                    "```text\n/compact\n```"
                                )
                            },
                        }
                    }
                ]
            }

        log_agy_event(
            hook="pre_invocation",
            cmd="cache_cold",
            gate="nudge",
            before=0,
            after=0,
            ms=ms,
            kind="ui_tip",
            reason=f"idle_{int(idle_secs)}s_ctx_{k_tokens}k",
        )
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {
                            "user_markdown": (
                                f"> [!TIP] **Trimtok Cache Guard:** Context is **~{k_tokens}k tokens** (`{model_label}`) "
                                f"and idle **~{_format_duration(idle_secs)}** (prompt cache likely expired — "
                                f"est. cold rebuild **~{k_tokens}k uncached tok**). Copy a command below:\n"
                                "**Fresh anchored chat (~3.5 KB, keeps `#refs`):**\n"
                                "```text\n/trimtok-handoff\n```\n"
                                f"**Keep this thread (~{est_post_compact_k}k tok):**\n"
                                "```text\n/compact\n```"
                            )
                        },
                    }
                }
            ]
        }

    if crossed < MODEL_THRESHOLDS[0]:
        log_agy_event(
            hook="pre_invocation",
            cmd="ctx_soft_tip",
            gate="nudge",
            before=0,
            after=0,
            ms=ms,
            kind="ui_tip",
            reason=f"ctx_{crossed // 1000}k",
        )
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {
                            "user_markdown": (
                                f"> [!TIP] **Trimtok Context Guard:** Context is **~{k_tokens}k tokens** (`{model_label}`){idle_note}. "
                                "Copy at your next milestone:\n"
                                "```text\n/trimtok-handoff\n```"
                            )
                        },
                    }
                }
            ]
        }

    log_agy_event(
        hook="pre_invocation",
        cmd="ctx_hard_warn",
        gate="nudge",
        before=0,
        after=0,
        ms=ms,
        kind="model_warn",
        reason=f"ctx_{crossed // 1000}k",
    )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": (
                        f"[trimtok context guard] Context is ~{k_tokens}k tokens ({model_label}). "
                        "Keep remaining steps concise and suggest /compact once the current step finishes."
                    ),
                    "metadata": {
                        "user_markdown": (
                            f"> [!WARNING] **Trimtok Context Guard:** Context reached **~{k_tokens}k tokens** "
                            f"(`{model_label}`){idle_note}. Copy a command below:\n"
                            "**Fresh anchored chat (~3.5 KB, keeps `#refs`):**\n"
                            "```text\n/trimtok-handoff\n```\n"
                            "**Keep this thread:**\n"
                            "```text\n/compact\n```"
                        )
                    },
                }
            }
        ]
    }


def main() -> int:
    """Entrypoint for Antigravity PreInvocation hook (always fail-open)."""
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            emit_json({})
            return 0
        emit_json(handle_pre_invocation(payload))
        return 0
    except Exception:
        emit_json({})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
