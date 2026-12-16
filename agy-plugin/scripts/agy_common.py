"""Shared stdlib-only primitives, locking, transcript scanning, and state for Trimtok AGY hooks."""

from __future__ import annotations

from datetime import datetime, timezone
import glob
import hashlib
import json
import os
import pathlib
import sys
import tempfile
import time
from typing import Any

SURFACE_DIRS: tuple[str, ...] = (
    "antigravity",
    "antigravity-cli",
    "antigravity-ide",
    "antigravity-acp",
)

INITIAL_TAIL_BYTES = 262_144
MAX_TAIL_BYTES = 2_097_152
MAX_CONV_FILES = 200
PRUNE_KEEP_CONVS = 100
MAX_TRACKED_READS = 40
MAX_TRACKED_SEARCHES = 30


def env_bool(name: str, default: bool) -> bool:
    """Parse a boolean environment variable with fail-safe default."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    low = raw.strip().lower()
    if low in {"1", "true", "yes", "on"}:
        return True
    if low in {"0", "false", "no", "off"}:
        return False
    return default


def env_int(name: str, default: int, *, min_val: int = 0) -> int:
    """Parse an integer environment variable clamped to min_val."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(min_val, int(raw.strip()))
    except ValueError:
        return default


def is_disabled(feature_env: str | None = None) -> bool:
    """Return True if Trimtok AGY hooks are disabled globally or for feature_env."""
    if env_bool("TRIMTOK_AGY_DISABLE", False):
        return True
    if feature_env and not env_bool(feature_env, True):
        return True
    return False


def gemini_root() -> pathlib.Path:
    """Return the user's ~/.gemini root directory."""
    override = os.environ.get("TRIMTOK_GEMINI_ROOT") or os.environ.get("GEMINI_HOME")
    if override and override.strip():
        return pathlib.Path(override.strip()).expanduser()
    return pathlib.Path.home() / ".gemini"


def is_writable_dir(path: pathlib.Path) -> bool:
    """Return True if path exists or can be created and accepts writes."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".tt_probe_{os.getpid()}"
        probe.write_bytes(b"")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def resolve_ccr_dir() -> pathlib.Path:
    """Resolve and export a writable Trimtok CCR/telemetry directory."""
    preferred_raw = (
        os.environ.get("TRIMTOK_DATA_DIR")
        or os.environ.get("TRIMTOK_AGY_DIR")
        or str(gemini_root() / "antigravity" / "brain" / "trimtok_ccr")
    )
    preferred = pathlib.Path(preferred_raw).expanduser()
    if is_writable_dir(preferred):
        os.environ["TRIMTOK_DATA_DIR"] = str(preferred)
        return preferred
    fallback = pathlib.Path(tempfile.gettempdir()) / "trimtok_ccr"
    is_writable_dir(fallback)
    os.environ["TRIMTOK_DATA_DIR"] = str(fallback)
    return fallback


def state_cache_dir() -> pathlib.Path:
    """Return a writable directory for per-conversation AGY guard state."""
    override = os.environ.get("TRIMTOK_AGY_STATE_DIR")
    if override and override.strip():
        d = pathlib.Path(override.strip()).expanduser()
        if is_writable_dir(d):
            return d
    base = os.environ.get("PLUGIN_DATA")
    if base and base.strip():
        d = pathlib.Path(base.strip()) / "trimtok-agy-state"
        if is_writable_dir(d):
            return d
    d = resolve_ccr_dir() / "agy_state"
    if is_writable_dir(d):
        return d
    fb = pathlib.Path(tempfile.gettempdir()) / "trimtok-agy-state"
    is_writable_dir(fb)
    return fb


def emit_json(payload: dict[str, Any]) -> None:
    """Write a single JSON response line to stdout and flush."""
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def plugin_version() -> str:
    """Read the AGY plugin version from plugin.json with safe fallback."""
    try:
        meta = json.loads((pathlib.Path(__file__).resolve().parents[1] / "plugin.json").read_text(encoding="utf-8"))
        return str(meta.get("version") or "0.0.0")
    except Exception:
        return "0.0.0"


class FileLock:
    """Cross-platform advisory file lock with bounded wait and fail-open behavior."""

    def __init__(self, lock_path: str | pathlib.Path, timeout_s: float = 0.25) -> None:
        """Initialize advisory lock target path and wait timeout."""
        self.lock_path = str(lock_path)
        self.timeout_s = max(0.01, float(timeout_s))
        self._fh: Any = None
        self._locked = False

    def __enter__(self) -> "FileLock":
        """Acquire non-blocking advisory lock until timeout, failing open on contention."""
        try:
            parent = os.path.dirname(os.path.abspath(self.lock_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            self._fh = open(self.lock_path, "a+b")
            if os.name == "nt" and os.fstat(self._fh.fileno()).st_size == 0:
                try:
                    self._fh.write(b"0")
                    self._fh.flush()
                except OSError:
                    pass
            deadline = time.monotonic() + self.timeout_s
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.01)
        except OSError:
            self._close_quiet()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """Release advisory lock and close lock file handle."""
        if self._fh is not None and self._locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        self._close_quiet()

    def _close_quiet(self) -> None:
        """Close the underlying lock file handle ignoring OS errors."""
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
            self._locked = False


def atomic_write_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    """Atomically write JSON to path via a PID-scoped temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def load_json_dict(path: pathlib.Path) -> dict[str, Any]:
    """Load a JSON object from path, returning an empty dict on error."""
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def conv_state_path(conv_id: str) -> pathlib.Path:
    """Return the per-conversation state file path for conv_id."""
    digest = hashlib.sha256(conv_id.encode("utf-8", "replace")).hexdigest()[:16]
    return state_cache_dir() / f"conv_{digest}.json"


