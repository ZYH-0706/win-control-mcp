"""Accessibility-tree backend (Windows UI Automation + MSAA fallback).

Why this module exists
----------------------
Screenshot + vision model works, but it is slow (2-5s per look) and imprecise
(a pixel estimate is one row off). Windows already exposes every control of
every well-behaved app through UI Automation: role, name, automation id,
bounding rectangle, value, and invokable actions.

Two hard-won lessons are baked into this version:

1. **Never walk the tree child by child.** ``GetFirstChildElement`` /
   ``GetNextSiblingElement`` are one cross-process COM call each. On a 600-node
   Chromium app that is seconds. ``FindAllBuildCache`` asks the provider for
   *all* descendants *and* a fixed set of properties in a single call, which
   turns the same read into ~0.2 s.

2. **Electron/Chromium apps look empty to a walker but are not.** 嘉立创EDA
   reports 584 elements through FindAll while the walker only reaches 15, so
   "no tree" was never the truth — the reading method was wrong.

Reading gives us:
  * exact rectangles  -> clicks land centre-of-control, no pixel guessing
  * semantic names    -> "发送" instead of "something at (1120,808)"
  * direct actions    -> Invoke / Select / SetValue without moving the mouse
  * speed             -> a full 600-control snapshot in ~0.2 s

Self-drawn UIs (WeChat 4.x, some Qt apps, games) still expose nothing; those go
through ``ocr.py`` instead. ``ui_status`` tells you which case you are in.

Only dependency: comtypes (optional).
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

# ---------------------------------------------------------------------------
# Control type / pattern constants (UIA ids)
# ---------------------------------------------------------------------------
CONTROL_TYPES: dict[int, str] = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox",
    50004: "Edit", 50005: "Hyperlink", 50006: "Image", 50007: "ListItem",
    50008: "List", 50009: "Menu", 50010: "MenuBar", 50011: "MenuItem",
    50012: "ProgressBar", 50013: "RadioButton", 50014: "ScrollBar",
    50015: "Slider", 50016: "Spinner", 50017: "StatusBar", 50018: "Tab",
    50019: "TabItem", 50020: "Text", 50021: "ToolBar", 50022: "ToolTip",
    50023: "Tree", 50024: "TreeItem", 50025: "Custom", 50026: "Group",
    50027: "Thumb", 50028: "DataGrid", 50029: "DataItem", 50030: "Document",
    50031: "SplitButton", 50032: "Window", 50033: "Pane", 50034: "Header",
    50035: "HeaderItem", 50036: "Table", 50037: "TitleBar", 50038: "Separator",
}
ROLE_ALIASES = {v.lower(): k for k, v in CONTROL_TYPES.items()}

# Pattern ids
UIA_InvokePatternId = 10000
UIA_SelectionPatternId = 10001
UIA_ValuePatternId = 10002
UIA_ExpandCollapsePatternId = 10005
UIA_SelectionItemPatternId = 10010
UIA_TextPatternId = 10014
UIA_TogglePatternId = 10015
UIA_LegacyIAccessiblePatternId = 10018

# Property ids (easy to get wrong — 30001 is the rectangle, 30017 is
# "is content element", which is why a wrong id silently returns a bool
# instead of a rect)
P_RECT = 30001
P_CONTROL_TYPE = 30003
P_LOCALIZED_TYPE = 30004
P_NAME = 30005
P_HAS_FOCUS = 30008
P_KEYBOARD_FOCUSABLE = 30009
P_IS_ENABLED = 30010
P_AUTOMATION_ID = 30011
P_CLASS = 30012
P_IS_CONTROL = 30016
P_IS_OFFSCREEN = 30022
P_VALUE = 30045

_TREE_DESCENDANTS = 4

_TL = threading.local()


# ---------------------------------------------------------------------------
# COM plumbing
# ---------------------------------------------------------------------------
def _load_typelib():
    """Import (or generate) the UIAutomationClient type library."""
    try:
        import comtypes  # noqa: F401
    except ImportError as e:  # pragma: no cover
        raise RuntimeError(
            "comtypes is required for accessibility-tree access. "
            "Install it with: python -m pip install comtypes"
        ) from e
    try:
        import comtypes.gen.UIAutomationClient as UIA
        return UIA
    except Exception:
        import comtypes.client
        comtypes.client.GetModule("UIAutomationCore.dll")
        import comtypes.gen.UIAutomationClient as UIA
        return UIA


def _auto():
    """Thread-local IUIAutomation instance (COM objects are apartment-bound)."""
    if getattr(_TL, "uia", None) is None:
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitialize()
        except Exception:
            pass
        UIA = _load_typelib()
        _TL.UIA = UIA
        _TL.uia = comtypes.client.CreateObject(UIA.CUIAutomation,
                                               interface=UIA.IUIAutomation)
        _TL.cache = None
    return _TL.UIA, _TL.uia


def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
    try:
        return fn()
    except Exception:
        return default


def available() -> dict[str, Any]:
    """Is the accessibility backend usable on this machine?"""
    try:
        _auto()
        return {"available": True, "backend": "UIAutomation (comtypes)"}
    except Exception as e:
        return {"available": False, "error": str(e)}


def _hwnd(window: Any) -> int:
    from .core import _hwnd_from_arg
    return int(_hwnd_from_arg(window))


def _root(uia, window: Any):
    hwnd = _hwnd(window)
    try:
        el = uia.ElementFromHandle(hwnd)
    except Exception as e:
        raise RuntimeError(f"cannot get accessibility root for window {window!r}: {e}")
    if el is None:
        raise RuntimeError(f"window {window!r} exposes no accessibility element")
    return el


# ---------------------------------------------------------------------------
# The fast read: one call, all descendants, cached properties
# ---------------------------------------------------------------------------
def _cache_request(uia):
    """A reusable cache request with exactly the properties we report."""
    if getattr(_TL, "cache", None) is not None:
        return _TL.cache
    cr = uia.CreateCacheRequest()
    for pid in (P_RECT, P_CONTROL_TYPE, P_LOCALIZED_TYPE, P_NAME, P_HAS_FOCUS,
                P_IS_ENABLED, P_AUTOMATION_ID, P_CLASS, P_IS_OFFSCREEN, P_VALUE):
        _safe(lambda p=pid: cr.AddProperty(p))
    _TL.cache = cr
    return cr


def _cached(el, pid, default=None):
    v = _safe(lambda: el.GetCachedPropertyValue(pid), None)
    return default if v is None else v


def _rect_tuple(v) -> list[int]:
    """Normalise a bounding rectangle to [left, top, right, bottom].

    Two shapes appear in practice:
      * a struct with .left/.top/... — from ``CurrentBoundingRectangle``
      * a 4-tuple of floats — what comtypes hands back for the cached
        ``UIA_BoundingRectanglePropertyId``. That tuple is
        (x, y, **width, height**), not (l, t, r, b). Treating it as l/t/r/b
        produced negative widths on every WPS/Electron element, which is how
        this was found.
    """
    if v is None:
        return [0, 0, 0, 0]
    try:
        if hasattr(v, "left"):
            return [int(v.left), int(v.top), int(v.right), int(v.bottom)]
        seq = list(v)
        if len(seq) >= 4:
            x, y, w, h = (float(seq[0]), float(seq[1]), float(seq[2]), float(seq[3]))
            return [int(x), int(y), int(x + w), int(y + h)]
    except Exception:
        pass
    return [0, 0, 0, 0]


def _read_flat(uia, root, max_nodes: int = 2000) -> tuple[list[dict[str, Any]], int]:
    """Every descendant with its cached properties — the core primitive."""
    t0 = time.time()
    arr = root.FindAllBuildCache(_TREE_DESCENDANTS, uia.CreateTrueCondition(),
                                 _cache_request(uia))
    n = min(int(arr.Length), max_nodes)
    items: list[dict[str, Any]] = []
    for i in range(n):
        el = arr.GetElement(i)
        ct = int(_cached(el, P_CONTROL_TYPE, 0) or 0)
        rect = _rect_tuple(_cached(el, P_RECT))
        name = _cached(el, P_NAME, "") or ""
        val = _cached(el, P_VALUE, "") or ""
        items.append({
            "role": CONTROL_TYPES.get(ct, f"Type{ct}"),
            "control_type_id": ct,
            "name": str(name),
            "auto_id": str(_cached(el, P_AUTOMATION_ID, "") or ""),
            "class": str(_cached(el, P_CLASS, "") or ""),
            "value": str(val) if isinstance(val, str) else "",
            "rect": rect,
            "center": [(rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2],
            "enabled": bool(_cached(el, P_IS_ENABLED, True)),
            "offscreen": bool(_cached(el, P_IS_OFFSCREEN, False)),
            "focus": bool(_cached(el, P_HAS_FOCUS, False)),
            "el": el,
        })
    return items, round((time.time() - t0) * 1000)


def _assign_depth(items: list[dict[str, Any]]) -> None:
    """Approximate the hierarchy from rectangle containment.

    Cheaper than asking the provider for each parent, and good enough to print
    an indented map — which is all a reader needs to understand a dialog.
    """
    for it in items:
        it["depth"] = 0
    if len(items) > 1500:
        return
    order = sorted(range(len(items)),
                   key=lambda i: -(items[i]["rect"][2] - items[i]["rect"][0]) *
                   (items[i]["rect"][3] - items[i]["rect"][1]))
    for pos, idx in enumerate(order):
        a = items[idx]["rect"]
        area_a = (a[2] - a[0]) * (a[3] - a[1])
        if area_a <= 0:
            continue
        best = -1
        best_area = None
        for jdx in order[:pos]:  # only larger boxes can be parents
            b = items[jdx]["rect"]
            if b[0] <= a[0] and b[1] <= a[1] and b[2] >= a[2] and b[3] >= a[3]:
                area_b = (b[2] - b[0]) * (b[3] - b[1])
                if area_b > area_a and (best_area is None or area_b < best_area):
                    best, best_area = jdx, area_b
        if best >= 0:
            items[idx]["depth"] = items[best].get("depth", 0) + 1


# Window classes whose accessibility tree is built *lazily* by the app itself.
# Chromium/Electron and WPF only start building when the first UIA client
# connects, so the very first read can legitimately return an empty shell even
# though the app is perfectly readable a second later.
_LAZY_TREE_HINTS = ("Chrome_WidgetWin", "Chrome_RenderWidgetHost",
                    "Chrome_WidgetTopLevel", "HwndWrapper", "WinUIDesktopWin32WindowClass")


def _window_class(hwnd: int) -> str:
    import ctypes
    buf = ctypes.create_unicode_buffer(256)
    ctypes.windll.user32.GetClassNameW(ctypes.c_void_p(hwnd), buf, 256)
    return buf.value


def _named_count(items: list[dict[str, Any]]) -> int:
    return sum(1 for i in items if i["name"].strip())


# Snapshot store: element references stay alive inside this process, so a
# numbered list can be acted on later without another full read.
_SNAP: dict[int, dict[str, Any]] = {}
_SNAP_TTL = 120.0


def strip_el(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if k != "el"}


def render_map(items: list[dict[str, Any]], max_lines: int = 400) -> str:
    """Human/model readable control map: ``idx role "name" @x,y wxh``."""
    lines = []
    for it in items[:max_lines]:
        r = it["rect"]
        label = it["name"] or it["value"] or it["auto_id"] or it["class"] or ""
        label = label.replace("\n", " ")[:60]
        flags = ""
        if not it["enabled"]:
            flags += " [disabled]"
        if it["focus"]:
            flags += " [focus]"
        lines.append(f"{it['idx']:>3} {'  ' * it.get('depth', 0)}"
                     f"{it['role']:<10} \"{label}\" "
                     f"@{r[0]},{r[1]} {r[2] - r[0]}x{r[3] - r[1]}{flags}")
    if len(items) > max_lines:
        lines.append(f"... {len(items) - max_lines} more controls (raise max_nodes)")
    return "\n".join(lines)


def snapshot(window: Any, *, only_visible: bool = True, named_only: bool = False,
             max_nodes: int = 2000, keep: bool = True, settle: bool = True,
             settle_timeout: float = 8.0,
             settle_interval: float = 0.3) -> dict[str, Any]:
    """Read the whole window once; return a numbered control map.

    Numbers stay valid for the next action (``ui_click(idx=..)``), which is what
    makes "look once, act twice" possible: one 200 ms read, then instant hits.

    ``settle`` handles lazily-built trees (Chromium/Electron/WPF): their first
    read after a cold start often returns an empty shell because the renderer
    only starts building accessibility when a client connects. Re-reading a few
    times until the count stops growing is the difference between "this app is
    unreadable" and 564 real controls.
    """
    t0 = time.time()
    UIA, uia = _auto()
    hwnd = _hwnd(window)
    root = _root(uia, window)
    items, read_ms = _read_flat(uia, root, max_nodes)
    settle_info = None

    if settle and _named_count(items) < 5 and max_nodes >= 50:
        cls = _window_class(hwnd)
        if any(h.lower() in cls.lower() for h in _LAZY_TREE_HINTS):
            s0 = time.time()
            first = _named_count(items)
            rounds = 0
            prev = len(items)
            while time.time() - s0 < settle_timeout and rounds < 25:
                rounds += 1
                time.sleep(settle_interval)
                try:
                    fresh, ms2 = _read_flat(uia, _root(uia, hwnd), max_nodes)
                except Exception:
                    break
                read_ms = ms2
                if len(fresh) > prev:
                    items, prev = fresh, len(fresh)
                if _named_count(items) >= 5:
                    break
                if len(fresh) <= prev and rounds >= 3:
                    break
            settle_info = {"rounds": rounds, "first_named": first,
                           "waited_ms": round((time.time() - s0) * 1000),
                           "class": cls}

    if only_visible:
        items = [i for i in items if not i["offscreen"]]
    if named_only:
        items = [i for i in items if i["name"].strip()]
    _assign_depth(items)
    for i, it in enumerate(items):
        it["idx"] = i
    if keep:
        _SNAP[hwnd] = {"ts": time.time(), "items": items, "window": hwnd}
    return {"window": hwnd, "count": len(items), "read_ms": read_ms,
            "elapsed_ms": round((time.time() - t0) * 1000),
            "items": items, "map": render_map(items), "settle": settle_info}


def get_snapshot(window: Any, max_age: float = 2.0, **kw) -> dict[str, Any]:
    """Reuse a fresh snapshot, otherwise take a new one."""
    hwnd = _hwnd(window)
    snap = _SNAP.get(hwnd)
    if snap and time.time() - snap["ts"] <= max_age:
        return {"window": hwnd, "count": len(snap["items"]), "cached": True,
                "read_ms": 0, "elapsed_ms": 0, "items": snap["items"],
                "map": render_map(snap["items"])}
    return snapshot(window, **kw)


# ---------------------------------------------------------------------------
# Public read API
# ---------------------------------------------------------------------------
def ui_tree(window: Any, depth: int = 99, max_nodes: int = 2000,
            only_visible: bool = True) -> dict[str, Any]:
    """Control map of a window as a nested tree (rebuilt from the flat read)."""
    snap = snapshot(window, only_visible=only_visible, max_nodes=max_nodes)
    items = snap["items"]
    keep = [i for i in items if i.get("depth", 0) <= depth]
    roots: list[dict[str, Any]] = []
    stack: list[tuple[int, dict[str, Any]]] = []
    for it in keep:
        node = strip_el(it)
        node["children"] = []
        d = it.get("depth", 0)
        while stack and stack[-1][0] >= d:
            stack.pop()
        if stack:
            stack[-1][1]["children"].append(node)
        else:
            roots.append(node)
        stack.append((d, node))
    if len(roots) == 1:
        tree = roots[0]
    else:
        tree = {"role": "Root", "name": "", "children": roots, "depth": 0,
                "rect": [0, 0, 0, 0], "center": [0, 0], "enabled": True,
                "offscreen": False, "value": "", "auto_id": "", "class": "",
                "control_type_id": 0, "focus": False, "idx": -1}
    return {"window": snap["window"], "nodes": len(keep),
            "elapsed_ms": snap["elapsed_ms"], "read_ms": snap["read_ms"],
            "settle": snap.get("settle"),
            "tree": tree, "truncated": len(items) >= max_nodes}


def ui_map(window: Any, named_only: bool = True, only_visible: bool = True,
           max_nodes: int = 2000) -> dict[str, Any]:
    """Numbered control map — the compact "what is on this screen" view."""
    snap = snapshot(window, named_only=named_only, only_visible=only_visible,
                    max_nodes=max_nodes)
    return {"window": snap["window"], "count": snap["count"],
            "elapsed_ms": snap["elapsed_ms"], "read_ms": snap["read_ms"],
            "settle": snap.get("settle"),
            "map": snap["map"], "items": [strip_el(i) for i in snap["items"]]}


def ui_find(window: Any, name: str | None = None, role: str | None = None,
            auto_id: str | None = None, class_name: str | None = None,
            value: str | None = None, limit: int = 30, exact: bool = False,
            max_nodes: int = 2000, fresh: bool = False) -> dict[str, Any]:
    """Filter the control map. One read, many questions."""
    t0 = time.time()
    snap = (snapshot(window, max_nodes=max_nodes) if fresh
            else get_snapshot(window, max_nodes=max_nodes))
    role_id = ROLE_ALIASES.get(role.lower()) if role else None
    hits: list[dict[str, Any]] = []
    for it in snap["items"]:
        if name is not None:
            nm = it["name"]
            if (nm != name) if exact else (name.lower() not in nm.lower()):
                continue
        if role is not None:
            if role_id is not None:
                if it["control_type_id"] != role_id:
                    continue
            elif role.lower() not in it["role"].lower():
                continue
        if auto_id is not None and (
                (it["auto_id"] != auto_id) if exact
                else (auto_id.lower() not in it["auto_id"].lower())):
            continue
        if class_name is not None and (
                (it["class"] != class_name) if exact
                else (class_name.lower() not in it["class"].lower())):
            continue
        if value is not None and (
                (it["value"] != value) if exact
                else (value.lower() not in it["value"].lower())):
            continue
        hits.append(it)
        if len(hits) >= limit:
            break
    return {"window": _hwnd(window), "count": len(hits),
            "elapsed_ms": round((time.time() - t0) * 1000),
            "cached": snap.get("cached", False),
            "matches": [strip_el(h) for h in hits],
            "_items": hits}


def ui_text(window: Any, max_chars: int = 4000, max_nodes: int = 3000) -> dict[str, Any]:
    """All visible text of a window, top-to-bottom — from the tree, not OCR."""
    t0 = time.time()
    snap = get_snapshot(window, max_nodes=max_nodes)
    TEXTUAL = {50020, 50004, 50030, 50007, 50029, 50011, 50019, 50024, 50000,
               50005, 50034, 50035, 50006}
    rows = []
    for it in snap["items"]:
        if it["offscreen"]:
            continue
        txt = (it["value"] or it["name"] or "").strip()
        if not txt or it["control_type_id"] not in TEXTUAL:
            continue
        if it["rect"][2] - it["rect"][0] <= 0:
            continue
        rows.append((it["rect"][1], it["rect"][0], it["role"], txt))
    rows.sort(key=lambda r: (r[0] // 12, r[1]))
    lines: list[str] = []
    seen: set[str] = set()
    for _, _, role, txt in rows:
        key = f"{role}:{txt}"
        if key in seen:
            continue
        seen.add(key)
        lines.append(txt)
        if sum(len(x) + 1 for x in lines) > max_chars:
            break
    return {"window": _hwnd(window), "lines": len(lines),
            "elapsed_ms": round((time.time() - t0) * 1000),
            "text": "\n".join(lines)}


# ---------------------------------------------------------------------------
# Public action API (no mouse needed when the control supports a pattern)
# ---------------------------------------------------------------------------
def _call_pattern(el, UIA, pid: int, iface: str, method: str, *args) -> bool:
    """Fetch a UIA pattern and invoke one of its methods.

    Two-step (GetCurrentPattern + QueryInterface) instead of
    GetCurrentPatternAs: the generated typelib expects a raw IID pointer there,
    and a NULL pointer simply means "pattern not supported" — which must not
    abort the whole action, just move on to the next candidate.
    """
    try:
        unk = el.GetCurrentPattern(pid)
        if not unk:
            return False
        obj = unk.QueryInterface(getattr(UIA, iface))
        getattr(obj, method)(*args)
        return True
    except Exception:
        return False


def _pick(window: Any, name: str | None, role: str | None,
          auto_id: str | None, index: int, exact: bool, idx: int | None):
    """Resolve (element, info) either by number from the last snapshot or by query."""
    if idx is not None:
        snap = _SNAP.get(_hwnd(window))
        if not snap:
            raise RuntimeError("no snapshot for this window yet — call ui_map first")
        items = snap["items"]
        if idx < 0 or idx >= len(items):
            raise RuntimeError(f"idx {idx} out of range (0..{len(items) - 1})")
        return items[idx]["el"], items[idx]
    found = ui_find(window, name=name, role=role, auto_id=auto_id, exact=exact,
                    limit=max(index + 1, 10))
    if found["count"] == 0:
        return None, {"error": "no matching control"}
    if index >= found["count"]:
        return None, {"error": f"index {index} out of range (found {found['count']})"}
    return found["_items"][index]["el"], found["_items"][index]


def ui_click(window: Any, name: str | None = None, role: str | None = None,
             auto_id: str | None = None, index: int = 0, exact: bool = False,
             allow_mouse: bool = True, idx: int | None = None) -> dict[str, Any]:
    """Activate a control by invoking its UIA pattern; fall back to a click.

    Pattern actions (Invoke/Select/Toggle/Expand) are the precise path: they
    act on the control itself, so they cannot miss by a few pixels and they do
    not move the user's cursor.
    """
    t0 = time.time()
    el, info = _pick(window, name, role, auto_id, index, exact, idx)
    if el is None:
        return {"ok": False, "error": (info or {}).get("error", "no matching control"),
                "query": {"name": name, "role": role, "auto_id": auto_id,
                          "idx": idx}}
    UIA, _ = _auto()
    info = strip_el(info)

    for pid, iface, method in (
        (UIA_InvokePatternId, "IUIAutomationInvokePattern", "Invoke"),
        (UIA_SelectionItemPatternId, "IUIAutomationSelectionItemPattern", "Select"),
        (UIA_TogglePatternId, "IUIAutomationTogglePattern", "Toggle"),
        (UIA_ExpandCollapsePatternId, "IUIAutomationExpandCollapsePattern", "Expand"),
        (UIA_LegacyIAccessiblePatternId, "IUIAutomationLegacyIAccessiblePattern",
         "DoDefaultAction"),
    ):
        if _call_pattern(el, UIA, pid, iface, method):
            time.sleep(0.05)
            return {"ok": True, "method": method, "control": info,
                    "elapsed_ms": round((time.time() - t0) * 1000)}

    if not allow_mouse:
        return {"ok": False, "error": "no UIA pattern available and mouse disabled",
                "control": info}

    from .core import click as mouse_click
    cx, cy = info["center"]
    if cx <= 0 and cy <= 0:
        return {"ok": False, "error": "control has no screen rectangle",
                "control": info}
    mouse_click(cx, cy)
    return {"ok": True, "method": "mouse_click", "at": [cx, cy], "control": info,
            "elapsed_ms": round((time.time() - t0) * 1000)}


def ui_set_value(window: Any, value: str, name: str | None = None,
                 role: str | None = None, auto_id: str | None = None,
                 index: int = 0, exact: bool = False,
                 idx: int | None = None) -> dict[str, Any]:
    """Write text into an edit box via ValuePattern (no keystrokes)."""
    t0 = time.time()
    el, info = _pick(window, name, role, auto_id, index, exact, idx)
    if el is None:
        return {"ok": False, "error": (info or {}).get("error", "no matching control")}
    UIA, _ = _auto()
    info = strip_el(info)
    if _call_pattern(el, UIA, UIA_ValuePatternId, "IUIAutomationValuePattern",
                     "SetValue", value):
        return {"ok": True, "method": "ValuePattern.SetValue", "control": info,
                "elapsed_ms": round((time.time() - t0) * 1000)}
    if _call_pattern(el, UIA, UIA_LegacyIAccessiblePatternId,
                     "IUIAutomationLegacyIAccessiblePattern", "SetValue", value):
        return {"ok": True, "method": "LegacyIAccessible.SetValue", "control": info,
                "elapsed_ms": round((time.time() - t0) * 1000)}
    if _safe(lambda: (el.SetFocus() or True), False):
        time.sleep(0.1)
        from .core import type_text
        type_text(value)
        return {"ok": True, "method": "focus+paste", "control": info,
                "elapsed_ms": round((time.time() - t0) * 1000)}
    return {"ok": False, "error": "cannot set value on control", "control": info}


def ui_focus(window: Any, name: str | None = None, role: str | None = None,
             auto_id: str | None = None, index: int = 0,
             idx: int | None = None) -> dict[str, Any]:
    """Move keyboard focus to a control without clicking."""
    el, info = _pick(window, name, role, auto_id, index, False, idx)
    if el is None:
        return {"ok": False, "error": (info or {}).get("error", "no matching control")}
    ok = _safe(lambda: (el.SetFocus() or True), False)
    return {"ok": bool(ok), "control": strip_el(info)}


def ui_wait(window: Any, name: str | None = None, role: str | None = None,
            auto_id: str | None = None, timeout: float = 5.0,
            interval: float = 0.12) -> dict[str, Any]:
    """Poll until a control appears — replaces blind sleeps after an action."""
    t0 = time.time()
    deadline = t0 + max(0.1, abs(timeout))
    while time.time() < deadline:
        found = ui_find(window, name=name, role=role, auto_id=auto_id, limit=5,
                        fresh=True)
        if found["count"]:
            return {"ok": True, "waited_ms": round((time.time() - t0) * 1000),
                    "control": found["matches"][0]}
        time.sleep(interval)
    return {"ok": False, "error": "timeout waiting for control",
            "waited_ms": round((time.time() - t0) * 1000),
            "query": {"name": name, "role": role, "auto_id": auto_id}}


def ui_status(window: Any | None = None) -> dict[str, Any]:
    """Backend availability, and — given a window — whether that app exposes a
    usable control map, or whether OCR/pixels are the only way in."""
    base = available()
    if not base.get("available") or window is None:
        return base
    try:
        t0 = time.time()
        snap = snapshot(window, named_only=True)
        items = snap["items"]
        INTERACTIVE = {"Button", "Edit", "ComboBox", "CheckBox", "RadioButton",
                       "MenuItem", "ListItem", "TabItem", "TreeItem", "Hyperlink",
                       "Text", "Document", "DataItem", "Slider", "Spinner",
                       "Tree", "Table", "DataGrid"}
        actionable = sum(1 for i in items
                         if i["name"].strip() and i["role"] in INTERACTIVE)
        usable = actionable >= 3
        hint = "accessibility tree usable — locate controls by name or idx"
        if not usable:
            cls = _window_class(_hwnd(window))
            if any(h.lower() in cls.lower() for h in _LAZY_TREE_HINTS):
                hint = ("Electron/Chromium window whose accessibility is off "
                        "(only the window shell is exposed). Read the pixels with "
                        "ocr_map, or relaunch it with "
                        "--force-renderer-accessibility to expose the page tree.")
            else:
                hint = ("no usable accessibility tree (self-drawn UI) — "
                        "use ocr_find / ocr_map, or screenshot + click_image")
        return {**base, "window": _hwnd(window), "nodes": snap["count"],
                "settle": snap.get("settle"),
                "actionable_named_controls": actionable,
                "elapsed_ms": round((time.time() - t0) * 1000),
                "usable": usable, "verdict": hint}
    except Exception as e:
        return {**base, "window": None, "usable": False, "error": str(e)}


# ---------------------------------------------------------------------------
# MSAA (IAccessible) — the older API, for apps that predate UIA
# ---------------------------------------------------------------------------
def msaa_children(window: Any, max_nodes: int = 400) -> dict[str, Any]:
    """Read the legacy IAccessible tree. Fallback for old MFC/VB6-era apps
    whose UIA wrapper is empty."""
    import ctypes
    from ctypes import wintypes

    import comtypes.client
    from comtypes.automation import VARIANT

    try:
        from comtypes.gen import Accessibility as Acc
    except Exception:
        comtypes.client.GetModule("oleacc.dll")
        from comtypes.gen import Accessibility as Acc

    oleacc = ctypes.oledll.oleacc
    hwnd = _hwnd(window)
    p = ctypes.POINTER(Acc.IAccessible)()
    hr = oleacc.AccessibleObjectFromWindow(
        wintypes.HWND(hwnd), wintypes.DWORD(0xFFFFFFFC),
        ctypes.byref(Acc.IAccessible._iid_), ctypes.byref(p))
    if hr != 0 or not p:
        return {"ok": False,
                "error": f"AccessibleObjectFromWindow hr={hr & 0xffffffff:#x}"}

    t0 = time.time()
    rows: list[dict[str, Any]] = []

    def kids(acc):
        n = int(_safe(lambda: acc.accChildCount, 0) or 0)
        if not n:
            return []
        n = min(n, 4000)
        arr = (VARIANT * n)()
        got = ctypes.c_long()
        oleacc.AccessibleChildren(acc, 0, n, arr, ctypes.byref(got))
        out = []
        for i in range(got.value):
            v = arr[i]
            if v.vt == 9:  # VT_DISPATCH -> a real IAccessible
                obj = _safe(lambda vv=v: vv.value.QueryInterface(Acc.IAccessible))
                out.append(obj)
            elif v.vt == 3:  # VT_I4 -> a child id inside the parent
                out.append(int(v.value))
        return out

    def walk(acc, d):
        if len(rows) >= max_nodes:
            return
        name = str(_safe(lambda: acc.accName(0), "") or "")
        role = _safe(lambda: acc.accRole(0), 0)
        loc = _safe(lambda: acc.accLocation(0), (0, 0, 0, 0))
        try:
            x, y, w, h = [int(v) for v in loc]
        except Exception:
            x = y = w = h = 0
        rows.append({"depth": d, "name": name, "role": str(role),
                     "rect": [x, y, x + w, y + h],
                     "center": [x + w // 2, y + h // 2]})
        if d >= 12:
            return
        for ch in kids(acc):
            if isinstance(ch, int):
                rows.append({"depth": d + 1, "name": str(ch), "role": "child-id",
                             "rect": [0, 0, 0, 0], "center": [0, 0]})
            elif ch is not None:
                walk(ch, d + 1)

    walk(p, 0)
    meaningful = [r for r in rows if r["name"].strip()]
    return {"ok": True, "window": hwnd, "count": len(rows),
            "named": len(meaningful), "elapsed_ms": round((time.time() - t0) * 1000),
            "nodes": rows[:max_nodes]}


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------
UI_DEFS = [
    {"name": "ui_status",
     "description": "Check the accessibility backend, and with a window argument report whether that app exposes a usable control map (or whether OCR/pixels are the only way in).",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string", "description": "Optional HWND/title to probe."}}}},
    {"name": "ui_map",
     "description": "THE fast way to look at a window: one call returns every control as a numbered map (idx + role + name + rect). Read once, then act with ui_click(idx=..). ~0.2s for 600 controls, no screenshot.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string", "description": "HWND or title substring."},
         "named_only": {"type": "boolean", "default": True,
                        "description": "Skip controls without a name (default true)."},
         "only_visible": {"type": "boolean", "default": True},
         "max_nodes": {"type": "integer", "description": "Read budget (default 2000)."}},
         "required": ["window"]}},
    {"name": "ui_tree",
     "description": "Nested control tree of a window (role/name/id/value/rect). Use ui_map for daily work; this one is for understanding structure.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"},
         "depth": {"type": "integer", "description": "Max depth (default 99)."},
         "max_nodes": {"type": "integer", "default": 2000},
         "only_visible": {"type": "boolean", "default": True}}, "required": ["window"]}},
    {"name": "ui_find",
     "description": "Find controls in a window by name/role/automation-id/class/value substring. Reuses the last snapshot when fresh, so repeated queries cost ~0ms.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"},
         "name": {"type": "string"}, "role": {"type": "string"},
         "auto_id": {"type": "string"}, "class_name": {"type": "string"},
         "value": {"type": "string"}, "limit": {"type": "integer"},
         "fresh": {"type": "boolean",
                   "description": "Force a new read instead of using the snapshot."},
         "exact": {"type": "boolean", "default": False}}, "required": ["window"]}},
    {"name": "ui_text",
     "description": "Read all visible text of a window (lists, chat, dialogs) straight from the accessibility tree — no OCR, no screenshot.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "max_chars": {"type": "integer"}},
         "required": ["window"]}},
    {"name": "ui_click",
     "description": "Activate a control by idx (from ui_map) or by name, via UIA Invoke/Select/Toggle/Expand — no mouse movement. Falls back to clicking its exact centre.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"},
         "idx": {"type": "integer",
                 "description": "Control number from ui_map — fastest and unambiguous."},
         "name": {"type": "string"}, "role": {"type": "string"},
         "auto_id": {"type": "string"}, "index": {"type": "integer"},
         "exact": {"type": "boolean"},
         "allow_mouse": {"type": "boolean", "default": True}}, "required": ["window"]}},
    {"name": "ui_set_value",
     "description": "Set text in an edit box using ValuePattern (no keystrokes), by idx or name; falls back to focus + paste.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "value": {"type": "string"},
         "idx": {"type": "integer"}, "name": {"type": "string"},
         "role": {"type": "string"}, "auto_id": {"type": "string"},
         "index": {"type": "integer"}}, "required": ["window", "value"]}},
    {"name": "ui_focus",
     "description": "Move keyboard focus to a control (by idx or name) without clicking.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "idx": {"type": "integer"},
         "name": {"type": "string"}, "role": {"type": "string"},
         "auto_id": {"type": "string"}, "index": {"type": "integer"}},
         "required": ["window"]}},
    {"name": "ui_wait",
     "description": "Wait until a named control appears (e.g. right after an action opens a dialog) instead of sleeping blindly.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "name": {"type": "string"},
         "role": {"type": "string"}, "auto_id": {"type": "string"},
         "timeout": {"type": "number", "description": "Seconds (default 5)."},
         "interval": {"type": "number"}}, "required": ["window"]}},
    {"name": "msaa_read",
     "description": "Read the legacy MSAA (IAccessible) tree — fallback for old MFC/VB6 apps whose UIA wrapper is empty.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "max_nodes": {"type": "integer"}},
         "required": ["window"]}},
]

UI_DISPATCH = {
    "ui_status": ui_status,
    "ui_map": ui_map,
    "ui_tree": ui_tree,
    "ui_find": lambda window, **kw: {k: v for k, v in
                                     ui_find(window, **kw).items() if k != "_items"},
    "ui_text": ui_text,
    "ui_click": ui_click,
    "ui_set_value": ui_set_value,
    "ui_focus": ui_focus,
    "ui_wait": ui_wait,
    "msaa_read": msaa_children,
}


def call_ui(name: str, args: dict[str, Any]) -> dict[str, Any]:
    fn = UI_DISPATCH.get(name)
    if fn is None:
        raise ValueError(f"Unknown ui tool: {name}")
    return fn(**(args or {}))
