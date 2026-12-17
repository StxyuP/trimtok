---
name: rust-dialect-contract
description: CPython ↔ regex dialect contract module for Rust porting
author: stx
version: "1.0.0"
metadata:
  hermes:
    tags: [rust, dialect, parity, regex, trimtok]
    related_skills: [trimtok]
---

# Rust dialect contract module (CPython ↔ regex parity)

Use when porting Python `re` patterns to the Rust `regex` crate and you need a single source of truth for the dialect gaps, not hand-translated classes scattered across patterns.

## When to apply

- Porting a Python module whose core logic is regex-driven.
- Patterns were hand-translated from CPython `re` and you suspect drift (whitespace, word, case-fold, anchor differences).
- You want a test that fails if someone adds a third spelling of the same class.

## Procedure

### 1. Record the four gaps in one module (`dialect.rs`)

CPython `re` and Rust `regex` differ in four places. Document each once, then export canonical constants instead of inlining patterns:

| Gap | Python behavior | Rust `regex` behavior | Fix |
|---|---|---|---|
| `\s` | Unicode White_Space + U+001C–U+001F | Unicode White_Space only | `WS` / `WS_COMPACT` include U+001C–U+001F |
| `\w` | `\p{L}\p{N}_`, marks excluded | `\w` counts Mn marks as word chars | `WORD = \p{L}\p{N}_`; never use `\w` |
| `(?i)` | Folds U+0130/U+0131, U+017F, U+212A | Simple case fold only | `CI_I`, `CI_S`, `CI_K` spell those folds |
| `$` | Matches before one trailing `\n` | Matches only at end of input | End patterns with `\n?$` explicitly |

### 2. Export canonical constants

```rust
pub const WS: &str = r"[...]";      // expanded spelling
pub const WS_COMPACT: &str = r"[...]"; // range spelling of same set
pub const WORD: &str = r"\p{L}\p{N}_";
pub const CI_I: &str = "[Ii\u{130}\u{131}]";
pub const CI_S: &str = "[Ss\u{17f}]";
pub const CI_K: &str = "[Kk\u{212a}]";
```

Do not add a fifth whitespace spelling. Every pattern in the crate uses `WS` or `WS_COMPACT`.

### 3. Contract tests (`#[cfg(test)] mod tests`)

Write tests that prove parity, not just that the code runs:

- **Whitespace over all code points:** iterate `0..=0x10FFFF`, compare each `char` against Python `str.isspace()` (Unicode White_Space + U+001C–U+001F). Both `WS` and `WS_COMPACT` must agree on every code point.
- **Word class rejects marks:** Thai vowel sign U+0E35 is a mark. `WORD` must reject it; Rust `\w` must accept it (proves the gap is real).
- **Case folds:** `CI_I` matches `i`, `I`, U+0130, U+0131; `CI_S` matches `s`, `S`, U+017F; `CI_K` matches `k`, `K`, U+212A.
- **Source scan:** read `lib.rs` source, scan every `[...]` class containing `\x{85}`; assert each is `WS` or `WS_COMPACT`; fail if a third spelling appears. Require ≥20 matches so the scan is not vacuous.

### 4. Wire the module

Add `pub mod dialect;` in `lib.rs` before the first `use regex::Regex;` so the module is compiled and the test runs.

### 5. Verification commands

```
cargo test -p trimtok-core          # dialect tests + any other unit tests
scripts/build_fast.py               # rebuild .pyd if trimtok-core changed
rust/parity/check.py                # byte-identical gate against golden
python -m pytest -q                 # full Python suite
```

On Windows, set `TMPDIR` to an external writable path before running gate scripts — the Hermes scratch dir can reject `mkdtemp` with WinError 5 and land debris in the repo root.

## Pitfalls

- **Duplicate whitespace spellings:** hand-translating the class inline instead of reusing `WS`/`WS_COMPACT` is the #1 source of dialect drift. The source-scan test catches it only if you run it.
- **`\w` silently accepts marks:** Rust `char::is_whitespace` does not count U+001C–U+001F; CPython `str.split()` does. Carry `py_is_space` in the port, never assume `\s` is enough.
- **`$` before trailing newline:** Python's `$` matches at end-of-input or before one trailing `\n`; Rust's `$` matches only at end-of-input. Patterns needing Python behavior must end with `\n?$` explicitly.

