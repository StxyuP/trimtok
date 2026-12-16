"""Stack-trace pruning: drop framework frames and repetition from Python/JS traces.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations

import re

_PY_TB_START = re.compile(r"^\s*Traceback \(most recent call last\):")
_PY_FRAME_RE = re.compile(r"^  File \"([^\"]+)\", line (\d+), in (.*)$")
_JS_FRAME_RE = re.compile(r"^\s+at\s+(?:(?:new\s+)?([^\s(]+)\s+\()?(.*?)(?::(\d+):(\d+))?\)?$")

_FRAMEWORK_PATH_RE = re.compile(
    r"(?i)(?:site-packages|dist-packages|node_modules|<frozen|lib[/\\]python\d|"
    r"unittest[/\\]case\.py|_pytest[/\\]|pluggy[/\\]|starlette[/\\]|"
    r"fastapi[/\\]|click[/\\]|tornado[/\\]|flask[/\\]|urllib3[/\\]|requests[/\\])"
)

MIN_FRAMEWORK_RUN = 2


def _is_framework_path(path: str) -> bool:
    """True when a frame path points inside a framework or library, not user code."""
    return bool(_FRAMEWORK_PATH_RE.search(path or ""))


def prune_python_traceback(lines: list[str]) -> list[str]:
    """Parse and prune Python traceback blocks within a line list."""
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not _PY_TB_START.match(line):
            out.append(line)
            i += 1
            continue

        tb_head = line
        i += 1
        frames: list[tuple[str, list[str], bool]] = []
        while i < n:
            m = _PY_FRAME_RE.match(lines[i])
            if m:
                hdr = lines[i]
                extra: list[str] = []
                i += 1
                # Consume code line + optional Python 3.11+ caret highlight lines (`~~~~^^^^`)
                while i < n and len(extra) < 3 and (lines[i].startswith("    ") or lines[i].startswith("\t")):
                    if _PY_FRAME_RE.match(lines[i]):
                        break
                    extra.append(lines[i])
                    i += 1
                is_fw = _is_framework_path(m.group(1))
                frames.append((hdr, extra, is_fw))
            else:
                break

        if len(frames) <= 3:
            out.append(tb_head)
            for hdr, extra, _ in frames:
                out.append(hdr)
                out.extend(extra)
            continue

        kept_blocks: list[tuple[str, list[str]] | str] = []
        kept_blocks.append((frames[0][0], frames[0][1]))

        fw_run = 0
        j = 1
        m_frames = len(frames) - 1
        while j < m_frames:
            hdr, code, is_fw = frames[j]
            if is_fw:
                fw_run += 1
                j += 1
                continue
            if fw_run > 0:
                if fw_run >= MIN_FRAMEWORK_RUN:
                    kept_blocks.append(f"  [... {fw_run} framework frames omitted ...]")
                else:
                    for k in range(j - fw_run, j):
                        kept_blocks.append((frames[k][0], frames[k][1]))
                fw_run = 0
            kept_blocks.append((hdr, code))
            j += 1

        if fw_run > 0:
            if fw_run >= MIN_FRAMEWORK_RUN:
                kept_blocks.append(f"  [... {fw_run} framework frames omitted ...]")
            else:
                for k in range(m_frames - fw_run, m_frames):
                    kept_blocks.append((frames[k][0], frames[k][1]))

        kept_blocks.append((frames[-1][0], frames[-1][1]))

        out.append(tb_head)
        for item in kept_blocks:
            if isinstance(item, str):
                out.append(item)
            else:
                out.append(item[0])
                out.extend(item[1])

    return out


def prune_js_traceback(lines: list[str]) -> list[str]:
    """Parse and prune Node/JS traceback lines."""
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not _JS_FRAME_RE.match(line):
            out.append(line)
            i += 1
            continue

        frames: list[tuple[str, bool]] = []
        while i < n and _JS_FRAME_RE.match(lines[i]):
            hdr = lines[i]
            is_fw = _is_framework_path(hdr)
            frames.append((hdr, is_fw))
            i += 1

        if len(frames) <= 3:
            for hdr, _ in frames:
                out.append(hdr)
            continue

        out.append(frames[0][0])
        fw_run = 0
        j = 1
        m_frames = len(frames) - 1
        while j < m_frames:
            hdr, is_fw = frames[j]
            if is_fw:
                fw_run += 1
                j += 1
                continue
            if fw_run > 0:
                if fw_run >= MIN_FRAMEWORK_RUN:
                    out.append(f"    [... {fw_run} framework frames omitted ...]")
                else:
                    for k in range(j - fw_run, j):
                        out.append(frames[k][0])
                fw_run = 0
            out.append(hdr)
            j += 1
        if fw_run > 0:
            if fw_run >= MIN_FRAMEWORK_RUN:
                out.append(f"    [... {fw_run} framework frames omitted ...]")
            else:
                for k in range(m_frames - fw_run, m_frames):
                    out.append(frames[k][0])
        out.append(frames[-1][0])

    return out


def prune_traceback(text: str) -> str:
    """Entry point: inspect text and prune recognized framework frames."""
    try:
        if not text:
            return text
        has_py = "Traceback (most recent call last):" in text
        has_js = "\n    at " in text or "\n  at " in text or text.startswith("    at ") or text.startswith("  at ")
        if not has_py and not has_js:
            return text
        lines = text.split("\n")
        if has_py:
            lines = prune_python_traceback(lines)
        if has_js:
            lines = prune_js_traceback(lines)
        res = "\n".join(lines)
        return res if len(res) < len(text) else text
    except Exception:
        return text
