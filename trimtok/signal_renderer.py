"""Accuracy-first signal rendering helpers for trimtok v6 Lean.

Provides deterministic root-cause traceback clustering, fault-context window
expansion (-2/+5 + assertion diffs), and valid-JSON noise-key pruning with
zero external dependencies.
"""

from __future__ import annotations

import json
import re
from typing import Any

# Python / pytest patterns
_PYTEST_HEADER_RE = re.compile(r"^_{4,}\s+(.+?)\s+_{4,}\s*$")
_PY_TB_START_RE = re.compile(r"^Traceback \(most recent call last\):\s*$")
_PY_FRAME_RE = re.compile(r'^\s*File "([^"]+)", line (\d+), in\s+(.+)$')
_PY_EXC_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit|Interrupt|Warning|Failure)?)(?::.*)?$")
_PY_ASSERT_EXC_RE = re.compile(r"^E\s+([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Failure)?)(?::.*)?$")
_PYTEST_SHORT_LOC_RE = re.compile(r"^([^\s:]+):(\d+):\s*(?:in\s+\S+:?\s*)?(.*)$")

# Rust patterns
_RUST_PANIC_RE = re.compile(
    r"^thread '([^']+)' panicked at\s+(?:'[^']*',\s+)?([^\s:]+):(\d+)(?::\d+)?"
)
_RUST_PANIC_AT_NEXT_RE = re.compile(r"^thread '([^']+)' panicked at\b")
_RUST_LOC_ARROW_RE = re.compile(r"^\s*-->\s*([^\s:]+):(\d+)(?::\d+)?\s*$")
_RUST_ERR_CODE_RE = re.compile(r"^error\[(E\d{4})\]:\s*(.*)$")

# Internal / library frame markers (deprioritized when user frames exist)
_INTERNAL_FRAME_MARKERS = (
    "/site-packages/",
    "/dist-packages/",
    "\\site-packages\\",
    "\\dist-packages\\",
    "/_pytest/",
    "\\_pytest\\",
    "/pluggy/",
    "\\pluggy\\",
    "/unittest/",
    "\\unittest\\",
    "/asyncio/",
    "\\asyncio\\",
    "<frozen ",
)
_STDLIB_PREFIXES = (
    "/usr/lib/python",
    "/usr/local/lib/python",
    "/opt/homebrew/lib/python",
    "/Library/Frameworks/Python.framework",
)

# Assertion / diff prefixes for fault-context expansion
_DIFF_PREFIXES = (
    "E   ",
    "- ",
    "+ ",
    "AssertionError",
    "Expected:",
    "Actual:",
    "left:",
    "right:",
    "diff:",
)

# JSON pruning rules
_NOISE_EXACT_KEYS = frozenset({"served_by", "rescued_from", "backend_error", "fbclid", "gclid"})
_EMPTY_NOISE_EXACT_KEYS = frozenset({"related_skills", "usage_hint"})


def _is_internal_frame(file_path: str) -> bool:
    if any(marker in file_path for marker in _INTERNAL_FRAME_MARKERS):
        return True
    if any(file_path.startswith(prefix) for prefix in _STDLIB_PREFIXES):
        return True
    return False


def _short_file(file_path: str) -> str:
    norm = file_path.replace("\\", "/")
    parts = norm.split("/")
    if len(parts) >= 2:
        return "/".join(parts[-2:])
    return norm


def _parse_python_signature(block_lines: list[str]) -> tuple[str, str, str] | None:
    """Return `(exc_class, file, line)` for a Python/pytest traceback block."""
    user_frames: list[tuple[str, str]] = []
    all_frames: list[tuple[str, str]] = []
    exc_class = ""

    for line in block_lines:
        frame_m = _PY_FRAME_RE.match(line)
        if frame_m:
            fpath, lineno = frame_m.group(1), frame_m.group(2)
            all_frames.append((fpath, lineno))
            if not _is_internal_frame(fpath):
                user_frames.append((fpath, lineno))
            continue

        e_m = _PY_ASSERT_EXC_RE.match(line)
        if e_m and not exc_class:
            exc_class = e_m.group(1)
            continue

        if line.startswith("E   "):
            if not exc_class:
                exc_class = "AssertionError"
            continue

        stripped = line.strip()
        if stripped and not stripped.startswith(("File ", "Traceback ", "_")):
            loc_m = _PYTEST_SHORT_LOC_RE.match(stripped)
            if loc_m and ("/" in loc_m.group(1) or loc_m.group(1).endswith(".py")):
                fpath, lineno, tail = loc_m.group(1), loc_m.group(2), loc_m.group(3)
                all_frames.append((fpath, lineno))
                if not _is_internal_frame(fpath):
                    user_frames.append((fpath, lineno))
                if tail and ":" in tail:
                    cand = tail.split(":", 1)[0].strip()
                    if _PY_EXC_RE.match(cand):
                        exc_class = cand
                continue

    if not exc_class:
        for line in reversed(block_lines):
            stripped = line.strip()
            if not stripped or stripped.startswith(("=", "_")):
                continue
            m = _PY_EXC_RE.match(stripped)
            if m and ("Error" in m.group(1) or "Exception" in m.group(1) or ":" in stripped):
                exc_class = m.group(1)
                break

    frames = user_frames or all_frames
    if not frames or not exc_class:
        return None
    inner_file, inner_line = frames[-1]
    return (exc_class, _short_file(inner_file), inner_line)


