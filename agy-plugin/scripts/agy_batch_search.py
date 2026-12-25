"""Concurrent read-only batch search engine for the Trimtok Antigravity plugin.

Runs up to 20 heterogeneous queries (`text`, `regex`, `glob`, read-only `git`)
in parallel with water-fill byte budgets, a hard <=8,800 UTF-8 byte inline cap,
and lossless CCR persistence when output is truncated.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import fnmatch
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from agy_common import env_int, log_agy_event  # noqa: E402

MAX_QUERIES = 20
MAX_WORKERS = 6
DEFAULT_MAX_BYTES = 8800
DEFAULT_MAX_RESULTS = 40
HARD_MAX_RESULTS = 200
PER_QUERY_TIMEOUT_SEC = 15

VALID_TYPES = frozenset({"text", "regex", "glob", "git"})
VALID_OUTPUT_MODES = frozenset({"content", "files_with_matches", "count"})
ALLOWED_GIT_SUBCMDS = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "branch",
        "rev-parse",
        "ls-files",
        "ls-tree",
        "blame",
        "shortlog",
        "describe",
        "tag",
        "remote",
        "grep",
        "rev-list",
        "cat-file",
    }
)
FORBIDDEN_GIT_FLAGS: dict[str, frozenset[str]] = {
    "tag": frozenset({"-d", "--delete", "-a", "--annotate", "-s", "--sign", "-f", "--force", "-m", "-F"}),
    "branch": frozenset({"-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "-f", "--force", "--set-upstream-to", "-u", "--unset-upstream"}),
    "remote": frozenset({"add", "remove", "rm", "rename", "set-url", "set-head", "set-branches", "prune"}),
}
IGNORE_DIRS = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", "target", "dist", "build", ".pytest_cache", ".mypy_cache"}
)


def _utf8_len(text: str) -> int:
    """Return UTF-8 encoded byte length of text."""
    return len(text.encode("utf-8"))


def _slice_utf8(text: str, max_bytes: int) -> str:
    """Truncate text to at most max_bytes UTF-8 bytes without splitting code points."""
    if max_bytes <= 0 or not text:
        return ""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[:max_bytes].decode("utf-8", errors="ignore")


def _rg_binary() -> str | None:
    """Return the path to ripgrep (`rg`) on PATH, or None if unavailable."""
    return shutil.which("rg")


def _git_binary() -> str | None:
    """Return the path to `git` on PATH, or None if unavailable."""
    return shutil.which("git")


def _resolve_search_root(base_cwd: str, raw_path: str | None) -> pathlib.Path:
    """Resolve a query path relative to base_cwd and validate it exists."""
    root = pathlib.Path(base_cwd).expanduser() if base_cwd else pathlib.Path.cwd()
    if raw_path and raw_path.strip():
        candidate = pathlib.Path(raw_path.strip()).expanduser()
        target = candidate if candidate.is_absolute() else (root / candidate)
    else:
        target = root
    return target.resolve()


def _validate_query(idx: int, raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Validate one query entry and return (normalized_query, error_message)."""
    if not isinstance(raw, dict):
        return None, f"queries[{idx}]: expected object with keys 'type' and 'pattern'"
    qtype = str(raw.get("type") or "").strip().lower()
    if qtype not in VALID_TYPES:
        return None, f"queries[{idx}].type: expected one of {sorted(VALID_TYPES)}, got {qtype!r}"
    pattern = raw.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        return None, f"queries[{idx}].pattern: expected non-empty string"
    output_mode = str(raw.get("outputMode") or "content").strip().lower()
    if output_mode not in VALID_OUTPUT_MODES:
        return None, f"queries[{idx}].outputMode: expected one of {sorted(VALID_OUTPUT_MODES)}, got {output_mode!r}"
    raw_max = raw.get("maxResults", DEFAULT_MAX_RESULTS)
    try:
        max_results = max(1, min(HARD_MAX_RESULTS, int(raw_max)))
    except (TypeError, ValueError):
        return None, f"queries[{idx}].maxResults: expected integer, got {raw_max!r}"
    ctx = 0
    if raw.get("contextLines") is not None:
        try:
            ctx = max(0, min(5, int(raw["contextLines"])))
        except (TypeError, ValueError):
            return None, f"queries[{idx}].contextLines: expected integer, got {raw['contextLines']!r}"
    return (
        {
            "index": idx,
            "type": qtype,
            "pattern": pattern.strip(),
            "path": str(raw["path"]).strip() if raw.get("path") else "",
            "glob": str(raw["glob"]).strip() if raw.get("glob") else "",
            "caseSensitive": bool(raw.get("caseSensitive", False)),
            "contextLines": ctx,
            "outputMode": output_mode,
            "sortBy": str(raw.get("sortBy") or "path").strip().lower(),
            "maxResults": max_results,
        },
        None,
    )


