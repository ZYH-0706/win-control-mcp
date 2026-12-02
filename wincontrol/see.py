"""One tool to look at the screen, whichever way works.

The agent should not have to remember *how* a given app can be read. ``see()``
picks the best available channel on its own:

  1. the accessibility tree (exact, named, ~0.2 s)  — standard apps, Electron
  2. local OCR of the window pixels (~0.4 s)       — self-drawn UIs (WeChat, Qt)
  3. both, merged                                  — when names alone are thin

It returns a numbered map in both cases, so the follow-up action is the same:
``ui_click(idx=..)`` for the tree, ``ocr_click(idx=..)`` for pixels.
"""
from __future__ import annotations

from typing import Any

from . import ocr, ui


def see(window: Any = None, mode: str = "auto", max_nodes: int = 2000,
        named_only: bool = True, scale: float = 1.5,
        include_ocr: bool = False) -> dict[str, Any]:
    """Look at a window (or the whole screen) and return a numbered map."""
    mode = (mode or "auto").lower()
    if window is None:
        snap = ocr.ocr_map(None, scale=scale)
        ocr.remember_map(snap)
        return {"backend": "ocr", "reason": "no window given — whole screen",
                **snap}

    if mode in ("auto", "uia"):
        try:
            status = ui.ui_status(window)
        except Exception as e:
            status = {"usable": False, "error": str(e)}
        if status.get("usable") or mode == "uia":
            snap = ui.ui_map(window, named_only=named_only, max_nodes=max_nodes)
            out = {"backend": "uia", "usable": bool(status.get("usable")),
                   "window": snap["window"], "count": snap["count"],
                   "elapsed_ms": snap["elapsed_ms"], "read_ms": snap["read_ms"],
                   "map": snap["map"], "items": snap["items"],
                   "note": "act with ui_click(idx=..) — no mouse movement"}
            if include_ocr:
                om = ocr.ocr_map(window, scale=scale)
                ocr.remember_map(om)
                out["ocr_map"] = om["map"]
                out["ocr_elapsed_ms"] = om["elapsed_ms"]
            return out
        if mode == "uia":
            return {"backend": "uia", "usable": False, "window": snap_or_none(window),
                    "error": status.get("error") or status.get("verdict")}

    om = ocr.ocr_map(window, scale=scale)
    ocr.remember_map(om)
    return {"backend": "ocr", "window": snap_or_none(window),
            "reason": "no usable accessibility tree — reading pixels locally",
            "count": om["count"], "elapsed_ms": om["elapsed_ms"],
            "ocr_ms": om["ocr_ms"], "map": om["map"], "items": om["items"],
            "note": "act with ocr_click(idx=..) — coordinates are screen pixels"}


def snap_or_none(window: Any):
    try:
        return ui._hwnd(window)
    except Exception:
        return None


SEE_DEFS = [
    {"name": "see",
     "description": "Look at a window and get a numbered control map — automatically chooses the accessibility tree (fast, exact, no screenshot) or local OCR (for self-drawn UIs like WeChat). Start here; then act with ui_click(idx=..) or ocr_click(idx=..).",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string",
                    "description": "HWND or title substring; omit for the whole screen."},
         "mode": {"type": "string", "enum": ["auto", "uia", "ocr"],
                  "description": "Force a backend (default auto)."},
         "named_only": {"type": "boolean", "default": True},
         "include_ocr": {"type": "boolean", "default": False,
                         "description": "Also return OCR text next to the tree (useful for icon-only toolbars)."},
         "scale": {"type": "number"},
         "max_nodes": {"type": "integer"}}}},
]


def call_see(args: dict[str, Any]) -> dict[str, Any]:
    return see(**(args or {}))
