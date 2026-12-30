"""Delta-Against-Last-Green test and build failure tracker (SQLite WAL).

Compares current test/compiler failures against the previous run for the same
`(repo_root, normalized_command)` so repeated runs surface NEW regressions in
full while collapsing unchanged pre-existing failures.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path

_PYTEST_SECTION_RE = re.compile(r"^_{4,}\s+(.+?)\s+_{4,}\s*$")
_PYTEST_FAILED_RE = re.compile(r"^FAILED\s+(\S+)")
_RUST_TEST_FAILED_RE = re.compile(r"^test\s+(\S+)\s+\.\.\.\s+FAILED\s*$")
_JS_FAIL_RE = re.compile(r"^FAIL\s+(\S+)")
_RUST_ERR_RE = re.compile(r"^error\[(E\d{4})\]:")
_TS_ERR_RE = re.compile(r"^([^\s(]+)\((\d+),\d+\):\s+error\s+(TS\d+):")
_CARGO_LOC_RE = re.compile(r"^\s*-->\s*([^\s:]+):(\d+)")
_WS_RE = re.compile(r"\s+")


def _default_db_path() -> Path:
    return Path.home() / ".trimtok" / "trimtok_delta.sqlite3"


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=0.5)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")
    con.execute("PRAGMA busy_timeout=200;")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS delta_runs (
            fingerprint TEXT PRIMARY KEY,
            repo_root TEXT NOT NULL,
            command TEXT NOT NULL,
            failures_json TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    return con


def _fingerprint(repo_root: str, command: str) -> str:
    norm_repo = str(Path(repo_root).resolve()) if repo_root else ""
    norm_cmd = _WS_RE.sub(" ", (command or "").strip())
    raw = f"{norm_repo}\n{norm_cmd}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:24]


def extract_failure_ids(output: str) -> list[str]:
    """Deterministically extract failing test IDs and compiler error signatures."""
    if not isinstance(output, str) or not output:
        return []
    seen: list[str] = []
    seen_set: set[str] = set()

    def _add(fid: str) -> None:
        fid = fid.strip()
        if fid and fid not in seen_set:
            seen_set.add(fid)
            seen.append(fid)

    lines = output.splitlines()
    pending_rust_err: str | None = None
    for line in lines:
        s = line.strip()
        if not s:
            continue
        m = _PYTEST_SECTION_RE.match(s)
        if m:
            _add(m.group(1))
            continue
        m = _PYTEST_FAILED_RE.match(s)
        if m:
            _add(m.group(1))
            continue
        m = _RUST_TEST_FAILED_RE.match(s)
        if m:
            _add(m.group(1))
            continue
        m = _JS_FAIL_RE.match(s)
        if m:
            _add(m.group(1))
            continue
        m = _TS_ERR_RE.match(s)
        if m:
            _add(f"{m.group(1)}:{m.group(2)}:{m.group(3)}")
            continue
        m = _RUST_ERR_RE.match(s)
        if m:
            pending_rust_err = m.group(1)
            continue
        if pending_rust_err:
            lm = _CARGO_LOC_RE.match(line)
            if lm:
                _add(f"{lm.group(1)}:{lm.group(2)}:{pending_rust_err}")
                pending_rust_err = None
    return seen


def _collapse_pre_existing_sections(output: str, pre_existing: set[str]) -> str:
    """Collapse verbose pytest sections whose test ID is in `pre_existing`."""
    lines = output.splitlines(keepends=True)
    out: list[str] = []
    n = len(lines)
    i = 0
    while i < n:
        s = lines[i].strip()
        m = _PYTEST_SECTION_RE.match(s)
        if m and m.group(1).strip() in pre_existing:
            end = i + 1
            while end < n:
                nxt = lines[end].strip()
                if _PYTEST_SECTION_RE.match(nxt) or re.match(r"^={4,}\s+.*={4,}\s*$", nxt):
                    break
                end += 1
            i = end
            continue
        out.append(lines[i])
        i += 1
    return "".join(out)


def render_delta(
    repo_root: str,
    command: str,
    output: str,
    *,
    db_path: str | Path | None = None,
) -> tuple[str, dict]:
    """Compare failures against previous run and collapse unchanged pre-existing blocks."""
    try:
        if not isinstance(output, str):
            output = str(output)
        current_list = extract_failure_ids(output)
        current_set = set(current_list)
        fp = _fingerprint(repo_root, command)
        target_db = Path(db_path) if db_path is not None else _default_db_path()

        prev_set: set[str] | None = None
        con = _connect(target_db)
        try:
            row = con.execute(
                "SELECT failures_json FROM delta_runs WHERE fingerprint = ?", (fp,)
            ).fetchone()
            if row is not None:
                prev_set = set(json.loads(row[0]))
            con.execute(
                """
                INSERT INTO delta_runs (fingerprint, repo_root, command, failures_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    failures_json = excluded.failures_json,
                    updated_at = excluded.updated_at
                """,
                (fp, str(repo_root), str(command), json.dumps(current_list), time.time()),
            )
            con.commit()
        finally:
            con.close()

        if prev_set is None:
            return output, {
                "has_baseline": False,
                "new": len(current_set),
                "fixed": 0,
                "pre_existing": 0,
                "saved_chars": 0,
            }

        new_failures = [f for f in current_list if f not in prev_set]
        fixed = sorted(prev_set - current_set)
        pre_existing = [f for f in current_list if f in prev_set]

        if not pre_existing:
            header = (
                f"[tt:delta +{len(new_failures)} NEW | {len(fixed)} FIXED | 0 PRE-EXISTING]\n"
            )
            rendered = header + output
            return rendered, {
                "has_baseline": True,
                "new": len(new_failures),
                "fixed": len(fixed),
                "pre_existing": 0,
                "saved_chars": max(0, len(output) - len(rendered)),
            }

        body = _collapse_pre_existing_sections(output, set(pre_existing))
        preview = ", ".join(pre_existing[:6])
        if len(pre_existing) > 6:
            preview += f", +{len(pre_existing) - 6} more"
        header = (
            f"[tt:delta +{len(new_failures)} NEW | {len(fixed)} FIXED | {len(pre_existing)} PRE-EXISTING]\n"
            f"[tt:pre_existing collapsed ({len(pre_existing)}): {preview}]\n"
        )
        rendered = header + body
        return rendered, {
            "has_baseline": True,
            "new": len(new_failures),
            "fixed": len(fixed),
            "pre_existing": len(pre_existing),
            "saved_chars": max(0, len(output) - len(rendered)),
        }
    except Exception:
        safe = output if isinstance(output, str) else ""
        return safe, {
            "has_baseline": False,
            "new": 0,
            "fixed": 0,
            "pre_existing": 0,
            "saved_chars": 0,
        }
