---
name: git-history-surgery
description: Git history surgery and per-commit verification for Trimtok
version: "1.0.0"
author: hermes-agent
license: MIT
metadata:
  hermes:
    tags: [git, history, commit, verification, trimtok]
    related_skills: [trimtok]
---

# Git History Surgery & Per-Commit Verification — Trimtok

## When to Use

Reshaping Trimtok commit history: splitting one commit into several, recovering specific files from an earlier commit without dragging the whole diff, amending a commit message or content, or verifying that each intermediate commit passes its own tests before merging.

## Command reference

### Recover files from another commit (cherry-pick pathspec replacement)

Git on Windows at version 2.56 and earlier does NOT accept a pathspec after `git cherry-pick` — it errors with "bad revision <path>". Use this instead:

```
git checkout <sha> -- <path1> <path2>
git add <path1> <path2>
git commit -m "..."
```

This applies the exact file states from `<sha>` into the index and worktree — the same net effect as cherry-picking one commit's changes to those paths, without needing editor interaction.

### Verify each commit independently

After every commit on a working branch:

```
git checkout <sha>
python -m pytest -q <targeted test files>
```

Record the real pass/fail count. A green full suite on HEAD does not prove each intermediate commit is self-consistent; `git bisect` breaks on red intermediate commits.

### Bisect-safe commit ordering

When a refactor removes a symbol that existing tests mock, carry the mock fix in the SAME commit as the removal — never a later commit. Otherwise the refactor commit fails its own targeted suite and violates "each commit passes on its own."

### Rebase editor stall → abort

If `git rebase -i` stops at an editor with a clean todo list (no file edits pending), run:

```
git rebase --abort
```

Then use `git checkout <sha> -- <paths>` + `git commit` instead. No editor is required on Windows Git Bash.

### Commit message must match real diff stat

Before writing the message:

```
git diff --stat HEAD
```

If the message claims "split files / break along seams" but `def` counts and line growth show no structural change, rewrite the message to match real scope, or do the split in a separate change first. Do not claim work not done.

### Untracked test files vanish on checkout

`git status --porcelain` shows `??` entries. `git add` them before checkout or commit, or they disappear when switching commits.

### Smoke-test behavior changes with a real probe

When changing an error path, timeout header, or any user-visible behavior, write a standalone script in the scratch directory (never inside the repo), run it against the real code, and assert the exact output line before declaring done.

## Commit message template

```
<type>(<scope>): <one-line summary>

- <bullet 1: what changed and why>
- <bullet 2: real numbers, if measured (e.g. "terminal fold 48.4ms -> 35.8ms")>
- <bullet 3: test impact (e.g. "test_dead_ranges mocks tok_pair instead of estimate_tokens so this commit passes on its own")>

Measured: <before> -> <after> on <machine>, median of N runs.
```

## Verdict rule

Before any Trimtok commit, give exactly one verdict — **GO**, **ITERATE**, or **KILL** — never hedge or soften.

- GO = all checks pass, real evidence attached.
- ITERATE = fix the listed issues, then re-review.
- KILL = revert the change and take a different approach.