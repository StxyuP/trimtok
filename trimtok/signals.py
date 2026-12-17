"""trimtok signals: unified marker shapes, polarity rules, deadline guards, and BPE token estimators."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from functools import wraps
from typing import Any

# Optional accelerators (tiktoken loaded lazily to avoid ~350ms import cost)
_TOKENIZER: Any = None
_TOKENIZER_TRIED = False


def _get_tokenizer() -> Any:
    global _TOKENIZER, _TOKENIZER_TRIED
    if not _TOKENIZER_TRIED:
        _TOKENIZER_TRIED = True
        try:
            import tiktoken
            _TOKENIZER = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _TOKENIZER = None
    return _TOKENIZER


_MSGSPEC_AVAILABLE = False
try:
    import msgspec
    _MSGSPEC_AVAILABLE = True
except Exception:
    pass


# Rust-owned fast paths live in trimtok_fast, including selected batch helpers
# and the six ported pruner modules. They have no Python implementation fallback;
# build the vendored extension with `python scripts/build_fast.py` if unavailable.
def _load_fast() -> Any:
    """Import trimtok_fast; raise an actionable error naming the build step."""
    try:
        from . import trimtok_fast as _tf
    except ImportError:
        try:
            from trimtok import trimtok_fast as _tf  # type: ignore
        except ImportError as _e:
            raise ImportError(
                "trimtok_fast extension missing for this CPython/platform. "
                "Build it: python scripts/build_fast.py  (needs cargo: https://rustup.rs) "
                "— Rust-owned fast paths and pruner APIs have no Python implementation fallback."
            ) from _e
    return _tf


_FAST = _load_fast()


def _surrogate_safe(lines: list[str]) -> list[str]:
    """Return lines encodable to UTF-8; lone surrogates become U+FFFD."""
    safe: list[str] = []
    for _l in lines:
        try:
            _l.encode("utf-8")
            safe.append(_l)
        except UnicodeEncodeError:
            safe.append(_l.encode("utf-8", "replace").decode("utf-8"))
    return safe


def _scan_batch2(
    raw_lines: list[str], norm_lines: list[str]
) -> tuple[list[bool], list[bool], list[str]]:
    """Two-input batch: exempt/value on raw lines, slot-sub on normalized lines.

    Fold loops check the value pattern against the original line but build
    template keys from the normalized line, so both views must cross the FFI
    boundary together. Input lists must have equal length.
    """
    if len(raw_lines) != len(norm_lines):
        raise ValueError("_scan_batch2 requires equal-length raw/norm inputs")
    return _FAST.template_scan_batch2(
        _surrogate_safe(raw_lines), _surrogate_safe(norm_lines)
    )


def _normalize_batch(lines: list[str]) -> list[str]:
    """Port of core._normalize_line (t12): strip ts/pid prefixes, then trim."""
    return _FAST.normalize_batch(_surrogate_safe(lines))


def _fault_sig_batch(lines: list[str]) -> list[str]:
    """Port of core._fault_sig (t12): normalize + session-id replace, len gate."""
    return _FAST.fault_sig_batch(_surrogate_safe(lines))


def _fuzzy_batch(strings: list[str], pairs: list[tuple[int, int]]) -> list[float]:
    """RapidFuzz Levenshtein.normalized_similarity for requested pairs (t12)."""
    return _FAST.fuzzy_batch(_surrogate_safe(strings), pairs)


def _fault_batch(lines: list[str]) -> list[bool]:
    """Whole-payload fault verdicts in one FFI crossing (Rust fault_batch)."""
    return _FAST.fault_batch(_surrogate_safe(lines))


# ---------------------------------------------------------------------------
# 1. BPE Token Estimator & Fast JSON
# ---------------------------------------------------------------------------
_SAMPLE_CHARS = 8192
_SAMPLE_THRESHOLD = 65536
_BPE_PAT = re.compile(
    r"'s|'t|'re|'ve|'m|'ll|'d| ?\w+| ?\d+| ?[^\s\w\d]+|\s+(?!\S)|\s+"
)


def digest(text: str) -> str:
    """Content-addressed 12-hex key, shared by every module."""
    try:
        return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]
    except Exception:
        return ""


def fast_json_loads(data: str | bytes) -> Any:
    """Fastest available JSON deserializer (msgspec > stdlib json)."""
    if _MSGSPEC_AVAILABLE:
        try:
            raw = data if isinstance(data, (bytes, bytearray)) else data.encode("utf-8")
            return msgspec.json.decode(raw)
        except Exception:
            pass
    if isinstance(data, bytes):
        return json.loads(data.decode("utf-8", "replace"))
    return json.loads(data)


def estimate_bpe_tokens(text: str) -> int:
    """Approximate or exact BPE token count. Never raises; 0 for non-str/empty."""
    try:
        if not text or not isinstance(text, str):
            return 0
        tok = _get_tokenizer()
        if tok is not None:
            if len(text) > _SAMPLE_THRESHOLD:
                sample = text[:_SAMPLE_CHARS]
                count = len(tok.encode_ordinary(sample))
                return max(1, int(len(text) * (count / _SAMPLE_CHARS)))
            return len(tok.encode_ordinary(text))
        if len(text) > _SAMPLE_THRESHOLD:
            sample = text[:_SAMPLE_CHARS]
            ratio = len(_BPE_PAT.findall(sample)) / _SAMPLE_CHARS
            return max(1, int(len(text) * ratio))
        return len(_BPE_PAT.findall(text))
    except Exception:
        return 0


def estimate_tokens(text: str) -> int:
    """Standard token estimator interface."""
    return estimate_bpe_tokens(text)


def estimate_bpe_gain(before: str, after: str) -> int:
    """Token gain of a fold (before - after); >0 means the fold is worth it."""
    return estimate_bpe_tokens(before) - estimate_bpe_tokens(after)


def tok_pair(orig: str, cand: str) -> tuple[int, int]:
    """Token counts for the BPE non-inflation gate.

    A real BPE pass costs ~0.5 ms per KB, which dominates a file read. When the
    candidate is clearly shorter (<90% of the original) the char ratio already
    proves the token count dropped, so the expensive pass is only used for the
    near-equal case where it actually matters.
    """
    if len(cand) < len(orig) * 0.9:
        return len(orig) // 4, len(cand) // 4
    return estimate_tokens(orig), estimate_tokens(cand)


def tok_pair_prechecked(orig_len: int, cand_len: int) -> bool:
    """True when tok_pair(cand) would skip BPE anyway (char ratio decides).

    Lets callers skip the near-equal estimate entirely for a clear loss
    (cand_len >= orig_len): BPE cannot overcome a non-shorter candidate here,
    so the gate outcome is already known without the pass.
    """
    return cand_len < orig_len * 0.9


# ---------------------------------------------------------------------------
# 2. Polarity & Error Detection
# ---------------------------------------------------------------------------
# Fault classification lives in Rust (`trimtok_fast.fault_line`): the error
# alternation, the pass-verdict guard and the benign-phrase strip are
# documented in `rust/trimtok_fast/src/lib.rs`.


def is_fault_line(line: str) -> bool:
    """True when the line carries a fault verdict (Rust trimtok_fast.is_fault_line)."""
    if not line:
        return False
    return _FAST.is_fault_line(line)


# ---------------------------------------------------------------------------
# 3. Markers & Sentinels
# ---------------------------------------------------------------------------
SENTINEL_RE = re.compile(
    r"\[(?:@#[0-9A-Za-z]+(?:x\d+)?\]"
    r"|tt:(?:legend\]|[a-z_]+\b[^\]]*(?:retrieve:[0-9a-f]+|#[0-9A-Za-z]+)))"
)

KEEP_PREFIX = "TRIMTOK_KEEP:"


def has_marker_head(text: str) -> bool:
    """True when the text *is* trimtok output: a marker on its first line.

    An unanchored search let any payload that merely quotes a marker (a README,
    trimtok's own source, a test echoing one) bypass compression forever.
    """
    if not text:
        return False
    head = text.lstrip()[:200].split("\n", 1)[0]
    return bool(SENTINEL_RE.search(head))


def has_persisted_stubs(text: str) -> bool:
    """True when text contains concrete persisted trimtok stubs anywhere."""
    try:
        from .guard import has_persisted_stubs as _guard_has_stubs
        return _guard_has_stubs(text)
    except ImportError:
        try:
            from guard import has_persisted_stubs as _guard_has_stubs  # type: ignore
            return _guard_has_stubs(text)
        except Exception:
            return False
    except Exception:
        return False

# SLOT_RE pattern now lives in rust/trimtok_fast (t11 Rust-only); see _load_fast above.

LEGEND_FOLD = "[tt:legend] Fold markers: [repeated Nx], [@#ref] (xN = N lines). Full originals in CCR via trimtok_retrieve."
LEGEND_TOON = (
    "[tt:legend] TOON table (lossless): \"@prefix(A)=base\" = shared path "
    "shorthand; \"@rows[N]{f1,f2}:\" header, then N rows, cells split by \"|\" "
    "(quoted = literal)."
)
def is_important(line: str) -> bool:
    """True when a line contains an error, exception, or failure indicator."""
    if not line:
        return False
    if line.startswith(KEEP_PREFIX):
        return True
    return is_fault_line(line)


def terminal_head(kind: str, hidden: int, ref: str) -> str:
    return f"[tt:terminal kind={kind} hidden={hidden} #{ref}]"


def tool_head(saved: int, ref: str) -> str:
    return f"[tt:tool kind=result saved={saved} #{ref}]"


def adaptive_terminal_head(
    kind: str,
    omitted_lines: int,
    digest: str,
    raw_len: int,
    gross_saved_chars: int,
    legend: str = LEGEND_FOLD,
    *,
    force_tier: int | None = None,
    errors_hidden: int = 0,
) -> list[str]:
    """Header lines scaled by saving, not payload size.

    Tier 0 none, tier 1 nano (~18c), tier 2 compact (~60c), tier 3 full (~165c).
    """
    if omitted_lines <= 0 and force_tier is None:
        return []
    ref = digest if digest.startswith("#") else f"#{digest}"
    tier = force_tier
    if tier is None:
        # Driven by the saving: a 10 KB payload that saved 100 chars must not
        # carry a 165-char header.
        if gross_saved_chars < 240:
            tier = 1
        elif gross_saved_chars < 450:
            tier = 2
        else:
            tier = 3

    if tier <= 0:
        return []
    if errors_hidden:
        # Never let the reader miss a dropped error line: the count needs at least
        # the compact tag, even when the saving would only pay for the nano one.
        tier = max(tier, 2)
        tag = f" errors_hidden={errors_hidden}"
    else:
        tag = ""
    if tier == 1:
        return [f"[tt:{ref} -{omitted_lines}L{tag}]"]
    if tier == 2:
        return [f"[tt:{kind} -{omitted_lines}L {ref} | retrieve(hash=\"{ref}\", section=\"errors|diff|tail\"){tag}]"]
    full = terminal_head(kind, omitted_lines, digest.lstrip("#"))
    if tag:
        full = full[:-1] + tag + "]" if full.endswith("]") else full + tag
    return [full, legend]


def adaptive_tool_head(
    saved_chars: int,
    digest: str,
    raw_len: int,
    *,
    is_lossless_only: bool = False,
    force_tier: int | None = None,
    hidden_lines: int = 0,
    hidden_kind: str = "",
) -> str:
    """Return tool header scaled to payload size and lossiness (Tier 0..3).

    Tier 0: nothing was removed (lossless-only result) -> "" (no header)
    Tier 1: 1-line nano tag (~18 chars)
    Tier 2: 1-line compact tag with a retrieve() hint (~60 chars)
    Tier 3: full tool_head with kind/saved/ref (~45 chars)
    """
    if is_lossless_only and force_tier is None:
        return ""
    ref = digest if digest.startswith("#") else f"#{digest}"
    tier = force_tier
    if tier is None:
        # Saving-driven, like adaptive_terminal_head: a small saving must not
        # carry a header bigger than the saving.
        if saved_chars < 240:
            tier = 1
        elif saved_chars < 450:
            tier = 2
        else:
            tier = 3

    if tier <= 0:
        return ""
    # A fold with no visible announcement is silent data removal: the reader of
    # the header must see how many lines are missing and how to get them back.
    # (file_skeleton/file_structure lanes emit in-body [tt:body]/[tt:prose]
    # markers; the header must say "N lines folded" for them to be trusted.)
    hidden_tag = ""
    if hidden_lines > 0:
        verb = hidden_kind or "lines"
        if tier == 1:
            hidden_tag = f" {verb}=+{hidden_lines}L"
        else:
            hidden_tag = f" [{verb}={hidden_lines}L -> trimtok_retrieve]"
    if tier == 1:
        return f"[tt:{ref} -{saved_chars}c{hidden_tag}]"                       # ~18 chars
    if tier == 2:
        head = tool_head(saved_chars, digest.lstrip("#"))
        return head + hidden_tag if not hidden_tag else head[:-1] + hidden_tag + "]"
    return f"[tt:tool kind=result saved={saved_chars} {ref}{hidden_tag} | retrieve(hash=\"{ref}\")]"


def seen_lines(count: int, ref: str) -> str:
    return f"[@#{ref}x{count}]"


def seen_line(ref: str) -> str:
    return f"[@#{ref}]"


def masked(chars: int, ref: str) -> str:
    return f"[tt:masked chars={chars} #{ref}]"


def template_head(count: int, ref: str) -> str:
    return f"[tt:template lines={count} #{ref}]"


def shingle_head(count: int, ref: str) -> str:
    return f"[tt:shingle #{ref}]"


def headtail_head(kept_head: int, kept_tail: int, omitted: int, ref: str) -> str:
    return f"[tt:headtail omitted={omitted} #{ref}]"


# _EXEMPT_RE / _VALUE_LINE_RE patterns now live in rust/trimtok_fast (t11 Rust-only).


def is_exempt(line: str) -> bool:
    """True when a line carries a volatile slot value or TRIMTOK_KEEP marker.

    Thin wrapper over the Rust trimtok_fast.is_exempt (single-line path used
    outside fold loops). Never raises: lone surrogates are replaced before the
    FFI crossing.
    """
    try:
        if not line:
            return False
        safe = _surrogate_safe([line])[0]
        return bool(_FAST.is_exempt(safe))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 4. Guard & ANSI Utilities
# ---------------------------------------------------------------------------
VERBATIM_TOOLS = frozenset({"read_file", "write_to_file", "replace_file_content", "ask_question"})
# Read tools whose payload is a numbered file body: the stateful file engine
# handles them, so they are NOT verbatim-only.
_READ_FILE_LIKE = frozenset({"read_file", "read_file_extra", "view_file", "get_file"})

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][AB0]")


def strip_ansi(text: str) -> str:
    if "\x1b" not in text and "\x9b" not in text:
        return text
    return _ANSI_RE.sub("", text)


class Deadline:
    """Monotonic deadline guard with configurable budget."""

    def __init__(self, budget_ms: float = 50.0) -> None:
        self.budget_ms = max(1.0, budget_ms)
        self.deadline = time.monotonic() + (self.budget_ms / 1000.0)

    def check(self) -> None:
        if time.monotonic() > self.deadline:
            raise TimeoutError(f"Trimtok deadline exceeded ({self.budget_ms:.1f}ms)")


_ANCHOR_RE = re.compile(
    r"[\w\-\./]+\.[a-zA-Z0-9_]+:\d+"
    r"|\b[A-Za-z]+(?:Error|Exception)\b"
    r"|\b(?:FAILED|PASSED|ERROR:)\b"
    r"|\btest_[a-zA-Z0-9_]+\b"
)

def score_anchor_preservation(original: str, candidate: str) -> float:
    # Navigation anchors (file:line, test names, errors) must survive compression
    # Cheap prefilter: skip regex scan when no anchor-looking substring exists.
    if ":" not in original and not any(
        h in original for h in ("Error", "Exception", "FAILED", "PASSED", "ERROR:", "test_")
    ):
        return 1.0
    orig_anchors = set(_ANCHOR_RE.findall(original))
    if not orig_anchors:
        return 1.0
    cand_anchors = set(_ANCHOR_RE.findall(candidate))
    return len(orig_anchors & cand_anchors) / len(orig_anchors)


import threading as _threading
from collections import OrderedDict as _OrderedDict

_THRASH_LOCK = _threading.Lock()
_THRASH_STATE: _OrderedDict[str, dict[str, Any]] = _OrderedDict()
_MAX_THRASH_SESSIONS = 128

def reset_thrash_tracker() -> None:
    with _THRASH_LOCK:
        _THRASH_STATE.clear()

def check_command_thrash(session_id: str, cmd: str, output: str, exit_code: int) -> str | None:
    with _THRASH_LOCK:
        if exit_code == 0 or not cmd:
            _THRASH_STATE.pop(session_id, None)
            return None
        state = _THRASH_STATE.get(session_id)
        if state and state.get("last_cmd") == cmd:
            state["streak"] = state.get("streak", 1) + 1
            _THRASH_STATE.move_to_end(session_id)
        else:
            state = {"last_cmd": cmd, "streak": 1}
            _THRASH_STATE[session_id] = state
            while len(_THRASH_STATE) > _MAX_THRASH_SESSIONS:
                _THRASH_STATE.popitem(last=False)
        if state["streak"] >= 3:
            return f"[tt:loop_warning streak={state['streak']} hint=\"'{cmd}' failed {state['streak']} times; inspect root cause instead of re-running\"]"
        return None


_SOURCE_CODE_EXTS = frozenset({
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".rs", ".go", ".c", ".h", ".cpp", ".cc", ".cxx", ".hpp",
    ".java", ".kt", ".swift", ".cs", ".rb", ".php", ".scala"
})

_HOTSPOT_PY_RE = re.compile(r'File "([^"]+)", line (\d+)')
_HOTSPOT_GENERIC_RE = re.compile(
    r'(?:^|[\s\(\[\'"])((?:[a-zA-Z]:[\\/]|/|[a-zA-Z0-9_\-\.]+)[a-zA-Z0-9_\-\./\\]+\.([a-zA-Z0-9_]+)):(\d+)(?::\d+)?'
)


def extract_traceback_hotspots(text: str, max_files: int = 5) -> dict[str, list[int]]:
    """Extract (file_path, line_no) failure hotspots from traceback/compiler output.

    Pure stdlib, sub-millisecond regex scanner. Returns mapping of normalized
    path -> sorted list of line numbers, bounded by `max_files`.
    """
    if not text or not isinstance(text, str):
        return {}
    # Cheap prefilter: if no line numbers or file markers exist, skip scanning
    if "line " not in text and ":" not in text:
        return {}

    found: dict[str, set[int]] = {}

    # Pass 1: Python-style File "path", line N
    for m in _HOTSPOT_PY_RE.finditer(text):
        p, ln = m.group(1).strip(), m.group(2)
        _, ext = os.path.splitext(p)
        if ext.lower() in _SOURCE_CODE_EXTS:
            norm_p = os.path.normcase(os.path.normpath(p))
            try:
                found.setdefault(norm_p, set()).add(int(ln))
            except (ValueError, TypeError):
                pass
            if len(found) >= max_files:
                break

    # Pass 2: Compiler/pytest-style path.ext:line[:col]
    if len(found) < max_files:
        for m in _HOTSPOT_GENERIC_RE.finditer(text):
            p, ext, ln = m.group(1).strip(), "." + m.group(2).lower(), m.group(3)
            if ext in _SOURCE_CODE_EXTS:
                norm_p = os.path.normcase(os.path.normpath(p))
                try:
                    found.setdefault(norm_p, set()).add(int(ln))
                except (ValueError, TypeError):
                    pass
                if len(found) >= max_files:
                    break

    return {p: sorted(lines)[:10] for p, lines in list(found.items())[:max_files]}





_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def utf8_clean(text: str) -> str:
    """Strip lone surrogates so the text is always UTF-8 encodable."""
    if text.isascii():
        return text
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        # D800-DFFF in a str is always unpaired; one U+FFFD each.
        return _LONE_SURROGATE.sub("\ufffd", text)


def utf8_safe_returns(fn):
    """Wrap a compressor so every string it returns is UTF-8 encodable."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        result = fn(*args, **kwargs)
        if isinstance(result, str):
            return utf8_clean(result)
        if isinstance(result, tuple) and result and isinstance(result[0], str):
            cleaned = utf8_clean(result[0])
            if cleaned is not result[0] and len(result) > 1 and isinstance(result[1], dict):
                result[1]["surrogate_clean"] = True
            return (cleaned,) + result[1:]
        return result

    return wrapper
