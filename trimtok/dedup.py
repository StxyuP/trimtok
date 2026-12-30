"""trimtok tool-result compression: span fold, hygiene, AST skeleton. Never raises."""

from __future__ import annotations

import hashlib
import json as _json
import os
import re
from collections import OrderedDict
import threading
import time
from typing import Any

try:
    from .signals import (
        KEEP_PREFIX as _KEEP_PREFIX,
        LEGEND_TOON as _TOON_LEGEND,
        SENTINEL_RE as SENTINEL_RE,
        has_marker_head,
        _scan_batch2,
        adaptive_tool_head,
        estimate_bpe_gain,
        estimate_tokens,
        fast_json_loads,
        headtail_head,
        is_exempt,
        is_important,
        masked,
        seen_line,
        seen_lines,
        shingle_head,
        template_head,
        tok_pair as _tok_pair,
        tok_pair_prechecked as _tok_pair_prechecked,
    )
    from .pruners import fold_text_structure, group_search_hits, skeletonize_code, smart_skeletonize_code
    from .toon_codec import fold_json_to_toon
    from .ccr import put as _ccr_put
    from . import lanes
except ImportError:
    from signals import (
        KEEP_PREFIX as _KEEP_PREFIX,
        LEGEND_TOON as _TOON_LEGEND,
        SENTINEL_RE as SENTINEL_RE,
        has_marker_head,
        _scan_batch2,
        adaptive_tool_head,
        estimate_bpe_gain,
        estimate_tokens,
        fast_json_loads,
        headtail_head,
        is_exempt,
        is_important,
        masked,
        seen_line,
        seen_lines,
        shingle_head,
        template_head,
        tok_pair as _tok_pair,
        tok_pair_prechecked as _tok_pair_prechecked,
    )
    from pruners import fold_text_structure, group_search_hits, skeletonize_code, smart_skeletonize_code
    from toon_codec import fold_json_to_toon
    from ccr import put as _ccr_put
    import lanes  # type: ignore

# --- read-file lane (split C): implementation lives in dedup_file_lane.py ---
from .dedup_file_lane import (  # noqa: E402,F401
    _ANTI_POISON_MAX,
    _COLD_READ_SKELETON_MIN_CHARS,
    _CODE_EXTS,
    _CODE_SKELETON_MIN_CHARS,
    _DEFAULT_LIMIT_FLOOR,
    _FILE_KEEP_TURNS,
    _LOCKFILE_MIN_CHARS,
    _LOCKFILE_NAMES,
    _MAX_FILE_CACHE,
    _MUTATING_SHELL_RE,
    _MUTATING_TOOLS,
    _NON_CODE_MIN_CHARS,
    _READ_FILE_TOOLS,
    _TEXT_STRUCT_EXTS,
    _build_file_outline,
    _extract_file_args,
    _handle_read_file_v42,
    _is_targeted_slice,
    _unwrap_numbered_lines,
)


def _compress_envelope_inner(text: str) -> str:
    """Compress the payload inside a JSON wrapper with the terminal pipeline.

    Imported lazily: ``core`` imports this module at load time, so the cycle is
    only safe at call time. Any failure returns the input unchanged, which makes
    the envelope fold a no-op instead of a data-loss path.
    """
    try:
        from .core import compress_terminal
    except Exception:
        try:
            from core import compress_terminal
        except Exception:
            return text
    try:
        folded, _stats = compress_terminal("envelope-inner", text,
                                           session_id="envelope", max_lines=60)
        return folded if isinstance(folded, str) else text
    except Exception:
        return text


_MIN_SPAN_LINES = 5
_MIN_SPAN_CHARS = 200
_MIN_LINE_CHARS = 40  # single repeated lines at/above this fold individually
_MAX_SPANS = 200  # per-session corpus count cap (FIFO by insertion)
_MAX_SPAN_CHARS = 2 * 1024 * 1024  # retained source characters per session
_MAX_INDEXED_LINES = 20_000  # bound duplicate-line lookup keys per session

_WS_TRAIL_RE = re.compile(r"[ \t]+(?=\n|$)")
_BLANK_RUN_RE = re.compile(r"\n{3,}")

_MAX_SESSIONS = 64
_SEEN: OrderedDict[str, dict] = OrderedDict()
_SEEN_LOCK = threading.RLock()


def _seen(session_id: str) -> dict:
    key = session_id or "default"
    with _SEEN_LOCK:
        entry = _SEEN.get(key)
        if entry is None:
            while len(_SEEN) >= _MAX_SESSIONS:
                _SEEN.popitem(last=False)
            entry = {
                "spans": [], "span_chars": 0, "lines": {}, "raw": set(), "turns": {}, "hotspots": {}
            }
            _SEEN[key] = entry
        else:
            _SEEN.move_to_end(key)
        if "span_chars" not in entry:
            entry["span_chars"] = sum(len(text) for _, text in entry["spans"])
        if "turns" not in entry:
            entry["turns"] = {}
        if "hotspots" not in entry:
            entry["hotspots"] = {}
        return entry


_TOON_LEGEND_SHORT = (
    "[tt:legend] TOON: \"@prefix(A)=base\" shared path, \"@rows[N]{f}:\" + N rows, "
    "\"|\" cells (quoted = literal)."
)


def _toon_legend(session_id: str) -> str:
    """Full TOON legend once per session, compact self-sufficient form after."""
    if not session_id:
        return _TOON_LEGEND
    with _SEEN_LOCK:
        seen = _seen(session_id)
        if seen.get("toon_legend"):
            return _TOON_LEGEND_SHORT
        seen["toon_legend"] = True
    return _TOON_LEGEND


_MASK_KEEP_TURNS = 2
_MASK_MIN_CHARS = 2000
_MASK_SUMMARY_LINES = 3


