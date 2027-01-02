"""Antigravity PreToolUse Read Gate for Trimtok (Skeleton, Lockfile, Spill & Dedupe).

Protects context on `read_file` / `view_file` while keeping 100% full-resolution
bypass for media/vision/binary files and single-turn comprehension for code:
  * Media/binary/vision bypass (0 interference with images, PDFs, audio, video).
  * High-noise lockfile & minified bundle gate: stores full file in CCR and returns
    a compact 8L head / 4L tail preview + CCR ref once (repeat allows raw read).
  * Giant single-line spill guard (>20 KB on any inspected line): stores full file
    in CCR and denies once with ByteOffset / trimtok_retrieve guidance.
  * Contiguous-union & sub-slice duplicate read dedupe within recent steps
    (auto-invalidated on file write/edit and on /compact).
  * Whole-file Auto-Skeleton Gate (>=32 KB & >=800 lines for code, or >=32 KB for
    large JSON/YAML/TOML/Markdown outlines) with CCR ref and repeat-to-override.

Kill switches: TRIMTOK_AGY_DISABLE=1, TRIMTOK_AGY_READ_GATE=0, TRIMTOK_AGY_DEDUPE=0.
"""

from __future__ import annotations

import ast
import json
import os
import pathlib
import re
import sys
import time
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from agy_common import (  # noqa: E402
    FileLock,
    MAX_TRACKED_READS,
    conv_state_path,
    emit_json,
    env_bool,
    env_int,
    is_disabled,
    load_json_dict,
    log_agy_event,
    parse_conv_state,
    resolve_ccr_dir,
    resolve_step_index,
    resolve_tool_path,
    save_conv_state,
)

SKIP_MEDIA_BINARY_EXTS = frozenset(
    {
        # Images & Vision inputs (always full-resolution passthrough)
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".tif", ".tiff",
        ".avif", ".heic", ".heif", ".psd", ".ai", ".eps", ".raw", ".cr2", ".nef", ".dng",
        # Documents, Audio, Video
        ".pdf", ".mp4", ".mov", ".webm", ".avi", ".mkv", ".mp3", ".wav", ".flac", ".ogg",
        # 3D, Fonts, Archives, Executables, Databases, ML Weights
        ".glb", ".gltf", ".fbx", ".blend", ".obj", ".stl", ".woff", ".woff2", ".ttf", ".otf",
        ".zip", ".7z", ".rar", ".tar", ".gz", ".xz", ".bz2", ".zst",
        ".exe", ".dll", ".pyd", ".so", ".dylib", ".wasm", ".bin", ".pdb",
        ".sqlite", ".sqlite3", ".db", ".pb", ".parquet", ".arrow",
        ".npy", ".npz", ".pt", ".pth", ".onnx", ".safetensors", ".gguf",
    }
)

HIGH_NOISE_FILENAMES = frozenset(
    {
        "package-lock.json",
        "cargo.lock",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
        "poetry.lock",
        "composer.lock",
        "gemfile.lock",
    }
)
HIGH_NOISE_SUFFIXES = (".min.js", ".min.css", ".map")

CODE_EXTS = frozenset(
    {
        ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
        ".go", ".rs", ".java", ".kt", ".cs", ".cpp", ".cc", ".cxx", ".c", ".h", ".hpp",
        ".rb", ".php", ".swift", ".ps1", ".sh", ".bash", ".zsh", ".sql",
    }
)
STRUCTURED_EXTS = frozenset({".json", ".yaml", ".yml", ".toml", ".md", ".markdown"})

_GENERIC_SYM_RE = re.compile(
    r"^(?P<indent>[ \t]*)"
    r"(?:export\s+(?:default\s+)?)?"
    r"(?:pub(?:\([^)]*\))?\s+)?"
    r"(?:public|private|protected|internal|static|async|abstract|final|override|virtual|inline|extern|const)?\s*"
    r"(?:class|interface|struct|enum|trait|impl|type|func|fn|function|def|module|namespace)\s+"
    r"[A-Za-z_][A-Za-z0-9_<>,\s:.()*&\[\]-]{0,90}"
)
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_YAML_TOP_KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*:(?:\s|$)")
_TOML_SECTION_RE = re.compile(r"^\s*(\[\[?[^\[\]]+\]\]?)\s*$")
_JSON_KEY_RE = re.compile(r'^([ \t]*)"((?:\\.|[^"\\])+)"\s*:')


