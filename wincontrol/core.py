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
import threading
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


# ---------------------------------------------------------------------------
# Where generated files live.
#
# Screenshots and the anchor memory MUST NOT depend on the current working
# directory: an MCP server is started by the host app from whatever folder it
# happens to sit in, so cwd-relative paths scattered JPEGs all over the disk
# and made anchors "disappear" between sessions. Both now live in one stable
# per-user folder, overridable with WINCONTROL_HOME.
# ---------------------------------------------------------------------------
def data_dir() -> str:
    """Stable per-user data folder (created on demand)."""
    base = os.environ.get("WINCONTROL_HOME")
    if not base:
        root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        base = os.path.join(root, "wincontrol")
    os.makedirs(base, exist_ok=True)
    return base


def shot_dir() -> str:
    """Folder for screenshots (``WINCONTROL_SHOTS`` wins, else data_dir/shots)."""
    d = os.environ.get("WINCONTROL_SHOTS") or os.path.join(data_dir(), "shots")
    os.makedirs(d, exist_ok=True)
    return d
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

# ---------------------------------------------------------------------------
# Targeted session: which window are we driving?
#
# Why this exists: the IDE that hosts the agent steals the foreground window
# between calls. A click is an absolute screen coordinate, so if another app
# is on top, the click lands on that app instead. Solution: remember the
# target HWND and re-assert it before *every* input event.
# ---------------------------------------------------------------------------
_TARGET_HWND: int = 0
_TARGET_TITLE: str = ""
_AUTO_MAXIMIZE: bool = True      # user rule: always drive windows maximized
_GUARD_THREAD: "threading.Thread | None" = None
_GUARD_STOP = None
_GUARD_INTERVAL = 0.15
_LAST_SHOT: dict[str, Any] = {}


def _force_foreground(hwnd: int, maximize: bool | None = None) -> bool:
    """Bring hwnd to front even when another process holds the foreground lock.

    SetForegroundWindow() is refused unless the calling thread owns the
    foreground. Attaching to the current foreground thread's input queue
    lifts that restriction; pressing ALT first also satisfies the shell's
    "last input came from this app" heuristic.
    """
    if not hwnd:
        return False
    if maximize is None:
        maximize = _AUTO_MAXIMIZE
    if u32.GetForegroundWindow() == hwnd:
        if maximize and not u32.IsZoomed(hwnd):
            u32.ShowWindow(hwnd, SW_MAXIMIZE)
            time.sleep(0.25)
        return True

    # ALT tap: makes this process the "last input" owner
    u32.keybd_event(0x12, 0, 0, 0)
    u32.keybd_event(0x12, 0, KEYEVENTF_KEYUP, 0)

    fg = u32.GetForegroundWindow()
    cur_tid = k32.GetCurrentThreadId()
    fg_tid = u32.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = False
    if fg_tid and fg_tid != cur_tid:
        attached = bool(u32.AttachThreadInput(cur_tid, fg_tid, True))
    try:
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, SW_RESTORE)
        if maximize and not u32.IsZoomed(hwnd):
            u32.ShowWindow(hwnd, SW_MAXIMIZE)
        u32.BringWindowToTop(hwnd)
        u32.SetForegroundWindow(hwnd)
        try:
            u32.SetFocus(hwnd)
        except Exception:
            pass
    finally:
        if attached:
            u32.AttachThreadInput(cur_tid, fg_tid, False)
    time.sleep(0.05)
    return u32.GetForegroundWindow() == hwnd


def _ensure_target_foreground() -> None:
    """Re-assert the bound target window right before an input event."""
    if _TARGET_HWND and _is_window(_TARGET_HWND):
        _force_foreground(_TARGET_HWND)


def _is_window(hwnd: int) -> bool:
    try:
        return bool(u32.IsWindow(hwnd))
    except Exception:
        return False


