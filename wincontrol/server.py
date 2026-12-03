"""MCP stdio server for wincontrol.

Implements the Model Context Protocol JSON-RPC 2.0 handshake over stdin/stdout:
  initialize -> notifications/initialized -> tools/list -> tools/call

No external MCP SDK required. Safe to pipe from any MCP client.
"""

from __future__ import annotations

import json
import sys
import traceback
from typing import Any

from .core import TOOL_DEFS, call_tool
from .ui import UI_DEFS, call_ui
from .anchors import ANCHOR_DEFS, call_anchor
from .ocr import OCR_DEFS, call_ocr
from .see import SEE_DEFS, call_see
from .phone import PHONE_DEFS, call_phone

UI_TOOL_NAMES = {d["name"] for d in UI_DEFS}
ANCHOR_TOOL_NAMES = {d["name"] for d in ANCHOR_DEFS}
OCR_TOOL_NAMES = {d["name"] for d in OCR_DEFS}
SEE_TOOL_NAMES = {d["name"] for d in SEE_DEFS}
PHONE_TOOL_NAMES = {d["name"] for d in PHONE_DEFS}
ALL_DEFS = TOOL_DEFS + UI_DEFS + ANCHOR_DEFS + OCR_DEFS + SEE_DEFS + PHONE_DEFS


def _dispatch(name: str, args: dict[str, Any]) -> Any:
    if name in UI_TOOL_NAMES:
        return call_ui(name, args)
    if name in ANCHOR_TOOL_NAMES:
        return call_anchor(name, args)
    if name in OCR_TOOL_NAMES:
        return call_ocr(name, args)
    if name in SEE_TOOL_NAMES:
        return call_see(args)
    if name in PHONE_TOOL_NAMES:
        return call_phone(name, args)
    return call_tool(name, args)

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "wincontrol", "version": "0.6.0"}


def _send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _result(id_: Any, value: Any) -> None:
    _send({"jsonrpc": "2.0", "id": id_, "result": value})


def _error(id_: Any, code: int, message: str) -> None:
    _send({"jsonrpc": "2.0", "id": id_,
           "error": {"code": code, "message": message}})


def handle(msg: dict[str, Any]) -> None:
    method = msg.get("method")
    id_ = msg.get("id")
    params = msg.get("params", {}) or {}

    if method == "initialize":
        _result(id_, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": (
                "Windows desktop control. Start with see(window=..): it returns "
                "a numbered control map and picks the right backend by itself — "
                "the accessiblity tree when the app exposes one (exact names + "
                "rectangles, ~0.2 s, no screenshot), or local OCR when it does "
                "not (WeChat, Qt, canvases, ~0.4 s). Then act on a number: "
                "ui_click(idx=..) or ocr_click(idx=..). ui_tree/ui_find/ui_text "
                "answer specific questions about a window; ocr_* work purely on "
                "pixels. Use screenshot + click_image only when you need to "
                "actually see appearance. ALWAYS call get_foreground before "
                "acting — the active window can change between calls."
            ),
        })
    elif method in ("notifications/initialized", "initialized"):
        pass  # notification, no reply
    elif method == "tools/list":
        _result(id_, {"tools": ALL_DEFS})
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments", {}) or {}
        try:
            value = _dispatch(name, args)
            _result(id_, {"content": [{
                "type": "text",
                "text": json.dumps(value, ensure_ascii=False),
            }], "isError": False})
        except Exception as e:  # noqa: BLE001
            detail = traceback.format_exc(limit=3)
            _result(id_, {"content": [{
                "type": "text",
                "text": f"ERROR: {e}\n{detail}",
            }], "isError": True})
    elif method == "ping":
        _result(id_, {})
    elif method == "shutdown":
        _result(id_, None)
        sys.exit(0)
    elif id_ is not None:
        _error(id_, -32601, f"Method not found: {method}")


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            handle(msg)
        except json.JSONDecodeError as e:
            _error(None, -32700, f"Parse error: {e}")
        except Exception as e:  # noqa: BLE001
            _error(None, -32603, f"Internal error: {e}")


if __name__ == "__main__":
    main()