def _is_high_noise_file(path: pathlib.Path) -> bool:
    """Return True if path is a lockfile or minified bundle."""
    name = path.name.lower()
    return name in HIGH_NOISE_FILENAMES or name.endswith(HIGH_NOISE_SUFFIXES)


def _store_in_ccr(text: str) -> str:
    """Best-effort store text in Trimtok CCR and return its #ref alias."""
    try:
        resolve_ccr_dir()
        from trimtok import ccr

        return ccr.put(text) or ""
    except Exception:
        return ""


def _inspect_slice_metrics(
    path: pathlib.Path,
    start_line: int,
    req_end: int | None,
    max_scan_lines: int = 800,
) -> tuple[int, int, int, int]:
    """Scan up to max_scan_lines of [start_line..req_end] and return (eff_end, max_line_bytes, max_line_no, slice_bytes)."""
    hard_end = req_end if req_end is not None else (start_line + max_scan_lines - 1)
    eff_end = start_line - 1
    max_line_bytes = 0
    max_line_no = start_line
    slice_bytes = 0
    with path.open("rb") as fh:
        for idx, raw_line in enumerate(fh, 1):
            if idx < start_line:
                continue
            eff_end = idx
            llen = len(raw_line)
            slice_bytes += llen
            if llen > max_line_bytes:
                max_line_bytes = llen
                max_line_no = idx
            if idx >= hard_end:
                break
    return max(start_line, eff_end), max_line_bytes, max_line_no, slice_bytes


def _find_covering_read(
    seen: dict[str, Any],
    norm_path: str,
    start_line: int,
    eff_end: int,
    mtime_ns: int,
    step_idx: int,
    dup_window: int,
) -> tuple[str, dict[str, Any]] | None:
    """Find an exact, strictly-containing, or contiguous-union unchanged slice read recently."""
    exact_key = f"{norm_path}|{start_line}|{eff_end}"
    prev = seen.get(exact_key)
    if (
        isinstance(prev, dict)
        and prev.get("mtime_ns") == mtime_ns
        and 0 <= (step_idx - int(prev.get("step", -999))) <= dup_window
    ):
        return exact_key, prev

    prefix = f"{norm_path}|"
    intervals: list[tuple[int, int, str, dict[str, Any]]] = []
    for k, entry in seen.items():
        if not k.startswith(prefix) or not isinstance(entry, dict):
            continue
        if entry.get("mtime_ns") != mtime_ns:
            continue
        if not (0 <= (step_idx - int(entry.get("step", -999))) <= dup_window):
            continue
        parts = k[len(prefix) :].split("|")
        if len(parts) != 2:
            continue
        try:
            prev_s, prev_e = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if prev_s <= start_line and prev_e >= eff_end:
            return k, entry
        if prev_e >= start_line - 1 and prev_s <= eff_end + 1:
            intervals.append((prev_s, prev_e, k, entry))

    if len(intervals) >= 2:
        intervals.sort(key=lambda item: (item[0], -item[1]))
        cov_s, cov_e = intervals[0][0], intervals[0][1]
        covering: list[tuple[str, dict[str, Any]]] = [(intervals[0][2], intervals[0][3])]
        for s_i, e_i, k_i, ent_i in intervals[1:]:
            if s_i <= cov_e + 1:
                if e_i > cov_e:
                    cov_e = e_i
                    covering.append((k_i, ent_i))
            else:
                if cov_s <= start_line and cov_e >= eff_end:
                    break
                cov_s, cov_e = s_i, e_i
                covering = [(k_i, ent_i)]
        if cov_s <= start_line and cov_e >= eff_end:
            any_warned = any(ent.get("warned", False) for _, ent in covering)
            anchor_k, anchor_ent = covering[0]
            return anchor_k, ({**anchor_ent, "warned": True} if any_warned else anchor_ent)
    return None