def note_turn(text: str, digest: str, session_id: str = "", turn_id: str = "") -> None:
    """Record a stored block's turn membership (mask clock)."""
    if not turn_id:
        return
    try:
        with _SEEN_LOCK:
            turns = _seen(session_id)["turns"]
            bucket = turns.get(turn_id)
            if bucket is None:
                bucket = {"hashes": [], "masked": False}
                turns[turn_id] = bucket
            if digest not in bucket["hashes"]:
                bucket["hashes"].append(digest)
    except Exception:
        pass


def expire_old_turns(
    session_id: str = "", keep_turns: int = _MASK_KEEP_TURNS
) -> int:
    """Drop fold-index entries (spans + lines) older than keep_turns turns."""
    try:
        with _SEEN_LOCK:
            seen = _seen(session_id)
            turns = seen.get("turns", {})
            ids = list(turns.keys())
            # A read -> search -> terminal -> read loop must still recognise the file.
            file_keep = max(keep_turns * 4, _FILE_KEEP_TURNS)
            stale_file_hashes: set[str] = set()
            if len(ids) > file_keep:
                for tid in ids[: len(ids) - file_keep]:
                    stale_file_hashes.update(turns.get(tid, {}).get("hashes", []))
            if len(ids) <= keep_turns:
                return 0
            old_ids = ids[: len(ids) - keep_turns]
            doomed: set[str] = set()
            for tid in old_ids:
                doomed.update(turns.get(tid, {}).get("hashes", []))
                del turns[tid]
            if not doomed:
                return len(old_ids)
            kept_spans = []
            removed_chars = 0
            for span_hash, span_text in seen["spans"]:
                if span_hash in doomed:
                    removed_chars += len(span_text)
                else:
                    kept_spans.append((span_hash, span_text))
            seen["spans"] = kept_spans
            seen["span_chars"] = max(0, seen["span_chars"] - removed_chars)
            for line, owner in list(seen["lines"].items()):
                if owner in doomed:
                    del seen["lines"][line]
            # An expired body is no longer in the agent's context.
            for fmeta in seen.get("files", {}).values():
                if isinstance(fmeta, dict) and fmeta.get("digest") in stale_file_hashes:
                    fmeta["expired"] = True
            return len(old_ids)
    except Exception:
        return 0


def mask_summary(text: str, digest: str, saved_chars: int) -> str:
    """Placeholder for a masked old block. Model re-fetches via retrieve."""
    first = ""
    try:
        for ln in text.split("\n")[:_MASK_SUMMARY_LINES]:
            s = ln.strip()
            if s:
                first = s[:120]
                break
    except Exception:
        pass
    head = masked(saved_chars, digest)
    return head + (f"\nStarts with: {first}" if first else "")


def _drop_indexed_lines(seen: dict, owner: str) -> None:
    """Remove duplicate-line keys owned by an evicted span."""
    for line, line_owner in list(seen["lines"].items()):
        if line_owner == owner:
            del seen["lines"][line]


def _index_long_line(seen: dict, line: str, owner: str) -> None:
    """Add a unique long line while the per-session lookup budget allows."""
    if len(line) < _MIN_LINE_CHARS or line.startswith("[tt:"):
        return
    lines = seen["lines"]
    if len(lines) < _MAX_INDEXED_LINES:
        lines.setdefault(line, owner)


def hygiene(text: str) -> tuple[str, int]:
    """Trailing-ws strip + blank-run collapse. Returns (text, saved)."""
    new = text
    if text.endswith((" ", "\t")) or " \n" in text or "\t\n" in text:
        new = _WS_TRAIL_RE.sub("", new)
    if "\n\n\n" in new:
        new = _BLANK_RUN_RE.sub("\n\n", new)
    return new, len(text) - len(new)


def fold_spans(
    text: str,
    session_id: str = "",
    *,
    min_lines: int = _MIN_SPAN_LINES,
    min_chars: int = _MIN_SPAN_CHARS,
    owner: str | None = None,
    deadline: Any | None = None,
) -> tuple[str, list[tuple[str, str]], int]:
    """Replace verbatim runs seen in earlier tool results with pointers."""
    with _SEEN_LOCK:
        seen = _seen(session_id)
        corpus = list(seen["spans"])
        line_owner = dict(seen["lines"])
    lines = text.split("\n")
    if not corpus:
        return text, [], 0
    by_first: dict[str, list[int]] = {}
    for idx, (h, span) in enumerate(corpus):
        fl = span.split("\n", 1)[0]
        by_first.setdefault(fl, []).append(idx)
    out: list[str] = []
    folded_chars = 0
    i = 0
    n = len(lines)
    while i < n:
        if deadline is not None and (i & 255) == 0:
            deadline.check()
        line = lines[i]
        # Prefer multi-line span folding before single-line pointers so a 10-line
        # verbatim block collapses to 1 pointer instead of 10 single-line stubs.
        best: tuple[int, int, str] | None = None
        if (
            not line.startswith("[tt:")
            and not line.startswith(_KEEP_PREFIX)
            and not is_exempt(line)
            and not is_important(line)
        ):
            for idx in by_first.get(line, ()):
                h, span = corpus[idx]
                slines = span.split("\n")
                m = 0
                while i + m < n and m < len(slines) and lines[i + m] == slines[m]:
                    cur_ln = lines[i + m]
                    if (
                        cur_ln.startswith("[tt:")
                        or cur_ln.startswith(_KEEP_PREFIX)
                        or is_exempt(cur_ln)
                        or is_important(cur_ln)
                    ):
                        break
                    m += 1
                if m >= min_lines:
                    seg = "\n".join(lines[i:i + m])
                    if len(seg) >= min_chars and (best is None or m > best[0]):
                        best = (m, idx, h)
        if best:
            m, _, _h = best
            seg = "\n".join(lines[i:i + m])
            ptr = seen_lines(m, owner or _h)
            out.append(ptr)
            folded_chars += len(seg) - len(ptr)
            i += m
            continue
        if (
            line_owner.get(line) is not None
            and len(line) >= _MIN_LINE_CHARS
            and not line.startswith("[tt:")
            and not line.startswith(_KEEP_PREFIX)
            and not is_exempt(line)
            and not is_important(line)
        ):
            ptr = seen_line(owner or line_owner[line])
            out.append(ptr)
            folded_chars += len(line) - len(ptr)
            i += 1
            continue
        folded_line, extra = _fold_inner(line, line_owner, owner)
        out.append(folded_line)
        folded_chars += extra
        i += 1
    if folded_chars == 0 and out:
        corpus_long = [ln for ln in line_owner if len(ln.split()) >= _SHINGLE_MIN_WORDS][-512:]
        if corpus_long:
            out, sh_saved = _fold_shingles(out, corpus_long, owner, deadline)
            folded_chars += sh_saved
    return "\n".join(out), [], folded_chars


