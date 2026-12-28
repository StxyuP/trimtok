//! PreInvocation context & prompt-cache warmth guard: the Rust port of
//! `agy-plugin/scripts/agy_pre_invocation.py`.
//!
//! Emits zero-model-token UI-only tips at 100k/160k context and around the
//! 5-minute prompt-cache TTL window, a model-facing reminder at >=240k, and
//! re-arms thresholds and dedupe caches after `/compact`. Kill switches:
//! TRIMTOK_AGY_DISABLE=1 or TRIMTOK_AGY_CACHE_GUARD=0.

use crate::common::{
    check_and_rearm_compaction, conv_state_path, env_int, idle_seconds_since, is_disabled,
    load_json_dict, log_agy_event, parse_conv_state, payload_str, py_int_value,
    read_latest_context_tokens, save_conv_state, AgyEvent, FileLock,
};
use serde_json::{json, Value};
use std::time::Instant;

const SOFT_UI_THRESHOLDS: [i64; 1] = [160_000];
const MODEL_THRESHOLDS: [i64; 2] = [240_000, 360_000];
const ALL_THRESHOLDS: [i64; 3] = [160_000, 240_000, 360_000];

/// Compact human duration: "4m", "1h", "1h 5m".
fn format_duration(seconds: f64) -> String {
    let mins = std::cmp::max(1, (seconds / 60.0).floor() as i64);
    if mins < 60 {
        return format!("{}m", mins);
    }
    let hours = mins / 60;
    let rem = mins % 60;
    if rem != 0 {
        format!("{}h {}m", hours, rem)
    } else {
        format!("{}h", hours)
    }
}

fn tip(user_markdown: String) -> Value {
    json!({
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "",
                    "metadata": {"user_markdown": user_markdown},
                }
            }
        ]
    })
}