def parse_conv_state(raw: Any) -> dict[str, Any]:
    """Normalize a raw per-conversation state dict with safe defaults."""
    if not isinstance(raw, dict):
        raw = {}
    reads = raw.get("seen_reads")
    searches = raw.get("seen_searches")
    return {
        "threshold": int(raw.get("threshold") or 0),
        "last_idle_ts": str(raw.get("last_idle_ts") or ""),
        "last_prewarn_ts": str(raw.get("last_prewarn_ts") or ""),
        "last_ctx": int(raw.get("last_ctx") or 0),
        "step_seq": int(raw.get("step_seq") or 0),
        "seen_reads": reads if isinstance(reads, dict) else {},
        "seen_searches": searches if isinstance(searches, dict) else {},
    }


def resolve_step_index(state: dict[str, Any], raw_step: Any) -> int:
    """Return payload stepIdx when present or advance a per-conversation fallback counter."""
    if isinstance(raw_step, int) and not isinstance(raw_step, bool):
        if raw_step > int(state.get("step_seq") or 0):
            state["step_seq"] = raw_step
        return raw_step
    nxt = int(state.get("step_seq") or 0) + 1
    state["step_seq"] = nxt
    return nxt


def _safe_mtime(path: pathlib.Path | str) -> float:
    """Return file mtime or 0.0 if the path cannot be stat'd."""
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def prune_old_convs(cache_dir: pathlib.Path) -> None:
    """Prune oldest per-conversation state files when count exceeds MAX_CONV_FILES."""
    try:
        files = [p for p in cache_dir.iterdir() if p.name.startswith("conv_") and p.name.endswith(".json")]
        if len(files) < MAX_CONV_FILES:
            return
        files.sort(key=_safe_mtime)
        for old_p in files[:-PRUNE_KEEP_CONVS]:
            try:
                old_p.unlink(missing_ok=True)
                old_p.with_name(old_p.name + ".lock").unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def save_conv_state(path: pathlib.Path, conv_state: dict[str, Any]) -> None:
    """Persist per-conversation state atomically and prune stale conversations."""
    is_new = not path.exists()
    atomic_write_json(path, conv_state)
    if is_new:
        prune_old_convs(path.parent)


def check_and_rearm_compaction(
    conv_state: dict[str, Any],
    ctx_tokens: int,
    thresholds: tuple[int, ...],
) -> bool:
    """Reset thresholds and read/search caches when context drops sharply after /compact."""
    if ctx_tokens <= 0:
        return False
    last_notified = int(conv_state.get("threshold") or 0)
    prev_ctx = int(conv_state.get("last_ctx") or 0)
    compacted = (last_notified > 0 and ctx_tokens < int(last_notified * 0.70)) or (
        prev_ctx >= 60_000 and ctx_tokens < int(prev_ctx * 0.65)
    )
    if not compacted:
        return False
    new_floor = 0
    for t in thresholds:
        if ctx_tokens >= t:
            new_floor = t
    conv_state["threshold"] = new_floor
    conv_state["seen_reads"] = {}
    conv_state["seen_searches"] = {}
    return True


