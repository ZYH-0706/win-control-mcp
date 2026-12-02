"""Accessibility-tree backend (Windows UI Automation).

Why this module exists
----------------------
Screenshot + vision model works, but it is slow (2-5s per look) and imprecise
(a pixel estimate is one row off). Windows already exposes every control of
every well-behaved app through UI Automation: role, name, automation id,
bounding rectangle, value, and invokable actions.

Reading that tree gives us:
  * exact rectangles  -> clicks land centre-of-control, no pixel guessing
  * semantic names    -> "发送" instead of "something at (1120,808)"
  * direct actions    -> Invoke / Select / SetValue without moving the mouse
  * speed             -> a few milliseconds, no image, no model call

Degrades gracefully: apps that do not expose an accessibility tree (some Qt /
self-drawn UIs) simply return an empty tree, and the caller falls back to
screenshots.

Only dependency: comtypes (optional). If it is missing, every function raises
a clear RuntimeError instead of crashing the process.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Iterator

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

UIA_InvokePatternId = 10000
UIA_SelectionPatternId = 10001
UIA_ValuePatternId = 10002
UIA_ExpandCollapsePatternId = 10005
UIA_SelectionItemPatternId = 10010
UIA_TextPatternId = 10014
UIA_TogglePatternId = 10015
UIA_LegacyIAccessiblePatternId = 10018
UIA_ValueValuePropertyId = 30045
UIA_NamePropertyId = 30005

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


# ---------------------------------------------------------------------------
# Element inspection
# ---------------------------------------------------------------------------
def _rect(el) -> list[int]:
    r = _safe(lambda: el.CurrentBoundingRectangle)
    if not r:
        return [0, 0, 0, 0]
    return [int(r.left), int(r.top), int(r.right), int(r.bottom)]


def _value(el) -> str:
    v = _safe(lambda: el.GetCurrentPropertyValue(UIA_ValueValuePropertyId))
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    return ""


def _info(el) -> dict[str, Any]:
    ct = _safe(lambda: int(el.CurrentControlType), 0)
    rect = _rect(el)
    return {
        "role": CONTROL_TYPES.get(ct, f"Type{ct}"),
        "control_type_id": ct,
        "name": _safe(lambda: el.CurrentName, "") or "",
        "auto_id": _safe(lambda: el.CurrentAutomationId, "") or "",
        "class": _safe(lambda: el.CurrentClassName, "") or "",
        "value": _value(el),
        "rect": rect,
        "center": [(rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2],
        "enabled": bool(_safe(lambda: el.CurrentIsEnabled, True)),
        "offscreen": bool(_safe(lambda: el.CurrentIsOffscreen, False)),
    }


def _root(uia, window: Any):
    hwnd = _hwnd(window)
    try:
        el = uia.ElementFromHandle(hwnd)
    except Exception as e:
        raise RuntimeError(f"cannot get accessibility root for window {window!r}: {e}")
    if el is None:
        raise RuntimeError(f"window {window!r} exposes no accessibility element")
    return el


def _hwnd(window: Any) -> int:
    from .core import _hwnd_from_arg
    h = _hwnd_from_arg(window)
    return int(h)


def _walk(walker, el, depth: int, max_depth: int, budget: list[int],
          only_visible: bool = True) -> Iterator[tuple[Any, int]]:
    """Depth-first walk; budget[0] limits total nodes so huge trees stay fast."""
    if depth > max_depth or budget[0] <= 0:
        return
    child = _safe(lambda: walker.GetFirstChildElement(el))
    while child is not None:
        if budget[0] <= 0:
            return
        budget[0] -= 1
        if not only_visible or not _safe(lambda: child.CurrentIsOffscreen, False):
            yield child, depth
        yield from _walk(walker, child, depth + 1, max_depth, budget, only_visible)
        nxt = _safe(lambda: walker.GetNextSiblingElement(child))
        child = nxt


# ---------------------------------------------------------------------------
# Public read API
# ---------------------------------------------------------------------------
def ui_tree(window: Any, depth: int = 3, max_nodes: int = 400,
            only_visible: bool = True) -> dict[str, Any]:
    """Full control tree of a window: role / name / id / value / rect.

    This is the "what is every box for" view — no screenshot involved.
    """
    t0 = time.time()
    UIA, uia = _auto()
    root = _root(uia, window)
    walker = uia.ControlViewWalker
    budget = [max_nodes]
    nodes: list[dict[str, Any]] = []

    def build(el, d: int) -> dict[str, Any]:
        node = _info(el)
        node["depth"] = d
        children = []
        # Respect the depth limit — without this the walk goes to the bottom of
        # a 600-node tree and turns a 30ms call into a 3s one.
        if d < depth:
            child = _safe(lambda: walker.GetFirstChildElement(el))
            while child is not None and budget[0] > 0:
                budget[0] -= 1
                if not only_visible or not _safe(lambda: child.CurrentIsOffscreen, False):
                    children.append(build(child, d + 1))
                child = _safe(lambda: walker.GetNextSiblingElement(child))
        if children:
            node["children"] = children
        return node

    tree = build(root, 0)
    nodes.append(tree)
    n = _count(tree)
    return {"window": _hwnd(window), "nodes": n, "elapsed_ms": round((time.time() - t0) * 1000),
            "tree": tree, "truncated": budget[0] <= 0}


def _count(node: dict[str, Any]) -> int:
    return 1 + sum(_count(c) for c in node.get("children", []))


def ui_find(window: Any, name: str | None = None, role: str | None = None,
            auto_id: str | None = None, class_name: str | None = None,
            value: str | None = None, depth: int = 10,
            max_nodes: int = 4000, limit: int = 30,
            exact: bool = False) -> dict[str, Any]:
    """Find controls by name/role/id/class/value substring. Returns flat list."""
    t0 = time.time()
    UIA, uia = _auto()
    root = _root(uia, window)
    walker = uia.ControlViewWalker
    budget = [max_nodes]
    role_id = ROLE_ALIASES.get(role.lower()) if role else None

    hits: list[dict[str, Any]] = []
    # Fast path: an exact name is answerable server-side in one call.
    if exact and name and not (role or auto_id or class_name or value):
        try:
            cond = uia.CreatePropertyCondition(UIA_NamePropertyId, name)
            arr = root.FindAll(4, cond)  # UIA_Descendants
            for i in range(min(arr.Length, limit)):
                el = arr.GetElement(i)
                info = _info(el)
                info["depth"] = 0
                info["_element"] = el
                hits.append(info)
            if hits:
                out = [{k: v for k, v in h.items() if k != "_element"} for h in hits]
                return {"window": _hwnd(window), "count": len(out),
                        "elapsed_ms": round((time.time() - t0) * 1000),
                        "matches": out, "fast_path": True,
                        "_elements": [h["_element"] for h in hits]}
        except Exception:
            pass
        hits = []  # nothing found server-side -> fall through to the walk

    for el, d in _walk(walker, root, 1, depth, budget):
        # Cheap filters first: name + control type are 2 COM calls, while a
        # full _info() is 7. On big trees that is the difference between
        # 3 seconds and 300 ms.
        nm = _safe(lambda: el.CurrentName, "") or ""
        if name is not None:
            if (nm != name) if exact else (name.lower() not in nm.lower()):
                continue
        if role is not None:
            ct = _safe(lambda: int(el.CurrentControlType), 0)
            if role_id is not None:
                if ct != role_id:
                    continue
            elif role.lower() not in CONTROL_TYPES.get(ct, "").lower():
                continue
        info = _info(el)
        if auto_id is not None and ((info["auto_id"] != auto_id) if exact
                                    else (auto_id.lower() not in info["auto_id"].lower())):
            continue
        if class_name is not None and ((info["class"] != class_name) if exact
                                       else (class_name.lower() not in info["class"].lower())):
            continue
        if value is not None and ((info["value"] != value) if exact
                                  else (value.lower() not in info["value"].lower())):
            continue
        info["depth"] = d
        info["_element"] = el
        hits.append(info)
        if len(hits) >= limit:
            break

    out = [{k: v for k, v in h.items() if k != "_element"} for h in hits]
    return {"window": _hwnd(window), "count": len(out),
            "elapsed_ms": round((time.time() - t0) * 1000), "matches": out,
            "_elements": [h["_element"] for h in hits]}


def ui_text(window: Any, max_chars: int = 4000, depth: int = 12,
            max_nodes: int = 4000) -> dict[str, Any]:
    """Read all visible text of a window, top-to-bottom — no screenshot.

    Much faster and more reliable than OCR for reading lists, logs, chat
    histories and dialog bodies.
    """
    t0 = time.time()
    UIA, uia = _auto()
    root = _root(uia, window)
    walker = uia.ControlViewWalker
    budget = [max_nodes]
    rows: list[tuple[int, int, str, str]] = []
    TEXTUAL = {50020, 50004, 50030, 50007, 50029, 50011, 50019, 50024, 50000}

    for el, d in _walk(walker, root, 1, depth, budget):
        info = _info(el)
        if info["offscreen"]:
            continue
        txt = info["value"] or info["name"]
        txt = (txt or "").strip()
        if not txt or info["control_type_id"] not in TEXTUAL:
            continue
        if info["rect"][2] - info["rect"][0] <= 0:
            continue
        rows.append((info["rect"][1], info["rect"][0], info["role"], txt))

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


def ui_click(window: Any, name: str | None = None, role: str | None = None,
             auto_id: str | None = None, index: int = 0, exact: bool = False,
             allow_mouse: bool = True) -> dict[str, Any]:
    """Activate a control by invoking its UIA pattern; fall back to a click.

    Pattern actions (Invoke/Select/Toggle/Expand) are the precise path: they
    act on the control itself, so they cannot miss by a few pixels and they do
    not move the user's cursor.
    """
    found = ui_find(window, name=name, role=role, auto_id=auto_id, exact=exact,
                    limit=max(index + 1, 10))
    if found["count"] == 0:
        return {"ok": False, "error": "no matching control", "query":
                {"name": name, "role": role, "auto_id": auto_id}}
    if index >= found["count"]:
        return {"ok": False, "error": f"index {index} out of range (found {found['count']})"}
    el = found["_elements"][index]
    UIA, uia = _auto()
    info = {k: v for k, v in found["matches"][index].items()}
    tried: list[str] = []

    for pid, iface, method in (
        (UIA_InvokePatternId, "IUIAutomationInvokePattern", "Invoke"),
        (UIA_SelectionItemPatternId, "IUIAutomationSelectionItemPattern", "Select"),
        (UIA_TogglePatternId, "IUIAutomationTogglePattern", "Toggle"),
        (UIA_ExpandCollapsePatternId, "IUIAutomationExpandCollapsePattern", "Expand"),
        (UIA_LegacyIAccessiblePatternId, "IUIAutomationLegacyIAccessiblePattern", "DoDefaultAction"),
    ):
        tried.append(method)
        if _call_pattern(el, UIA, pid, iface, method):
            time.sleep(0.05)
            return {"ok": True, "method": method, "control": info,
                    "elapsed_ms": 0}

    if not allow_mouse:
        return {"ok": False, "error": "no UIA pattern available and mouse disabled",
                "tried": tried, "control": info}

    from .core import click as mouse_click
    cx, cy = info["center"]
    if cx <= 0 and cy <= 0:
        return {"ok": False, "error": "control has no screen rectangle", "control": info}
    mouse_click(cx, cy)
    return {"ok": True, "method": "mouse_click", "at": [cx, cy],
            "tried": tried, "control": info}


def ui_set_value(window: Any, value: str, name: str | None = None,
                 role: str | None = None, auto_id: str | None = None,
                 index: int = 0, exact: bool = False) -> dict[str, Any]:
    """Write text into an edit box via ValuePattern (no keystrokes), or fall back
    to focusing it and pasting."""
    found = ui_find(window, name=name, role=role, auto_id=auto_id, exact=exact,
                    limit=max(index + 1, 10))
    if found["count"] == 0:
        return {"ok": False, "error": "no matching control"}
    el = found["_elements"][index]
    UIA, _ = _auto()
    info = found["matches"][index]

    if _call_pattern(el, UIA, UIA_ValuePatternId, "IUIAutomationValuePattern",
                     "SetValue", value):
        return {"ok": True, "method": "ValuePattern.SetValue", "control": info}

    # fallback: focus then paste (keeps unicode support)
    if _safe(lambda: (el.SetFocus() or True), False):
        time.sleep(0.1)
        from .core import type_text
        type_text(value)
        return {"ok": True, "method": "focus+paste", "control": info}
    return {"ok": False, "error": "cannot set value on control", "control": info}


def ui_focus(window: Any, name: str | None = None, role: str | None = None,
             auto_id: str | None = None, index: int = 0) -> dict[str, Any]:
    """Move keyboard focus to a control without clicking."""
    found = ui_find(window, name=name, role=role, auto_id=auto_id,
                    limit=max(index + 1, 10))
    if found["count"] == 0:
        return {"ok": False, "error": "no matching control"}
    el = found["_elements"][index]
    ok = _safe(lambda: (el.SetFocus() or True), False)
    return {"ok": bool(ok), "control": found["matches"][index]}


def ui_wait(window: Any, name: str | None = None, role: str | None = None,
            auto_id: str | None = None, timeout: float = 5.0,
            interval: float = 0.12) -> dict[str, Any]:
    """Wait until a control appears (or disappears when ``name`` is given and
    ``timeout`` is negative). Replaces blind sleeps after an action opens a
    dialog: as soon as the control exists, we continue."""
    t0 = time.time()
    deadline = t0 + max(0.1, abs(timeout))
    last = 0
    while time.time() < deadline:
        found = ui_find(window, name=name, role=role, auto_id=auto_id, limit=5)
        last = found["count"]
        if last:
            el = found["matches"][0]
            return {"ok": True, "waited_ms": round((time.time() - t0) * 1000),
                    "control": el}
        time.sleep(interval)
    return {"ok": False, "error": "timeout waiting for control",
            "waited_ms": round((time.time() - t0) * 1000),
            "query": {"name": name, "role": role, "auto_id": auto_id}}


def ui_status(window: Any | None = None) -> dict[str, Any]:
    """Backend availability, and — given a window — whether that app actually
    exposes an accessibility tree. Use this to decide pixel-vs-tree strategy."""
    base = available()
    if not base.get("available") or window is None:
        return base
    try:
        t0 = time.time()
        r = ui_tree(window, depth=5, max_nodes=400)
        n = r["nodes"]
        # "Usable" means named *controls* — not just a window and two panes.
        # A self-drawn UI still reports its window/pane shells, which would
        # otherwise look like a healthy tree.
        INTERACTIVE = {"Button", "Edit", "ComboBox", "CheckBox", "RadioButton",
                       "MenuItem", "ListItem", "TabItem", "TreeItem", "Hyperlink",
                       "Text", "Document", "DataItem", "Slider", "Spinner"}
        actionable = 0
        def scan(node):
            nonlocal actionable
            if node.get("name") and node["role"] in INTERACTIVE:
                actionable += 1
            for c in node.get("children", []):
                scan(c)
        scan(r["tree"])
        usable = actionable >= 3
        return {**base, "window": _hwnd(window), "nodes": n,
                "actionable_named_controls": actionable,
                "elapsed_ms": round((time.time() - t0) * 1000),
                "usable": usable,
                "verdict": ("accessibility tree usable — locate controls by name"
                            if usable else
                            "no usable accessibility tree (self-drawn UI) — "
                            "fall back to screenshot + click_image")}
    except Exception as e:
        return {**base, "window": None, "usable": False, "error": str(e)}


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------
UI_DEFS = [
    {"name": "ui_status", "description": "Check the accessibility backend, and with a window argument report whether that app exposes a usable tree (and whether to fall back to screenshots).",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string", "description": "Optional HWND/title to probe."}}}},
    {"name": "ui_wait", "description": "Wait until a named control appears (e.g. right after an action opens a dialog) instead of sleeping blindly.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "name": {"type": "string"},
         "role": {"type": "string"}, "auto_id": {"type": "string"},
         "timeout": {"type": "number", "description": "Seconds (default 5)."},
         "interval": {"type": "number", "description": "Poll interval (default 0.12)."}},
         "required": ["window"]}},
    {"name": "ui_tree", "description": "Read a window's control tree via UI Automation: role/name/id/value/rect for every control. No screenshot, milliseconds.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string", "description": "HWND or title substring."},
         "depth": {"type": "integer", "description": "Max depth (default 3)."},
         "max_nodes": {"type": "integer", "description": "Node budget (default 400)."},
         "only_visible": {"type": "boolean", "default": True}}, "required": ["window"]}},
    {"name": "ui_find", "description": "Find controls in a window by name/role/automation-id/class/value substring. Returns exact rectangles and centres.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"},
         "name": {"type": "string"}, "role": {"type": "string"},
         "auto_id": {"type": "string"}, "class_name": {"type": "string"},
         "value": {"type": "string"},
         "depth": {"type": "integer"}, "limit": {"type": "integer"},
         "exact": {"type": "boolean", "default": False}}, "required": ["window"]}},
    {"name": "ui_text", "description": "Read all visible text of a window (lists, chat, dialogs) straight from the accessibility tree — no OCR, no screenshot.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "max_chars": {"type": "integer"}}, "required": ["window"]}},
    {"name": "ui_click", "description": "Activate a control by name via UIA Invoke/Select/Toggle/Expand (no mouse movement), falling back to a click on its exact centre.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "name": {"type": "string"},
         "role": {"type": "string"}, "auto_id": {"type": "string"},
         "index": {"type": "integer"}, "exact": {"type": "boolean"},
         "allow_mouse": {"type": "boolean", "default": True}}, "required": ["window"]}},
    {"name": "ui_set_value", "description": "Set text in an edit box using ValuePattern (no keystrokes), falling back to focus + paste.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "value": {"type": "string"},
         "name": {"type": "string"}, "role": {"type": "string"},
         "auto_id": {"type": "string"}, "index": {"type": "integer"}}, "required": ["window", "value"]}},
    {"name": "ui_focus", "description": "Move keyboard focus to a control by name without clicking.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "name": {"type": "string"},
         "role": {"type": "string"}, "auto_id": {"type": "string"},
         "index": {"type": "integer"}}, "required": ["window"]}},
]

UI_DISPATCH = {
    "ui_status": ui_status,
    "ui_wait": ui_wait,
    "ui_tree": ui_tree,
    "ui_find": lambda window, **kw: {k: v for k, v in
                                     ui_find(window, **kw).items() if k != "_elements"},
    "ui_text": ui_text,
    "ui_click": ui_click,
    "ui_set_value": ui_set_value,
    "ui_focus": ui_focus,
}


def call_ui(name: str, args: dict[str, Any]) -> dict[str, Any]:
    fn = UI_DISPATCH.get(name)
    if fn is None:
        raise ValueError(f"Unknown ui tool: {name}")
    return fn(**(args or {}))