def set_target(window: str | int | None, maximize: bool = True) -> dict[str, Any]:
    """Bind the window the agent is currently driving (so focus theft is fixed)."""
    global _TARGET_HWND, _TARGET_TITLE
    if window is None:
        _TARGET_HWND, _TARGET_TITLE = 0, ""
        return {"target": None}
    hwnd = _hwnd_from_arg(window)
    _TARGET_HWND = hwnd
    _TARGET_TITLE = _window_text(hwnd)
    ok = _force_foreground(hwnd, maximize=maximize)
    return {"target": hex(hwnd), "title": _TARGET_TITLE, "foreground": ok,
            "maximized": bool(u32.IsZoomed(hwnd))}


def start_guard(interval: float = 0.15) -> dict[str, Any]:
    """Start a background thread that keeps the target window in front.

    Enabled automatically for the duration of a daemon task so that the
    hosting IDE cannot steal focus mid-sequence.
    """
    global _GUARD_THREAD, _GUARD_STOP, _GUARD_INTERVAL
    import threading
    if _GUARD_THREAD and _GUARD_THREAD.is_alive():
        _GUARD_INTERVAL = interval
        return {"guard": "already running", "target": hex(_TARGET_HWND)}
    _GUARD_INTERVAL = interval
    _GUARD_STOP = threading.Event()

    def loop() -> None:
        while not _GUARD_STOP.is_set():
            try:
                if _TARGET_HWND and _is_window(_TARGET_HWND):
                    if u32.GetForegroundWindow() != _TARGET_HWND:
                        _force_foreground(_TARGET_HWND)
                    elif not u32.IsZoomed(_TARGET_HWND):
                        u32.ShowWindow(_TARGET_HWND, SW_MAXIMIZE)
            except Exception:
                pass
            _GUARD_STOP.wait(_GUARD_INTERVAL)

    _GUARD_THREAD = threading.Thread(target=loop, daemon=True, name="fg-guard")
    _GUARD_THREAD.start()
    return {"guard": "started", "target": hex(_TARGET_HWND), "interval": interval}


def stop_guard() -> dict[str, Any]:
    global _GUARD_THREAD, _GUARD_STOP
    if _GUARD_STOP:
        _GUARD_STOP.set()
    _GUARD_THREAD = None
    return {"guard": "stopped"}


def guard_status() -> dict[str, Any]:
    return {"guard_running": bool(_GUARD_THREAD and _GUARD_THREAD.is_alive()),
            "target": hex(_TARGET_HWND) if _TARGET_HWND else None,
            "target_title": _TARGET_TITLE,
            "auto_maximize": _AUTO_MAXIMIZE,
            "last_shot": _LAST_SHOT or None}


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


SHOT_INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".last_shot.json")


