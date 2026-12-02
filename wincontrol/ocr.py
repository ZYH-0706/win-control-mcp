"""Local OCR backend (Windows.Media.Ocr).

Why
---
UI Automation covers well-behaved apps. It does not cover apps that draw their
own pixels: WeChat 4.x renders the whole client into a Direct2D surface
("MMUIRenderSubWindowHW"), Qt apps can ship without the accessibility bridge,
games and CAD canvases expose nothing at all.

For those, the only way to know "what is on screen and where" without asking a
vision model is local OCR. Windows ships an OCR engine (the one behind
Photos/Snipping Tool) that:
  * runs offline, no model download
  * handles Chinese + English once the language pack is present
  * returns a bounding box for every word, so text becomes clickable
  * costs ~100-300ms on a full screen, versus 2-5s for a vision model call

This module wraps it. Python 3.13 has no wheels for the old `winsdk`/`winrt`
monolith, but the modular `winrt-*` packages do work, so we depend on those
and degrade gracefully when they are missing.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Sequence

_ENGINE: dict[str, Any] = {}


def available() -> dict[str, Any]:
    try:
        from winrt.windows.media.ocr import OcrEngine  # noqa: F401
    except Exception as e:  # pragma: no cover
        return {
            "available": False,
            "error": f"{e}\ninstall with: python -m pip install winrt-runtime "
                     "winrt-Windows.Media.Ocr winrt-Windows.Graphics.Imaging "
                     "winrt-Windows.Storage winrt-Windows.Storage.Streams "
                     "winrt-Windows.Globalization winrt-Windows.Foundation",
        }
    try:
        from winrt.windows.media.ocr import OcrEngine
        langs = [str(x.language_tag) for x in OcrEngine.available_recognizer_languages]
        return {"available": bool(langs), "languages": langs,
                "backend": "Windows.Media.Ocr"}
    except Exception as e:
        return {"available": False, "error": str(e)}


def _engine(lang: str | None = None):
    from winrt.windows.globalization import Language
    from winrt.windows.media.ocr import OcrEngine

    key = lang or ""
    if key in _ENGINE:
        return _ENGINE[key]
    if lang:
        eng = OcrEngine.try_create_from_language(Language(lang))
    else:
        eng = OcrEngine.try_create_from_user_profile_languages()
    if eng is None:
        raise RuntimeError(
            f"no OCR engine for language {lang!r}. Installed: "
            f"{[str(x.language_tag) for x in OcrEngine.available_recognizer_languages]}"
        )
    _ENGINE[key] = eng
    return eng


def _bitmap_from_png(data: bytes):
    """PNG bytes -> SoftwareBitmap, via an in-memory WinRT stream."""
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    async def build():
        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream.get_output_stream_at(0))
        writer.write_bytes(data)
        await writer.store_async()
        await writer.flush_async()
        stream.seek(0)
        decoder = await BitmapDecoder.create_async(stream)
        return await decoder.get_software_bitmap_async()

    return asyncio.run(build())


def _run(op):
    """Await a WinRT IAsyncOperation.

    asyncio.run() insists on a real coroutine, and pywinrt hands back an
    awaitable object instead, so wrap it in a task on a private loop.
    """
    async def _await(op):
        return await op

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_await(op))
    finally:
        loop.close()


def ocr_image(source: Any, lang: str | None = None, scale: float = 1.0,
              region: Sequence[int] | None = None) -> dict[str, Any]:
    """OCR an image file / PIL image / PNG bytes.

    Returns text lines with rectangles **in the source image's pixel space**
    (so coordinates can be fed straight back into click_image).

    ``scale`` > 1 upsamples before recognition (small UI fonts read better at
    1.5-2x); coordinates are divided back down, so callers never see it.
    """
    from PIL import Image

    t0 = time.time()
    if isinstance(source, (bytes, bytearray)):
        img = Image.open(__import__("io").BytesIO(source)).convert("RGB")
    elif isinstance(source, str):
        img = Image.open(source).convert("RGB")
    else:
        img = source.convert("RGB") if hasattr(source, "convert") else source

    if region:
        left, top, right, bottom = [int(v) for v in region]
        img = img.crop((left, top, right, bottom))
        offset = (left, top)
    else:
        offset = (0, 0)

    if scale and scale != 1.0:
        img = img.resize((max(1, int(img.width * scale)),
                          max(1, int(img.height * scale))), Image.LANCZOS)

    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    bmp = _bitmap_from_png(buf.getvalue())

    engine = _engine(lang)
    result = _run(engine.recognize_async(bmp))

    lines: list[dict[str, Any]] = []
    for line in result.lines:
        words = []
        for w in line.words:
            r = w.bounding_rect
            x = offset[0] + r.x / scale
            y = offset[1] + r.y / scale
            ww = r.width / scale
            hh = r.height / scale
            words.append({
                "text": str(w.text),
                "rect": [int(round(x)), int(round(y)),
                         int(round(x + ww)), int(round(y + hh))],
            })
        if not words:
            continue
        left = min(w["rect"][0] for w in words)
        top = min(w["rect"][1] for w in words)
        right = max(w["rect"][2] for w in words)
        bottom = max(w["rect"][3] for w in words)
        lines.append({
            "text": _join(line.words),
            "raw_text": str(line.text),
            "rect": [left, top, right, bottom],
            "center": [(left + right) // 2, (top + bottom) // 2],
            "words": words,
        })

    return {
        "lines": lines,
        "count": len(lines),
        "image_size": [img.width, img.height],
        "elapsed_ms": round((time.time() - t0) * 1000),
    }


def _join(words) -> str:
    """Rebuild a line from its words.

    Windows OCR splits Chinese into per-character "words", so a naive join
    gives "搜 索". Join without spaces when both sides are CJK; keep a space
    for latin text, where it carries meaning.
    """
    out = ""
    for w in words:
        t = str(w.text)
        if not t:
            continue
        if not out:
            out = t
            continue
        prev = out[-1]
        cur = t[0]
        if ord(prev) < 128 and ord(cur) < 128:
            out += " " + t
        else:
            out += t
    return out


def find(text: str, source: Any = None, image: str | None = None,
         exact: bool = False, index: int = 0, lang: str | None = None,
         scale: float = 1.5) -> dict[str, Any]:
    """Locate on-screen text and return its rectangle in screen pixel space.

    ``source`` is an already-taken screenshot dict (from core.screenshot) so a
    caller can screenshot once and hit several texts without re-capturing.
    """
    from . import core

    shot = source
    if shot is None:
        shot = core.screenshot(max_width=2600)
    if isinstance(shot, dict):
        path = shot["path"]
        origin = shot.get("origin", [0, 0])
        sc = shot.get("scale", 1.0)
    else:
        path, origin, sc = image or shot, [0, 0], 1.0

    res = ocr_image(path, lang=lang, scale=scale)
    needle = text.strip().lower()
    hits = []
    for ln in res["lines"]:
        hay = ln["text"].strip().lower()
        ok = (hay == needle) if exact else (needle in hay)
        if ok:
            r = ln["rect"]
            x1 = origin[0] + r[0] / sc
            y1 = origin[1] + r[1] / sc
            x2 = origin[0] + r[2] / sc
            y2 = origin[1] + r[3] / sc
            hits.append({
                "text": ln["text"],
                "rect": [int(x1), int(y1), int(x2), int(y2)],
                "center": [int((x1 + x2) // 2), int((y1 + y2) // 2)],
            })
    if not hits:
        return {"found": False, "query": text, "elapsed_ms": res["elapsed_ms"],
                "lines_seen": res["count"],
                "sample": [l["text"] for l in res["lines"][:12]]}
    if index >= len(hits):
        index = len(hits) - 1
    out = dict(hits[index])
    out.update({"found": True, "query": text, "matches": len(hits),
                "all": hits[:20], "elapsed_ms": res["elapsed_ms"]})
    return out


# ---------------------------------------------------------------------------
# Screen-level tools (screenshot -> OCR -> screen coordinates)
# ---------------------------------------------------------------------------
def _capture(window: Any = None, max_width: int = 2600,
             region: Sequence[int] | None = None) -> dict[str, Any]:
    """Screenshot the window (or screen), optionally cropped, with its mapping."""
    from . import core

    shot = core.screenshot(max_width=max_width, window=window)
    if region:
        from PIL import Image
        img = Image.open(shot["path"])
        left, top, right, bottom = [int(v) for v in region]
        img.crop((left, top, right, bottom)).save(shot["path"])
        shot["region"] = [left, top, right, bottom]
        shot["saved_size"] = [img.width, img.height]
    shot["blank"] = _is_blank(shot["path"])
    return shot


def _is_blank(path: str) -> bool:
    """True for an all-black capture: the usual sign of a locked session or a
    display that is off. Reporting it beats returning "0 lines" as if the app
    were empty."""
    try:
        from PIL import Image
        img = Image.open(path).convert("L")
        img.thumbnail((64, 64))
        lo, hi = img.getextrema()
        return hi <= 8
    except Exception:
        return False


def _auto_scale(width: int, height: int) -> float:
    """Upsampling helps small UI text, but only while the sheet stays sane.

    Windows OCR cost grows with pixel count: a 3072x1920 screen took 402ms at
    1.0x and 900ms at 1.5x. Big captures therefore run at native size; small
    ones (a crop of a toolbar) get the 1.5x that makes 10px text readable.
    """
    if max(width, height) > 2400:
        return 1.0
    if max(width, height) < 1200:
        return 2.0
    return 1.5


def ocr_map(window: Any = None, max_width: int = 2600, scale: float | None = None,
            min_chars: int = 1, limit: int = 300) -> dict[str, Any]:
    """The pixel-side equivalent of ``ui_map``: numbered text boxes on screen.

    Use this for self-drawn UIs (WeChat, Qt, canvases, games) where no
    accessibility tree exists. Every line gets a number, a rectangle in *screen*
    pixels and a centre that can be clicked directly.
    """
    t0 = time.time()
    shot = _capture(window, max_width)
    if scale is None:
        scale = _auto_scale(*shot["saved_size"])
    res = ocr_image(shot["path"], scale=scale)
    ox, oy = shot.get("origin", [0, 0])
    sc = shot.get("scale", 1.0)
    items = []
    for ln in res["lines"]:
        txt = ln["text"].strip()
        if len(txt) < min_chars:
            continue
        r = ln["rect"]
        items.append({
            "text": txt,
            "rect": [int(ox + r[0] / sc), int(oy + r[1] / sc),
                     int(ox + r[2] / sc), int(oy + r[3] / sc)],
            "center": [int(ox + (r[0] + r[2]) / 2 / sc),
                       int(oy + (r[1] + r[3]) / 2 / sc)],
        })
    items = items[:limit]
    for i, it in enumerate(items):
        it["idx"] = i
    lines = []
    for it in items:
        r = it["rect"]
        lines.append(f"{it['idx']:>3} \"{it['text'][:56]}\" "
                     f"@{r[0]},{r[1]} {r[2] - r[0]}x{r[3] - r[1]}")
    out_warn = None
    if shot.get("blank"):
        out_warn = ("capture is all black — the session is locked or the display "
                    "is off, so pixels carry no information")
    return {"backend": "ocr", "count": len(items), "scale": scale, "warning": out_warn,
            "blank_capture": bool(shot.get("blank")),
            "elapsed_ms": round((time.time() - t0) * 1000),
            "ocr_ms": res["elapsed_ms"], "shot": shot["path"],
            "map": "\n".join(lines), "items": items}


def ocr_read(window: Any = None, max_width: int = 2600,
             scale: float | None = None, max_chars: int = 4000) -> dict[str, Any]:
    """Plain text of the window (or screen), top-to-bottom."""
    t0 = time.time()
    shot = _capture(window, max_width)
    if scale is None:
        scale = _auto_scale(*shot["saved_size"])
    res = ocr_image(shot["path"], scale=scale)
    lines = [ln["text"].strip() for ln in res["lines"] if ln["text"].strip()]
    text = "\n".join(lines)
    return {"backend": "ocr", "lines": len(lines),
            "elapsed_ms": round((time.time() - t0) * 1000),
            "text": text[:max_chars], "shot": shot["path"],
            "blank_capture": bool(shot.get("blank")),
            "warning": ("capture is all black — session locked or display off"
                        if shot.get("blank") else None)}


def ocr_click(window: Any = None, text: str | None = None, idx: int | None = None,
              index: int = 0, exact: bool = False, scale: float | None = None,
              double: bool = False, snapshot: dict[str, Any] | None = None,
              allow_mouse: bool = True, dry_run: bool = False) -> dict[str, Any]:
    """Find text on screen and click its centre.

    ``idx`` reuses the numbering from a previous ``ocr_map`` (so one capture can
    drive several clicks); ``text`` searches a fresh capture.
    """
    from . import core

    t0 = time.time()
    target = None
    if idx is not None:
        snap = snapshot or _LAST_MAP.get("last")
        if not snap:
            return {"ok": False, "error": "no ocr_map to reuse — call ocr_map first"}
        for it in snap.get("items", []):
            if it["idx"] == idx:
                target = it
                break
        if target is None:
            return {"ok": False, "error": f"idx {idx} not in last ocr_map"}
    else:
        if not text:
            return {"ok": False, "error": "pass text or idx"}
        hit = ocr_find(text, window=window, exact=exact, index=index, scale=scale)
        if not hit.get("found"):
            return {"ok": False, "error": "text not found on screen",
                    "query": text, "sample": hit.get("sample"),
                    "elapsed_ms": round((time.time() - t0) * 1000)}
        target = hit

    cx, cy = target["center"]
    out = {"ok": True, "text": target.get("text"), "at": [cx, cy],
           "elapsed_ms": round((time.time() - t0) * 1000)}
    if dry_run or not allow_mouse:
        out["clicked"] = False
        return out
    core.click(cx, cy)
    if double:
        time.sleep(0.05)
        core.click(cx, cy)
    out["clicked"] = True
    return out


_LAST_MAP: dict[Any, Any] = {}


def remember_map(snap: dict[str, Any]) -> None:
    """Keep the latest ocr_map so ocr_click(idx=..) can reuse it."""
    _LAST_MAP["last"] = snap


OCR_DEFS = [
    {"name": "ocr_map",
     "description": "Pixel-side 'what is on screen': OCR the window (or whole screen) and return a numbered list of text boxes with screen coordinates. Use for apps with no accessibility tree (WeChat, Qt, canvases). ~0.3-0.5s, fully local.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string", "description": "Optional HWND/title; omit for the whole screen."},
         "scale": {"type": "number", "description": "Upscale factor before recognition (default 1.5; raise for tiny fonts)."},
         "max_width": {"type": "integer", "description": "Screenshot width cap (default 2600)."},
         "limit": {"type": "integer"}}}},
    {"name": "ocr_read",
     "description": "OCR the window (or screen) and return plain text, top to bottom. No vision model, no network.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "scale": {"type": "number"},
         "max_chars": {"type": "integer"}}}},
    {"name": "ocr_find",
     "description": "Locate text on screen by substring; returns its screen rectangle and centre (no clicking).",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "text": {"type": "string"},
         "index": {"type": "integer"}, "exact": {"type": "boolean"},
         "scale": {"type": "number"}}, "required": ["text"]}},
    {"name": "ocr_click",
     "description": "Click a piece of text found by OCR — by idx from the last ocr_map, or by text substring. The answer for self-drawn UIs where controls do not exist.",
     "inputSchema": {"type": "object", "properties": {
         "window": {"type": "string"}, "text": {"type": "string"},
         "idx": {"type": "integer"}, "index": {"type": "integer"},
         "exact": {"type": "boolean"}, "double": {"type": "boolean"},
         "dry_run": {"type": "boolean", "description": "Resolve the target, do not click."}}}},
]


def ocr_find(text: str, window: Any = None, index: int = 0, exact: bool = False,
             scale: float | None = None, max_width: int = 2600) -> dict[str, Any]:
    """Search the window (or screen) for text; return screen coords, no click."""
    t0 = time.time()
    shot = _capture(window, max_width)
    if scale is None:
        scale = _auto_scale(*shot["saved_size"])
    hit = find(text, source=shot, exact=exact, index=index, scale=scale)
    hit["elapsed_ms"] = round((time.time() - t0) * 1000)
    hit["shot"] = shot["path"]
    return hit


def _ocr_map_tool(window=None, **kw):
    snap = ocr_map(window, **kw)
    remember_map(snap)
    return snap


OCR_DISPATCH = {
    "ocr_map": _ocr_map_tool,
    "ocr_read": ocr_read,
    "ocr_find": ocr_find,
    "ocr_click": ocr_click,
}


def call_ocr(name: str, args: dict[str, Any]) -> dict[str, Any]:
    fn = OCR_DISPATCH.get(name)
    if fn is None:
        raise ValueError(f"Unknown ocr tool: {name}")
    return fn(**(args or {}))