def _fold_intra_repeats(text: str, deadline: Any | None = None) -> tuple[str, int]:
    """Fold adjacent duplicate line runs inside one first-seen document."""
    lines = text.split("\n")
    if len(lines) < 4:
        return text, 0
    out: list[str] = []
    saved = 0
    i = 0
    n = len(lines)
    while i < n:
        if deadline is not None and (i & 511) == 0:
            deadline.check()
        line = lines[i]
        key = line.strip()
        if (
            not key
            or len(key) < _MIN_LINE_CHARS
            or line.startswith("[tt:")
            or line.startswith(_KEEP_PREFIX)
        ):
            out.append(line)
            i += 1
            continue
        j = i + 1
        while j < n and lines[j].strip() == key:
            j += 1
        run = j - i
        if run >= 3:
            out.append(line)
            marker = f"[repeated {run - 1}x]"
            out.append(marker)
            saved += sum(len(lines[k]) for k in range(i + 1, j)) - len(marker)
        else:
            out.extend(lines[i:j])
        i = j
    if not saved:
        return text, 0
    return "\n".join(out), saved


_MAX_TEMPLATE_LINE = 4096


def _fold_intra_templates(
    text: str, owner: str | None = None, deadline: Any | None = None
) -> tuple[str, int]:
    lines = text.split("\n")
    groups: dict[str, list[int]] = {}
    for start in range(0, len(lines), 512):
        if deadline is not None:
            deadline.check()
        cand_idx: list[int] = []
        raw_lines: list[str] = []
        norms: list[str] = []
        for offset, line in enumerate(lines[start : start + 512]):
            if (
                not line.strip()
                # A huge single line is data: 30+ regexes over it cost 465ms.
                or len(line) > _MAX_TEMPLATE_LINE
                or line.startswith("[tt:")
                or line.startswith(_KEEP_PREFIX)
                or is_important(line)
            ):
                continue
            norm = line.strip()
            if len(norm) < 20:
                continue
            cand_idx.append(start + offset)
            raw_lines.append(line)
            norms.append(norm)
        if not cand_idx:
            continue
        exempts, values, keys = _scan_batch2(raw_lines, norms)
        for j, idx in enumerate(cand_idx):
            if exempts[j] or values[j]:
                continue
            key = keys[j]
            if len(key) >= 20 and "{}" in key:
                groups.setdefault(key, []).append(idx)
    big = {k: v for k, v in groups.items() if len(v) >= 3}
    if not big:
        return text, 0
    first_of = {}
    for key, members in big.items():
        first_of[members[0]] = (key, len(members))
    in_big = set()
    for members in big.values():
        in_big.update(members[1:])
    out: list[str] = []
    saved = 0
    for idx, line in enumerate(lines):
        if idx in in_big:
            saved += len(line)
            continue
        out.append(line)
        if idx in first_of:
            _, count = first_of[idx]
            marker = template_head(count - 1, owner or "")
            out.append(marker)
            saved -= len(marker)
    if saved <= 0:
        return text, 0
    return "\n".join(out), saved


_HT_MIN_CHARS_ENV = "TRIMTOK_HOST_RESULT_CHARS"
_DEFAULT_HT_MIN_CHARS = 100_000
_ht_min_chars_override: int | None = None
_HT_HEAD_LINES = 30
_HT_TAIL_LINES = 30


def set_host_result_chars(chars: int | None) -> None:
    """Inject the host's inline result cap in chars; ``None`` falls back to env/default."""
    global _ht_min_chars_override
    try:
        value = int(chars) if chars is not None else 0
    except (TypeError, ValueError):
        value = 0
    _ht_min_chars_override = value if value > 0 else None


