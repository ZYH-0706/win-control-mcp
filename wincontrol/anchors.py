"""Anchor memory — remember where a named UI spot lives, so repeated actions
need no screenshot and no vision model.

Two kinds of apps exist:

  * Accessibility-friendly (Win32 / WinForms / WPF / UWP / Office / system
    dialogs): ``wincontrol.ui`` reads exact control rectangles. Nothing to
    remember — ask every time, it costs ~30 ms.
  * Self-drawn (Qt apps such as WeChat, Electron apps such as LCEDA): the OS
    exposes no control tree at all, so the only way to know "where is the
    message input box" is to look. Looking is expensive (screenshot +
    understanding). But the answer almost never changes.

This module caches that answer. First time: locate visually, then
``anchor_set``. Afterwards: ``anchor_click`` costs one cursor move.

Invalidation: an anchor stores the window's client size and the screen size it
was recorded at. If either changes (window not maximized, resolution changed,
DPI changed) the anchor is reported stale instead of silently clicking the
wrong pixel — which is exactly the failure mode that makes screen-space
automation unreliable.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from .core import (
    _hwnd_from_arg,
    _window_text,
    click,
    data_dir,
    list_windows,
    screen_info,
)


def _anchor_file() -> str:
    """Anchor memory path, resolved lazily so WINCONTROL_HOME is honoured."""
    return os.path.join(data_dir(), "anchors.json")


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------
def _load() -> dict[str, Any]:
    try:
        with open(_anchor_file(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save(data: dict[str, Any]) -> None:
    path = _anchor_file()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _app_key(window: Any) -> str:
    """Stable identity of a window: title + current client size."""
    hwnd = _hwnd_from_arg(window)
    title = _window_text(hwnd)
    rect = _rect_of(hwnd)
    return f"{title}|{rect[2] - rect[0]}x{rect[3] - rect[1]}"


def _rect_of(hwnd: int) -> list[int]:
    import ctypes
    from ctypes import wintypes
    from .core import u32
    r = wintypes.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(r))
    return [r.left, r.top, r.right, r.bottom]


def _screen() -> list[int]:
    si = screen_info()
    return si["primary"]


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------
def anchor_set(window: Any, name: str, x: int | None = None, y: int | None = None,
               rect: list[int] | None = None, note: str = "") -> dict[str, Any]:
    """Record where `name` lives inside `window`.

    Pass either a rect [l,t,r,b] or a point (x, y); a rect is preferred because
    it survives small layout shifts and lets us click its centre.
    """
    hwnd = _hwnd_from_arg(window)
    if rect is None:
        if x is None or y is None:
            return {"ok": False, "error": "provide rect or x/y"}
        rect = [int(x), int(y), int(x), int(y)]
    wrect = _rect_of(hwnd)
    data = _load()
    key = _app_key(window)
    entry = {
        "name": name,
        "rect": [int(v) for v in rect],
        "window_rect": wrect,
        "screen": _screen(),
        "title": _window_text(hwnd),
        "note": note,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    data.setdefault(key, {})[name] = entry
    _save(data)
    return {"ok": True, "key": key, "anchor": entry,
            "center": [(rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2]}


def anchor_get(window: Any, name: str) -> dict[str, Any]:
    key = _app_key(window)
    entry = _load().get(key, {}).get(name)
    if not entry:
        return {"ok": False, "error": f"no anchor {name!r} for {key}",
                "hint": "locate it visually once, then anchor_set"}
    stale, why = _staleness(entry)
    return {"ok": True, "stale": stale, "reason": why, "anchor": entry}


def _staleness(entry: dict[str, Any]) -> tuple[bool, str]:
    if entry.get("screen") != _screen():
        return True, "screen resolution changed"
    hwnd_rect = entry.get("window_rect")
    if hwnd_rect:
        # window moved is fine (anchors are absolute screen coords) — but a
        # different size means the layout inside changed.
        pass
    return False, ""


def anchor_click(window: Any, name: str, allow_stale: bool = False,
                 double: bool = False) -> dict[str, Any]:
    """Click a remembered spot. No screenshot, no vision model."""
    got = anchor_get(window, name)
    if not got.get("ok"):
        return got
    if got["stale"] and not allow_stale:
        return {"ok": False, "error": f"anchor stale: {got['reason']}",
                "hint": "re-locate and anchor_set again, or pass allow_stale=true"}
    rect = got["anchor"]["rect"]
    cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
    res = click(cx, cy, double=double)
    return {"ok": True, "clicked": [cx, cy], "anchor": name,
            "saved_at": got["anchor"]["saved_at"], "result": res}


def anchor_list(window: Any | None = None) -> dict[str, Any]:
    data = _load()
    if window is None:
        return {"ok": True, "apps": {k: sorted(v.keys()) for k, v in data.items()}}
    key = _app_key(window)
    return {"ok": True, "key": key, "anchors": data.get(key, {})}


def anchor_delete(window: Any, name: str | None = None) -> dict[str, Any]:
    data = _load()
    key = _app_key(window)
    if name is None:
        removed = len(data.pop(key, {}) or {})
    else:
        removed = 1 if data.get(key, {}).pop(name, None) else 0
    _save(data)
    return {"ok": True, "removed": removed, "key": key}


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------
ANCHOR_DEFS = [
    {"name": "anchor_set", "description": "Remember where a named UI spot lives in a window (rect or x/y), so later clicks need no screenshot. Use after locating something visually once.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "name": {"type": "string"},
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "rect": {"type": "array", "items": {"type": "integer"},
                  "description": "[left, top, right, bottom]"},
         "note": {"type": "string"}}, "required": ["window", "name"]}},
    {"name": "anchor_click", "description": "Click a remembered spot by name — zero screenshots, milliseconds. Valid only while window size and screen resolution are unchanged.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "name": {"type": "string"},
         "allow_stale": {"type": "boolean", "default": False},
         "double": {"type": "boolean", "default": False}},
         "required": ["window", "name"]}},
    {"name": "anchor_get", "description": "Look up a remembered anchor (with staleness check) without clicking.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "name": {"type": "string"}},
         "required": ["window", "name"]}},
    {"name": "anchor_list", "description": "List remembered anchors (all apps, or one window).",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}}}},
    {"name": "anchor_delete", "description": "Forget one anchor, or every anchor of a window.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "name": {"type": "string"}},
         "required": ["window"]}},
]

ANCHOR_DISPATCH = {
    "anchor_set": anchor_set,
    "anchor_click": anchor_click,
    "anchor_get": anchor_get,
    "anchor_list": anchor_list,
    "anchor_delete": anchor_delete,
}


def call_anchor(name: str, args: dict[str, Any]) -> dict[str, Any]:
    fn = ANCHOR_DISPATCH.get(name)
    if fn is None:
        raise ValueError(f"Unknown anchor tool: {name}")
    return fn(**(args or {}))
