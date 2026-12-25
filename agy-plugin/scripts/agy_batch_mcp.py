"""Minimal zero-dependency stdio JSON-RPC MCP server exposing Trimtok `batch_search`."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from agy_batch_search import run_batch_search  # noqa: E402
from agy_ccr_exec import RECIPE_NAMES, run_ccr_exec  # noqa: E402
from agy_common import plugin_version  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"

BATCH_SEARCH_SCHEMA: dict[str, Any] = {
    "name": "batch_search",
    "description": (
        "Run up to 20 read-only queries (text, regex, glob, allowlisted git) concurrently "
        "in one turn with water-fill budgets, <=8.8 KB UTF-8 cap, and lossless Trimtok CCR ref."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "cwd": {"type": "string", "description": "Optional base directory for relative paths."},
            "maxBytes": {"type": "integer", "description": "Optional UTF-8 byte cap (default 8800, 0 disables)."},
            "queries": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "enum": ["text", "regex", "glob", "git"]},
                        "pattern": {"type": "string", "description": "Search term, regex, glob, or read-only git args."},
                        "path": {"type": "string", "description": "Optional file or directory path."},
                        "glob": {"type": "string", "description": "Optional file filter glob for text/regex."},
                        "caseSensitive": {"type": "boolean"},
                        "contextLines": {"type": "integer"},
                        "outputMode": {"type": "string", "enum": ["content", "files_with_matches", "count"]},
                        "sortBy": {"type": "string", "enum": ["path", "mtime"]},
                        "maxResults": {"type": "integer"},
                    },
                    "required": ["type", "pattern"],
                },
            },
        },
        "required": ["queries"],
    },
}


CCR_EXEC_SCHEMA: dict[str, Any] = {
    "name": "ccr_exec",
    "description": (
        "Run a built-in recipe or short Python snippet over a stored Trimtok CCR `#ref` "
        "without loading the raw payload back into context."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "ref": {"type": "string", "description": "Stored CCR ref starting with '#' (e.g. '#c1')."},
            "recipe": {"type": "string", "enum": list(RECIPE_NAMES), "description": "Reusable block recipe."},
            "code": {"type": "string", "description": "Custom Python reading $TRIMTOK_PAYLOAD."},
            "maxOut": {"type": "integer", "description": "Max output chars (default 4000)."},
        },
        "required": ["ref"],
    },
}


def handle_request(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Dispatch one JSON-RPC 2.0 MCP message and return a response dict (or None for notifications)."""
    method = str(msg.get("method") or "")
    msg_id = msg.get("id")
    if msg_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "trimtok-batch-search", "version": plugin_version()},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": [BATCH_SEARCH_SCHEMA, CCR_EXEC_SCHEMA]}}
    if method == "tools/call":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        tool_name = str(params.get("name") or "")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if tool_name == "batch_search":
            max_bytes = args.get("maxBytes")
            cap = int(max_bytes) if isinstance(max_bytes, int) and max_bytes >= 0 else None
            text, is_error = run_batch_search(
                args.get("queries"),
                cwd=str(args.get("cwd") or ""),
                max_bytes=cap,
            )
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": is_error},
            }
        if tool_name == "ccr_exec":
            max_out = args.get("maxOut")
            limit = int(max_out) if isinstance(max_out, int) and max_out > 0 else 4000
            text, is_error = run_ccr_exec(
                args.get("ref"),
                recipe=args.get("recipe"),
                code=args.get("code"),
                max_out=limit,
            )
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": is_error},
            }
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": f"unknown tool: {tool_name!r}"}],
                "isError": True,
            },
        }
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    """Serve newline-delimited JSON-RPC MCP requests on stdin/stdout."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        if not isinstance(msg, dict):
            continue
        resp = handle_request(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