def host_result_chars() -> int:
    """Chars the host inlines before spilling to disk — the fold starts here."""
    if _ht_min_chars_override:
        return _ht_min_chars_override
    raw = os.environ.get(_HT_MIN_CHARS_ENV, "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return _DEFAULT_HT_MIN_CHARS  # Hermes: clamp(ctx*4*0.15, 8000, 100000)


def _fold_headtail(text: str) -> tuple[str, int]:
    """HEAD_TAIL stub for large non-repetitive docs."""
    limit = host_result_chars()
    if len(text) < limit or "[tt:" in text[:2000]:
        return text, 0
    lines = text.split("\n")
    if len(lines) <= _HT_HEAD_LINES + _HT_TAIL_LINES + 10:
        return text, 0
    head = lines[:_HT_HEAD_LINES]
    tail = lines[-_HT_TAIL_LINES:]
    omitted = len(lines) - len(head) - len(tail)
    stub = f"[... {omitted} lines in CCR ...]"
    new_text = "\n".join(head + [stub] + tail)
    saved = len(text) - len(new_text)
    if saved <= 0:
        return text, 0
    return new_text, saved


def _shingles(line: str) -> frozenset:
    words = line.strip().split()
    if len(words) < 4:
        return frozenset()
    return frozenset(tuple(words[i:i + 3]) for i in range(len(words) - 2))


def _jaccard(a: frozenset, b: frozenset) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


_SHINGLE_MIN_JACCARD = 0.8
_SHINGLE_MIN_WORDS = 6


def _fold_shingles(
    lines: list[str],
    corpus_lines: list[str],
    owner: str | None,
    deadline: Any | None = None,
) -> tuple[list[str], int]:
    """Fold near-duplicate lines (Jaccard>=0.8) against prior corpus lines."""
    if not corpus_lines:
        return lines, 0
    prints: list[dict] = []
    for cl in corpus_lines:
        if len(cl.split()) >= _SHINGLE_MIN_WORDS and not cl.startswith("[tt:"):
            prints.append((cl, _shingles(cl)))
    if not prints:
        return lines, 0
    min_len = len(shingle_head(1, "0" * 12))
    out: list[str] = []
    saved = 0
    for li, line in enumerate(lines):
        if deadline is not None and (li & 255) == 0:
            deadline.check()
        if (
            len(line) <= min_len
            or line.startswith("[tt:")
            or line.startswith(_KEEP_PREFIX)
            or is_exempt(line)
            or is_important(line)
        ):
            out.append(line)
            continue
        fp = _shingles(line)
        hit = False
        for cl, cfp in prints:
            if cl == line:
                continue
            if _jaccard(fp, cfp) >= _SHINGLE_MIN_JACCARD:
                out.append(shingle_head(1, owner or ""))
                saved += max(0, len(line) - len(out[-1]))
                hit = True
                break
        if not hit:
            out.append(line)
    return out, saved


def _fold_inner(
    line: str, line_owner: dict[str, str], owner: str | None = None
) -> tuple[str, int]:
    """Fold indexed inner lines inside one JSON envelope line."""
    if len(line) < 500 or line.lstrip()[:1] not in "{[":
        return line, 0
    try:
        data = fast_json_loads(line)
    except Exception:
        return line, 0
    saved = 0

    def _walk(o: object) -> object:
        nonlocal saved
        if isinstance(o, dict):
            return {k: _walk(v) for k, v in o.items()}
        if isinstance(o, list):
            return [_walk(v) for v in o]
        if isinstance(o, str) and "\n" in o:
            parts = o.split("\n")
            kept = 0
            for idx, ln in enumerate(parts):
                if (
                    line_owner.get(ln) is not None
                    and len(ln) >= _MIN_LINE_CHARS
                    and not ln.startswith("[tt:")
                    and not ln.startswith(_KEEP_PREFIX)
                    and not is_exempt(ln)
                    and not is_important(ln)
                ):
                    ptr = seen_line(owner or line_owner[ln])
                    saved += len(ln) - len(ptr)
                    parts[idx] = ptr
                    kept += 1
            if kept:
                return "\n".join(parts)
        return o

    try:
        new_data = _walk(data)
        if not saved:
            return line, 0
        return _json.dumps(new_data, separators=(",", ":"), ensure_ascii=False), saved
    except Exception:
        return line, 0


def _index_json_inners(seen: dict, text: str, key: str) -> None:
    """Index lines inside JSON string fields."""
    import json as _json

    def _walk(o: object) -> None:
        if isinstance(o, dict):
            for v in o.values():
                _walk(v)
        elif isinstance(o, list):
            for v in o:
                _walk(v)
        elif isinstance(o, str):
            for ln in o.split("\n"):
                _index_long_line(seen, ln, key)

    if text.lstrip()[:1] in "{[":
        try:
            _walk(fast_json_loads(text))
            return
        except Exception:
            pass
        try:
            obj, _ = _json.JSONDecoder().raw_decode(text.strip())
            _walk(obj)
            return
        except Exception:
            pass
    for ln in text.split("\n"):
        s = ln.strip()
        if len(s) > 200 and s[:1] in "{[":
            try:
                _walk(fast_json_loads(s))
            except Exception:
                continue


def remember(text: str, session_id: str = "", owner: str | None = None) -> str:
    """Index content for future folding within bounded per-session budgets."""
    if not isinstance(text, str):
        return owner or ""
    key = owner or hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]
    if len(text) > _MAX_SPAN_CHARS:
        return key
    with _SEEN_LOCK:
        seen = _seen(session_id)
        corpus = seen["spans"]
        if any(eh == key for eh, _ in corpus):
            return key
        while corpus and (
            len(corpus) >= _MAX_SPANS
            or seen["span_chars"] + len(text) > _MAX_SPAN_CHARS
        ):
            old_hash, old_text = corpus.pop(0)
            seen["span_chars"] = max(0, seen["span_chars"] - len(old_text))
            _drop_indexed_lines(seen, old_hash)
        corpus.append((key, text))
        seen["span_chars"] += len(text)
        for ln in text.split("\n"):
            _index_long_line(seen, ln, key)
        _index_json_inners(seen, text, key)
    return key


def clear_session(session_id: str = "") -> None:
    with _SEEN_LOCK:
        _SEEN.pop(session_id or "default", None)


def mask_old_turns(
    session_id: str = "",
    current_turn: str = "",
    *,
    keep_turns: int = _MASK_KEEP_TURNS,
    store: dict[str, str] | None = None,
) -> dict[str, str]:
    """Replace stored originals older than keep_turns with placeholders."""
    out: dict[str, str] = {}
    try:
        with _SEEN_LOCK:
            seen = _seen(session_id)
            turns = seen.get("turns", {})
            ids = list(turns.keys())
            if current_turn in ids:
                cutoff = ids.index(current_turn) - keep_turns
                old_ids = ids[: cutoff + 1] if cutoff >= 0 else []
            else:
                old_ids = ids[:-keep_turns] if len(ids) > keep_turns else []
            for tid in old_ids:
                bucket = turns.get(tid, {})
                if bucket.get("masked"):
                    continue
                for digest in bucket.get("hashes", []):
                    original = (store or {}).get(digest, "")
                    if not original or len(original) < _MASK_MIN_CHARS:
                        continue
                    out[digest] = mask_summary(original, digest, len(original))
                bucket["masked"] = True
    except Exception:
        pass
    return out