def screenshot(path: str | None = None, max_width: int = 1600,
               window: str | int | None = None) -> dict[str, Any]:
    """Capture the screen (or one window) and return path + coordinate mapping.

    Saves to a PNG file so the agent can inspect it with a vision tool.

    The returned ``scale``/``origin`` fields are what makes clicks accurate:
    the PNG is usually *resized*, so a pixel read off the image is NOT a
    screen pixel. ``click_image(x, y, image=path)`` converts automatically —
    the agent should never do that arithmetic by hand.
    """
    from PIL import ImageGrab

    vx, vy = u32.GetSystemMetrics(76), u32.GetSystemMetrics(77)  # virtual screen origin

    if window is not None:
        hwnd = _hwnd_from_arg(window)
        rect = wintypes.RECT()
        u32.GetWindowRect(hwnd, ctypes.byref(rect))
        box = (rect.left, rect.top, rect.right, rect.bottom)
        img = ImageGrab.grab(bbox=box, all_screens=True)
        vx, vy = rect.left, rect.top
    else:
        img = ImageGrab.grab(all_screens=True)

    w, h = img.size
    scale = 1.0
    if max_width and w > max_width:
        scale = max_width / w
        img = img.resize((max_width, max(1, int(h * scale))))

    if path is None:
        safe = time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(shot_dir(), f"wincontrol_shot_{safe}.png")
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    img.save(path)

    meta = {
        "path": path,
        "origin": [vx, vy],
        "original_size": [w, h],
        "saved_size": list(img.size),
        "scale": scale,
        # physical = origin + image_pixel / scale
        "hint": "call click_image(x=img_x, y=img_y, image=this_path) — do not convert manually",
    }
    global _LAST_SHOT
    _LAST_SHOT = meta
    try:
        with open(path + ".json", "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
        with open(SHOT_INDEX, "w", encoding="utf-8") as f:
            json.dump({"last": path}, f)
    except Exception:
        pass
    return meta


def _shot_meta(image: str | None = None) -> dict[str, Any]:
    """Load the coordinate mapping for a screenshot (sidecar JSON)."""
    candidates = []
    if image:
        candidates.append(os.path.abspath(image))
    if _LAST_SHOT.get("path"):
        candidates.append(_LAST_SHOT["path"])
    try:
        with open(SHOT_INDEX, encoding="utf-8") as f:
            last = json.load(f).get("last")
        if last:
            candidates.append(last)
    except Exception:
        pass
    for p in candidates:
        try:
            with open(p + ".json", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            continue
    raise ValueError("No screenshot metadata found — take a screenshot first "
                     "(screenshot returns path/scale/origin).")


def click_image(x: int, y: int, image: str | None = None,
                button: str = "left", double: bool = False) -> dict[str, Any]:
    """Click a point *as seen in the screenshot* — conversion handled here.

    Read the pixel off the PNG you were given, pass it as-is. This removes the
    single biggest source of misclicks (treating scaled-image pixels as
    physical screen pixels).
    """
    meta = _shot_meta(image)
    scale = float(meta.get("scale") or 1.0)
    ox, oy = meta.get("origin", [0, 0])
    px = int(round(ox + float(x) / scale))
    py = int(round(oy + float(y) / scale))
    res = click(px, py, button=button, double=double)
    res.update({"from_image": [int(x), int(y)], "scale": scale,
                "image": meta.get("path")})
    return res


def crop_shot(image: str | None = None, x: int = 0, y: int = 0,
              width: int | None = None, height: int | None = None,
              zoom: float = 2.0, path: str | None = None) -> dict[str, Any]:
    """Crop + magnify a region of a screenshot so small UI text is readable.

    The returned image carries its own coordinate mapping, so you can read a
    pixel off the *zoomed* crop and pass it straight to ``click_image`` —
    the conversion back to screen coordinates is already baked in.
    """
    from PIL import Image

    meta = _shot_meta(image)
    src = meta["path"]
    scale = float(meta.get("scale") or 1.0)
    ox, oy = meta.get("origin", [0, 0])

    im = Image.open(src)
    W, H = im.size
    x = max(0, min(int(x), W - 1))
    y = max(0, min(int(y), H - 1))
    width = int(width or (W - x))
    height = int(height or (H - y))
    width = max(1, min(width, W - x))
    height = max(1, min(height, H - y))

    crop = im.crop((x, y, x + width, y + height))
    zw, zh = int(width * zoom), int(height * zoom)
    crop = crop.resize((zw, zh), Image.LANCZOS)

    if path is None:
        path = src.replace(".png", f"_crop_{x}_{y}_{width}x{height}.png")
    path = os.path.abspath(path)
    crop.save(path)

    new_meta = {
        "path": path,
        "origin": [ox + x / scale, oy + y / scale],
        "original_size": [width / scale, height / scale],
        "saved_size": [zw, zh],
        "scale": scale * zoom,
        "parent": src,
        "crop_rect": [x, y, width, height],
        "hint": "click_image on this file uses zoomed-crop pixels",
    }
    global _LAST_SHOT
    _LAST_SHOT = new_meta
    try:
        with open(path + ".json", "w", encoding="utf-8") as f:
            json.dump(new_meta, f, ensure_ascii=False)
        with open(SHOT_INDEX, "w", encoding="utf-8") as f:
            json.dump({"last": path}, f)
    except Exception:
        pass
    return new_meta


def grid_shot(image: str | None = None, step: int = 100,
              path: str | None = None) -> dict[str, Any]:
    """Overlay a labeled coordinate grid on a screenshot (or crop).

    Reading a pixel position by eye is unreliable — one row off is the most
    common misclick. With gridlines every ``step`` pixels plus axis labels,
    coordinates can be read against a reference instead of estimated. The
    grid is drawn *on* the pixels, so the coordinate mapping is unchanged and
    ``click_image`` still works with the same numbers.
    """
    from PIL import Image, ImageDraw

    meta = _shot_meta(image)
    src = meta["path"]
    im = Image.open(src).convert("RGB")
    W, H = im.size
    d = ImageDraw.Draw(im)
    col = (255, 0, 128)
    for x in range(0, W, step):
        d.line([(x, 0), (x, H)], fill=col, width=1)
        d.text((x + 2, 2), str(x), fill=col)
        d.text((x + 2, H - 12), str(x), fill=col)
    for y in range(0, H, step):
        d.line([(0, y), (W, y)], fill=col, width=1)
        d.text((2, y + 1), str(y), fill=col)
        d.text((W - 34, y + 1), str(y), fill=col)

    if path is None:
        path = src.replace(".png", f"_grid{step}.png")
    path = os.path.abspath(path)
    im.save(path)

    new_meta = dict(meta)
    new_meta.update({"path": path, "grid_step": step, "parent": src,
                     "hint": "grid lines are drawn on pixels — coordinates unchanged"})
    global _LAST_SHOT
    _LAST_SHOT = new_meta
    try:
        with open(path + ".json", "w", encoding="utf-8") as f:
            json.dump(new_meta, f, ensure_ascii=False)
        with open(SHOT_INDEX, "w", encoding="utf-8") as f:
            json.dump({"last": path}, f)
    except Exception:
        pass
    return new_meta


def screen_info() -> dict[str, Any]:
    w = u32.GetSystemMetrics(0)
    h = u32.GetSystemMetrics(1)
    total_w = u32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
    total_h = u32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
    vx = u32.GetSystemMetrics(76)       # SM_XVIRTUALSCREEN
    vy = u32.GetSystemMetrics(77)       # SM_YVIRTUALSCREEN
    return {"primary": [w, h], "virtual": [total_w, total_h],
            "virtual_origin": [vx, vy], "dpi_aware": True}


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


def activate_window(window: str | int, maximize: bool = True) -> dict[str, Any]:
    """Bring a window to the foreground, maximized by default, and bind it as
    the current target so later input events re-assert focus automatically."""
    hwnd = _hwnd_from_arg(window)
    ok = _force_foreground(hwnd, maximize=maximize)
    set_target(hwnd, maximize=maximize)
    time.sleep(0.25)  # let the window finish relayouting before we screenshot
    return {"hwnd": hex(hwnd), "title": _window_text(hwnd),
            "maximized": bool(u32.IsZoomed(hwnd)),
            "foreground": ok}


def close_window(window: str | int) -> dict[str, Any]:
    hwnd = _hwnd_from_arg(window)
    title = _window_text(hwnd)
    u32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    return {"closed": title, "hwnd": hex(hwnd)}


# ---------------------------------------------------------------------------
# Mouse & keyboard
# ---------------------------------------------------------------------------
def move(x: int, y: int) -> dict[str, Any]:
    _ensure_target_foreground()
    u32.SetCursorPos(int(x), int(y))
    return {"x": int(x), "y": int(y)}


def click(x: int, y: int, button: str = "left", double: bool = False) -> dict[str, Any]:
    _ensure_target_foreground()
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
    _ensure_target_foreground()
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
    _ensure_target_foreground()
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

    _ensure_target_foreground()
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
    {"name": "screenshot", "description": "Capture the screen (or one window) to a PNG file. Returns scale/origin so click_image can convert image pixels to screen pixels automatically.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "Optional output path."},
         "max_width": {"type": "integer", "description": "Max width of saved image (default 1600)."},
         "window": {"type": "string", "description": "Optional: capture only this window (HWND or title). Image origin becomes the window's top-left."}}}},
    {"name": "crop_shot", "description": "Crop and magnify part of a screenshot so small text is readable. The crop keeps its own coordinate mapping, so pixels read off the zoomed crop can be passed straight to click_image.",
     "inputSchema": {"type": "object", "properties": {
         "image": {"type": "string", "description": "Source screenshot; defaults to the most recent one."},
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "width": {"type": "integer"}, "height": {"type": "integer"},
         "zoom": {"type": "number", "description": "Magnification factor (default 2)."},
         "path": {"type": "string", "description": "Optional output path."}}}},
    {"name": "grid_shot", "description": "Overlay a labeled coordinate grid (default every 100px) on a screenshot or crop so positions can be read reliably instead of estimated. Coordinates are unchanged.",
     "inputSchema": {"type": "object", "properties": {
         "image": {"type": "string", "description": "Source image; defaults to the most recent one."},
         "step": {"type": "integer", "description": "Grid spacing in pixels (default 100)."},
         "path": {"type": "string", "description": "Optional output path."}}}},
    {"name": "screen_info", "description": "Get screen resolution and DPI information.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "activate_window", "description": "Bring a window to the foreground, maximized by default, and bind it as the target so later input re-asserts focus.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string", "description": "HWND (hex) or title substring."},
         "maximize": {"type": "boolean", "description": "Maximize (default true)."}, "required": ["window"]}}},
    {"name": "set_target", "description": "Bind (or clear) the window being driven. While bound, every mouse/keyboard action first re-asserts this window as foreground, which defeats focus stealing by other apps.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string", "description": "HWND or title substring; null to clear."},
         "maximize": {"type": "boolean", "description": "Also keep it maximized (default true)."}}}},
    {"name": "start_guard", "description": "Start a background thread that keeps the target window in front and maximized (used during long task sequences).",
     "inputSchema": {"type": "object", "properties": {
         "interval": {"type": "number", "description": "Poll interval seconds (default 0.15)."}}}},
    {"name": "stop_guard", "description": "Stop the foreground guard thread.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "guard_status", "description": "Report guard thread state, bound target and last screenshot metadata.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "close_window", "description": "Close a window by HWND or title substring.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}}, "required": ["window"]}},
    {"name": "move", "description": "Move mouse cursor to x,y (physical pixels).",
     "inputSchema": {"type": "object", "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"}}, "required": ["x", "y"]}},
    {"name": "click", "description": "Click at physical screen coordinates x,y. Prefer click_image when working from a screenshot.",
     "inputSchema": {"type": "object", "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "button": {"type": "string", "enum": ["left", "right"], "default": "left"},
         "double": {"type": "boolean", "default": False}}, "required": ["x", "y"]}},
    {"name": "click_image", "description": "Click a point as seen in a screenshot (image pixels). Handles scaling/offset automatically — read the pixel off the PNG and pass it unchanged.",
     "inputSchema": {"type": "object", "properties": {
         "x": {"type": "integer", "description": "x in image pixels"},
         "y": {"type": "integer", "description": "y in image pixels"},
         "image": {"type": "string", "description": "Screenshot path; defaults to the most recent one."},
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
    "crop_shot": crop_shot,
    "grid_shot": grid_shot,
    "screen_info": screen_info,
    "activate_window": activate_window,
    "set_target": set_target,
    "start_guard": start_guard,
    "stop_guard": stop_guard,
    "guard_status": guard_status,
    "close_window": close_window,
    "move": move,
    "click": click,
    "click_image": click_image,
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
