"""trimtok core: deterministic terminal-output compression. Never raises."""

from __future__ import annotations

import hashlib
import pathlib
import re
import threading
import time
from collections import OrderedDict
from functools import lru_cache
from typing import Any

# rapidfuzz is a declared dependency; difflib fallback.
try:
    from rapidfuzz.distance import Levenshtein as _Levenshtein
    _FUZZY_AVAILABLE = True
except Exception:
    _Levenshtein = None
    _FUZZY_AVAILABLE = False


# trimtok is git-clone only: the version lives here in core.py, no package
# metadata to keep in sync.
VERSION = "5.15.0"

# Dead-Range incompressibility cache: skip heavy transforms on repeated reverts
_DEAD_RANGES: OrderedDict[str, dict] = OrderedDict()
_MAX_DEAD_RANGES = 256
_dead_lock = threading.Lock()


def _record_dead_range(key: str, stats: dict) -> None:
    with _dead_lock:
        if len(_DEAD_RANGES) >= _MAX_DEAD_RANGES:
            _DEAD_RANGES.popitem(last=False)
        _DEAD_RANGES[key] = dict(stats)


def _get_dead_range(key: str) -> dict | None:
    with _dead_lock:
        res = _DEAD_RANGES.get(key)
        if res is not None:
            _DEAD_RANGES.move_to_end(key)
            return dict(res)
        return None

try:
    from .signals import (
        KEEP_PREFIX as _KEEP_PREFIX,
        LEGEND_FOLD as LEGEND,
        SENTINEL_RE as SENTINEL_RE,
        has_marker_head,
        _scan_batch2,
        _normalize_batch,
        _fault_sig_batch,
        _fuzzy_batch,
        Deadline,
        fast_json_loads,
        is_exempt,
        is_exempt as _signals_is_exempt,
        is_important,
        is_important as _signals_is_important,
        _fault_batch,
        strip_ansi,
        adaptive_terminal_head,
        score_anchor_preservation,
        tok_pair,
    )
    from .pruners import prune_traceback, prune_unified_diff, prune_test_runner, group_search_hits
    from .ccr import put as _ccr_put
except (ImportError, ValueError):
    from trimtok.signals import (
        KEEP_PREFIX as _KEEP_PREFIX,
        LEGEND_FOLD as LEGEND,
        SENTINEL_RE as SENTINEL_RE,
        has_marker_head,
        _scan_batch2,
        _normalize_batch,
        _fault_sig_batch,
        _fuzzy_batch,
        Deadline,
        fast_json_loads,
        is_exempt,
        is_exempt as _signals_is_exempt,
        is_important,
        is_important as _signals_is_important,
        _fault_batch,
        strip_ansi,
        adaptive_terminal_head,
        score_anchor_preservation,
        tok_pair,
    )
    from trimtok.pruners import prune_traceback, prune_unified_diff, prune_test_runner, group_search_hits
    from trimtok.ccr import put as _ccr_put

try:
    from .filters import try_command_filter
except Exception:
    try:
        from trimtok.filters import try_command_filter
    except Exception:
        def try_command_filter(c, o):  # type: ignore
            return None

_PROGRESS_RE = re.compile(
    r"^\s*(?:[⠁⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏◐◓◑◒]|[-/\\|]\s*(?:$|\d+%)|(?:\d{1,3}%|\[\s*\d+/\d+\]))"
)
_NOISE_LINE_RE = re.compile(
    r"(?i)^\s*(?:npm notice\b|[^\n]{0,200}\bdeprecated\b|"
    r"[^\n]{0,120}\baudit\b[^\n]{0,80}\bvulnerabilities?\s*\([^\n]{0,80}\)|"
    r"[^\n]{0,120}\bup to date\b|[^\n]{0,120}\balready (?:satisfied|installed)\b|"
    r"Collecting\s+|Downloading\s+|Using cached\s+)"
)
_HEAD_KEEP = 2
_TAIL_KEEP = 2


# Prefix-strip patterns now live in the Rust extension (t12): _normalize_line
# delegates to signals._normalize_batch. The single-line entry stays for
# tests and non-batch callers: the fold loops precompute whole-payload
# batches via _normalize_batch instead of paying one FFI call per line.
@lru_cache(maxsize=8192)
def _normalize_line(line: str) -> str:
    return _normalize_batch([line])[0]


@lru_cache(maxsize=8192)
def _template_key(line: str) -> str:
    """Template key with volatile slots normalized; '' = not groupable."""
    norm = _normalize_line(line)
    if len(norm) < 20:
        return ""
    # Distinct port/config values must not share a template key.
    _exempt, is_value, keys = _scan_batch2([line or ""], [norm])
    if is_value[0]:
        return ""
    key = keys[0]
    if len(key) < 20:
        return ""
    return key