def minify_json(text: str) -> tuple[str, int]:
    """Lossless JSON minify (whole-doc only, never partial). Returns (text, saved)."""
    try:
        import json as _json

        stripped = text.strip()
        if not stripped or stripped[0] not in "{[":
            return text, 0
        try:
            data = fast_json_loads(stripped)
            tail = ""
        except Exception:
            try:
                data, idx = _json.JSONDecoder().raw_decode(stripped)
            except Exception:
                return text, 0
            tail = stripped[idx:]
            if len(tail) > 4096 or not tail.strip():
                return text, 0
            if "{" in tail or "[" in tail:
                return text, 0
        mini = _json.dumps(data, separators=(",", ":"), ensure_ascii=False) + tail
        if len(mini) < len(text):
            return mini, len(text) - len(mini)
        return text, 0
    except Exception:
        return text, 0


_MICRO_MIN_CHARS = 512
# Shell commands that can change files on disk -> the cached file body is stale.

def invalidate_shell_mutations(command: str, session_id: str = "") -> int:
    """Drop cached file bodies when a shell command may have changed files.

    Conservative by design: the whole per-session file cache is dropped, so the
    next read is a cold verbatim read.  That is a small token cost, never a
    correctness risk.
    """
    if not command or not _MUTATING_SHELL_RE.search(command):
        return 0
    try:
        with _SEEN_LOCK:
            seen = _seen(session_id or "default")
            files = seen.get("files") or {}
            n = len(files)
            if n:
                seen["files"] = {}
            return n
    except Exception:
        return 0


def _try_merged_toon(text: str) -> str | None:
    """Try mixed-schema JSON array encoding via merged or bucketed TOON."""
    if len(text) > 65536 or not text.lstrip().startswith("["):
        return None
    try:
        from .toon_codec import encode_rows_to_toon
        value = fast_json_loads(text)
        if not isinstance(value, list) or len(value) < 3 or not all(isinstance(r, dict) for r in value):
            return None
        schemas = {frozenset(r.keys()) for r in value}
        if len(schemas) < 2:
            return None  # uniform — handled by fold_json_to_toon
        encoded = encode_rows_to_toon(value)
        if encoded is None:
            return None
        toon, _mode = encoded
        if len(toon) >= len(text):
            return None
        ref = _ccr_put(text)
        if not ref:
            return None
        candidate = f"[tt:json_toon_merged rows={len(value)} schemas={len(schemas)}]\n{toon}"
        return f"[@{ref}]\n{candidate}"
    except Exception:
        return None



def micro_minify_tool(result: str, session_id: str, t0: float) -> tuple[str, dict]:
    """Zero-risk fast lane for 512..2047 char tool outputs (Tier 0 headerless).

    Deliberately avoids estimate_tokens(): that is a real BPE pass (~0.19 ms per
    1.6 KB) and this lane's whole point is to be near-free on every tool result
    (plan target p95 < 0.25 ms). hygiene/minify_json only remove characters, so a
    char-based estimate is both safe and honest here.
    """
    digest = hashlib.sha256(result.encode("utf-8", "replace")).hexdigest()[:12]
    # Diff context lines carry a leading space; hygiene would strip it.
    if "diff --git" in result[:512] or "\n@@ -" in result[:512]:
        text, h_saved = result, 0
    else:
        text, h_saved = hygiene(result)
    t_saved = 0
    s_strip = text.strip()
    if s_strip.startswith(("{", "[")) and s_strip.endswith(("}", "]")):
        try:
            cand = fold_json_to_toon(text)
            if cand != text and len(cand) < len(text):
                t_saved = len(text) - len(cand)
                text = cand
        except Exception:
            pass
    if t_saved == 0:
        text, m_saved = minify_json(text)
    else:
        m_saved = 0
    total_saved = len(result) - len(text)
    if total_saved >= 4 and len(text) < len(result):
        remember(text, session_id, owner=digest)
        return text, {
            "gate": "ok",
            "digest": digest,
            "kind": "json_toon" if t_saved > 0 else "micro_min",
            "lossless_tier0": True,  # nothing semantic was removed -> no CCR write needed
            "before_chars": len(result),
            "after_chars": len(text),
            "saved_chars": total_saved,
            "est_tokens_before": len(result) // 4,
            "est_tokens_after": len(text) // 4,
            "hygiene_saved": h_saved,
            "minify_saved": m_saved,
            "toon_saved": t_saved,
            "toon_used": t_saved > 0,
            "ms": (time.perf_counter() - t0) * 1000,
        }
    return result, {"gate": "passthrough_small", "reason": "micro_no_gain",
                     "ms": (time.perf_counter() - t0) * 1000}


def _terminal_envelope(text: str) -> tuple[str, dict] | None:
    """Split {"output": str, "exit_code": N, ...} into (inner_text, envelope).

    The host hands terminal results over as a JSON envelope, so without this the
    JSON lane minifies one long line and the terminal lane never runs.
    """
    if not text or len(text) < 512:
        return None
    head = text.lstrip()
    if not head.startswith("{"):
        return None
    try:
        obj = _json.loads(head)
    except Exception:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("output"), str):
        return None
    if "exit_code" not in obj and "error" not in obj:
        return None
    return obj["output"], obj


def record_hotspots(session_id: str, text: str, exit_code: int = 0) -> None:
    """Capture failing traceback file:line coordinates into the session hotspot buffer."""
    try:
        from .signals import extract_traceback_hotspots, is_important
    except ImportError:
        from signals import extract_traceback_hotspots, is_important  # type: ignore
    try:
        if not text or not isinstance(text, str):
            return
        if exit_code != 0 or any(is_important(ln) for ln in text.splitlines()[:50]):
            spots = extract_traceback_hotspots(text)
            if spots:
                with _SEEN_LOCK:
                    h_dict = _seen(session_id).setdefault("hotspots", {})
                    for p, lns in spots.items():
                        h_dict[p] = lns
                    while len(h_dict) > 10:
                        h_dict.pop(next(iter(h_dict)), None)
    except Exception:
        pass