def _parse_rust_signature(block_lines: list[str]) -> tuple[str, str, str] | None:
    """Return `(exc_class, file, line)` for a Rust panic or error[E...] block."""
    exc_class = ""
    fpath = ""
    lineno = ""

    for line in block_lines:
        panic_m = _RUST_PANIC_RE.match(line)
        if panic_m:
            exc_class = "panic"
            fpath, lineno = panic_m.group(2), panic_m.group(3)
            break
        err_m = _RUST_ERR_CODE_RE.match(line)
        if err_m:
            exc_class = err_m.group(1)
            continue
        arrow_m = _RUST_LOC_ARROW_RE.match(line)
        if arrow_m and not fpath:
            fpath, lineno = arrow_m.group(1), arrow_m.group(2)

    if not exc_class and any(_RUST_PANIC_AT_NEXT_RE.match(ln) for ln in block_lines):
        exc_class = "panic"

    if exc_class and fpath:
        return (exc_class, _short_file(fpath), lineno or "0")
    return None


def _extract_blocks(lines: list[str]) -> list[tuple[int, int, str, tuple[str, str, str]]]:
    """Identify failure blocks as `(start_idx, end_idx_excl, test_label, sig)`."""
    blocks: list[tuple[int, int, str, tuple[str, str, str]]] = []
    n = len(lines)
    i = 0

    while i < n:
        line = lines[i]

        pytest_m = _PYTEST_HEADER_RE.match(line)
        if pytest_m:
            test_name = pytest_m.group(1).strip()
            end = i + 1
            while end < n:
                if _PYTEST_HEADER_RE.match(lines[end]):
                    break
                if re.match(r"^={4,}\s+.*={4,}\s*$", lines[end]):
                    break
                end += 1
            sig = _parse_python_signature(lines[i:end])
            if sig is not None:
                blocks.append((i, end, test_name, sig))
                i = end
                continue

        if _PY_TB_START_RE.match(line):
            end = i + 1
            saw_exc = False
            while end < n:
                cur = lines[end]
                if _PY_TB_START_RE.match(cur) or _PYTEST_HEADER_RE.match(cur):
                    break
                if re.match(r"^={4,}\s+.*={4,}\s*$", cur):
                    break
                if saw_exc and not cur.strip():
                    break
                if cur.startswith(("  ", "\t", "E   ", "- ", "+ ")):
                    end += 1
                    continue
                if cur.strip() and _PY_EXC_RE.match(cur.strip()):
                    end += 1
                    saw_exc = True
                    continue
                if not saw_exc and not cur.strip():
                    end += 1
                    continue
                break
            sig = _parse_python_signature(lines[i:end])
            if sig is not None:
                blocks.append((i, end, f"tb@{sig[1]}:{sig[2]}", sig))
                i = end
                continue

        rust_panic_m = _RUST_PANIC_AT_NEXT_RE.match(line)
        if rust_panic_m:
            test_name = rust_panic_m.group(1).strip()
            end = i + 1
            while end < n:
                cur = lines[end]
                if _RUST_PANIC_AT_NEXT_RE.match(cur) or _RUST_ERR_CODE_RE.match(cur):
                    break
                if re.match(r"^failures:\s*$", cur) or re.match(r"^test result:", cur):
                    break
                if not cur.strip() and end + 1 < n and _RUST_PANIC_AT_NEXT_RE.match(lines[end + 1]):
                    break
                end += 1
            sig = _parse_rust_signature(lines[i:end])
            if sig is not None:
                blocks.append((i, end, test_name, sig))
                i = end
                continue

        rust_err_m = _RUST_ERR_CODE_RE.match(line)
        if rust_err_m:
            code = rust_err_m.group(1)
            end = i + 1
            while end < n:
                cur = lines[end]
                if _RUST_ERR_CODE_RE.match(cur) or cur.startswith("error: could not compile"):
                    break
                if _RUST_PANIC_AT_NEXT_RE.match(cur):
                    break
                end += 1
            sig = _parse_rust_signature(lines[i:end])
            if sig is not None:
                blocks.append((i, end, code, sig))
                i = end
                continue

        i += 1

    return blocks


def _format_names_preview(names: list[str], limit: int = 5) -> str:
    shown = names[:limit]
    extra = len(names) - len(shown)
    preview = ", ".join(shown)
    if extra > 0:
        return f"{preview}, +{extra} more"
    return preview