def _fold_templates(
    flagged: list[tuple[str, bool]],
    deadline: Any | None = None,
) -> tuple[list[tuple[str, bool]], int, int]:
    """Fold scattered same-template runs, keeping the first of each group."""
    groups: dict[str, list[int]] = {}
    # Batch path unless a test patches trimtok.core.is_exempt; then honour the
    # patched callable per line (identity check against the signals import).
    use_batch = is_exempt is _signals_is_exempt
    for start in range(0, len(flagged), 512):
        if deadline is not None:
            deadline.check()
        cand_idx: list[int] = []
        raw_lines: list[str] = []
        for offset, (line, important) in enumerate(flagged[start : start + 512]):
            if important:
                continue
            cand_idx.append(start + offset)
            raw_lines.append(line)
        if not cand_idx:
            continue
        # One normalize batch per 512-line chunk (Rust) instead of per-line
        # calls; the <20-char gate is applied after, identically for both
        # the batch and patch-honouring paths below.
        norms = (
            _normalize_batch(raw_lines)
            if use_batch
            else [_normalize_line(x) for x in raw_lines]
        )
        keep = [k for k, nm in enumerate(norms) if len(nm) >= 20]
        raw_lines = [raw_lines[k] for k in keep]
        cand_idx = [cand_idx[k] for k in keep]
        norms = [norms[k] for k in keep]
        if not cand_idx:
            continue
        if use_batch:
            exempts, values, keys = _scan_batch2(raw_lines, norms)
            for j, idx in enumerate(cand_idx):
                if exempts[j] or values[j]:
                    continue
                key = keys[j]
                if len(key) >= 20:
                    groups.setdefault(key, []).append(idx)
        else:
            for j, idx in enumerate(cand_idx):
                if is_exempt(raw_lines[j]):
                    continue
                key = _template_key(raw_lines[j])
                if key:
                    groups.setdefault(key, []).append(idx)
    big = {k: v for k, v in groups.items() if len(v) >= 3}
    if not big:
        return flagged, 0, 0
    first_of = {}
    for key, members in big.items():
        first_of[members[0]] = (key, len(members))
    in_big = set()
    for members in big.values():
        in_big.update(members[1:])
    out: list[tuple[str, bool]] = []
    hidden = 0
    for idx, (line, important) in enumerate(flagged):
        if idx in in_big:
            hidden += 1
            continue
        out.append((line, important))
        if idx in first_of:
            _, count = first_of[idx]
            out.append((f"[template ×{count - 1}]", False))
    return out, hidden, len(big)


# _fault_sig delegates to the Rust batch port (t12); the Python
# _SESSION_ID_RE pattern was deleted with the other prefix regexes.
@lru_cache(maxsize=8192)
def _fault_sig(line: str) -> str:
    """Fault-line identity, ignoring only timestamps and session ids.

    Digits stay in: stripping them merged `attempt 2/3` with `attempt 3/3`.
    """
    return _fault_sig_batch([line])[0]


def _fold_fault_sigs(
    flagged: list[tuple[str, bool]],
    deadline: Any | None = None,
    min_group: int = 3,
) -> tuple[list[tuple[str, bool]], int]:
    """Fold fault lines that repeat with only timestamp/session id changed.

    `_fold_templates` skips important lines, so a looped traceback kept every
    copy. First and last stay inline, the middle becomes `[template xN]`.
    """
    groups: dict[str, list[int]] = {}
    # One Rust batch for the whole payload (t12) instead of a per-line
    # _fault_sig call; the important/blank gates stay in Python exactly as
    # before, and deadline is still probed every 512 lines.
    cand_idx: list[int] = []
    cand_lines: list[str] = []
    for idx, (line, important) in enumerate(flagged):
        if deadline is not None and (idx & 511) == 0:
            deadline.check()
        if not important or not line.strip():
            continue
        cand_idx.append(idx)
        cand_lines.append(line)
    if cand_lines:
        for idx, key in zip(cand_idx, _fault_sig_batch(cand_lines)):
            if key:
                groups.setdefault(key, []).append(idx)
    big = {k: v for k, v in groups.items() if len(v) >= min_group}
    if not big:
        return flagged, 0
    hide: set[int] = set()
    marker_at: dict[int, int] = {}
    for members in big.values():
        hide.update(members[1:-1])
        marker_at[members[-1]] = len(members) - 2
    out: list[tuple[str, bool]] = []
    hidden = 0
    for idx, item in enumerate(flagged):
        if idx in hide:
            hidden += 1
            continue
        out.append(item)
        if idx in marker_at:
            out.append((f"[template ×{marker_at[idx]}]", False))
    return out, hidden


def detect_kind(text: str) -> str:
    """Cheap content-type router inspecting head and tail for late failure summaries."""
    sample = text[:4000] if len(text) <= 8000 else (text[:4000] + "\n" + text[-4000:])
    if "diff --git" in sample or re.search(r"^@@ -\d+", sample, re.M):
        return "diff"
    if re.search(r"(?m)^(FAIL|ERROR|ok|PASSED|FAILED|Traceback|  File |panic:|thread '.*' panicked)", sample):
        return "log"
    if re.search(r"(?m)^(?:[A-Za-z]:[/\\])?(?!\d{1,2}:\d{2}:\d{2})[^:\n]{1,120}:\d+:", text[:4000]):
        return "search"
    try:
        stripped = text.strip()
        if len(stripped) >= 2 and (
            (stripped[0] == "{" and stripped[-1] == "}") or
            (stripped[0] == "[" and stripped[-1] == "]")
        ):
            if len(stripped) <= 65536:
                fast_json_loads(stripped)
            return "json"
    except Exception:
        pass
    return "text"


