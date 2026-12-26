"""Antigravity localhost adapter for `trimtok handoff --new-chat`.

Kept under `agy-plugin/scripts/` so the universal `trimtok/` package stays
100% free of HTTP/socket imports (enforced by tests/test_offline_invariant.py).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any


def create_agy_handoff_chat(markdown: str, *, title: str = "Handoff continuation") -> str:
    """Create a fresh Antigravity conversation pre-loaded with handoff Markdown."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        raise RuntimeError("ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not set in environment.")
    body: dict[str, Any] = {
        "title": title,
        "prompt": [{"text": markdown}],
    }
    project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    if project_id:
        body["projectId"] = project_id
    req = urllib.request.Request(
        f"http://{addr}/product.v1.ConversationService/CreateConversation",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"ConversationService/CreateConversation failed: {exc}") from exc
    conv_id = str((data.get("conversation") or {}).get("id") or "")
    if not conv_id:
        raise RuntimeError("CreateConversation returned no conversation.id.")
    return conv_id