def cluster_tracebacks(text: str) -> tuple[str, dict]:
    """Collapse duplicate-root Python/pytest and Rust failure tracebacks."""
    try:
        if not isinstance(text, str):
            text = str(text)
        before_chars = len(text)
        if not text:
            return text, {
                "clusters": 0,
                "collapsed_failures": 0,
                "before_chars": 0,
                "after_chars": 0,
            }

        lines = text.splitlines(keepends=True)
        raw_lines = [ln.rstrip("\r\n") for ln in lines]
        blocks = _extract_blocks(raw_lines)
        if len(blocks) < 2:
            return text, {
                "clusters": 0,
                "collapsed_failures": 0,
                "before_chars": before_chars,
                "after_chars": before_chars,
            }

        groups: dict[tuple[str, str, str], list[int]] = {}
        for idx, (_s, _e, _name, sig) in enumerate(blocks):
            groups.setdefault(sig, []).append(idx)

        collapse_indices: set[int] = set()
        summary_after_block: dict[int, str] = {}
        clusters = 0
        collapsed_failures = 0

        for sig, member_indices in groups.items():
            if len(member_indices) < 2:
                continue
            clusters += 1
            first_idx = member_indices[0]
            dup_indices = member_indices[1:]
            collapse_indices.update(dup_indices)
            collapsed_failures += len(dup_indices)

            exc_class, short_file, lineno = sig
            dup_names = [blocks[j][2] for j in dup_indices]
            preview = _format_names_preview(dup_names)
            summary_after_block[first_idx] = (
                f"[tt:root_cluster +{len(dup_indices)} similar failures sharing root "
                f"{short_file}:{lineno} ({exc_class}): {preview}]\n"
            )

        if clusters == 0:
            return text, {
                "clusters": 0,
                "collapsed_failures": 0,
                "before_chars": before_chars,
                "after_chars": before_chars,
            }

        out_parts: list[str] = []
        cursor = 0
        for idx, (start, end, _name, _sig) in enumerate(blocks):
            if start > cursor:
                out_parts.extend(lines[cursor:start])
            if idx not in collapse_indices:
                out_parts.extend(lines[start:end])
                if idx in summary_after_block:
                    out_parts.append(summary_after_block[idx])
            cursor = end

        if cursor < len(lines):
            out_parts.extend(lines[cursor:])

        rendered = "".join(out_parts)
        return rendered, {
            "clusters": clusters,
            "collapsed_failures": collapsed_failures,
            "before_chars": before_chars,
            "after_chars": len(rendered),
        }
    except Exception:
        safe_text = text if isinstance(text, str) else ""
        return safe_text, {
            "clusters": 0,
            "collapsed_failures": 0,
            "before_chars": len(safe_text),
            "after_chars": len(safe_text),
        }


def _is_diff_line(line: str) -> bool:
    stripped = line.lstrip()
    return any(stripped.startswith(prefix) or line.startswith(prefix) for prefix in _DIFF_PREFIXES)


def extract_fault_context(
    lines: list[str],
    fault_flags: list[bool],
    *,
    before: int = 2,
    after: int = 5,
) -> list[bool]:
    """Expand boolean fault flags with surrounding context and adjacent diff lines."""
    try:
        n = min(len(lines), len(fault_flags))
        if n == 0:
            return []

        before_n = max(0, int(before))
        after_n = max(0, int(after))
        keep = [False] * len(lines)

        for i in range(n):
            if not fault_flags[i]:
                continue
            lo = max(0, i - before_n)
            hi = min(len(lines), i + after_n + 1)
            for j in range(lo, hi):
                keep[j] = True

            k = i + 1
            while k < len(lines) and _is_diff_line(lines[k]):
                keep[k] = True
                k += 1

        return keep
    except Exception:
        return list(fault_flags) if isinstance(fault_flags, list) else []


def _is_always_noise_key(key: str) -> bool:
    return key in _NOISE_EXACT_KEYS or key.startswith("utm_")


def _is_empty_noise_key(key: str) -> bool:
    return key in _EMPTY_NOISE_EXACT_KEYS or key.startswith("missing_required_")


def _prune_value(value: Any, stats: dict[str, int]) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if isinstance(k, str):
                if _is_always_noise_key(k):
                    stats["pruned_keys"] += 1
                    continue
                pruned_v = _prune_value(v, stats)
                if pruned_v is None or pruned_v == [] or pruned_v == {}:
                    if _is_empty_noise_key(k) or k in ("debug_notes", "empty_tags", "warnings", "notes", "extra", "labels", "error", "request_id"):
                        stats["pruned_keys"] += 1
                        continue
                cleaned[k] = pruned_v
            else:
                cleaned[k] = _prune_value(v, stats)
        return cleaned
    if isinstance(value, list):
        return [_prune_value(item, stats) for item in value]
    return value


def compact_json_prune(raw: str) -> tuple[str, dict] | None:
    """Safely prune known noise keys from JSON while guaranteeing valid JSON output."""
    try:
        if not isinstance(raw, str):
            return None
        parsed = json.loads(raw)
    except Exception:
        return None

    try:
        stats = {"pruned_keys": 0}
        pruned = _prune_value(parsed, stats)
        out = json.dumps(pruned, ensure_ascii=False, separators=(",", ":"))
        json.loads(out)
        return out, {
            "pruned_keys": stats["pruned_keys"],
            "before_bytes": len(raw.encode("utf-8")),
            "after_bytes": len(out.encode("utf-8")),
            "saved_bytes": len(raw.encode("utf-8")) - len(out.encode("utf-8")),
        }
    except Exception:
        return None