def _classify(lines: list[str]) -> list[tuple[str, bool]]:
    """Single pass importance flags: classify once, reuse across stages.

    Batch path unless a test patches trimtok.core.is_important; then honour the
    patched callable per line (identity check against the signals import),
    exactly like _fold_templates / _fold_repeats. is_important is
    ``line.startswith(KEEP_PREFIX) or is_fault_line(line)``, so the fence is
    re-applied here and every fault verdict comes from one FFI crossing
    instead of one lru_cache lookup per line.
    """
    if is_important is not _signals_is_important:
        return [(line, is_important(line)) for line in lines]
    faults = _fault_batch(lines)
    return [(line, line.startswith(_KEEP_PREFIX) or fault)
            for line, fault in zip(lines, faults)]


def _fold_repeats(
    flagged: list[tuple[str, bool]],
    deadline: Any | None = None,
) -> tuple[list[tuple[str, bool]], int]:
    """Fold adjacent normalized-duplicate runs. Returns ((line, important), hidden)."""
    n = len(flagged)
    # Batch path unless a test patches trimtok.core.is_exempt; then honour the
    # patched callable per line (identity check against the signals import),
    # exactly like _fold_templates. The Rust batch precomputes normalized
    # lines in one FFI crossing; fuzzy verdicts are precomputed ONLY for
    # adjacent pairs (k, k+1) plus, per run-scan window, for the anchor
    # pairs the scan actually reaches — never all-pairs (1.28M pairs on a
    # 2000-line corpus = 31s). The run-scan loop stays in Python because
    # its break conditions (important/exempt/short-norm gates) are
    # order-dependent against that very precomputation.
    use_batch = is_exempt is _signals_is_exempt
    _norms_all: list[str] | None = None
    if use_batch and n:
        if deadline is not None:
            deadline.check()
        _norms_all = _normalize_batch([ln for ln, _ in flagged])
    out: list[tuple[str, bool]] = []
    hidden = 0
    i = 0
    _exempt_cache: dict[str, bool] = {}
    while i < n:
        if deadline is not None and (i & 511) == 0:
            deadline.check()
        line, important = flagged[i]
        if important:
            out.append((line, important))
            i += 1
            continue
        ex = _exempt_cache.get(line)
        if ex is None:
            ex = is_exempt(line)
            _exempt_cache[line] = ex
        if ex:
            out.append((line, important))
            i += 1
            continue
        norm = _norms_all[i] if _norms_all is not None else _normalize_line(line)
        j = i + 1
        # Fuzzy template match (>=0.85) on short lines only: O(n^2) guard.
        _short_norm = len(norm) < 200
        _do_fuzzy = _FUZZY_AVAILABLE and _short_norm
        while j < n and not flagged[j][1]:
            if deadline is not None and (j & 511) == 0:
                deadline.check()
            _other = flagged[j][0]
            _oex = _exempt_cache.get(_other)
            if _oex is None:
                _oex = is_exempt(_other)
                _exempt_cache[_other] = _oex
            if _oex:
                break
            other_norm = (
                _norms_all[j] if _norms_all is not None else _normalize_line(_other)
            )
            if other_norm == norm:
                j += 1
                continue
            if not _short_norm or len(other_norm) >= 200:
                break
            if _do_fuzzy:
                if _norms_all is not None:
                    # One Rust verdict for this anchor pair (i, j). Send
                    # only the two strings: passing the whole 2000-line
                    # list per call costs 0.44ms (surrogate scan + FFI
                    # copy) and multiplied by ~2000 calls is the measured
                    # 880ms regression; two strings cost 0.01ms.
                    sim = _fuzzy_batch([norm, other_norm], [(0, 1)])[0]
                else:
                    sim = _Levenshtein.normalized_similarity(norm, other_norm)
            else:
                import difflib
                sim = difflib.SequenceMatcher(None, norm, other_norm).ratio()
            if sim < 0.85:
                break
            j += 1
        run = j - i
        if run >= 3:
            out.append((flagged[i][0], False))
            out.append((f"[repeated {run - 1}x]", False))
            hidden += run - 1
        else:
            out.extend((flagged[k][0], False) for k in range(i, j))
        i = j
    return out, hidden


def _blob_stub(output: str) -> tuple[str, str] | None:
    """Pointer stub for one giant line (base64/JSON blob), else None.

    A 50KB single-line payload has nothing to fold and no lines to head/tail
    sample, so the old paths shipped it raw. The stub keeps the first and last
    slice for shape plus a #ref that restores the whole thing.
    """
    lines = output.splitlines() or [output]
    if len(lines) > 4 or max(len(ln) for ln in lines) < 2000:
        return None
    try:
        ref = _ccr_put(output)
    except Exception:
        return None
    if not ref:
        return None
    stub = (
        f"{output[:300].rstrip()}\n"
        f"[tt:pointer_large {ref} {len(output):,} chars on {len(lines)} line(s) "
        f"-> trimtok_retrieve {ref}]\n"
        f"{output[-300:].lstrip()}"
    )
    return stub, ref


