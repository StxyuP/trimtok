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
   - If the user passed a next goal or focus after `/trimtok-handoff`:
     `trimtok handoff --last --new-chat --goal "<exact user goal>"`
   - If the user asked for a short custom title:
     add `--title "<title>"`
   - If the user asked to preview/copy Markdown without opening a new chat:
     `trimtok handoff --last`
2. Run the command directly in the shell without editing or compressing its output.
3. Verify exit code `0`:
   - For `--new-chat`, return the exact `[Open <short-id>](conversation://<id>)` link and the size/timing summary printed by the command.
   - If `trimtok handoff` exits non-zero or prints no conversation link, report the real stderr/stdout verbatim and stop; do not invent a link.
   - For preview mode, return the generated Markdown block verbatim so the user can copy it into another host or chat.

## Constraints

- Skip creating a second handoff chat when one was already created for the same turn unless the user asks for another.
- Keep the fresh chat's `--goal` strictly to what the user requested; do not expand scope.
