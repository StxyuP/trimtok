"""Native spill-file storage for oversized trimtok outputs.

Writes full command outputs atomically to a local spill directory (preferring
`<repo_root>/.trimtok/spill` inside git repos with `.git/info/exclude` setup)
so callers can keep compact previews inline and reference the full log on disk
without forcing agents to learn a custom `#ref` retrieval DSL.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path

_LABEL_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_EXCLUDE_ENTRY = ".trimtok/spill/"
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/=]{20,}"),
    re.compile(
        r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)"
        r"\s*[:=]\s*['\"]?\S{8,}['\"]?"
    ),
)


def _find_git_root(start: Path) -> Path | None:
    """Walk upward from `start` looking for a `.git` directory or file."""
    current = start if start.is_dir() else start.parent
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _ensure_git_exclude(repo_root: Path) -> None:
    """Ensure `.trimtok/spill/` is listed in `.git/info/exclude` (idempotent)."""
    git_dir = repo_root / ".git"
    if not git_dir.is_dir():
        return
    try:
        info_dir = git_dir / "info"
        info_dir.mkdir(parents=True, exist_ok=True)
        exclude_path = info_dir / "exclude"
        existing = ""
        if exclude_path.exists():
            existing = exclude_path.read_text(encoding="utf-8", errors="ignore")
            for line in existing.splitlines():
                if line.strip() == _EXCLUDE_ENTRY:
                    return
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        with exclude_path.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}{_EXCLUDE_ENTRY}\n")
    except OSError:
        return


def _fallback_spill_dir() -> Path:
    return Path.home() / ".trimtok" / "spill"


def spill_dir(cwd: str | Path | None = None) -> Path:
    """Resolve the spill directory for `cwd` (repo-local when inside git)."""
    try:
        start = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
        repo_root = _find_git_root(start)
        if repo_root is not None:
            _ensure_git_exclude(repo_root)
            return repo_root / ".trimtok" / "spill"
    except Exception:
        pass
    return _fallback_spill_dir()


def _looks_secret(content: str) -> bool:
    """Check if content appears to contain secrets via policy module or regex."""
    try:
        from trimtok.policy import looks_secret as policy_looks_secret

        if policy_looks_secret(content):
            return True
    except Exception:
        pass
    for pattern in _SECRET_PATTERNS:
        if pattern.search(content):
            return True
    return False


def _sanitize_label(label: str) -> str:
    cleaned = _LABEL_RE.sub("_", str(label or "")).strip("_-")
    if not cleaned:
        return "output"
    return cleaned[:24]


def _format_kb(byte_len: int) -> str:
    kb = byte_len / 1024.0
    if kb >= 10.0:
        return f"{kb:.0f}KB"
    return f"{kb:.1f}KB"


def _compute_rel_path(full_path: Path, cwd: str | Path | None) -> str:
    try:
        base = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
        return str(full_path.relative_to(base)).replace("\\", "/")
    except Exception:
        return str(full_path)


def write_spill(
    content: str,
    label: str = "output",
    cwd: str | Path | None = None,
    *,
    check_secret: bool = True,
) -> dict | None:
    """Atomically write `content` to a `.log` spill file, or return None on refusal/error."""
    try:
        if not isinstance(content, str):
            content = str(content)

        if check_secret and _looks_secret(content):
            return None

        raw = content.encode("utf-8", errors="replace")
        full_sha256 = hashlib.sha256(raw).hexdigest()
        hash10 = full_sha256[:10]
        safe_label = _sanitize_label(label)

        target_dir = spill_dir(cwd)
        target_dir.mkdir(parents=True, exist_ok=True)

        full_path = target_dir / f"{safe_label}_{hash10}.log"
        tmp_path = target_dir / f".{safe_label}_{hash10}.{os.getpid()}.{time.monotonic_ns()}.tmp"

        try:
            with tmp_path.open("wb") as fh:
                fh.write(raw)
                fh.flush()
            os.replace(tmp_path, full_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        line_count = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
        byte_len = len(raw)
        rel_or_abs = _compute_rel_path(full_path, cwd)
        kb_str = _format_kb(byte_len)
        footer = f"[full output: {rel_or_abs} ({line_count}L, {kb_str}) — use read_file/grep only if needed]"

        return {
            "path": str(full_path),
            "rel_path": rel_or_abs,
            "lines": line_count,
            "bytes": byte_len,
            "sha256": full_sha256,
            "footer": footer,
        }
    except Exception:
        return None


def purge_spill(
    cwd: str | Path | None = None,
    max_age_hours: float = 168.0,
    max_mb: float = 50.0,
) -> dict:
    """Delete expired and LRU-excess `.log` spill files."""
    deleted = 0
    remaining_bytes = 0
    try:
        target_dir = spill_dir(cwd)
        if not target_dir.is_dir():
            return {"deleted": 0, "remaining_bytes": 0}

        now = time.time()
        max_age_sec = max(0.0, float(max_age_hours)) * 3600.0
        max_bytes = int(max(0.0, float(max_mb)) * 1024 * 1024)

        survivors: list[tuple[float, float, int, Path]] = []
        for entry in target_dir.iterdir():
            if entry.suffix != ".log" or not entry.is_file():
                continue
            try:
                st = entry.stat()
            except OSError:
                continue

            age_sec = now - st.st_mtime
            if age_sec > max_age_sec:
                try:
                    entry.unlink()
                    deleted += 1
                except OSError:
                    survivors.append((st.st_atime, st.st_mtime, st.st_size, entry))
                continue

            survivors.append((st.st_atime, st.st_mtime, st.st_size, entry))

        total_bytes = sum(item[2] for item in survivors)
        if total_bytes > max_bytes:
            survivors.sort(key=lambda item: (item[0], item[1]))
            kept: list[tuple[float, float, int, Path]] = []
            for item in survivors:
                if total_bytes > max_bytes:
                    try:
                        item[3].unlink()
                        deleted += 1
                        total_bytes -= item[2]
                        continue
                    except OSError:
                        pass
                kept.append(item)
            survivors = kept

        remaining_bytes = max(0, total_bytes)
    except Exception:
        pass

    return {"deleted": deleted, "remaining_bytes": remaining_bytes}