def _window(
    flagged: list[tuple[str, bool]],
    budget: int,
) -> tuple[list[str], int]:
    """Balanced HEAD/TAIL window with forced error lines. Returns (lines, dropped)."""
    lines = [ln for ln, _ in flagged]
    n = len(lines)
    if n <= budget:
        return lines, 0
    forced_set = {i for i, (_, imp) in enumerate(flagged) if imp}

    # Summaries and failure stats live at the tail.
    head_count = max(_HEAD_KEEP, min(budget // 4, 30))
    tail_count = max(_TAIL_KEEP, min(budget // 3, 40))

    head_indices = set(range(min(head_count, n)))
    tail_indices = set(range(max(0, n - tail_count), n))

    keep_set = forced_set | head_indices | tail_indices
    if len(keep_set) > budget:
        essential = forced_set | {0, max(0, n - 1)}
        if len(essential) <= budget:
            keep_set = set(essential)
            rem = budget - len(keep_set)
            if rem > 0:
                # Prioritize tail (summaries/exit stats) then head within exact budget
                tail_fill = sorted(tail_indices - keep_set, reverse=True)[:rem]
                keep_set.update(tail_fill)
                rem = budget - len(keep_set)
            if rem > 0:
                head_fill = sorted(head_indices - keep_set)[:rem]
                keep_set.update(head_fill)
        else:
            # Fault-dense: sample faults evenly and always keep the tail.
            faults = sorted(forced_set)
            tail_n = min(max(_TAIL_KEEP, budget // 4), len(faults))
            head_n = max(1, budget - tail_n)
            step = max(1, len(faults) // head_n)
            keep_set = set(faults[::step][:head_n]) | set(faults[-tail_n:]) | {0, max(0, n - 1)}
    else:
        rem = budget - len(keep_set)
        if rem > 0:
            for i in range(n):
                if i not in keep_set:
                    keep_set.add(i)
                    rem -= 1
                    if rem == 0:
                        break

    keep = sorted(keep_set)
    out: list[str] = []
    dropped = 0
    prev = -1
    for idx in keep:
        if idx > prev + 1:
            gap = idx - prev - 1
            out.append(f"[... {gap} lines omitted ...]")
            dropped += gap
        out.append(lines[idx])
        prev = idx
    return out, dropped


# Budgets by command verb
_CMD_BUDGETS: tuple[tuple[str, int], ...] = (
    ("diff", 200),
    ("log", 200),
    ("test", 200),
    ("pytest", 200),
    ("grep", 80),
    ("rg", 80),
    ("ls", 60),
    ("git log", 60),
    ("git status", 40),
)


def _budget_for(command: str, kind: str, default: int) -> int:
    cmd = (command or "").lower()
    tokens = re.split(r"[^a-z0-9]+", cmd)
    words = {t for t in tokens if t}
    for verb, budget in _CMD_BUDGETS:
        parts = verb.split()
        if len(parts) == 2 and parts[0] in words and parts[1] in words:
            return budget
    for verb, budget in _CMD_BUDGETS:
        if " " not in verb and verb in words:
            return budget
    if kind in ("diff", "log"):
        return 200
    return default


def _revert_reason(omitted_total: int) -> str:
    """Why a transform was thrown away: nothing folded, or the header ate the gain."""
    return "header_cost" if omitted_total else "no_fold"


def _command_lanes(command: str, output: str, exit_code: int, t0: float) -> tuple[str, dict] | None:
    """Package-manager / known-command shortcuts: a 1-line factsheet beats the log."""
    if not command or len(output) < 256 or exit_code != 0:
        return None
    filtered = try_command_filter(command, output)
    if filtered is None or len(filtered) >= len(output):
        return None
    _ref = _ccr_put(output)
    if not _ref:
        return None
    ref_clean = _ref.lstrip("#")
    final_filtered = f"{filtered} #{ref_clean}"
    if len(final_filtered) >= len(output):
        return None
    tb, ta = tok_pair(output, final_filtered)
    if ta >= tb:
        return None
    return final_filtered, {
        "gate": "ok", "kind": "cmd_filter", "digest": ref_clean,
        "before_chars": len(output), "after_chars": len(final_filtered),
        "saved_chars": len(output) - len(final_filtered),
        "est_tokens_before": tb, "est_tokens_after": ta,
        "hidden_lines": output.count("\n"), "dropped_lines": 0,
        "ms": (time.perf_counter() - t0) * 1000,
    }


def _tier0_small(output: str, deadline: Any | None, t0: float) -> tuple[str, dict]:
    """512..min_chars: ship the cleaned text with no header (tier 0)."""
    if len(output) >= 512 and not has_marker_head(output):
        try:
            kind_small = detect_kind(output)
            clean = strip_ansi(output)
            if kind_small != "diff":
                # Diff context lines carry a leading space; hygiene would strip it.
                try:
                    from .dedup import hygiene
                except (ImportError, ValueError):
                    from trimtok.dedup import hygiene
                clean, _ = hygiene(clean.rstrip())
            folded_small, hidden_small = _fold_repeats(_classify(clean.split("\n")), deadline)
            if hidden_small >= 3:
                # Repeated lines: fold them and mark the omission.
                digest_s = hashlib.sha256(output.encode("utf-8", "replace")).hexdigest()[:12]
                body_s = "\n".join(ln for ln, _ in folded_small)
                head_s = adaptive_terminal_head(
                    kind_small, hidden_small, digest_s, len(output),
                    len(output) - len(body_s), LEGEND, force_tier=1)
                cand_s = "\n".join(head_s + [body_s]) if head_s else body_s
                tb, ta = tok_pair(output, cand_s)
                if len(cand_s) + 40 <= len(output) and ta < tb:
                    return cand_s, {
                        "gate": "ok", "kind": kind_small, "digest": digest_s,
                        "before_chars": len(output), "after_chars": len(cand_s),
                        "saved_chars": len(output) - len(cand_s),
                        "est_tokens_before": tb, "est_tokens_after": ta,
                        "hidden_lines": hidden_small, "dropped_lines": 0,
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
            if len(clean) < len(output):
                tb, ta = tok_pair(output, clean)
                if ta < tb:
                    return clean, {
                        "gate": "ok", "kind": kind_small, "lossless_tier0": True,
                        "before_chars": len(output), "after_chars": len(clean),
                        "saved_chars": len(output) - len(clean),
                        "est_tokens_before": tb, "est_tokens_after": ta,
                        "hidden_lines": 0, "dropped_lines": 0,
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
        except Exception:
            pass
    return output, {"gate": "passthrough_small", "reason": "below_min_chars", "ms": 0.0}


_WIDE_LINE_MIN = 500
_WIDE_LINE_HEAD = 220
_WIDE_LINE_TAIL = 100
_WIDE_LINE_MIN_OMIT = 160


def _fold_wide_lines(
    text: str,
    kind: str,
    digest: str,
    deadline: Any | None = None,
) -> tuple[str, int]:
    """Fold oversized single lines in 5+ line non-JSON/diff outputs while keeping head/tail + #ref."""
    if not digest or kind in ("diff", "json") or len(text) < 2048:
        return text, 0
    lines = text.split("\n")
    # Leave 1-4 line giant blobs (>=8KB) to the dedicated pointer_large tier.
    if len(lines) <= 4 and len(text) >= 8192:
        return text, 0
    folded_chars = 0
    out: list[str] = []
    for idx, ln in enumerate(lines):
        if deadline is not None and (idx & 255) == 0:
            deadline.check()
        if (
            len(ln) < _WIDE_LINE_MIN
            or ln.startswith(("[tt:", "[@#", _KEEP_PREFIX))
        ):
            out.append(ln)
            continue
        mid = ln[_WIDE_LINE_HEAD:-_WIDE_LINE_TAIL]
        if len(mid) < _WIDE_LINE_MIN_OMIT:
            out.append(ln)
            continue
        # Never hide a fault signal that occurs inside the omitted middle slice.
        if is_important(ln) and is_important(mid):
            out.append(ln)
            continue
        stub = f"{ln[:_WIDE_LINE_HEAD]} [... {len(mid)} chars in #{digest} ...] {ln[-_WIDE_LINE_TAIL:]}"
        if len(stub) < len(ln):
            out.append(stub)
            folded_chars += len(ln) - len(stub)
        else:
            out.append(ln)
    if folded_chars <= 0:
        return text, 0
    return "\n".join(out), folded_chars


def _fold_pipeline(
    text: str, kind: str, budget: int, deadline: Any | None, digest: str = ""
) -> tuple[list[str], int, int, list[tuple[str, bool]], int]:
    """Prune, fold and window one payload. Returns (windowed, hidden, dropped, flagged, budget)."""
    if kind == "diff":
        text = prune_unified_diff(text, budget=0)
    text = prune_traceback(text)
    text, test_hidden = prune_test_runner(text)
    search_hidden = 0
    if kind == "search":
        grouped, s_saved = group_search_hits(text, owner=digest or None, deadline=deadline)
        if s_saved > 0:
            search_hidden = max(0, text.count("\n") - grouped.count("\n"))
            text = grouped
    text, _wide_saved = _fold_wide_lines(text, kind, digest, deadline)
    flagged_all = _classify(text.split("\n"))
    folded, hidden = _fold_repeats(flagged_all, deadline)
    folded, t_hidden, _t_groups = _fold_templates(folded, deadline)
    hidden += t_hidden + test_hidden + search_hidden
    if kind == "diff":
        # A dropped + or - line is a silently wrong patch: force all of them.
        folded = [(ln, True) if ln.startswith(("+", "-", "@")) else (ln, imp)
                  for ln, imp in folded]
        budget = max(budget, sum(1 for _, imp in folded if imp) + _HEAD_KEEP + _TAIL_KEEP)
    kept = [
        (ln, imp) for ln, imp in folded
        if imp
        or (kind == "diff" and (ln.startswith(("+", "-", "@", "diff ", "index ", "---", "+++")) or ln.startswith(" ")))
        or (not _PROGRESS_RE.match(ln) and not _NOISE_LINE_RE.match(ln))
    ]
    hidden += len(folded) - len(kept)
    windowed, dropped = _window(kept, budget)
    # Fold after the window: before it, markers ate budget slots (49K -> 58K).
    windowed_f, f_hidden = _fold_fault_sigs(
        [(ln, is_important(ln)) for ln in windowed], deadline)
    if f_hidden:
        windowed = [ln for ln, _ in windowed_f]
        hidden += f_hidden
    return windowed, hidden, dropped, flagged_all, budget


def compress_terminal(
    command: str,
    output: str,
    *,
    min_chars: int = 2048,
    max_lines: int = 120,
    now: float | None = None,
    session_id: str = "",
    deadline: Any | None = None,
    pressure: float = 0.0,
    exit_code: int = 0,
    level: str = "",
    policy_enabled: bool = True,
) -> tuple[str, dict]:
    """Compress one terminal output. Returns (new_output, stats).

    stats keys: kind, before_chars, after_chars, saved_chars, hidden_lines,
    dropped_lines, gate (ok|passthrough_small|passthrough_sentinel|
    passthrough_single|reverted_quality|reverted_gate), ms.
    Never raises.
    """
    t0 = time.perf_counter()
    try:
        if not isinstance(output, str):
            return output, {"gate": "passthrough_non_str", "ms": 0.0}

        # Dead-Range incompressibility cache: skip heavy transforms on repeated reverts.
        # The lookup is deferred until after the delta lane: an identical repeat is
        # exactly what a delta describes best, yet a cached revert used to ship the
        # whole payload again instead of a two-line "nothing changed".
        # Secrets stay verbatim; the budget follows context pressure.
        if policy_enabled:
            try:
                from .policy import budget_for as _budget_for_level, classify as _classify_policy
                _pol = _classify_policy(output, tool="", path="", pressure=pressure,
                                        toon_ok=True, allow_secret_scan=True)
                if not _pol.compress:
                    return output, {"gate": "passthrough_policy", "reason": _pol.reason,
                                    "policy": _pol.reason, "ms": 0.0}
                _lvl = level or _pol.level
                if _lvl != "normal":
                    max_lines = _budget_for_level(_lvl, max_lines)
                    level = _lvl
            except Exception:
                pass
        if deadline is not None and len(output) > 100_000:
            # Scale only an unexpired deadline (never resurrect an already-expired guard).
            _remain = max(0.0, (getattr(deadline, "deadline", 0.0) - time.monotonic()) * 1000.0)
            _base = getattr(deadline, "budget_ms", 200.0)
            _scaled = _base + (len(output) - 100_000) / 1200.0
            if _remain > 0.0 and _scaled > _remain:
                deadline = Deadline(min(_base * 3.0, max(_scaled, _remain)))
        if session_id and command:
            # A command that rewrites files invalidates that path's cached body.
            try:
                from .dedup import invalidate_shell_mutations
            except (ImportError, ValueError):
                from trimtok.dedup import invalidate_shell_mutations
            try:
                invalidate_shell_mutations(command, session_id)
            except Exception:
                pass
        _lane = _command_lanes(command, output, exit_code, t0)
        if _lane is not None:
            return _lane
        if len(output) < min_chars:
            return _tier0_small(output, deadline, t0)
        if has_marker_head(output):
            return output, {"gate": "passthrough_sentinel", "reason": "sentinel", "ms": 0.0}
        if deadline is not None:
            deadline.check()
        kind = detect_kind(output)
        budget = _budget_for(command, kind, max_lines)
        text = strip_ansi(output)

        fast_hash = hashlib.sha256(output.encode("utf-8", "replace")).hexdigest()[:16]
        digest = fast_hash[:12]
        cache_key = f"{fast_hash}:{budget}:{exit_code}:{level}"
        pending_dead = _get_dead_range(cache_key)

        if pending_dead is not None:
            pending_dead["ms"] = (time.perf_counter() - t0) * 1000
            pending_dead["cached_dead_range"] = True
            return output, pending_dead
        windowed, hidden, dropped, flagged_all, budget = _fold_pipeline(
            text, kind, budget, deadline, digest=digest)
        if kind in ("text", "log") and hidden + dropped == 0:
            # Nothing foldable as one blob: try per-section head/tail for the
            # `echo "=== a ===" && ...` idiom (47 no_fold reverts in 4 days).
            try:
                from .pruners import fold_sections
            except (ImportError, ValueError):
                from trimtok.pruners import fold_sections  # type: ignore
            sectioned = fold_sections(text)
            if sectioned is not None:
                windowed, hidden, dropped = sectioned
                flagged_all = _classify(text.split("\n"))
                budget = len(windowed)
        try:
            _ccr_put(output)
        except Exception:
            pass
        # Announce faults the window dropped: multiset count, not substring search.
        fault_counts: dict[str, int] = {}
        for _ln, _imp in flagged_all:
            if _imp and _ln and not _ln.startswith(_KEEP_PREFIX):
                fault_counts[_ln] = fault_counts.get(_ln, 0) + 1
        for _ln in windowed:
            if fault_counts.get(_ln):
                fault_counts[_ln] -= 1
        n_missing_faults = sum(fault_counts.values())

        # Critical-line recovery backstop: re-append omitted fault lines up to cap
        recovered_lines: list[str] = []
        if n_missing_faults > 0:
            rec_cap = 20
            missing_lines: list[str] = []
            for _ln, _cnt in fault_counts.items():
                if _cnt > 0:
                    missing_lines.extend([_ln] * _cnt)
            recovered_lines = missing_lines[:rec_cap]

        unrecovered_faults = n_missing_faults - len(recovered_lines)
        omitted_total = max(0, hidden + dropped - len(recovered_lines))
        gross_saved = len(output) - sum(len(x) + 1 for x in windowed)
        # Gate on one tok_pair scale per candidate: the <90% shortcut keeps the
        # common fold off the BPE pass, and the near-equal case still pays exact.
        tokens_before = None
        tokens_after = None
        head = adaptive_terminal_head(kind, omitted_total, digest, len(output), gross_saved, LEGEND,
                                      errors_hidden=unrecovered_faults)

        if recovered_lines:
            cand_body = list(windowed)
            rec_note = f"[tt: {len(recovered_lines)} flagged line(s) recovered]"
            if unrecovered_faults > 0:
                rec_note += f" ({unrecovered_faults} more in #{digest})"
            cand_body.append(rec_note)
            cand_body.extend(recovered_lines)
            cand_output = "\n".join(head + cand_body) if head else "\n".join(cand_body)
            if len(cand_output) >= len(output):
                tokens_before, cand_tok = len(output) // 4, len(output) // 4
            else:
                tokens_before, cand_tok = tok_pair(output, cand_output)
            if len(cand_output) < len(output) and cand_tok < tokens_before:
                body_lines = cand_body
                new_output = cand_output
                tokens_after = cand_tok
            else:
                recovered_lines = []
                unrecovered_faults = n_missing_faults
                omitted_total = hidden + dropped
                head = adaptive_terminal_head(kind, omitted_total, digest, len(output), gross_saved, LEGEND,
                                              errors_hidden=unrecovered_faults)
                body_lines = list(windowed)
                new_output = "\n".join(head + body_lines) if head else "\n".join(body_lines)
                # Char prefilter: a non-shorter candidate cannot win the token
                # gate either -- skip the near-equal tok_pair pass.
                if len(new_output) < len(output):
                    tokens_before, tokens_after = tok_pair(output, new_output)
                else:
                    tokens_before, tokens_after = len(output) // 4, len(new_output) // 4
        else:
            body_lines = list(windowed)
            new_output = "\n".join(head + body_lines) if head else "\n".join(body_lines)
            if len(new_output) < len(output):
                tokens_before, tokens_after = tok_pair(output, new_output)
            else:
                tokens_before, tokens_after = len(output) // 4, len(new_output) // 4
        if len(new_output) >= len(output) or tokens_after >= tokens_before:
            # Rescue: nano header, then lossless strip, before giving up.
            if omitted_total > 0:
                nano = adaptive_terminal_head(
                    kind, omitted_total, digest, len(output), gross_saved, LEGEND, force_tier=1,
                    errors_hidden=n_missing_faults)
                nano_out = "\n".join(nano + windowed) if nano else "\n".join(windowed)
                if len(nano_out) < len(output):
                    _ntb, nano_tok = tok_pair(output, nano_out)
                    if nano_tok < _ntb:
                        new_output, tokens_after = nano_out, nano_tok
                        tokens_before = _ntb
            if len(new_output) >= len(output) or tokens_after >= tokens_before:
                clean_only = strip_ansi(output).rstrip()
                if len(clean_only) < len(output):
                    _ctb, clean_tok = tok_pair(output, clean_only)
                else:
                    _ctb, clean_tok = len(output) // 4, len(output) // 4
                if len(clean_only) + 12 <= len(output) and clean_tok < _ctb:
                    return clean_only, {
                        "gate": "ok", "kind": kind, "lossless_tier0": True,
                        "before_chars": len(output), "after_chars": len(clean_only),
                        "saved_chars": len(output) - len(clean_only),
                        "est_tokens_before": _ctb, "est_tokens_after": clean_tok,
                        "hidden_lines": 0, "dropped_lines": 0,
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
                # Nothing foldable: a giant single-line blob still ships as a
                # pointer instead of raw (the #ref restores all of it).
                if len(output) >= 8192:
                    stubbed = _blob_stub(output)
                    if stubbed:
                        stub, ref = stubbed
                        if len(stub) < len(output):
                            _stb, stub_tok = tok_pair(output, stub)
                        else:
                            _stb, stub_tok = len(output) // 4, len(output) // 4
                        if len(stub) + 40 <= len(output) and stub_tok < _stb:
                            return stub, {
                                "gate": "ok", "kind": "pointer_large", "digest": ref,
                                "reason": "blob_pointer",
                                "before_chars": len(output), "after_chars": len(stub),
                                "saved_chars": len(output) - len(stub),
                                "est_tokens_before": _stb, "est_tokens_after": stub_tok,
                                "hidden_lines": 0, "dropped_lines": 0,
                                "ms": (time.perf_counter() - t0) * 1000,
                            }
                # Nothing won: record why, and the digest so the payload can
                # be replayed from CCR instead of only counted.
                rev_st = {
                    "gate": "reverted_gate", "kind": kind,
                    "reason": _revert_reason(omitted_total),
                    "digest": digest,
                    "omitted_lines": omitted_total, "gross_saved": gross_saved,
                    "before_chars": len(output), "after_chars": len(output),
                    "saved_chars": 0, "ms": (time.perf_counter() - t0) * 1000,
                }
                if cache_key:
                    _record_dead_range(cache_key, rev_st)
                return output, rev_st
        if unrecovered_faults:
            # Partial output keeps the saving; the #ref restores the rest.
            if not new_output:
                rev_st = {
                    "gate": "reverted_quality", "kind": kind, "digest": digest,
                    "before_chars": len(output), "after_chars": len(output),
                    "saved_chars": 0, "missing_errors": unrecovered_faults,
                    "ms": (time.perf_counter() - t0) * 1000,
                }
                if cache_key:
                    _record_dead_range(cache_key, rev_st)
                return output, rev_st
            return new_output, {
                "gate": "ok", "kind": kind, "digest": digest,
                "before_chars": len(output), "after_chars": len(new_output),
                "saved_chars": len(output) - len(new_output),
                "est_tokens_before": tokens_before,
                "est_tokens_after": tokens_after,
                "hidden_lines": hidden, "dropped_lines": dropped,
                "partial": True, "omitted_errors": unrecovered_faults,
                "recovered_errors": len(recovered_lines),
                "ms": (time.perf_counter() - t0) * 1000,
            }
        saved_chars = len(output) - len(new_output)
        if (
            saved_chars >= 0.80 * len(output)
            and kind not in ("log", "repeat")
            and len(output) < 50_000
        ):
            # Below 50KB only: above it the revert never fires.
            anchor_score = score_anchor_preservation(output, new_output)
            if anchor_score < 0.70:
                rev_st = {
                    "gate": "reverted_gate", "kind": kind, "reason": "low_anchor_preservation",
                    "digest": digest,
                    "before_chars": len(output), "after_chars": len(output),
                    "saved_chars": 0, "anchor_score": anchor_score, "ms": (time.perf_counter() - t0) * 1000,
                }
                if cache_key:
                    _record_dead_range(cache_key, rev_st)
                return output, rev_st
        ret_st = {
            "gate": "ok", "kind": kind, "digest": digest,
            "before_chars": len(output), "after_chars": len(new_output),
            "saved_chars": saved_chars,
            "est_tokens_before": tokens_before,
            "est_tokens_after": tokens_after,
            "hidden_lines": hidden, "dropped_lines": dropped,
            "ms": (time.perf_counter() - t0) * 1000,
        }
        if recovered_lines:
            ret_st["recovered_errors"] = len(recovered_lines)
        return new_output, ret_st
    except TimeoutError:
        # Budget died mid-fold: stash in CCR, ship head+tail.
        try:
            if len(output) >= 20_000:
                _ref = _ccr_put(output)
                lines = output.splitlines()
                n_total = len(lines)
                if _ref and n_total > 80:
                    kept_head = lines[:30]
                    kept_tail = lines[-30:]
                    omitted = n_total - 60
                    ref_clean = _ref.lstrip("#")
                    ref_tag = f" #{ref_clean}"
                    try:
                        _kept = {ln.strip() for ln in kept_head + kept_tail}
                        _hidden_f = sum(
                            1 for ln in lines
                            if is_important(ln) and ln.strip() and ln.strip() not in _kept
                        )
                    except Exception:
                        _hidden_f = 0
                    _tail_tag = f" [tt: errors_hidden={_hidden_f} under deadline -> trimtok_retrieve]" if _hidden_f else ""
                    stub = (
                        "\n".join(kept_head)
                        + f"\n[tt:timeout_bounded{ref_tag} ({omitted} lines omitted under deadline){_tail_tag} -> trimtok_retrieve]\n"
                        + "\n".join(kept_tail)
                    )
                    return stub, {
                        "gate": "ok", "kind": "timeout_bounded", "digest": ref_clean,
                        "degraded": "deadline", "before_chars": len(output),
                        "after_chars": len(stub), "saved_chars": len(output) - len(stub),
                        "hidden_lines": omitted, "dropped_lines": 0,
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
            clean = strip_ansi(output).rstrip()
            if len(clean) + 12 <= len(output):
                return clean, {
                    "gate": "ok", "kind": detect_kind(output), "lossless_tier0": True,
                    "degraded": "deadline",
                    "before_chars": len(output), "after_chars": len(clean),
                    "saved_chars": len(output) - len(clean),
                    "est_tokens_before": 0, "est_tokens_after": 0,
                    "ms": (time.perf_counter() - t0) * 1000,
                }
        except Exception:
            pass
        return output, {"gate": "passthrough_timeout", "reason": "deadline", "ms": (time.perf_counter() - t0) * 1000}
    except Exception as _e:
        return output, {"gate": "passthrough_exception", "reason": f"{type(_e).__name__}: {_e}"[:200],
                        "ms": (time.perf_counter() - t0) * 1000}


# UTF-8 safety net: one exit point, so no fold path can leak a surrogate.
try:
    from .signals import utf8_safe_returns as _utf8_safe_returns
except ImportError:
    from signals import utf8_safe_returns as _utf8_safe_returns

compress_terminal = _utf8_safe_returns(compress_terminal)
