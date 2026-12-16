"""Read-file lane for trimtok: skeleton/outline fold for read_file results.

Extracted from dedup.py (split C). The session store (_SEEN_LOCK/_seen), the
corpus index helpers (hygiene/remember) and the CCR writer still live in
dedup.py; this module imports them lazily inside the handler so loading order
never cycles. Exposed names are re-exported by dedup.py for compatibility.
"""

from __future__ import annotations

import hashlib
import json as _json
import os
import re
import time
from typing import Any

try:
    from .signals import (
        adaptive_tool_head,
        fast_json_loads,
        tok_pair as _tok_pair,
    )
    from .pruners import fold_text_structure, skeletonize_code, smart_skeletonize_code
    from .toon_codec import fold_json_to_toon
    from .ccr import put as _ccr_put
except ImportError:  # standalone (non-package) execution
    from signals import (  # type: ignore
        adaptive_tool_head,
        fast_json_loads,
        tok_pair as _tok_pair,
    )
    from pruners import fold_text_structure, skeletonize_code, smart_skeletonize_code  # type: ignore
    from toon_codec import fold_json_to_toon  # type: ignore
    from ccr import put as _ccr_put  # type: ignore

_COLD_READ_SKELETON_MIN_CHARS = 12_000  # legacy fallback threshold for unknown formats
_CODE_SKELETON_MIN_CHARS = 4_096        # code files >= 4KB with oversized functions get safe AST skeletonization
_NON_CODE_MIN_CHARS = 2_000             # non-code docs/configs have no patch line offset constraints
_CODE_EXTS = frozenset({
    "py", "ts", "js", "jsx", "tsx", "go", "rs", "java", "c", "cpp", "h", "hpp", "cs", "rb", "php", "swift", "kt", "scala"
})
# Prose only: folding code would break patch-by-offset.
_TEXT_STRUCT_EXTS = frozenset({
    "md", "markdown", "rst", "txt", "yaml", "yml", "toml", "ini", "cfg", "jsonl", "log", "csv",
})
_MAX_FILE_CACHE = 64                    # per-session cached file bodies (memory bound)
_MUTATING_TOOLS = frozenset({
    "patch", "edit_file", "write_file", "replace_in_file",
    "multi_edit", "apply_patch", "create_file", "str_replace_editor",
    "skill_manage", "write_to_file", "replace_file_content",
})
# Hermes exposes a second read tool with the same payload shape.
_READ_FILE_TOOLS = frozenset({
    "read_file", "read_file_extra", "view_file", "get_file",
})
_DEFAULT_LIMIT_FLOOR = 500   # Hermes default limit=2000; an explicit slice <500 is targeted
_FILE_KEEP_TURNS = 8         # file bodies stay relevant far longer than 2 tool steps
_ANTI_POISON_MAX = 1         # full-body escapes per (path, content digest), per session
_NUMBERED_LINE_RE = re.compile(r"^(\s*(\d+)\|)(.*)$")
_LOCKFILE_NAMES = frozenset({
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "cargo.lock",
    "poetry.lock", "pipfile.lock", "composer.lock", "gemfile.lock", "flake.lock",
})
_LOCKFILE_MIN_CHARS = 4096


_MUTATING_SHELL_RE = re.compile(
    r"(?i)(?:\bgit\s+(?:checkout|reset|restore|switch|clean|stash\s+(?:pop|apply|drop))\b"
    r"|\bsed\s+-i\b|\btruncate\b|\btee\b|\b(?:cp|mv|rm)\s+-\w|\bcat\b[^|;]*>)"
)