def _format_rel_paths(text: str, root: pathlib.Path) -> str:
    """Shorten absolute paths inside root to forward-slash relative paths."""
    prefix = str(root).replace("\\", "/").rstrip("/") + "/"
    return text.replace("\\", "/").replace(prefix, "")


def _iter_walk_files(root: pathlib.Path) -> list[pathlib.Path]:
    """Walk files under root while skipping common build and VCS ignore directories."""
    if root.is_file():
        return [root]
    results: list[pathlib.Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
        base = pathlib.Path(dirpath)
        for fname in sorted(filenames):
            results.append(base / fname)
    return results


def _run_text_or_regex_rg(q: dict[str, Any], target: pathlib.Path, rg: str) -> str:
    """Run a literal or regex query using ripgrep."""
    cmd = [rg, "--no-heading", "--color", "never"]
    if q["type"] == "text":
        cmd.append("-F")
    if not q["caseSensitive"]:
        cmd.append("-i")
    if q["glob"]:
        cmd.extend(["-g", q["glob"]])
    if q["outputMode"] == "files_with_matches":
        cmd.append("-l")
    elif q["outputMode"] == "count":
        cmd.append("-c")
    else:
        cmd.append("-n")
        if q["contextLines"] > 0:
            cmd.extend(["-C", str(q["contextLines"])])
    cmd.extend(["--max-columns", "240", "--", q["pattern"], str(target)])
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=PER_QUERY_TIMEOUT_SEC,
    )
    if proc.returncode == 1 and not proc.stderr.strip():
        return "(no matches)"
    if proc.returncode not in (0, 1):
        err = proc.stderr.strip() or f"rg exited {proc.returncode}"
        return f"[error] {err}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    cap = q["maxResults"]
    shown = lines[:cap]
    rel_root = target.parent if target.is_file() else target
    out = _format_rel_paths("\n".join(shown), rel_root)
    if len(lines) > cap:
        out += f"\n... ({len(lines) - cap} more lines)"
    return out or "(no matches)"


def _run_text_or_regex_py(q: dict[str, Any], target: pathlib.Path) -> str:
    """Fallback literal or regex search in pure Python when ripgrep is absent."""
    flags = 0 if q["caseSensitive"] else re.IGNORECASE
    pat = re.escape(q["pattern"]) if q["type"] == "text" else q["pattern"]
    try:
        rx = re.compile(pat, flags)
    except re.error as exc:
        return f"[error] invalid regex: {exc}"
    rel_root = target.parent if target.is_file() else target
    out_lines: list[str] = []
    files = _iter_walk_files(target)
    for fp in files:
        rel = fp.relative_to(rel_root).as_posix() if fp.is_relative_to(rel_root) else str(fp)
        if q["glob"] and not fnmatch.fnmatch(rel, q["glob"]) and not fnmatch.fnmatch(fp.name, q["glob"]):
            continue
        try:
            text = fp.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        file_hits = 0
        for lineno, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                file_hits += 1
                if q["outputMode"] == "files_with_matches":
                    out_lines.append(rel)
                    break
                if q["outputMode"] == "content":
                    snippet = line[:240]
                    out_lines.append(f"{rel}:{lineno}:{snippet}")
                    if len(out_lines) > q["maxResults"]:
                        break
        if q["outputMode"] == "count" and file_hits > 0:
            out_lines.append(f"{rel}:{file_hits}")
        if len(out_lines) > q["maxResults"]:
            break
    if not out_lines:
        return "(no matches)"
    shown = out_lines[: q["maxResults"]]
    suffix = f"\n... (truncated at {q['maxResults']} results)" if len(out_lines) > q["maxResults"] else ""
    return "\n".join(shown) + suffix


