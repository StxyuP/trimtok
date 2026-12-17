---
name: context-compression-ecosystem
description: "Use when evaluating context token compression ecosystems."
version: 1.1.0
author: Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [context-compression, token-optimizer, trimtok, lcc, rtk, snip, squeez, toon, jina, trafilatura]
    related_skills: [context-compression-maintenance, codebase-inspection]
---

# Context & Token Compression Ecosystem Guide

## When to use
- Choosing, designing, or evaluating context compression pipelines for coding agents.
- Comparing mechanisms across CLI proxies, hook compressors, AST skeletonizers, and compaction managers.
- Deciding which compression layer (pre-execution, post-execution, compaction, serialization, web intake) to target.

## Architectural Layers (Taxonomy)

1. **Pre-Execution / Command Rewriters (`snip`, `rtk`)**:
   - Intercepts shell commands BEFORE execution and injects flags (`pytest -q --tb=short`, `go test -json`, `git log --oneline -n 20`).
   - Advantage: Eliminates noise before process I/O and terminal pipe buffering occur.
   - Pitfall: Can break tools expecting specific stdout formats or conflict with explicit user flags.

2. **Post-Execution / Hook Output Compressors (`trimtok`, `squeez`, `token-optimizer`)**:
   - Intercepts stdout/stderr after process exit.
   - Advantage: Safe against command failure; can inspect full exit code and error trace.
   - Core levers: ANSI stripping, framework traceback pruning (omitting internal library frames), log repeat folding, and cross-turn stateful delta (`[tt:delta]`).

3. **Session & Compaction Lifecycle (`lcc`, `token-optimizer`)**:
   - Intercepts agent `/compact` lifecycle hooks.
   - Anti-Lossy Compaction pattern: Stashes raw tool outputs into local disk cache with `#c...` retrieval markers while preserving user and assistant reasoning messages verbatim.
   - Factual accuracy benchmark: Stashed verbatim retains ~98% factual recall vs ~73% on LLM summary.

4. **Code Structure & Serialization (`Aider`, `laravel-toon`, `Repomix`, `mcp-compressor`)**:
   - AST skeletonization: Folds function bodies while preserving signatures, types, and docstrings.
   - TOON (Token-Oriented Object Notation): Transcodes nested JSON arrays into columnar tables with 50-69% token reduction.
   - Repo-Map (Aider): Tree-sitter symbol graph + Personalized PageRank fitted to a fixed token budget.
   - Deferred Schema Loading (mcp-compressor): Hides massive tool schemas behind `get_tool_schema` on demand.

5. **Linguistic Grammar Stripping (`caveman`)**:
   - Strips predictable grammar/connectives from natural language prompts.
   - STRICT RULE: Never use on source code, JSON, diffs, or logs — syntax breaks immediately.

6. **Model Weight Quantization & Pruning (`LightCompress` / LLMC)**:
   - CRITICAL DISTINCTION: Model weight / KV cache compression (QuaRot, AWQ, Wanda) operates inside GPU memory during inference. It is NOT prompt/context window compression. Never conflate the two.

7. **Web & Document Intake Stream Shaving (`Jina Reader`, `Trafilatura`, `Tiered Intake`)**:
   - URL Target De-bloat: Stripping markdown URL targets `[Anchor](https://...)` -> `Anchor` cuts link-dense web documents (Wikipedia, API docs, docs.python.org) by 35–45% in <6ms with zero information loss.
   - Heuristic Noise Pruning: Filters cookie consent notices, navigation breadcrumbs (`Home > ...`), social share links, and citation tags (`[[1]]`, `[[edit]]`).
   - Heading + Factsheet Digest: Preserves headings (`#`, `##`), markdown tables, and code fences verbatim, while retaining the first 2 descriptive lines of each section and folding deep narrative prose runs into CCR stubs (`[tt:prose]`). Achieves 75–96% token reduction on real web scrapes while enabling single-turn comprehension without subsequent tool calls.

## Always-On Engineering Rules
- **Complementary portfolios are not mutually exclusive options.** When the request names several output lanes or reduction functions, map each to its own mechanism and interface, then evaluate each independently and in composition; ask the user to choose only when a real product trade-off makes the methods incompatible.
- **Transfer mechanisms, not third-party claims.** Read primary sources, check whether the current hook/API has the context the method requires, and measure locally on a matching real corpus; vendor/paper benchmark numbers are not trimtok results.
- **Avoid the RTK Multi-Turn Trap in File Reading**: Aggressive signature-only stripping (`signatures only`) eliminates all implementation details, creating a multi-turn penalty where agents are forced into repetitive `read_file` loops that inflate total session tokens and turn latency. Enforce Single-Turn Comprehension: retain short utility/helper functions (<20 lines), interfaces, and types inline; fold only oversized functions (>25 lines) into CCR-retrievable stubs with intact `LINE|` prefixes for 100% patch alignment.
- **Anchor Preservation Floor**: Before emitting high-reduction (>80%) output, score surviving navigation anchors (`file:line`, file paths, test verdicts) on code, diff, and test payloads under 50KB. If anchor score < 0.70, revert to verbatim original. Never apply anchor floors to large server log tail dumps where historical turn logs legitimately drop out of active windows.
- **Pre-Execution Argument Injection (`snip` pattern)**: When intercepting commands before execution (`pytest`, `git log`, `cargo test`), always evaluate `skip_if_present` flags before injecting options (e.g., skip `-q` if `-v` or `--verbose` exists) to prevent breaking explicit user intent.
- **Directory Grouping for File Listings (`squeez` pattern)**: Collapse sibling file entries in the same directory (threshold >= 5 files) to `dir/ N modified` during `git status` or file tree inspection to condense boilerplate without losing path anchors.
- **Success Collapse on Monotonic Verbs**: For clean build/push/deploy commands (`npm install`, `docker pull`, `git push`) with exit code 0 and zero error indicators, collapse full output to a single-line success summary.
- **Thrash Guard / Loop Detection (`token-optimizer` pattern)**: Track command execution across turns. If a command fails >= 3 times consecutively with differing errors (edit-compile-fail cycle) or repeats identical output, inject an in-band nudge to steer the agent out of the loop.
- **Anti-Lossy Compaction Hook (`lcc` pattern)**: During `/compact`, stash raw tool outputs into local content-addressed storage (`#c...`) and preserve user and assistant reasoning messages verbatim. Never allow lossy LLM summarization to destroy exact file paths, line numbers, or crash identifiers.
- **Fail-Open Deadline**: Compression must be bounded by monotonic deadline timers (`guard_ms`). Timeouts must return raw original without blocking.
- **Strict In-Memory Roundtrip on Codecs**: Any structured transcode (e.g., JSON -> TOON) must decode back and assert equality against the source in memory before emission.
- **Honest Telemetry**: Compute reduction exclusively from `sum(saved)/sum(before)` over production logs (purging internal test harness rows). Never use `1 - after/before` (passthrough rows with after=0 inflate by 3.5x).