def compress_tool_result(
    tool_name: str,
    result: str,
    *,
    args: Any = None,
    session_id: str = "",
    min_chars: int = 2048,
    toon_enabled: bool = True,
    deadline: Any | None = None,
    pressure: float = 0.0,
    level: str = "",
    policy_enabled: bool = True,
    max_lines: int = 120,
    cwd: str = "",
    spill_enabled: bool | None = None,
) -> tuple[str, dict]:
    """Full v2+v4 pipeline on one tool result (scoped search + TOON + AST code skeletonizer). Never raises."""
    t0 = time.perf_counter()
    try:
        if not isinstance(result, str):
            return result, {"gate": "passthrough_non_str", "ms": 0.0}
        if has_marker_head(result):
            return result, {"gate": "passthrough_sentinel", "reason": "sentinel", "ms": 0.0}
        # Keep the body: invalidate/mark mutated files BEFORE policy short-circuit
        # so write/edit calls always reset cached stub state.
        if tool_name in _MUTATING_TOOLS:
            try:
                mut_path, _, _ = _extract_file_args(args)
                if mut_path:
                    with _SEEN_LOCK:
                        f_entry = _seen(session_id or "default").setdefault("files", {}).get(mut_path)
                        if isinstance(f_entry, dict):
                            f_entry["mutated"] = True
                            f_entry["stub_hits"] = 0
            except Exception:
                pass
        # Secrets and edit payloads stay byte-exact at any size.
        if tool_name in _MUTATING_TOOLS:
            # A patch/write confirmation is never compressible (policy reason
            # edit_tool), so skip the policy pass and the rest of the pipeline.
            # 560 of 4,655 real events end here; the cache marking above already ran.
            return result, {"gate": "passthrough_policy", "reason": "edit_tool",
                            "policy": "edit_tool", "ms": (time.perf_counter() - t0) * 1000}
        # skill_view has its own lane contract (cold SOP verbatim, repeat ->
        # cached pointer). Route it before policy: classify() would short-
        # circuit on secret-shaped SOP text and skip the lane entirely.
        if tool_name == "skill_view":
            lane = lanes.skill_cache(tool_name, args, result, session_id, min_chars, t0)
            if lane is not None:
                return lane
        if policy_enabled:
            try:
                from .policy import classify as _classify_policy
                _path = ""
                try:
                    _p, _, _ = _extract_file_args(args)
                    _path = _p or ""
                except Exception:
                    pass
                _pol = _classify_policy(result, tool=tool_name, path=_path,
                                        pressure=pressure, toon_ok=toon_enabled)
                if not _pol.compress:
                    return result, {"gate": "passthrough_policy", "reason": _pol.reason,
                                    "policy": _pol.reason, "ms": 0.0}
                if level not in ("", "normal"):
                    _pol = type(_pol)(verbatim=False, level=level, toon_ok=_pol.toon_ok)
                level = level or _pol.level
                if not _pol.toon_ok:
                    toon_enabled = False
            except Exception:
                pass
        if tool_name in _READ_FILE_TOOLS:
            return _handle_read_file_v42(result, session_id, args, min_chars, t0, deadline, level, toon_enabled)
        # Unwrap the {"output": ...} envelope so the terminal lane sees the text.
        if tool_name == "terminal":
            env = _terminal_envelope(result)
            inner_text = result
            envelope = None
            _code = 0
            if env is not None:
                inner_text, envelope = env
                try:
                    _code = int(envelope.get("exit_code") or 0)
                except (TypeError, ValueError):
                    _code = 0
            elif result.lstrip().startswith("{"):
                try:
                    _parsed = _json.loads(result)
                    if isinstance(_parsed, dict) and isinstance(_parsed.get("output"), str):
                        inner_text = _parsed["output"]
                        _code = int(_parsed.get("exit_code") or 0)
                except Exception:
                    pass

            record_hotspots(session_id, inner_text, _code)

            if env is not None and envelope is not None:
                if has_marker_head(inner_text):
                    return result, {"gate": "passthrough_sentinel", "reason": "sentinel", "ms": 0.0}
                command = ""
                if isinstance(args, dict):
                    command = str(args.get("command") or args.get("cmd") or "")
                try:
                    from .core import compress_terminal
                    new_inner, inner_stats = compress_terminal(
                        command, inner_text, min_chars=min_chars, max_lines=max_lines,
                        session_id=session_id, deadline=deadline,
                        level=level, pressure=pressure, exit_code=_code,
                        cwd=cwd, spill_enabled=spill_enabled,
                    )
                except Exception:
                    new_inner, inner_stats = inner_text, {"gate": "error"}
                if inner_stats.get("gate") == "ok" and len(new_inner) < len(inner_text):
                    packed = _json.dumps({**envelope, "output": new_inner}, ensure_ascii=False)
                    if len(packed) < len(result):
                        return (
                            packed,
                            {
                                **inner_stats,
                                "before_chars": len(result),
                                "after_chars": len(packed),
                                "saved_chars": len(result) - len(packed),
                                "kind": inner_stats.get("kind", "terminal_envelope"),
                            },
                        )
                # Do not fall through to generic JSON minification when the
                # terminal pipeline already decided passthrough or reverted.
                passthrough_stats = {
                    **inner_stats,
                    "before_chars": len(result),
                    "after_chars": len(result),
                    "saved_chars": 0,
                }
                if not inner_stats.get("kind"):
                    passthrough_stats.pop("kind", None)
                return result, passthrough_stats
        lane = lanes.web_intake(tool_name, result, t0)
        if lane is not None:
            return lane
        lane = lanes.web_search_fold(tool_name, result, t0)
        if lane is not None:
            return lane
        lane = lanes.skill_cache(tool_name, args, result, session_id, min_chars, t0)
        if lane is not None:
            return lane
        lane = lanes.skills_list_cache(tool_name, args, result, session_id, t0)
        if lane is not None:
            return lane
        lane = lanes.skills_list_index(tool_name, result, t0)
        if lane is not None:
            return lane
        lane = lanes.search_files_prefix(tool_name, result, t0)
        if lane is not None:
            return lane
        lane = lanes.session_search_fold(tool_name, result, min_chars, t0)
        if lane is not None:
            return lane
        if len(result) < min_chars:
            if len(result) >= _MICRO_MIN_CHARS:
                return micro_minify_tool(result, session_id, t0)
            return result, {"gate": "passthrough_small", "reason": "below_min_chars", "ms": 0.0}
        _rh = hashlib.sha256(result.encode("utf-8", "replace")).hexdigest()[:12]
        # CCR store is deferred to the win exit below: nothing is written for
        # reverted/passthrough outcomes, whose #ref is never shipped.
        seen_state = _seen(session_id or "default")
        failed_hashes = seen_state.setdefault("failed_raw", set())
        # Only a previously reverted hash without a span may be skipped.
        if _rh in failed_hashes and not any(h == _rh for h, _ in seen_state["spans"]):
            # Same payload again after a fold that did not stick: ship the body
            # verbatim. The old B2b pointer (`[tt:rerun #ref ...]`) made the
            # model blind a second time -- 338 of them shipped before 2026-12-17
            # and every one kept the loop alive.
            return result, {"gate": "passthrough_repeat", "loop_break": 1,
                            "digest": _rh, "ms": 0.0}
        if deadline is not None:
            deadline.check()
        text, h_saved = hygiene(result)
        v_saved = 0
        text, m_saved = minify_json(text)
        grouped, ss_saved = group_search_hits(text, owner=_rh, deadline=deadline)
        t_saved = 0
        toon_used = False
        toon_kind = ""
        f_saved = 0
        i_saved = 0
        dt_saved = 0
        if ss_saved > 0:
            folded = grouped
        else:
            folded, _, f_saved = fold_spans(text, session_id, owner=_rh, deadline=deadline)
        if ss_saved == 0 and f_saved == 0:
            folded, i_saved = _fold_intra_repeats(folded, deadline)
        if ss_saved == 0 and i_saved == 0:
            folded, dt_saved = _fold_intra_templates(folded, owner=_rh, deadline=deadline)
        
        ht_saved = 0
        ht_head = ht_tail = ht_omitted = 0
        sk_saved = 0
        sk_lines_hidden = 0
        if ss_saved == 0 and f_saved == 0 and i_saved == 0 and dt_saved == 0:
            # AST Code Skeletonizer check
            if len(folded) >= 2048 and (tool_name in ("view_file", "cat", "get_file") or "\ndef " in folded or "\nclass " in folded or "\nfunction " in folded or "\nfunc " in folded or "\nfn " in folded or "\npublic class " in folded):
                sk_cand = None
                try:
                    sk_cand = skeletonize_code(folded)
                except Exception:
                    sk_cand = folded
                    if sk_cand is not None and len(sk_cand) < len(folded):
                        sk_lines_hidden = max(0, len(folded.split("\n")) - len(sk_cand.split("\n")))
                        sk_saved = len(folded) - len(sk_cand)
                        folded = sk_cand
                except Exception:
                    pass

            # HEAD_TAIL check if not skeletonized
            if sk_saved == 0:
                stubbed, ht_saved = _fold_headtail(folded)
                if ht_saved > 0:
                    folded = stubbed
                    ht_lines = folded.split("\n")
                    ht_head = min(_HT_HEAD_LINES, len(ht_lines))
                    ht_tail = min(_HT_TAIL_LINES, max(0, len(ht_lines) - ht_head - 1))
                    ht_omitted = max(0, len(text.split("\n")) - ht_head - ht_tail)

        remember(text, session_id, owner=_rh)
        if toon_enabled:
            _legend = _toon_legend(session_id)
            try:
                # Mixed-schema JSON arrays: merge or bucket into TOON tables.
                _merged = _try_merged_toon(folded)
                if _merged is not None and len(_merged) < len(folded):
                    _cand = _legend + "\n" + _merged if "[tt:legend]" not in _merged else _merged
                    if len(_cand) < len(folded) and estimate_bpe_gain(folded, _cand) >= 4:
                        t_saved = len(folded) - len(_cand)
                        folded = _cand
                        toon_used = True
                        toon_kind = "json_toon_merged"
            except Exception:
                pass
            if not toon_used:
                try:
                    _cand = fold_json_to_toon(folded)
                    if _cand != folded:
                        _cand = _legend + "\n" + _cand
                        if len(_cand) < len(folded) and estimate_bpe_gain(folded, _cand) >= 4:
                            t_saved = len(folded) - len(_cand)
                            folded = _cand
                            toon_used = True
                            toon_kind = "json_toon"
                except Exception:
                    pass
            if not toon_used:
                # Wrapper objects: {"output": <terminal text>} and
                # {"items": [{...}]} that a flat TOON table cannot reach.
                # Search/session wrappers have structured row arrays that should
                # become TOON tables before single-string terminal fallback runs.
                try:
                    from .json_envelope import fold_envelope_array, fold_envelope_text
                    if tool_name in ("web_search", "session_search"):
                        _env = fold_envelope_array(folded)
                        if _env is None:
                            _env = fold_envelope_text(folded, _compress_envelope_inner)
                    elif tool_name == "web_extract":
                        _env = fold_envelope_array(folded)
                    else:
                        _env = fold_envelope_text(folded, _compress_envelope_inner)
                        if _env is None:
                            _env = fold_envelope_array(folded)
                    if _env is not None:
                        _cand, _env_meta = _env
                        if len(_cand) < len(folded) and estimate_bpe_gain(folded, _cand) >= 4:
                            t_saved = len(folded) - len(_cand)
                            folded = _cand
                            toon_used = True
                            toon_kind = "json_envelope"
                except Exception:
                    pass
        if len(folded) >= len(result):
            failed_hashes.add(_rh)
            return result, {
                "gate": "reverted_gate", "before_chars": len(result),
                "digest": _rh, "reason": "no_gain_fold",
                "ms": (time.perf_counter() - t0) * 1000,
            }
        digest = _rh
        is_lossless_only = (
            v_saved == 0 and ss_saved == 0 and f_saved == 0 and i_saved == 0
            and dt_saved == 0 and ht_saved == 0 and sk_saved == 0 and not toon_used
        )
        if ht_saved > 0:
            head = headtail_head(ht_head, ht_tail, ht_omitted, digest)
        else:
            head = adaptive_tool_head(
                len(result) - len(folded), digest, len(result),
                is_lossless_only=is_lossless_only,
                hidden_lines=sk_lines_hidden, hidden_kind="folded",
            )
        new_result = f"{head}\n{folded}" if head else folded
        # Char prefilter BEFORE any BPE pass: tok_pair decides by char ratio
        # when cand < 0.9 * orig, and a candidate not shorter than the original
        # cannot win on tokens either -- so BPE is spent only in the near band.
        tok_before = tok_after = 0
        _head_blocked = False
        if _tok_pair_prechecked(len(result), len(new_result)):
            tok_before, tok_after = _tok_pair(result, new_result)
        elif len(new_result) < len(result):
            tok_before, tok_after = estimate_tokens(result), estimate_tokens(new_result)
        else:
            _head_blocked = True
        if _head_blocked or (tok_after and tok_after >= tok_before):
            # Header costs more than it saves: try the nano header first.
            if not is_lossless_only and ht_saved == 0:
                nano_head = adaptive_tool_head(
                    len(result) - len(folded), digest, len(result), force_tier=1,
                    hidden_lines=sk_lines_hidden
                )
                nano_cand = f"{nano_head}\n{folded}" if nano_head else folded
                if len(nano_cand) < len(result):
                    if _tok_pair_prechecked(len(result), len(nano_cand)):
                        _ntb, nano_tok = _tok_pair(result, nano_cand)
                    else:
                        _ntb, nano_tok = estimate_tokens(result), estimate_tokens(nano_cand)
                    if nano_tok < _ntb:
                        new_result = nano_cand
                        tok_before, tok_after = _ntb, nano_tok
                        _head_blocked = False
            if _head_blocked or (tok_after and tok_after >= tok_before):
                failed_hashes.add(_rh)
                return result, {
                    "gate": "reverted_gate", "before_chars": len(result),
                    "digest": _rh, "reason": "header_cost",
                    "ms": (time.perf_counter() - t0) * 1000,
                }
        _stage_saved = {
            "skeleton": sk_saved, "search": ss_saved, "fold": f_saved,
            "template": dt_saved, "toon": t_saved, "intra": i_saved,
            "headtail": ht_saved, "minify": m_saved, "hygiene": h_saved,
        }
        _top = max(_stage_saved, key=lambda k: _stage_saved[k])
        # Deferred store (was a pre-put at function head): only a shipped fold
        # writes CCR, so reverted outcomes stop paying a SQLite write + seal.
        _use_spill = (
            spill_enabled is True
            or (
                spill_enabled is None
                and os.environ.get("TRIMTOK_SPILL", "").strip().lower() in ("1", "true", "yes")
            )
        )
        spill_meta: dict[str, Any] | None = None
        if _use_spill and not is_lossless_only and len(new_result) < len(result):
            try:
                from .spill import write_spill as _write_spill
            except (ImportError, ValueError):
                from trimtok.spill import write_spill as _write_spill  # type: ignore
            try:
                _sm = _write_spill(result, label=tool_name or "tool", cwd=cwd or None, check_secret=True)
                if _sm is not None:
                    _cand_sp = f"{new_result}\n{_sm['footer']}"
                    if len(_cand_sp) < len(result):
                        new_result = _cand_sp
                        spill_meta = _sm
            except Exception:
                pass
        try:
            _ccr_put(result)
        except Exception:
            pass
        _out_stats = {
            "gate": "ok", "digest": digest,
            # Name the winning stage: an unnamed kind made this lane (24% of all
            # tokens) unattributable in telemetry, readable only from 9 counters.
            "kind": f"tool_{_top}",
            "lossless_tier0": bool(is_lossless_only and not head),
            "before_chars": len(result), "after_chars": len(new_result),
            "saved_chars": len(result) - len(new_result),
            "est_tokens_before": tok_before,
            "est_tokens_after": tok_after,
            "hygiene_saved": h_saved, "volatile_saved": v_saved,
            "minify_saved": m_saved, "toon_saved": t_saved,
            "toon_used": toon_used,
            "toon_kind": toon_kind if toon_used else "",
            "fold_saved": f_saved, "intra_saved": i_saved,
            "intra_template_saved": dt_saved,
            "search_saved": ss_saved,
            "headtail_saved": ht_saved,
            "skeleton_saved": sk_saved,
            "ms": (time.perf_counter() - t0) * 1000,
        }
        if spill_meta is not None:
            _out_stats["spill_path"] = spill_meta["path"]
            _out_stats["spill_sha256"] = spill_meta["sha256"]
            _out_stats["spill_footer"] = spill_meta["footer"]
        return new_result, _out_stats
    except TimeoutError:
        return result, {"gate": "passthrough_timeout", "reason": "deadline",
                        "ms": (time.perf_counter() - t0) * 1000}
    except Exception as _e:
        # Surface the cause: a swallowed error here disables all compression.
        return result, {"gate": "passthrough_exception",
                        "error": f"{type(_e).__name__}: {_e}"[:300],
                        "ms": (time.perf_counter() - t0) * 1000}


# UTF-8 safety net: same single exit point for tool results.
try:
    from .signals import utf8_safe_returns as _utf8_safe_returns
except ImportError:
    from signals import utf8_safe_returns as _utf8_safe_returns

compress_tool_result = _utf8_safe_returns(compress_tool_result)