def resolve_transcript_candidates(transcript_path: str = "", conv_id: str = "") -> list[str]:
    """Return ordered existing transcript JSONL files including rotated chunks."""
    candidates: list[str] = []
    if transcript_path:
        log_dir = os.path.dirname(transcript_path)
        candidates.append(os.path.join(log_dir, "transcript_full.jsonl"))
        candidates.append(transcript_path)
        for sub in ("transcript_full", "transcript"):
            chunks = sorted(
                glob.glob(os.path.join(log_dir, "chunks", sub, "*.jsonl")),
                key=lambda p: (_safe_mtime(p), p),
                reverse=True,
            )
            if chunks:
                candidates.append(chunks[0])
    elif conv_id:
        root = str(gemini_root())
        for surf in SURFACE_DIRS:
            log_dir = os.path.join(root, surf, "brain", conv_id, ".system_generated", "logs")
            if os.path.isdir(log_dir):
                candidates.append(os.path.join(log_dir, "transcript_full.jsonl"))
                candidates.append(os.path.join(log_dir, "transcript.jsonl"))
                for sub in ("transcript_full", "transcript"):
                    chunks = sorted(
                        glob.glob(os.path.join(log_dir, "chunks", sub, "*.jsonl")),
                        key=lambda p: (_safe_mtime(p), p),
                        reverse=True,
                    )
                    if chunks:
                        candidates.append(chunks[0])
                break

    seen: set[str] = set()
    existing: list[str] = []
    for p in candidates:
        if not p:
            continue
        norm = os.path.normcase(os.path.abspath(p))
        if norm in seen:
            continue
        seen.add(norm)
        try:
            if os.path.isfile(p) and os.path.getsize(p) > 0:
                existing.append(p)
        except OSError:
            continue
    return existing


def read_latest_context_tokens(transcript_path: str = "", conv_id: str = "") -> tuple[int, str, str]:
    """Scan transcript tail progressively (256 KB -> 2 MB) for latest (ctx_tokens, model, created_at)."""
    for target in resolve_transcript_candidates(transcript_path, conv_id=conv_id):
        try:
            with open(target, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                window = INITIAL_TAIL_BYTES
                while True:
                    start = max(0, size - window)
                    fh.seek(start)
                    chunk = fh.read(min(window, size - start)).decode("utf-8", errors="replace")
                    for line in reversed(chunk.splitlines()):
                        line = line.strip()
                        if not line or ("input_tokens" not in line and "cache_read_tokens" not in line):
                            continue
                        try:
                            entry = json.loads(line)
                        except Exception:
                            continue
                        if isinstance(entry, dict) and ("input_tokens" in entry or "cache_read_tokens" in entry):
                            try:
                                in_tok = int(entry.get("input_tokens") or 0)
                                cache_tok = int(entry.get("cache_read_tokens") or 0)
                            except (TypeError, ValueError):
                                continue
                            return (
                                in_tok + cache_tok,
                                str(entry.get("model") or ""),
                                str(entry.get("created_at") or ""),
                            )
                    if start == 0 or window >= MAX_TAIL_BYTES:
                        break
                    window = min(window * 2, MAX_TAIL_BYTES)
        except OSError:
            continue
    return 0, "", ""


def resolve_tool_path(raw_path: str, payload: dict[str, Any]) -> str:
    """Resolve relative tool file paths against payload cwd or workspace roots."""
    if not raw_path:
        return ""
    if os.path.isabs(raw_path) or os.path.exists(raw_path):
        return raw_path
    bases: list[str] = []
    for key in ("cwd", "workspaceRoot", "workspace_root"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            bases.append(val.strip())
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for p in ws_paths:
            if isinstance(p, str) and p.strip():
                bases.append(p.strip())
    elif isinstance(ws_paths, str) and ws_paths.strip():
        bases.append(ws_paths.strip())
    pwd = os.environ.get("PWD")
    if pwd and pwd.strip():
        bases.append(pwd.strip())
    for base in bases:
        cand = os.path.join(base, raw_path)
        if os.path.exists(cand):
            return cand
    return raw_path


def invalidate_file_reads(seen: dict[str, Any], norm_path: str) -> bool:
    """Drop cached read slices and warning markers for norm_path after a write/edit."""
    prefixes = (
        f"{norm_path}|",
        f"single_line:{norm_path}|",
        f"subwarn:{norm_path}|",
        f"skel:{norm_path}",
    )
    noise_key = f"noise:{norm_path}"
    to_drop = [k for k in list(seen.keys()) if k == noise_key or k.startswith(prefixes)]
    for k in to_drop:
        seen.pop(k, None)
    return bool(to_drop)


def idle_seconds_since(created_at: str) -> float:
    """Return elapsed UTC seconds since ISO-8601 created_at timestamp."""
    if not created_at:
        return 0.0
    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return 0.0
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    except Exception:
        return 0.0


def log_agy_event(
    *,
    hook: str,
    cmd: str,
    gate: str,
    before: int,
    after: int,
    ms: float,
    kind: str | None = None,
    shape: str = "meta",
    reason: str | None = None,
) -> None:
    """Append a zero-import JSONL telemetry row to Trimtok's usage.jsonl."""
    try:
        data_dir = resolve_ccr_dir()
        row = {
            "hook": hook,
            "surface": "agy-hook",
            "cmd": cmd,
            "kind": kind,
            "shape": shape,
            "gate": gate,
            "before": before,
            "after": after,
            "saved": max(0, before - after),
            "hash": "",
            "reason": reason,
            "ms": round(ms, 2),
            "ts": int(time.time()),
            "version": plugin_version(),
        }
        with (data_dir / "usage.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