def _python_outline(text: str) -> list[str]:
    """Extract top-level classes and functions with line ranges from Python source."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            end = getattr(node, "end_lineno", node.lineno)
            out.append(f"L{node.lineno}-{end}: class {node.name}")
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    send = getattr(sub, "end_lineno", sub.lineno)
                    prefix = "async def" if isinstance(sub, ast.AsyncFunctionDef) else "def"
                    out.append(f"  L{sub.lineno}-{send}: {prefix} {sub.name}(...)")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = getattr(node, "end_lineno", node.lineno)
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            out.append(f"L{node.lineno}-{end}: {prefix} {node.name}(...)")
    return out


def _is_recent_skeleton_followup(
    seen: dict[str, Any],
    norm_path: str,
    mtime_ns: int,
    now_secs: float,
    window_s: float = 300.0,
) -> bool:
    """Return True when a recent skeleton denial for norm_path matches mtime_ns within window_s."""
    sk = seen.get(f"skel:{norm_path}")
    if not isinstance(sk, dict) or sk.get("mtime_ns") != mtime_ns:
        return False
    try:
        age = int(now_secs) - int(float(sk.get("ts", 0.0)))
    except (TypeError, ValueError):
        return False
    return 0 <= age <= int(window_s)


def _slice_char_count(path: pathlib.Path, start_line: int, eff_end: int) -> int:
    """Count decoded UTF-8 characters (with replacement) for [start_line..eff_end]."""
    total = 0
    with path.open("rb") as fh:
        for idx, raw_line in enumerate(fh, 1):
            if idx < start_line:
                continue
            total += len(raw_line.decode("utf-8", errors="replace"))
            if idx >= eff_end:
                break
    return total


def _find_brace_end(lines: list[str], start_line: int, max_lookahead: int = 5) -> int | None:
    """Find closing brace line for a block opened on or shortly after start_line."""
    n = len(lines)
    depth = 0
    opened = False
    in_quote: str | None = None
    in_block_comment = False
    for idx in range(start_line - 1, n):
        if not opened and idx >= start_line - 1 + max_lookahead:
            return None
        line = lines[idx]
        i = 0
        llen = len(line)
        while i < llen:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < llen else ""
            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue
            if in_quote is not None:
                if ch == "\\":
                    i += 2
                    continue
                if ch == in_quote:
                    in_quote = None
                i += 1
                continue
            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block_comment = True
                i += 2
                continue
            if ch in ('"', "'", "`"):
                in_quote = ch
                i += 1
                continue
            if ch == "{":
                depth += 1
                opened = True
            elif ch == "}" and opened:
                depth -= 1
                if depth == 0:
                    return idx + 1
            elif ch == ";" and not opened:
                return None
            i += 1
    return None


def _generic_outline(lines: list[str]) -> list[str]:
    """Extract language-agnostic symbol headers with L{start}-{end} ({n}L) spans."""
    syms: list[tuple[int, int, str]] = []
    for idx, line in enumerate(lines, 1):
        m = _GENERIC_SYM_RE.match(line)
        if m:
            ind_width = len(m.group("indent").expandtabs(4))
            sig = line.strip()
            if len(sig) > 100:
                sig = sig[:97] + "..."
            syms.append((idx, ind_width, sig))
    eof = len(lines)
    out: list[str] = []
    for i, (start, ind_width, sig) in enumerate(syms):
        end: int | None = _find_brace_end(lines, start)
        if end is None:
            end = eof
            for next_start, next_ind, _ in syms[i + 1 :]:
                if next_ind <= ind_width:
                    end = max(start, next_start - 1)
                    break
        else:
            end = max(start, min(end, eof))
        prefix = "  " if ind_width >= 2 else ""
        span = end - start + 1
        out.append(f"{prefix}L{start}-{end} ({span}L): {sig}")
    return out


def _structured_outline(path: pathlib.Path, text: str, lines: list[str]) -> list[str]:
    """Extract compact structural outline with L{start}-{end} spans for Markdown, JSON, YAML, or TOML."""
    ext = path.suffix.lower()
    eof = len(lines)
    out: list[str] = []
    if ext in {".md", ".markdown"}:
        headings: list[tuple[int, int, str]] = []
        in_fence = False
        for idx, line in enumerate(lines, 1):
            if line.lstrip().startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            m = _MD_HEADING_RE.match(line)
            if m:
                headings.append((idx, len(m.group(1)), m.group(2)[:90]))
        for i, (s, level, title) in enumerate(headings):
            e = eof
            for next_s, next_level, _ in headings[i + 1 :]:
                if next_level <= level:
                    e = max(s, next_s - 1)
                    break
            out.append(f"L{s}-{e}: {'#' * level} {title}")
        return out
    if ext == ".json":
        obj: Any = None
        parsed = False
        try:
            obj = json.loads(text)
            parsed = True
        except Exception:
            pass
        if parsed and isinstance(obj, list):
            out.append(f"Array[{len(obj)}]")
            if obj and isinstance(obj[0], dict):
                out.append(f"  item[0] keys: {', '.join(list(obj[0].keys())[:20])}")
            return out
        first_non_ws = text.lstrip()[:1]
        if first_non_ws == "{":
            raw_keys: list[tuple[int, int, str]] = []
            for idx, line in enumerate(lines, 1):
                m = _JSON_KEY_RE.match(line)
                if m:
                    ind_len = len(m.group(1).expandtabs(4))
                    raw_keys.append((idx, ind_len, m.group(2)))
            if raw_keys:
                indented = [ind for _, ind, _ in raw_keys if ind > 0]
                target_ind = min(indented) if indented else 0
                top_keys = [(idx, k) for idx, ind, k in raw_keys if ind == target_ind]
                for i, (s, k) in enumerate(top_keys[:80]):
                    e = max(s, top_keys[i + 1][0] - 1) if i + 1 < len(top_keys) else eof
                    if parsed and isinstance(obj, dict) and k in obj:
                        v = obj[k]
                        vtype = type(v).__name__
                        extra = f"({len(v)})" if isinstance(v, (list, dict, str)) else ""
                        out.append(f'L{s}-{e}: "{k}": {vtype}{extra}')
                    else:
                        out.append(f'L{s}-{e}: "{k}"')
                if len(top_keys) > 80:
                    out.append(f"  ... (+{len(top_keys) - 80} more keys)")
                return out
        if parsed and isinstance(obj, dict):
            for k, v in list(obj.items())[:80]:
                vtype = type(v).__name__
                extra = f"({len(v)})" if isinstance(v, (list, dict, str)) else ""
                out.append(f'  "{k}": {vtype}{extra}')
            if len(obj) > 80:
                out.append(f"  ... (+{len(obj) - 80} more keys)")
        return out
    if ext in {".yaml", ".yml"}:
        entries: list[tuple[int, str]] = []
        for idx, line in enumerate(lines, 1):
            m = _YAML_TOP_KEY_RE.match(line)
            if m:
                entries.append((idx, m.group(1)))
        for i, (s, key) in enumerate(entries):
            e = max(s, entries[i + 1][0] - 1) if i + 1 < len(entries) else eof
            out.append(f"L{s}-{e}: {key}:")
        return out
    if ext == ".toml":
        sections: list[tuple[int, str]] = []
        for idx, line in enumerate(lines, 1):
            m = _TOML_SECTION_RE.match(line)
            if m:
                sections.append((idx, m.group(1)))
        for i, (s, sec) in enumerate(sections):
            e = max(s, sections[i + 1][0] - 1) if i + 1 < len(sections) else eof
            out.append(f"L{s}-{e}: {sec}")
        return out
    return out


def _build_skeleton_reason(path: pathlib.Path, text: str, lines: list[str], max_reason_chars: int) -> str | None:
    """Build a compact skeleton/outline denial message backed by a CCR ref."""
    ext = path.suffix.lower()
    if ext == ".py":
        outline = _python_outline(text)
    elif ext in CODE_EXTS:
        outline = _generic_outline(lines)
    elif ext in STRUCTURED_EXTS:
        outline = _structured_outline(path, text, lines)
    else:
        return None

    body = ""
    if len(outline) >= 3:
        body = "\n".join(outline)
    elif ext in CODE_EXTS:
        try:
            if ext == ".py":
                from trimtok.pruners.skeleton import smart_skeletonize_code

                skel, saved, _folded = smart_skeletonize_code(
                    text,
                    min_body_lines=15,
                    arg_style="agy",
                )
                if saved > 0 and skel and len(skel) < len(text) * 0.65:
                    body = skel
            else:
                import trimtok

                skel = trimtok.skeletonize_code(text, max_body_lines=2)
                if skel and len(skel) < len(text) * 0.65:
                    body = skel
        except Exception:
            pass

    if not body:
        return None

    ref = _store_in_ccr(text)
    approx_tokens = len(text) // 4
    header = (
        f"[trimtok auto-skeleton] {path.name} ({len(lines)} lines, {len(text) / 1024:.1f} KB, ~{approx_tokens:,} tokens)\n"
        "Whole-file read intercepted to save context. Request targeted <=150L slices via read_file(StartLine=..., EndLine=...), "
        "or repeat the same read_file call once to read raw."
    )
    footer = f"\nCCR ref: {ref}" if ref else ""
    budget = max(800, max_reason_chars - len(header) - len(footer) - 64)
    if len(body) > budget:
        body = body[:budget].rstrip() + "\n... [outline truncated; use StartLine/EndLine to inspect]"

    reason = f"{header}\n\n{body}{footer}"
    if len(reason) >= len(text) * 0.65:
        return None
    return reason


def _build_lockfile_reason(path: pathlib.Path, text: str, lines: list[str]) -> str:
    """Build an 8L-head / 4L-tail preview backed by CCR for lockfiles and minified bundles."""
    ref = _store_in_ccr(text)
    head = "\n".join(ln[:160] for ln in lines[:8])
    tail = "\n".join(ln[:160] for ln in lines[-4:]) if len(lines) > 12 else ""
    omitted = max(0, len(lines) - 12)
    preview = f"{head}\n... [{omitted:,} lines omitted] ...\n{tail}" if tail else head
    footer = f"\nCCR ref: {ref}" if ref else ""
    return (
        f"[trimtok lockfile gate] {path.name} ({len(lines):,} lines, {len(text) / 1024:.1f} KB) "
        "is a high-noise lockfile or minified bundle.\n"
        "Use targeted grep_search or trimtok_retrieve instead, or retry once to read raw.\n\n"
        f"{preview}{footer}"
    )


def _extract_ccr_ref(reason: str) -> str:
    """Extract the trailing `CCR ref: #...` token from a read-gate denial message."""
    marker = "CCR ref: "
    idx = reason.rfind(marker)
    if idx < 0:
        return ""
    return reason[idx + len(marker) :].strip().split()[0] if reason[idx + len(marker) :].strip() else ""


def handle_pre_read(payload: dict[str, Any]) -> dict[str, Any]:
    """Evaluate a PreToolUse read_file/view_file call and return allow or deny."""
    allow: dict[str, Any] = {"decision": "allow"}
    if is_disabled("TRIMTOK_AGY_READ_GATE"):
        return allow

    call = payload.get("toolCall") or {}
    name = str(call.get("name") or "")
    if name not in {"read_file", "view_file"}:
        return allow

    args = call.get("args") or {}
    if not isinstance(args, dict):
        return allow

    # Never interfere with ByteOffset / ContentOffset continuation reads.
    if args.get("ByteOffset") is not None or args.get("ContentOffset") is not None:
        return allow

    raw_path = str(args.get("Path") or args.get("AbsolutePath") or args.get("path") or "").strip()
    if not raw_path:
        return allow
    resolved = resolve_tool_path(raw_path, payload)
    path = pathlib.Path(resolved)
    if not path.is_file():
        return allow

    ext = path.suffix.lower()
    if ext in SKIP_MEDIA_BINARY_EXTS:
        return allow

    started = time.perf_counter()
    min_bytes = env_int("TRIMTOK_AGY_READ_MIN_BYTES", 32_768, min_val=1024)
    min_lines = env_int("TRIMTOK_AGY_READ_MIN_LINES", 800, min_val=50)
    max_reason_chars = env_int("TRIMTOK_AGY_READ_MAX_CHARS", 5500, min_val=800)
    single_line_limit = env_int("TRIMTOK_AGY_SINGLE_LINE_BYTES", 20_480, min_val=2048)
    dup_window = env_int("TRIMTOK_AGY_DUP_WINDOW", 15, min_val=1)
    dedupe_enabled = env_bool("TRIMTOK_AGY_DEDUPE", True)

    try:
        st = path.stat()
        file_size = st.st_size
        mtime_ns = st.st_mtime_ns
    except OSError:
        return allow

    conv_id = str(payload.get("conversationId") or "").strip() or "__default__"
    step_idx_raw = payload.get("stepIdx")
    norm_path = os.path.normcase(os.path.abspath(str(path)))
    cpath = conv_state_path(conv_id)

    with FileLock(str(cpath) + ".lock"):
        _st = parse_conv_state(load_json_dict(cpath))
        step_idx = resolve_step_index(_st, step_idx_raw)
        save_conv_state(cpath, _st)

    start_val = args.get("StartLine") if args.get("StartLine") is not None else args.get("start_line")
    end_val = args.get("EndLine") if args.get("EndLine") is not None else args.get("end_line")
    is_bounded = start_val is not None or end_val is not None
    try:
        start_line = max(1, int(start_val)) if start_val is not None else 1
    except (TypeError, ValueError):
        start_line = 1
    try:
        req_end = int(end_val) if end_val is not None else None
    except (TypeError, ValueError):
        req_end = None
    if req_end is not None and req_end < start_line:
        return allow

    # 1. High-noise lockfile & minified bundle gate (>= 4 KB)
    noise_retry = False
    if _is_high_noise_file(path) and file_size >= 4096:
        noise_key = f"noise:{norm_path}"
        with FileLock(str(cpath) + ".lock"):
            state = parse_conv_state(load_json_dict(cpath))
            seen = state["seen_reads"]
            prev_n = seen.get(noise_key)
            is_retry = (
                isinstance(prev_n, dict)
                and prev_n.get("mtime_ns") == mtime_ns
                and prev_n.get("warned", False)
                and (
                    step_idx is None
                    or 0 <= (step_idx - int(prev_n.get("step", -999))) <= dup_window
                )
            )
            if not is_retry:
                seen[noise_key] = {"mtime_ns": mtime_ns, "step": step_idx or 0, "warned": True}
            else:
                seen.pop(noise_key, None)
            state["seen_reads"] = seen
            save_conv_state(cpath, state)
        noise_retry = is_retry
        if not is_retry:
            text = path.read_text(encoding="utf-8", errors="replace")
            reason = _build_lockfile_reason(path, text, text.splitlines())
            log_agy_event(
                hook="tool",
                cmd="read_file",
                gate="ok",
                before=len(text),
                after=len(reason),
                ms=(time.perf_counter() - started) * 1000.0,
                kind="lockfile_gate",
                shape="lockfile",
                ref=_extract_ccr_ref(reason),
            )
            return {"decision": "deny", "reason": reason}

    eff_end, max_line_bytes, max_line_no, slice_bytes = _inspect_slice_metrics(path, start_line, req_end)

    # 2. Giant single-line spill guard (>20 KB on any inspected line)
    single_line_retry = False
    if max_line_bytes > single_line_limit and not noise_retry:
        sl_key = f"single_line:{norm_path}|{start_line}"
        with FileLock(str(cpath) + ".lock"):
            state = parse_conv_state(load_json_dict(cpath))
            seen = state["seen_reads"]
            prev_sl = seen.get(sl_key)
            is_retry = (
                isinstance(prev_sl, dict)
                and prev_sl.get("mtime_ns") == mtime_ns
                and prev_sl.get("warned", False)
                and (
                    step_idx is None
                    or 0 <= (step_idx - int(prev_sl.get("step", -999))) <= dup_window
                )
            )
            if not is_retry:
                seen[sl_key] = {"mtime_ns": mtime_ns, "step": step_idx or 0, "warned": True}
            else:
                seen.pop(sl_key, None)
                single_line_retry = True
            state["seen_reads"] = seen
            save_conv_state(cpath, state)
        if not is_retry:
            kb = max_line_bytes / 1024.0
            ref = ""
            if file_size <= 2_000_000:
                ref = _store_in_ccr(path.read_text(encoding="utf-8", errors="replace"))
            footer = f" CCR ref: {ref}" if ref else ""
            reason = (
                f"[trimtok spill guard] Line {max_line_no} of {path.name} is a single {kb:.1f} KB line "
                "(minified file or spilled tool output). Use ByteOffset, filter with Python/grep_search, "
                f"or retry once to read raw.{footer}"
            )
            log_agy_event(
                hook="tool",
                cmd="read_file",
                gate="ok",
                # read_file caps a single read window at 46,080 bytes; do not inflate savings past that.
                before=min(max_line_bytes, 46_080),
                after=len(reason),
                ms=(time.perf_counter() - started) * 1000.0,
                kind="single_line_guard",
                shape="dense",
                ref=ref,
            )
            return {"decision": "deny", "reason": reason}

    # 3. Contiguous-union & sub-slice duplicate read dedupe
    followup_chars: int | None = None
    if dedupe_enabled:
        read_key = f"{norm_path}|{start_line}|{eff_end}"
        dup_deny: dict[str, Any] | None = None
        dedupe_override = False
        with FileLock(str(cpath) + ".lock"):
            state = parse_conv_state(load_json_dict(cpath))
            seen = state["seen_reads"]
            match = _find_covering_read(seen, norm_path, start_line, eff_end, mtime_ns, step_idx, dup_window)
            if match is not None:
                matched_key, prev = match
                if matched_key == read_key:
                    if not prev.get("warned", False):
                        prev["warned"] = True
                        seen[matched_key] = prev
                        dup_deny = {
                            "decision": "deny",
                            "reason": (
                                f"[trimtok read dedupe] Unchanged lines {start_line}-{eff_end} of {path.name} "
                                "were just read recently and are already in active context. "
                                "Reuse them, read a different range, or retry once if needed."
                            ),
                        }
                    else:
                        dedupe_override = True
                else:
                    subwarn_key = f"subwarn:{norm_path}|{start_line}|{eff_end}"
                    prev_sw = seen.get(subwarn_key)
                    already = (
                        isinstance(prev_sw, dict)
                        and prev_sw.get("mtime_ns") == mtime_ns
                        and prev_sw.get("warned", False)
                        and 0 <= (step_idx - int(prev_sw.get("step", -999))) <= dup_window
                    )
                    if not already:
                        seen[subwarn_key] = {"mtime_ns": mtime_ns, "step": step_idx, "warned": True}
                        dup_deny = {
                            "decision": "deny",
                            "reason": (
                                f"[trimtok read dedupe] Unchanged lines {start_line}-{eff_end} of {path.name} "
                                "are already covered by recent reads in active context. "
                                "Reuse them, read a different range, or retry once if needed."
                            ),
                        }
                    else:
                        seen.pop(subwarn_key, None)
                        dedupe_override = True

            if dup_deny is None and is_bounded:
                if _is_recent_skeleton_followup(seen, norm_path, mtime_ns, time.time(), 300.0):
                    followup_chars = _slice_char_count(path, start_line, eff_end)
                seen[read_key] = {"mtime_ns": mtime_ns, "step": step_idx, "warned": False}
                if len(seen) > MAX_TRACKED_READS:
                    sorted_k = sorted(seen.keys(), key=lambda k: int((seen[k] or {}).get("step", 0)))
                    for old_k in sorted_k[:-MAX_TRACKED_READS]:
                        seen.pop(old_k, None)
            state["seen_reads"] = seen
            save_conv_state(cpath, state)

        if dup_deny is not None:
            log_agy_event(
                hook="tool",
                cmd="read_file",
                gate="ok",
                before=max(1, slice_bytes),
                after=len(dup_deny["reason"]),
                ms=(time.perf_counter() - started) * 1000.0,
                kind="read_dedupe",
                shape="dedupe",
            )
            return dup_deny
        if dedupe_override:
            log_agy_event(
                hook="tool",
                cmd="read_file",
                gate="override_repeat",
                before=max(1, slice_bytes),
                after=max(1, slice_bytes),
                ms=(time.perf_counter() - started) * 1000.0,
                kind="read_dedupe_override",
                shape="dedupe",
            )

    # 4. Whole-file Auto-Skeleton Gate (unbounded reads only)
    if (
        not is_bounded
        and not noise_retry
        and not single_line_retry
        and (ext in CODE_EXTS or ext in STRUCTURED_EXTS)
        and file_size >= min_bytes
    ):
        skel_key = f"skel:{norm_path}"
        is_skel_retry = False
        with FileLock(str(cpath) + ".lock"):
            state = parse_conv_state(load_json_dict(cpath))
            seen = state["seen_reads"]
            prev_sk = seen.get(skel_key)
            if (
                isinstance(prev_sk, dict)
                and prev_sk.get("mtime_ns") == mtime_ns
                and (time.time() - float(prev_sk.get("ts", 0.0))) <= 60.0
            ):
                seen.pop(skel_key, None)
                state["seen_reads"] = seen
                save_conv_state(cpath, state)
                is_skel_retry = True

        if is_skel_retry:
            log_agy_event(
                hook="tool",
                cmd="read_file",
                gate="override_repeat",
                before=file_size,
                after=file_size,
                ms=(time.perf_counter() - started) * 1000.0,
                shape="code",
                reason="repeat_within_60s",
            )
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
            lines = text.splitlines()
            if ext in STRUCTURED_EXTS or len(lines) >= min_lines:
                reason = _build_skeleton_reason(path, text, lines, max_reason_chars)
                if reason:
                    with FileLock(str(cpath) + ".lock"):
                        state = parse_conv_state(load_json_dict(cpath))
                        state["seen_reads"][skel_key] = {
                            "mtime_ns": mtime_ns,
                            "step": step_idx,
                            "ts": time.time(),
                        }
                        save_conv_state(cpath, state)
                    log_agy_event(
                        hook="tool",
                        cmd="read_file",
                        gate="ok",
                        before=len(text),
                        after=len(reason),
                        ms=(time.perf_counter() - started) * 1000.0,
                        kind="file_skeleton",
                        shape="code" if ext in CODE_EXTS else "structured",
                        ref=_extract_ccr_ref(reason),
                    )
                    return {"decision": "deny", "reason": reason}

    # Record successful unbounded read in dedupe tracker.
    if dedupe_enabled and not is_bounded:
        read_key = f"{norm_path}|{start_line}|{eff_end}"
        with FileLock(str(cpath) + ".lock"):
            state = parse_conv_state(load_json_dict(cpath))
            seen = state["seen_reads"]
            seen[read_key] = {"mtime_ns": mtime_ns, "step": step_idx, "warned": False}
            if len(seen) > MAX_TRACKED_READS:
                sorted_k = sorted(seen.keys(), key=lambda k: int((seen[k] or {}).get("step", 0)))
                for old_k in sorted_k[:-MAX_TRACKED_READS]:
                    seen.pop(old_k, None)
            state["seen_reads"] = seen
            save_conv_state(cpath, state)

    if followup_chars is not None:
        log_agy_event(
            hook="retrieve_out",
            cmd="read_file_followup",
            gate="followup",
            before=followup_chars,
            after=followup_chars,
            ms=(time.perf_counter() - started) * 1000.0,
            kind="skeleton_followup",
            shape="code" if ext in CODE_EXTS else "structured",
        )

    return allow


def main() -> int:
    """Entrypoint for Antigravity PreToolUse read_file/view_file hook (always fail-open)."""
    allow = {"decision": "allow"}
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            emit_json(allow)
            return 0
        emit_json(handle_pre_read(data))
        return 0
    except Exception:
        emit_json(allow)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
