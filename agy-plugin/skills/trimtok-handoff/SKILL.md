---
name: trimtok-handoff
description: "Hand off current chat into a fresh continuation chat."
---

# Trimtok Handoff

Use when the user runs `/trimtok-handoff` or asks to move the current long conversation into a fresh chat with a compact handoff summary.

## Procedure

1. Choose the command matching the request:
   - Default (new chat immediately):
     `trimtok handoff --last --new-chat`
   - If the user asks to split a focused task into a fresh worker room:
     `trimtok handoff --last --new-chat --split --intent "<purpose>" --owns "<files/systems>" --do-not-touch "<parent files/crons/bg tasks>" --done-when "<proof>"`
   - If the user passed a next goal or focus after `/trimtok-handoff`:
     `trimtok handoff --last --new-chat --goal "<exact user goal>"`
   - If the user asked for a short custom title:
     add `--title "<title>"`
   - If the user asked to preview/copy Markdown without opening a new chat:
     `trimtok handoff --last` (add `--split ...` to preview the 4-line Split Contract)
2. Run the command directly in the shell without editing or compressing its output.
3. Verify exit code `0`:
   - For `--new-chat`, return the exact `[Open <short-id>](conversation://<id>)` link and the size/timing summary printed by the command.
   - If `trimtok handoff` exits non-zero or prints no conversation link, report the real stderr/stdout verbatim and stop; do not invent a link.
   - For preview mode, return the generated Markdown block verbatim so the user can copy it into another host or chat.

## Constraints

- Skip creating a second handoff chat when one was already created for the same turn unless the user asks for another.
- Keep the fresh chat's `--goal` strictly to what the user requested; do not expand scope.
- Never let a handoff summary invent `#ref` ids, git hashes, or file paths; keep factual sections from `trimtok handoff` verbatim.
- In `--split` mode, supply only the 4 contract flags (`--intent`, `--owns`, `--do-not-touch`, `--done-when`); never let an LLM rewrite the deterministic fact spine.

## Optional 1-Shot Semantic Note (No Tool Loops)

Only when the user explicitly asks to enrich the handoff summary with deeper rationale before switching chats, run `trimtok handoff --last` first (for the deterministic fact spine) and append up to 4 concise bullets in a single pass with zero extra tool calls: `Hard Constraints`, `Decisions & Why`, `Open Questions / Blockers`, and `Next Action (pending user confirmation)`.