def _extract_file_args(args: Any) -> tuple[str, int | None, int | None]:
    """Extract normalized (file_path, offset, limit) from tool arguments."""
    if isinstance(args, str) and args.strip().startswith("{"):
        try:
            args = fast_json_loads(args)
        except Exception:
            return "", None, None
    if not isinstance(args, dict):
        return "", None, None
    raw_path = (
        args.get("path")
        or args.get("file_path")
        or args.get("target_file")
        or args.get("filename")
        or ""
    )
    norm_path = os.path.normcase(os.path.normpath(str(raw_path).strip())) if raw_path else ""
    offset = args.get("offset") or args.get("start_line")
    limit = args.get("limit") or args.get("num_lines") or args.get("end_line")
    try:
        offset_i = int(offset) if offset is not None else None
    except Exception:
        offset_i = None
    try:
        limit_i = int(limit) if limit is not None else None
    except Exception:
        limit_i = None
    return norm_path, offset_i, limit_i


def _unwrap_numbered_lines(
    text: str,
) -> tuple[str, list[str] | None, list[int] | None, list[str], list[str]]:
    """Unwrap Hermes `LINE|CONTENT` output into (raw_body, prefixes, line_nos, headers, footers).

    Hermes' read_file returns every line prefixed with its own line number
    ("42|    return total"). That prefix breaks ast.parse(), breaks the outline
    detector and makes every re-read look like a full-file change, so the 3-tier
    engine has to look at the raw source and re-attach the original numbers.
    Raw (unnumbered) payloads are returned untouched.
    """
    lines = text.split("\n")
    if len(lines) < 4:
        return text, None, None, [], []
    sample = [ln for ln in lines[:12] if ln.strip()]
    matches = sum(1 for ln in sample if _NUMBERED_LINE_RE.match(ln))
    if matches < max(2, len(sample) // 2):
        return text, None, None, [], []
    first_idx = -1
    last_idx = -1
    for i, ln in enumerate(lines):
        if _NUMBERED_LINE_RE.match(ln):
            if first_idx == -1:
                first_idx = i
            last_idx = i
    if first_idx == -1 or last_idx - first_idx < 3:
        return text, None, None, [], []
    headers = lines[:first_idx]
    footers = lines[last_idx + 1:]
    prefixes: list[str] = []
    line_nos: list[int] = []
    raw_lines: list[str] = []
    for i in range(first_idx, last_idx + 1):
        m = _NUMBERED_LINE_RE.match(lines[i])
        if m:
            prefixes.append(m.group(1))
            line_nos.append(int(m.group(2)))
            raw_lines.append(m.group(3))
        else:
            prev_no = line_nos[-1] if line_nos else 1
            prefixes.append("")
            line_nos.append(prev_no)
            raw_lines.append(lines[i])
    return "\n".join(raw_lines), prefixes, line_nos, headers, footers


def _is_targeted_slice(
    offset: int | None,
    limit: int | None,
    first_line_no: int,
    n_lines: int,
) -> bool:
    """Is this a targeted line-range slice (must stay verbatim) or a full read?

    Hermes always fills `offset=1, limit=2000` on a full read, so the mere
    presence of those args says nothing. A read is targeted only when it starts
    inside the file or when the caller deliberately capped a small window.
    """
    if offset is not None and offset > 1:
        return True
    if first_line_no > 1:
        return True
    if limit is not None and limit < _DEFAULT_LIMIT_FLOOR and n_lines >= limit:
        return True
    return False


def _build_file_outline(text: str, line_nos: list[int] | None = None, max_items: int = 35) -> str:
    """Fast O(N) structural outline (classes/functions with real file line numbers)."""
    items: list[str] = []
    raw_lines = text.split("\n")
    for idx, line in enumerate(raw_lines):
        ln_no = line_nos[idx] if (line_nos and idx < len(line_nos)) else (idx + 1)
        s = line.lstrip()
        if s.startswith(("def ", "async def ", "class ", "interface ", "func ", "fn ", "pub fn ", "export function ")):
            sig = s.split("{")[0].strip()
            if sig.endswith(":"):
                sig = sig[:-1].strip()
            items.append(f"  L{ln_no}: {sig[:90]}")
            if len(items) >= max_items:
                items.append("  ...")
                break
    return "\n".join(items) if items else f"  (total {len(raw_lines)} lines)"



def _handle_read_file_v42(
    result: str,
    session_id: str,
    args: Any,
    min_chars: int,
    t0: float,
    deadline: Any | None = None,
    level: str = "normal",
    toon_enabled: bool = True,
) -> tuple[str, dict]:
    """Stateful read_file handler: numbered `LINE|` prefixes map 1:1 to patch targets."""
    # Session store + corpus index live in dedup.py; import lazily to avoid a
    # module cycle (dedup imports this handler at load time).
    try:
        from .dedup import _SEEN_LOCK, _seen, hygiene, remember
    except ImportError:  # standalone execution
        from dedup import _SEEN_LOCK, _seen, hygiene, remember  # type: ignore
    bail_reason = "below_skeleton_min"
    json_envelope = None
    file_body = result
    if result.lstrip().startswith("{"):
        try:
            parsed = fast_json_loads(result)
            if isinstance(parsed, dict) and "content" in parsed and isinstance(parsed["content"], str):
                json_envelope = parsed
                file_body = parsed["content"]
        except Exception:
            pass

    def _pack(s: str) -> str:
        if json_envelope is not None:
            try:
                return _json.dumps(dict(json_envelope, content=s))
            except Exception:
                pass
        return s

    norm_path, offset, limit = _extract_file_args(args)
    digest = hashlib.sha256(result.encode("utf-8", "replace")).hexdigest()[:12]

    # Files > 512 KB skip line-indexing (`remember`), full unwrap, and multi-second AST parsing.
    _READ_FILE_MAX_AST_CHARS = 524_288
    if len(result) > _READ_FILE_MAX_AST_CHARS:
        _lg_ref = _ccr_put(result)
        if _lg_ref:
            _ref_tag = _lg_ref.lstrip("#")
            n_lines_est = file_body.count("\n") + 1
            head_chunk = file_body[:16384].splitlines()[:35]
            tail_chunk = file_body[-16384:].splitlines()[-25:] if n_lines_est > 65 else []
            omitted_l = max(0, n_lines_est - len(head_chunk) - len(tail_chunk))
            marker = (
                f"[tt:file_large #{_ref_tag} path=\"{norm_path or 'file'}\" "
                f"({n_lines_est}L, {len(result):,} chars — exceeds 512KB AST cap, {omitted_l}L omitted) "
                f"-> trimtok_retrieve \"#{_ref_tag}\" or read_file(offset=..., limit=...)]"
            )
            stub = "\n".join(head_chunk + [marker] + tail_chunk)
            final_stub = _pack(stub)
            tb, ta = _tok_pair(result, final_stub)
            if len(final_stub) < len(result) and ta < tb:
                with _SEEN_LOCK:
                    fc = _seen(session_id).setdefault("files", {})
                    ck = norm_path or f"__anon_{digest}"
                    fc[ck] = {
                        "digest": digest, "text": "", "raw_body": "",
                        "reads": 1, "stub_hits": 0, "expired": False, "skeleton_only": True,
                    }
                return final_stub, {
                    "gate": "ok",
                    "kind": "file_large_pointer",
                    "digest": _ref_tag,
                    "before_chars": len(result),
                    "after_chars": len(final_stub),
                    "saved_chars": len(result) - len(final_stub),
                    "est_tokens_before": tb,
                    "est_tokens_after": ta,
                    "ms": (time.perf_counter() - t0) * 1000,
                }

    raw_body, prefixes, line_nos, headers, footers = _unwrap_numbered_lines(file_body)
    clean_text, _ = hygiene(raw_body)
    remember(clean_text, session_id, owner=digest)

    fname = os.path.basename(norm_path).lower() if norm_path else ""
    if (fname in _LOCKFILE_NAMES or fname.endswith(".lock")) and len(result) >= _LOCKFILE_MIN_CHARS:
        _lk_ref = _ccr_put(result)
        if _lk_ref:
            lines = file_body.splitlines()
            head_lines = lines[:8]
            tail_lines = lines[-4:] if len(lines) > 12 else []
            body_preview = "\n".join(head_lines + [f"  [... {len(lines) - len(head_lines) - len(tail_lines)} lines collapsed ...]"] + tail_lines)
            stub = (
                f"[@#{_lk_ref.lstrip('#')}]\n"
                f"[tt:lockfile path=\"{norm_path}\" "
                f"({len(lines)}L, {len(result)} chars) — machine-generated lockfile collapsed -> trimtok_retrieve \"#{_lk_ref.lstrip('#')}\"]\n"
                f"{body_preview}"
            )
            final_stub = _pack(stub)
            tb, ta = _tok_pair(result, final_stub)
            if len(final_stub) < len(result) and ta < tb:
                return final_stub, {
                    "gate": "ok",
                    "kind": "lockfile",
                    "digest": _lk_ref.lstrip("#"),
                    "before_chars": len(result),
                    "after_chars": len(final_stub),
                    "saved_chars": len(result) - len(final_stub),
                    "est_tokens_before": tb,
                    "est_tokens_after": ta,
                    "fold_saved": len(result) - len(final_stub),
                    "ms": (time.perf_counter() - t0) * 1000,
                }

    first_line_no = line_nos[0] if line_nos else (offset if offset and offset > 0 else 1)
    n_lines = len(line_nos) if line_nos else (raw_body.count("\n") + 1)
    is_slice = _is_targeted_slice(offset, limit, first_line_no, n_lines)
    is_small = len(result) < min_chars

    with _SEEN_LOCK:
        seen = _seen(session_id)
        file_cache: dict[str, dict] = seen.setdefault("files", {})
        slice_tag = f"::L{first_line_no}+{n_lines}" if is_slice else ""
        cache_key = f"{norm_path}{slice_tag}" if norm_path else f"__anon_{digest}"
        prev_entry = file_cache.get(cache_key)

        # Case A: the same file is read again with identical content.
        if (
            prev_entry is not None
            and prev_entry.get("digest") == digest
            and not prev_entry.get("expired", False)
        ):
            # Anti-poisoning: never answer a stub with another stub — but only once
            # per content digest. The unconditional form oscillated forever
            # (full -> stub -> full -> stub on every re-read), and real logs show
            # 2,848 identical-content re-reads costing 12.1M chars, with the model
            # never learning anything new. After the one escape, the full body is
            # already in the active context, so a stub is the honest answer.
            prev_entry["anti_poison_hits"] = prev_entry.get("anti_poison_hits", 0)
            if (
                prev_entry.get("skeleton_only") or prev_entry.get("stub_hits", 0) >= 1
            ) and prev_entry["anti_poison_hits"] < _ANTI_POISON_MAX:
                prev_entry["anti_poison_hits"] += 1
                prev_entry["skeleton_only"] = False
                prev_entry["stub_hits"] = 0
                return result, {
                    "gate": "passthrough_reference", "digest": digest,
                    "reason": "anti_poison",
                    "anti_poison_hits": prev_entry["anti_poison_hits"],
                    "ms": (time.perf_counter() - t0) * 1000,
                }
            prev_entry["reads"] = prev_entry.get("reads", 1) + 1
            prev_entry["stub_hits"] = prev_entry.get("stub_hits", 0) + 1
            _ref = _ccr_put(result)
            _ref_tag = _ref.lstrip("#") if _ref else digest
            outline = _build_file_outline(raw_body, line_nos=line_nos)
            stub = (
                f"[tt:file_unchanged #{_ref_tag} path=\"{norm_path or 'file'}\" "
                f"({len(result)} chars, {n_lines}L) — identical to prior read in active context]\n"
                f"Outline (read_file offset/limit for exact lines):\n"
                f"{outline}"
            )
            final_stub = _pack(stub)
            tb, ta = _tok_pair(result, final_stub)
            if len(final_stub) < len(result) and ta < tb:
                return final_stub, {
                    "gate": "ok",
                    "kind": "file_cache_hit",
                    "digest": _ref_tag,
                    "before_chars": len(result),
                    "after_chars": len(final_stub),
                    "saved_chars": len(result) - len(final_stub),
                    "est_tokens_before": tb,
                    "est_tokens_after": ta,
                    "fold_saved": len(result) - len(final_stub),
                    "ms": (time.perf_counter() - t0) * 1000,
                }
            # Minimal pointer fallback: outline overhead can exceed savings on small files.
            minimal_stub = _pack(
                f"[tt:file_unchanged #{_ref_tag} path=\"{norm_path or 'file'}\" "
                f"({len(result)} chars, {n_lines}L)]"
            )
            tb2, ta2 = _tok_pair(result, minimal_stub)
            if len(minimal_stub) < len(result) and ta2 < tb2:
                return minimal_stub, {
                    "gate": "ok",
                    "kind": "file_cache_hit",
                    "digest": _ref_tag,
                    "before_chars": len(result),
                    "after_chars": len(minimal_stub),
                    "saved_chars": len(result) - len(minimal_stub),
                    "est_tokens_before": tb2,
                    "est_tokens_after": ta2,
                    "fold_saved": len(result) - len(minimal_stub),
                    "ms": (time.perf_counter() - t0) * 1000,
                }

        # Rule 0: cold targeted slices or small files pass through verbatim on first read.
        if is_small or is_slice:
            if len(file_cache) >= _MAX_FILE_CACHE:
                for _old_key in list(file_cache.keys())[: len(file_cache) - _MAX_FILE_CACHE + 1]:
                    file_cache.pop(_old_key, None)
            file_cache[cache_key] = {
                "digest": digest, "text": result, "raw_body": raw_body,
                "reads": 1, "stub_hits": 0, "expired": False, "skeleton_only": False,
            }
            try:
                _ccr_put(result)
            except Exception:
                pass
            return result, {
                "gate": "passthrough_reference", "digest": digest,
                "reason": "small" if is_small else "targeted_slice",
                "ms": (time.perf_counter() - t0) * 1000,
            }

        # Record the state of this read (first read or a read we did not fold).
        if len(file_cache) >= _MAX_FILE_CACHE:
            for _old_key in list(file_cache.keys())[: len(file_cache) - _MAX_FILE_CACHE + 1]:
                file_cache.pop(_old_key, None)
        file_cache[cache_key] = {
            "digest": digest, "text": result, "raw_body": raw_body,
            "reads": 1, "stub_hits": 0, "expired": False, "skeleton_only": False,
        }

        # Case C: cold large file -> AST skeleton. Fail open on a spent budget.
        budget_left = True
        if deadline is not None:
            try:
                deadline.check()
            except Exception:
                budget_left = False
                bail_reason = "skeleton_budget"
        _ext = (norm_path or "").rsplit(".", 1)[-1].lower() if "." in (norm_path or "") else ""
        if _ext in _TEXT_STRUCT_EXTS:
            min_skel = _NON_CODE_MIN_CHARS
        elif _ext in _CODE_EXTS:
            min_skel = _CODE_SKELETON_MIN_CHARS
        else:
            min_skel = _COLD_READ_SKELETON_MIN_CHARS
        if budget_left and (len(result) >= min_skel or len(raw_body) >= min_skel):
            # Store the body before the marker ships, else it is a dead pointer.
            _sk_ref = _ccr_put(result)
            if not _sk_ref:
                return result, {
                    "gate": "passthrough_reference", "digest": digest,
                    "reason": "ccr_unavailable",
                    "ms": (time.perf_counter() - t0) * 1000,
                }
            # For 4KB-12KB band, protect single-turn comprehension by keeping helpers <=15L
            _is_mid_band = len(raw_body) < _COLD_READ_SKELETON_MIN_CHARS
            skel_body_lines = 15 if _is_mid_band else 8
            try:
                from .policy import fold_min_lines as _fold_min
                _policy_min = _fold_min(level)
                skel_body_lines = (
                    max(15, _policy_min)
                    if (_is_mid_band and level != "aggressive")
                    else _policy_min
                )
            except Exception:
                pass
            focus_lines = None
            if norm_path:
                with _SEEN_LOCK:
                    h_dict = _seen(session_id).get("hotspots", {})
                    if norm_path in h_dict:
                        focus_lines = h_dict[norm_path]
                    else:
                        for hp, lns in h_dict.items():
                            if (
                                norm_path.endswith(hp)
                                or hp.endswith(norm_path)
                                or norm_path.endswith(os.path.normpath(hp))
                            ):
                                focus_lines = lns
                                break
            sk_body, sk_saved, fn_count = smart_skeletonize_code(
                raw_body, ref=f"#{_sk_ref.lstrip('#')}", line_prefixes=prefixes, line_nos=line_nos,
                min_body_lines=skel_body_lines,
                focus_lines=focus_lines,
                deadline=deadline,
            )
            if focus_lines and not (sk_saved > 200 and fn_count > 0):
                # A hotspot range that spans most of the file preserves every body
                # it touches, so the focused skeleton saves nothing. A plain
                # skeleton is strictly better than shipping the file verbatim.
                sk_body, sk_saved, fn_count = smart_skeletonize_code(
                    raw_body, ref=f"#{_sk_ref.lstrip('#')}", line_prefixes=prefixes,
                    line_nos=line_nos, min_body_lines=skel_body_lines,
                    deadline=deadline,
                )
            sk_kind = "file_skeleton"
            _ext = (norm_path or "").rsplit(".", 1)[-1].lower() if "." in (norm_path or "") else ""
            if not (sk_saved > 200 and fn_count > 0) and _ext in _TEXT_STRUCT_EXTS:
                # Non-Python: the AST lane has nothing to say, so fold prose.
                sk_body, sk_saved = fold_text_structure(
                    raw_body, ref=f"#{_sk_ref.lstrip('#')}", line_prefixes=prefixes, line_nos=line_nos,
                )
                fn_count = 1 if sk_saved > 200 else 0
                sk_kind = "file_structure"
            if sk_saved > 200 and fn_count > 0:
                rebuilt = "\n".join(headers + [sk_body] + footers) if (headers or footers) else sk_body
                actual_saved = len(result) - len(rebuilt)
                # The header counts folded lines so the reader knows it is incomplete.
                sk_lines_hidden = max(0, len(raw_body.split("\n")) - len(sk_body.split("\n")))
                head = adaptive_tool_head(max(actual_saved, sk_saved), digest, len(result),
                                          hidden_lines=sk_lines_hidden, hidden_kind="folded",
                                          is_lossless_only=False)
                candidate = _pack(f"{head}\n{rebuilt}" if head else rebuilt)
                tb, ta = _tok_pair(result, candidate)
                if len(candidate) < len(result) and ta < tb:
                    file_cache[cache_key]["skeleton_only"] = True
                    return candidate, {
                        "gate": "ok",
                        "kind": sk_kind,
                        "digest": digest,
                        "before_chars": len(result),
                        "after_chars": len(candidate),
                        "saved_chars": len(result) - len(candidate),
                        "est_tokens_before": tb,
                        "est_tokens_after": ta,
                        "skeleton_saved": len(result) - len(candidate),
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
            else:
                bail_reason = "skeleton_no_gain"

    # JSON: TOON for arrays, minify for objects, both round-trip verified.
    if _ext in ("json",) or (raw_body.lstrip()[:1] in "{[" and _ext in ("json", "jsonl", "")):
        _jbody = raw_body.strip()
        if len(_jbody) >= 512:
            _jcand, _jkind = None, ""
            if toon_enabled:
                try:
                    from .toon_codec import fold_json_to_toon as _fold_toon, encode_rows_to_toon as _encode_rows
                    _t = _fold_toon(_jbody)
                    if _t != _jbody and len(_t) < len(_jbody):
                        _jcand, _jkind = _t, "file_toon"
                    elif _jbody.startswith("[") and len(_jbody) <= 65536:
                        _rows = fast_json_loads(_jbody)
                        _enc = _encode_rows(_rows) if isinstance(_rows, list) else None
                        if _enc is not None and len(_enc[0]) < len(_jbody):
                            _jcand, _jkind = _enc[0], "file_toon"
                except Exception:
                    pass
            if _jcand is None:
                try:
                    from .json_envelope import fold_envelope_array as _fold_env
                    _e = _fold_env(_jbody)
                    if _e is not None and len(_e[0]) < len(_jbody):
                        _jcand, _jkind = _e[0], "file_envelope"
                except Exception:
                    pass
            if _jcand is None:
                try:
                    from .dedup import minify_json as _minify_json
                except Exception:
                    try:
                        from dedup import minify_json as _minify_json  # type: ignore
                    except Exception:
                        _minify_json = None  # type: ignore
                try:
                    if _minify_json is not None:
                        _m, _msaved = _minify_json(_jbody)
                        if _msaved >= 40 and len(_m) < len(_jbody):
                            _jcand, _jkind = _m, "file_json_min"
                except Exception:
                    pass
            if _jcand is not None:
                _jout = _jcand
                # Output is not byte-identical: ship a #ref or stay verbatim.
                _jref = _ccr_put(result)
                if not _jref:
                    _jcand = None
                else:
                    _jhead = adaptive_tool_head(
                        len(result) - len(_jout), _jref.lstrip("#"), len(result),
                        is_lossless_only=False,
                    )
                    _jcand_full = _pack(f"{_jhead}\n{_jout}" if _jhead else _jout)
                    _tb, _ta = _tok_pair(result, _jcand_full)
                    if len(_jcand_full) < len(result) and _ta < _tb:
                        with _SEEN_LOCK:
                            fc_j = _seen(session_id).setdefault("files", {})
                            if cache_key in fc_j:
                                fc_j[cache_key]["skeleton_only"] = True
                        return _jcand_full, {
                            "gate": "ok",
                            "kind": _jkind,
                            "digest": _jref.lstrip("#"),
                            "before_chars": len(result),
                            "after_chars": len(_jcand_full),
                            "saved_chars": len(result) - len(_jcand_full),
                            "est_tokens_before": _tb,
                            "est_tokens_after": _ta,
                            "toon_saved": len(result) - len(_jcand_full) if _jkind in ("file_toon", "file_envelope") else 0,
                            "toon_used": _jkind in ("file_toon", "file_envelope"),
                            "toon_kind": _jkind,
                            "minify_saved": len(result) - len(_jcand_full) if _jkind == "file_json_min" else 0,
                            "ms": (time.perf_counter() - t0) * 1000,
                        }

    # A2 cold bail: only skeleton_no_gain at/above the legacy 12k cold-read
    # threshold ships outline+ref. Sub-12k and below-min reads keep their
    # historical verbatim contracts (mid-band helpers, targeted small reads,
    # UTF-8 safety probes) — only a genuinely large cold read collapses.
    if (
        bail_reason == "skeleton_no_gain"
        and len(result) >= _COLD_READ_SKELETON_MIN_CHARS
        and not is_slice and not is_small
    ):
        try:
            _bref = _ccr_put(result)
        except Exception:
            _bref = ""
        if _bref:
            _outline = _build_file_outline(raw_body, line_nos=line_nos)
            _stub_body = (
                f"[tt:file_outline {_bref} path=\"{norm_path or 'file'}\" "
                f"({len(result)} chars, {n_lines}L)]\n{_outline}"
            )
            _bstub = _pack(_stub_body)
            if len(_bstub) < len(result):
                _btb, _bta = _tok_pair(result, _bstub)
                if _bta < _btb:
                    return _bstub, {
                        "gate": "ok",
                        "kind": "file_outline",
                        "digest": _bref.lstrip("#"),
                        "ccr_ref": _bref,
                        "before_chars": len(result),
                        "after_chars": len(_bstub),
                        "saved_chars": len(result) - len(_bstub),
                        "est_tokens_before": _btb,
                        "est_tokens_after": _bta,
                        "reason": bail_reason,
                        "ms": (time.perf_counter() - t0) * 1000,
                    }
    return result, {
        "gate": "passthrough_reference", "digest": digest,
        "reason": bail_reason,
        "ms": (time.perf_counter() - t0) * 1000,
    }