/// `handle_pre_invocation(payload)`.
pub fn handle(payload: &serde_json::Map<String, Value>) -> Value {
    if is_disabled(Some("TRIMTOK_AGY_CACHE_GUARD")) {
        return json!({});
    }

    let started = Instant::now();
    let conv_id = payload_str(payload, "conversationId");
    let transcript_path = payload_str(payload, "transcriptPath");
    let model_hint = payload_str(payload, "modelName");
    if conv_id.is_empty() {
        return json!({});
    }

    let idle_ctx_min = env_int("TRIMTOK_AGY_IDLE_TOKENS", 140_000, 1);
    let prewarn_secs = env_int("TRIMTOK_AGY_CACHE_PREWARN_SECS", 0, 0);
    let ttl_secs = env_int("TRIMTOK_AGY_CACHE_TTL_SECS", 300, 1);
    let idle_cooldown_secs = env_int("TRIMTOK_AGY_IDLE_COOLDOWN_SECS", 1800, 0);

    let (ctx_tokens, model_from_log, last_ts) =
        read_latest_context_tokens(&transcript_path, &conv_id);
    if ctx_tokens <= 0 {
        return json!({});
    }

    let cpath = conv_state_path(&conv_id);
    let mut crossed: i64 = 0;
    let mut idle_hit = false;
    let mut prewarn_hit = false;
    let mut idle_secs: f64 = 0.0;

    {
        let mut lock_path = cpath.clone().into_os_string();
        lock_path.push(".lock");
        let _lock = FileLock::acquire(std::path::Path::new(&lock_path));
        let mut state = parse_conv_state(&load_json_dict(&cpath));
        let mut dirty = check_and_rearm_compaction(&mut state, ctx_tokens, &ALL_THRESHOLDS);
        let last_notified = state
            .get("threshold")
            .map(|v| py_int_value(Some(v)))
            .unwrap_or(0);

        let last_ctx = state
            .get("last_ctx")
            .map(|v| py_int_value(Some(v)))
            .unwrap_or(0);
        if ctx_tokens != last_ctx {
            state.insert("last_ctx".into(), json!(ctx_tokens));
            dirty = true;
        }

        if ctx_tokens >= std::cmp::min(SOFT_UI_THRESHOLDS[0], idle_ctx_min) {
            for t in ALL_THRESHOLDS {
                if ctx_tokens >= t && t > last_notified {
                    crossed = t;
                }
            }

            idle_secs = if ctx_tokens >= idle_ctx_min {
                idle_seconds_since(&last_ts)
            } else {
                0.0
            };
            let last_idle_ts = state
                .get("last_idle_ts")
                .map(|v| v.as_str().unwrap_or("").to_string())
                .unwrap_or_default();
            let last_prewarn_ts = state
                .get("last_prewarn_ts")
                .map(|v| v.as_str().unwrap_or("").to_string())
                .unwrap_or_default();
            let cooldown_ok = last_idle_ts.is_empty()
                || idle_cooldown_secs == 0
                || idle_seconds_since(&last_idle_ts) >= idle_cooldown_secs as f64;
            idle_hit = ctx_tokens >= idle_ctx_min
                && idle_secs >= ttl_secs as f64
                && !last_ts.is_empty()
                && last_ts != last_idle_ts
                && cooldown_ok;
            prewarn_hit = !idle_hit
                && ctx_tokens >= idle_ctx_min
                && prewarn_secs > 0
                && (prewarn_secs as f64) <= idle_secs
                && idle_secs < ttl_secs as f64
                && !last_ts.is_empty()
                && last_ts != last_prewarn_ts;

            if crossed != 0 {
                state.insert("threshold".into(), json!(crossed));
                dirty = true;
            }
            if idle_hit {
                state.insert("last_idle_ts".into(), json!(last_ts));
                dirty = true;
            } else if prewarn_hit {
                state.insert("last_prewarn_ts".into(), json!(last_ts));
                dirty = true;
            }
        }

        if dirty {
            save_conv_state(&cpath, &state);
        }
    }

    if crossed == 0 && !idle_hit && !prewarn_hit {
        return json!({});
    }

    let ms = started.elapsed().as_secs_f64() * 1000.0;
    let model_label = if !model_from_log.is_empty() {
        model_from_log.clone()
    } else if !model_hint.is_empty() {
        model_hint.clone()
    } else {
        "current model".to_string()
    };
    let k_tokens = ctx_tokens / 1000;
    let est_post_compact_k = std::cmp::max(15, (k_tokens as f64 * 0.28) as i64);
    let idle_note = if idle_hit {
        format!(
            " (idle ~{}; prompt cache likely cold)",
            format_duration(idle_secs)
        )
    } else {
        String::new()
    };

    if crossed == 0 {
        if prewarn_hit {
            let rem_s = std::cmp::max(1, (ttl_secs as f64 - idle_secs) as i64);
            log_agy_event(&AgyEvent {
                hook: "pre_invocation",
                cmd: "cache_prewarn",
                gate: "nudge",
                before: 0,
                after: 0,
                ms,
                kind: Some("ui_tip"),
                shape: "meta",
                reason: Some(&format!("idle_{}s_ctx_{}k", idle_secs as i64, k_tokens)),
            });
            return tip(format!(
                "> [!TIP] **Trimtok Cache Warmth:** Context is **~{}k tokens** (`{}`) and idle **~{}s** (~{}s left in typical 5m cache TTL). Send your next turn now to keep cache warm, or compact (~{}k → ~{}k):\n```text\n/compact\n```",
                k_tokens, model_label, idle_secs as i64, rem_s, k_tokens, est_post_compact_k
            ));
        }

        log_agy_event(&AgyEvent {
            hook: "pre_invocation",
            cmd: "cache_cold",
            gate: "nudge",
            before: 0,
            after: 0,
            ms,
            kind: Some("ui_tip"),
            shape: "meta",
            reason: Some(&format!("idle_{}s_ctx_{}k", idle_secs as i64, k_tokens)),
        });
        return tip(format!(
            "> [!TIP] **Trimtok Cache Guard:** Context is **~{}k tokens** (`{}`) and idle **~{}** (prompt cache likely expired — est. cold rebuild **~{}k uncached tok**). Copy a command below:\n**Fresh anchored chat (~3.5 KB, keeps `#refs`):**\n```text\n/trimtok-handoff\n```\n**Keep this thread (~{}k tok):**\n```text\n/compact\n```",
            k_tokens,
            model_label,
            format_duration(idle_secs),
            k_tokens,
            est_post_compact_k
        ));
    }

    if crossed < MODEL_THRESHOLDS[0] {
        log_agy_event(&AgyEvent {
            hook: "pre_invocation",
            cmd: "ctx_soft_tip",
            gate: "nudge",
            before: 0,
            after: 0,
            ms,
            kind: Some("ui_tip"),
            shape: "meta",
            reason: Some(&format!("ctx_{}k", crossed / 1000)),
        });
        return tip(format!(
            "> [!TIP] **Trimtok Context Guard:** Context is **~{}k tokens** (`{}`){}. Copy at your next milestone:\n```text\n/trimtok-handoff\n```",
            k_tokens, model_label, idle_note
        ));
    }

    log_agy_event(&AgyEvent {
        hook: "pre_invocation",
        cmd: "ctx_hard_warn",
        gate: "nudge",
        before: 0,
        after: 0,
        ms,
        kind: Some("model_warn"),
        shape: "meta",
        reason: Some(&format!("ctx_{}k", crossed / 1000)),
    });
    json!({
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": format!(
                        "[trimtok context guard] Context is ~{}k tokens ({}). Keep remaining steps concise and suggest /compact once the current step finishes.",
                        k_tokens, model_label
                    ),
                    "metadata": {
                        "user_markdown": format!(
                            "> [!WARNING] **Trimtok Context Guard:** Context reached **~{}k tokens** (`{}`){}. Copy a command below:\n**Fresh anchored chat (~3.5 KB, keeps `#refs`):**\n```text\n/trimtok-handoff\n```\n**Keep this thread:**\n```text\n/compact\n```",
                            k_tokens, model_label, idle_note
                        )
                    },
                }
            }
        ]
    })
}
