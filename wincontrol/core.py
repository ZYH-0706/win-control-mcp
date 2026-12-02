"""Low-level Windows control primitives.

Only depends on the Python standard library + Pillow. Uses ctypes to talk to
user32.dll directly so there is no pyautogui/pywin32 dependency.

Key design choices (learned the hard way):
  * Locate windows by HWND, not by screenshot coordinates.
  * Re-read state before every action — the foreground window can change in
    under a second.
  * Mark the process DPI-aware so mouse coordinates match screenshot pixels
    on high-DPI displays.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import time
from typing import Any

# ---------------------------------------------------------------------------
# DPI awareness: without this, SetCursorPos uses logical pixels while
# ImageGrab captures physical pixels — clicks land in the wrong place.
# ---------------------------------------------------------------------------
def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_enable_dpi_awareness()

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32

# CRITICAL on 64-bit Python: without explicit prototypes ctypes assumes
# 32-bit int for return values and truncates HGLOBAL handles -> GlobalLock
# returns NULL and memmove crashes with an access violation.
if hasattr(ctypes, "windll"):
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalLock.restype = wintypes.LPVOID
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalUnlock.restype = wintypes.BOOL
    k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    k32.GlobalFree.restype = wintypes.HGLOBAL
    u32.OpenClipboard.argtypes = [wintypes.HWND]
    u32.OpenClipboard.restype = wintypes.BOOL
    u32.CloseClipboard.argtypes = []
    u32.CloseClipboard.restype = wintypes.BOOL
    u32.EmptyClipboard.argtypes = []
    u32.EmptyClipboard.restype = wintypes.BOOL
    u32.GetClipboardData.argtypes = [wintypes.UINT]
    u32.GetClipboardData.restype = wintypes.HANDLE
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u32.SetClipboardData.restype = wintypes.HANDLE

# Win32 constants
SW_RESTORE = 9
SW_MAXIMIZE = 3
SW_MINIMIZE = 6
SW_SHOW = 5
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
KEYEVENTF_KEYUP = 0x0002
VK_CODES = {
    "enter": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "backspace": 0x08, "delete": 0x2E, "space": 0x20,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pgup": 0x21, "pgdn": 0x22,
    "ctrl": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B,
}
for _c in "abcdefghijklmnopqrstuvwxyz0123456789":
    VK_CODES[_c] = ord(_c.upper())
for _i in range(1, 13):
    VK_CODES[f"f{_i}"] = 0x6F + _i

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def _window_text(hwnd: int) -> str:
    n = u32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    u32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _is_visible(hwnd: int) -> bool:
    return bool(u32.IsWindowVisible(hwnd))


# ---------------------------------------------------------------------------
# Perception
# ---------------------------------------------------------------------------
def list_windows(include_invisible: bool = False) -> dict[str, Any]:
    """Enumerate top-level windows with title, handle and class name."""
    results: list[dict[str, Any]] = []

    def cb(hwnd: int, _: int) -> bool:
        if not include_invisible and not _is_visible(hwnd):
            return True
        title = _window_text(hwnd)
        if not title:
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        u32.GetClassNameW(hwnd, cls_buf, 256)
        rect = wintypes.RECT()
        u32.GetWindowRect(hwnd, ctypes.byref(rect))
        results.append({
            "hwnd": hex(hwnd),
            "hwnd_int": int(hwnd),
            "title": title,
            "class": cls_buf.value,
            "rect": [rect.left, rect.top, rect.right, rect.bottom],
        })
        return True

    u32.EnumWindows(WNDENUMPROC(cb), 0)
    return {"count": len(results), "windows": results}


def get_foreground() -> dict[str, Any]:
    hwnd = u32.GetForegroundWindow()
    return {
        "hwnd": hex(hwnd),
        "hwnd_int": int(hwnd),
        "title": _window_text(hwnd),
    }


def screenshot(path: str | None = None, max_width: int = 1600) -> dict[str, Any]:
    """Capture the whole virtual screen. Returns path + dimensions.

    Saves to a PNG file (returns its path) so the agent can inspect it with a
    vision-capable tool instead of receiving a huge base64 blob.
    """
    from PIL import ImageGrab

    img = ImageGrab.grab(all_screens=True)
    w, h = img.size
    if w > max_width:
        ratio = max_width / w
        img = img.resize((max_width, int(h * ratio)))
    if path is None:
        safe = time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(os.getcwd(), f"wincontrol_shot_{safe}.png")
    img.save(path)
    return {"path": os.path.abspath(path), "original_size": [w, h],
            "saved_size": list(img.size)}


def screen_info() -> dict[str, Any]:
    w = u32.GetSystemMetrics(0)
    h = u32.GetSystemMetrics(1)
    total_w = u32.GetSystemMetrics(78)  # SM_XVIRTUALSCREEN
    total_h = u32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
    return {"primary": [w, h], "virtual": [total_w, total_h],
            "dpi_aware": True}


# ---------------------------------------------------------------------------
# Window control (handle based — the reliable way)
# ---------------------------------------------------------------------------
def _hwnd_from_arg(window: str | int) -> int:
    if isinstance(window, int):
        return window
    s = str(window).lower().replace("0x", "")
    try:
        return int(s, 16)
    except ValueError:
        pass
    # fuzzy title match
    from ctypes import c_void_p
    found = None

    def cb(hwnd: int, _: int) -> bool:
        nonlocal found
        if _is_visible(hwnd) and window.lower() in _window_text(hwnd).lower():
            found = hwnd
            return False
        return True

    u32.EnumWindows(WNDENUMPROC(cb), 0)
    if found is None:
        raise ValueError(f"No visible window matching {window!r}")
    return int(found)


def activate_window(window: str | int, maximize: bool = False) -> dict[str, Any]:
    hwnd = _hwnd_from_arg(window)
    u32.ShowWindow(hwnd, SW_MAXIMIZE if maximize else SW_RESTORE)
    u32.SetForegroundWindow(hwnd)
    time.sleep(0.2)
    return {"hwnd": hex(hwnd), "title": _window_text(hwnd),
            "foreground": hex(u32.GetForegroundWindow())}


def close_window(window: str | int) -> dict[str, Any]:
    hwnd = _hwnd_from_arg(window)
    title = _window_text(hwnd)
    u32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    return {"closed": title, "hwnd": hex(hwnd)}


# ---------------------------------------------------------------------------
# Mouse & keyboard
# ---------------------------------------------------------------------------
def move(x: int, y: int) -> dict[str, Any]:
    u32.SetCursorPos(int(x), int(y))
    return {"x": int(x), "y": int(y)}


def click(x: int, y: int, button: str = "left", double: bool = False) -> dict[str, Any]:
    u32.SetCursorPos(int(x), int(y))
    time.sleep(0.05)
    down = MOUSEEVENTF_LEFTDOWN if button == "left" else MOUSEEVENTF_RIGHTDOWN
    up = MOUSEEVENTF_LEFTUP if button == "left" else MOUSEEVENTF_RIGHTUP
    for _ in range(2 if double else 1):
        u32.mouse_event(down, 0, 0, 0, 0)
        u32.mouse_event(up, 0, 0, 0, 0)
        time.sleep(0.08)
    return {"clicked": [int(x), int(y)], "button": button, "double": double}


def scroll(x: int, y: int, amount: int) -> dict[str, Any]:
    u32.SetCursorPos(int(x), int(y))
    u32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(amount) * 120, 0)
    return {"scrolled": amount, "at": [int(x), int(y)]}


def _key_event(vk: int, up: bool = False) -> None:
    u32.keybd_event(vk, 0, KEYEVENTF_KEYUP if up else 0, 0)


def hotkey(combo: str) -> dict[str, Any]:
    """Press a key combination, e.g. 'ctrl+s', 'alt+tab', 'win'."""
    parts = [p.strip().lower() for p in combo.split("+")]
    keys = []
    for p in parts:
        if p not in VK_CODES:
            raise ValueError(f"Unknown key {p!r}. Available: {sorted(VK_CODES)}")
        keys.append(VK_CODES[p])
    for k in keys:
        _key_event(k)
    time.sleep(0.05)
    for k in reversed(keys):
        _key_event(k, up=True)
    return {"pressed": combo}


def type_text(text: str, interval: float = 0.02) -> dict[str, Any]:
    """Type text using the Windows clipboard + Ctrl+V.

    Handles Unicode (Chinese etc.) reliably, unlike keybd_event scanning.
    Restores the previous clipboard content afterwards.
    """
    import ctypes.wintypes as wt

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    # read current clipboard (best-effort)
    prev = None
    if u32.OpenClipboard(0):
        try:
            h = u32.GetClipboardData(CF_UNICODETEXT)
            if h:
                p = k32.GlobalLock(h)
                if p:
                    prev = ctypes.wstring_at(p)
                    k32.GlobalUnlock(h)
        except Exception:
            prev = None
        finally:
            u32.CloseClipboard()

    if not u32.OpenClipboard(0):
        raise RuntimeError("Cannot open clipboard")
    try:
        u32.EmptyClipboard()
        buf = ctypes.create_unicode_buffer(text)
        size = ctypes.sizeof(buf)  # includes the trailing NUL
        hglob = k32.GlobalAlloc(GMEM_MOVEABLE, size)
        if not hglob:
            raise RuntimeError("GlobalAlloc failed")
        ptr = k32.GlobalLock(hglob)
        if not ptr:
            k32.GlobalFree(hglob)
            raise RuntimeError("GlobalLock returned NULL")
        ctypes.memmove(ptr, buf, size)
        k32.GlobalUnlock(hglob)
        u32.SetClipboardData(CF_UNICODETEXT, hglob)
    finally:
        u32.CloseClipboard()

    hotkey("ctrl+v")
    time.sleep(0.15)

    if prev is not None:
        try:
            if u32.OpenClipboard(0):
                u32.EmptyClipboard()
                pbuf = ctypes.create_unicode_buffer(prev)
                sz = ctypes.sizeof(pbuf)
                hg = k32.GlobalAlloc(GMEM_MOVEABLE, sz)
                if hg:
                    pp = k32.GlobalLock(hg)
                    if pp:
                        ctypes.memmove(pp, pbuf, sz)
                        k32.GlobalUnlock(hg)
                        u32.SetClipboardData(CF_UNICODETEXT, hg)
                u32.CloseClipboard()
        except Exception:
            pass
    return {"typed_chars": len(text)}


def launch_app(target: str) -> dict[str, Any]:
    """Launch an executable or a Start Menu app name."""
    import subprocess
    try:
        subprocess.Popen(target, shell=True)
        return {"launched": target, "ok": True}
    except Exception as e:
        return {"launched": target, "ok": False, "error": str(e)}


# ---------------------------------------------------------------------------
# Tool registry — MCP server reads this to advertise capabilities
# ---------------------------------------------------------------------------
TOOL_DEFS = [
    {"name": "list_windows", "description": "List all visible top-level windows with titles and HWND handles.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_foreground", "description": "Get the currently focused window. Call before acting.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "screenshot", "description": "Capture the screen to a PNG file and return its path.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "Optional output path."},
         "max_width": {"type": "integer", "description": "Max width of saved image (default 1600)."}}}},
    {"name": "screen_info", "description": "Get screen resolution and DPI information.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "activate_window", "description": "Bring a window to the foreground by HWND or title substring.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string", "description": "HWND (hex) or title substring."},
         "maximize": {"type": "boolean", "description": "Also maximize the window."}}, "required": ["window"]}},
    {"name": "close_window", "description": "Close a window by HWND or title substring.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}}, "required": ["window"]}},
    {"name": "move", "description": "Move mouse cursor to x,y (physical pixels).",
     "inputSchema": {"type": "object", "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"}}, "required": ["x", "y"]}},
    {"name": "click", "description": "Click at screen coordinates x,y.",
     "inputSchema": {"type": "object", "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "button": {"type": "string", "enum": ["left", "right"], "default": "left"},
         "double": {"type": "boolean", "default": False}}, "required": ["x", "y"]}},
    {"name": "scroll", "description": "Scroll wheel at x,y. Positive amount scrolls up.",
     "inputSchema": {"type": "object", "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "amount": {"type": "integer"}}, "required": ["x", "y", "amount"]}},
    {"name": "hotkey", "description": "Press a keyboard shortcut, e.g. 'ctrl+s', 'alt+tab'.",
     "inputSchema": {"type": "object", "properties": {
         "combo": {"type": "string"}}, "required": ["combo"]}},
    {"name": "type_text", "description": "Type Unicode text via clipboard paste.",
     "inputSchema": {"type": "object", "properties": {
         "text": {"type": "string"}}, "required": ["text"]}},
    {"name": "launch_app", "description": "Launch an executable or Start Menu app.",
     "inputSchema": {"type": "object", "properties": {
         "target": {"type": "string"}}, "required": ["target"]}},
]

DISPATCH = {
    "list_windows": list_windows,
    "get_foreground": get_foreground,
    "screenshot": screenshot,
    "screen_info": screen_info,
    "activate_window": activate_window,
    "close_window": close_window,
    "move": move,
    "click": click,
    "scroll": scroll,
    "hotkey": hotkey,
    "type_text": type_text,
    "launch_app": launch_app,
}


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    fn = DISPATCH.get(name)
    if fn is None:
        raise ValueError(f"Unknown tool: {name}")
    return fn(**(args or {}))