def _run_glob_query(q: dict[str, Any], target: pathlib.Path) -> str:
    """List files matching a glob pattern, sorted by path or newest mtime."""
    pattern = q["pattern"]
    rg = _rg_binary()
    paths: list[pathlib.Path] = []
    if rg and target.is_dir():
        proc = subprocess.run(
            [rg, "--files", "-g", pattern, str(target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PER_QUERY_TIMEOUT_SEC,
        )
        if proc.returncode == 0:
            paths = [pathlib.Path(ln) for ln in proc.stdout.splitlines() if ln.strip()]
    if not paths:
        for fp in _iter_walk_files(target):
            rel = fp.relative_to(target).as_posix() if target.is_dir() and fp.is_relative_to(target) else fp.name
            if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(fp.name, pattern):
                paths.append(fp)
    if not paths:
        return "(no matches)"
    if q["sortBy"] == "mtime":
        def _mtime(p: pathlib.Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0
        paths.sort(key=_mtime, reverse=True)
    else:
        paths.sort(key=lambda p: p.as_posix().lower())
    cap = q["maxResults"]
    rel_root = target.parent if target.is_file() else target
    shown = [
        p.relative_to(rel_root).as_posix() if p.is_relative_to(rel_root) else p.as_posix()
        for p in paths[:cap]
    ]
    out = "\n".join(shown)
    if len(paths) > cap:
        out += f"\n... ({len(paths) - cap} more files)"
    return out


def _run_git_query(q: dict[str, Any], target: pathlib.Path) -> str:
    """Execute an allowlisted read-only git subcommand without invoking a shell."""
    git = _git_binary()
    if not git:
        return "[error] git not found on PATH"
    try:
        tokens = shlex.split(q["pattern"], posix=(os.name != "nt"))
    except ValueError as exc:
        return f"[error] invalid git args: {exc}"
    if not tokens:
        return "[error] empty git subcommand"
    cleaned = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t for t in tokens]
    subcmd = cleaned[0].lower()
    if subcmd not in ALLOWED_GIT_SUBCMDS:
        return f"[error] git subcommand {subcmd!r} is not in the read-only allowlist"
    blocked = FORBIDDEN_GIT_FLAGS.get(subcmd)
    if blocked:
        for tok in cleaned[1:]:
            flag = tok.split("=", 1)[0]
            if flag in blocked:
                return f"[error] git {subcmd} flag/action {flag!r} is not permitted in read-only batch_search"
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_PAGER"] = "cat"
    cwd = str(target.parent if target.is_file() else target)
    proc = subprocess.run(
        [git, "--no-pager", *cleaned],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=PER_QUERY_TIMEOUT_SEC,
    )
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0 and not out:
        return f"[error] git {subcmd} exited {proc.returncode}"
    lines = out.splitlines()
    cap = q["maxResults"]
    if len(lines) > cap:
        return "\n".join(lines[:cap]) + f"\n... ({len(lines) - cap} more lines)"
    return out or "(empty)"


def _execute_one(q: dict[str, Any], base_cwd: str) -> tuple[int, str, str]:
    """Execute one validated query and return (index, header, body)."""
    header = f"### [{q['index'] + 1}] {q['type']}: {q['pattern']}" + (f" ({q['path']})" if q["path"] else "")
    try:
        target = _resolve_search_root(base_cwd, q["path"])
        if not target.exists():
            return q["index"], header, f"[error] path not found: {target}"
        if q["type"] in ("text", "regex"):
            rg = _rg_binary()
            body = _run_text_or_regex_rg(q, target, rg) if rg else _run_text_or_regex_py(q, target)
        elif q["type"] == "glob":
            body = _run_glob_query(q, target)
        else:
            body = _run_git_query(q, target)
        return q["index"], header, body
    except subprocess.TimeoutExpired:
        return q["index"], header, f"[error] query timed out after {PER_QUERY_TIMEOUT_SEC}s"
    except Exception as exc:
        return q["index"], header, f"[error] {exc}"


def _water_fill_budgets(sizes: list[int], total_budget: int) -> list[int]:
    """Distribute total_budget fairly so small sections stay intact and large ones share slack."""
    n = len(sizes)
    if n == 0 or total_budget <= 0:
        return [0] * n
    alloc = [0] * n
    remaining_idx = set(range(n))
    remaining_budget = total_budget
    while remaining_idx:
        share = max(0, remaining_budget // len(remaining_idx))
        fitted = [i for i in remaining_idx if sizes[i] <= share]
        if not fitted:
            for i in remaining_idx:
                alloc[i] = share
            break
        for i in fitted:
            alloc[i] = sizes[i]
            remaining_budget -= sizes[i]
            remaining_idx.remove(i)
    return alloc


def _persist_raw_to_ccr(raw_text: str) -> str:
    """Persist oversized batch output into Trimtok CCR and return its #ref or empty string."""
    try:
        from trimtok import ccr

        return str(ccr.put(raw_text) or "")
    except Exception:
        return ""


def _fit_sections(
    sections: list[tuple[int, str, str]],
    max_bytes: int,
    ccr_put: Any = _persist_raw_to_ccr,
) -> tuple[str, int, int, bool]:
    """Assemble sections within max_bytes using water-fill budgets and CCR fallback."""
    full_text = "\n\n".join(f"{h}\n{b}" for _, h, b in sections)
    raw_bytes = _utf8_len(full_text)
    if max_bytes <= 0 or raw_bytes <= max_bytes:
        return full_text, len(full_text), len(full_text), False

    ref = ""
    if callable(ccr_put):
        try:
            ref = str(ccr_put(full_text) or "")
        except Exception:
            ref = ""
    if not ref:
        # Fail-open if CCR persistence fails so no matches are silently lost.
        return full_text, len(full_text), len(full_text), False

    trailer = f"\n\n[tt:batch_cap {raw_bytes}B->{max_bytes}B {ref} — retrieve raw via trimtok_retrieve]"
    overhead = _utf8_len(trailer) + sum(_utf8_len(h) + 3 for _, h, _ in sections)
    body_budget = max(0, max_bytes - overhead)
    allocs = _water_fill_budgets([_utf8_len(b) for _, _, b in sections], body_budget)

    parts: list[str] = []
    for (_, header, body), budget in zip(sections, allocs):
        if _utf8_len(body) <= budget:
            parts.append(f"{header}\n{body}")
        else:
            note = " ..."
            trimmed = _slice_utf8(body, max(0, budget - _utf8_len(note))).rstrip()
            parts.append(f"{header}\n{trimmed}{note}")
    rendered = "\n\n".join(parts) + trailer
    if _utf8_len(rendered) > max_bytes:
        rendered = _slice_utf8(rendered, max_bytes - _utf8_len(trailer)).rstrip() + trailer
    return rendered, len(full_text), len(rendered), True


def run_batch_search(
    queries: Any,
    cwd: str = "",
    max_bytes: int | None = None,
) -> tuple[str, bool]:
    """Run validated read-only search queries concurrently and return (formatted_text, is_error)."""
    if not isinstance(queries, list) or not queries:
        return "invalid input: 'queries' must be a non-empty array of query objects", True
    if len(queries) > MAX_QUERIES:
        return f"invalid input: 'queries' accepts at most {MAX_QUERIES} items (got {len(queries)})", True

    validated: list[dict[str, Any]] = []
    errors: list[str] = []
    for idx, item in enumerate(queries):
        q, err = _validate_query(idx, item)
        if err:
            errors.append(err)
        elif q is not None:
            validated.append(q)
    if errors:
        return "invalid queries:\n- " + "\n- ".join(errors), True

    cap = env_int("TRIMTOK_AGY_BATCH_MAX_BYTES", DEFAULT_MAX_BYTES, min_val=0) if max_bytes is None else max_bytes
    base_cwd = cwd.strip() if isinstance(cwd, str) else ""
    started = time.perf_counter()

    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(validated))) as pool:
        results = list(pool.map(lambda q: _execute_one(q, base_cwd), validated))
    results.sort(key=lambda item: item[0])

    rendered, before_chars, after_chars, capped = _fit_sections(results, cap)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    log_agy_event(
        cmd="batch_search",
        kind="search",
        gate="ok" if capped else "passthrough_small",
        before=before_chars,
        after=after_chars,
        shape="mixed",
        ms=elapsed_ms,
        hook="tool",
        reason="batch_cap" if capped else "within_budget",
    )
    return rendered, False
