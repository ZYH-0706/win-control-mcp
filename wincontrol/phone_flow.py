"""Whole-job phone flows: one command, one process, no round trips.

Measured on a Xiaomi 15 / Android 16, before and after:

    adb call overhead              314 ms      (~300 ms, unavoidable)
    uiautomator dump            2500-5700 ms    -> never used here
    screencap (exec-out)         760-1200 ms    -> one per state change
    local OCR (Windows)            200-800 ms
    open_app via monkey             7000 ms     ->  778 ms (am start / already front)
    quiet notifications             1628 ms     -> 1012 ms (one round trip)
    serial() re-resolve               300 ms    -> cached 15 s

The original slowness was structural, not bad luck: every "look at the screen"
went through the slowest possible path, each step was its own process and its
own model turn, and a failed step was retried by hand. This module does the
whole job in one process: OCR instead of dump, **one capture answers every
question**, verify after each state change, bounded retry per step.
"""

from __future__ import annotations

import re
import time
from typing import Any

from . import ocr as ocr_mod
from .phone import (
    PhoneError, _ensure_keyboard_alive, _inject, _quiet_notifications, _q,
    _current_ime, _set_ime, _has_keyboard, _ADBKEY_BOARD, _sh, key, open_app,
    screenshot, serial, tap_color,
)

WECHAT = "com.tencent.mm"
_TAB = ("通讯录", "发现")          # only the conversation list shows these
# A chat page always has a composer. Its placeholder disappears as soon as
# there is text, leaving just the green "发送" button -- both forms count.
_BAR = ("按住", "转文字", "发送消息", "语音", "发送")
_PLACEHOLDER = ("按住", "转文字")

_SHAPE: list[tuple[int, int]] = []


# ---------------------------------------------------------------------------
# one capture -> every answer
# ---------------------------------------------------------------------------

def _shape(s: str) -> tuple[int, int]:
    if not _SHAPE:
        shot = screenshot(ser=s, save=False)
        _SHAPE.append((shot["width"], shot["height"]))
    return _SHAPE[0]


def _norm(t: str) -> str:
    """Compare labels the way OCR sees them: no spaces, no punctuation noise."""
    return re.sub(r"[\s，。、：:,.!！?？'\"()\[\]（）「」]+", "", t).lower()


def _scan(s: str) -> dict[str, Any]:
    """The only place that looks at the screen. One shot, one OCR, all answers."""
    shot = screenshot(ser=s, save=False)
    if shot.get("blank"):
        raise PhoneError("屏幕是黑的（锁屏或息屏）。先在手机上亮屏解锁。")
    w, h = shot["width"], shot["height"]
    if not _SHAPE:
        _SHAPE.append((w, h))
    lines: list[dict[str, Any]] = []
    for l in ocr_mod.ocr_image(shot["png"]).get("lines") or []:
        t = (l.get("text") or "").strip()
        if not t:
            continue
        rect = l.get("rect") or [0, 0, 0, 0]
        cx, cy = l.get("center") or [(rect[0] + rect[2]) // 2,
                                     (rect[1] + rect[3]) // 2]
        lines.append({"text": t, "x": int(cx), "y": int(cy),
                      "rect": [int(v) for v in rect]})

    joined = _norm("".join(l["text"] for l in lines))
    if all(k in joined for k in _TAB):
        state = "list"
    elif any(k in joined for k in _BAR):
        state = "chat"
    else:
        state = "other"
    return {"state": state, "lines": lines, "w": w, "h": h, "png": shot["png"]}


def _match(lines: list[dict], needle: str) -> dict | None:
    want = _norm(needle)
    if not want:
        return None
    exact = [l for l in lines if _norm(l["text"]) == want]
    if exact:
        return exact[0]
    part = [l for l in lines
            if want in _norm(l["text"]) or _norm(l["text"]) in want]
    if part:
        return max(part, key=lambda l: len(l["text"]))
    return None


def _top(scan: dict, frac: float = 0.12) -> list[dict]:
    return [l for l in scan["lines"] if l["y"] < scan["h"] * frac]


def _input_box(scan: dict) -> dict[str, Any]:
    """Where to tap to focus the composer, read off the same capture.

    Never returns the send button: tapping that would fire the message off
    before it has been written.
    """
    w, h = scan["w"], scan["h"]
    bottom = [l for l in scan["lines"] if l["y"] > h * 0.85]
    for l in bottom:                                  # placeholder = empty box
        if any(k in l["text"] for k in _PLACEHOLDER):
            return {**l, "empty": True}
    wide = [l for l in bottom
            if l["x"] < w * 0.75 and "发送" not in l["text"]]
    if wide:
        return {**max(wide, key=lambda l: len(l["text"])), "empty": False}
    # known geometry: the composer centre on a 1200x2670 screen
    return {"x": w // 2, "y": int(h * 0.949), "text": "", "empty": False}


def _tap(s: str, x: int, y: int) -> None:
    """WeChat ignores instantaneous taps; a 90 ms press registers as a touch."""
    _inject(f"input swipe {int(x)} {int(y)} {int(x)} {int(y)} 90", s)


# ---------------------------------------------------------------------------
# the flow
# ---------------------------------------------------------------------------

def say(to: str, text: str, ser: str | None = None, send: bool = True,
        verify: bool = True) -> dict[str, Any]:
    """Open a chat, type ``text``, optionally send it, and prove each step."""
    t_all = time.time()
    s = serial(ser)
    steps: list[str] = []
    detail: dict[str, Any] = {}

    def mark(name: str, t0: float, ok: bool = True) -> None:
        steps.append(f"{name} {int((time.time() - t0) * 1000)}ms"
                     + ("" if ok else "（重试过）"))

    # 0 -- interference off: a heads-up banner steals focus mid-typing, and it
    #      once covered the title bar so a tap landed on Settings instead
    t = time.time()
    _ensure_keyboard_alive(s)
    _quiet_notifications(s)
    mark("清通知/保活输入法", t)

    # 1 -- already where we need to be? Then do not tour the whole app again.
    t = time.time()
    scan = _scan(s)
    if scan["state"] == "chat" and _match(_top(scan), to):
        mark("已在目标聊天页（跳过导航）", t)
    else:
        mark("当前不在这里，开始导航", t, False)
        open_app(WECHAT, s)
        t = time.time()
        for i in range(4):
            time.sleep(0.6)
            scan = _scan(s)
            if scan["state"] == "list":
                break
            key("BACK", s)
            time.sleep(0.5)
        if scan["state"] != "list":
            raise PhoneError("进不到微信会话列表（微信没在前台，或停在朋友圈/我 页面）。")
        mark("回到会话列表", t)

        t = time.time()
        hit = _match([l for l in scan["lines"] if l["y"] > scan["h"] * 0.08], to)
        if hit is None:
            t2 = time.time()
            _tap(s, int(scan["w"] * 0.83), int(scan["h"] * 0.081))     # 放大镜
            time.sleep(1.1)
            sc = _scan(s)
            if not any("搜索" in l["text"] for l in sc["lines"]):
                raise PhoneError("点搜索图标没打开搜索页（多半被通知横幅挡住）。"
                                 "把通知栏划掉再重跑。")
            _tap(s, sc["w"] // 2, int(sc["h"] * 0.09))
            time.sleep(0.7)
            _inject(f"input text {_q(to.replace(' ', '%s'))}", s)
            time.sleep(1.4)
            sc = _scan(s)
            hit = _match([l for l in sc["lines"] if l["y"] > sc["h"] * 0.15], to)
            if hit is None:
                raise PhoneError(f"搜索「{to}」没有结果。检查名字有没有打错。")
            mark("搜索定位联系人", t2)

        _tap(s, hit["x"], hit["y"])
        time.sleep(1.4)
        scan = _scan(s)
        if scan["state"] != "chat":
            _tap(s, hit["x"], hit["y"] + 40)   # a list row is taller than its text
            time.sleep(1.3)
            scan = _scan(s)
        if scan["state"] != "chat":
            raise PhoneError(f"点「{to}」之后没进聊天页（底部没有输入栏）。")
        mark("进入聊天页", t)

    box = _input_box(scan)
    detail["input_box"] = [box["x"], box["y"]]

    # 2 -- type, then read the composer back
    t = time.time()
    ascii_only = all(ord(c) < 128 for c in text)
    detail["ascii"] = ascii_only
    prev_ime = _current_ime(s)
    typed = False
    after: dict[str, Any] | None = None

    if ascii_only:
        for attempt in range(1, 4):
            _tap(s, box["x"], box["y"])
            time.sleep(0.55)
            _inject(f"input text {_q(text.replace(' ', '%s'))}", s)
            time.sleep(0.8)
            after = _scan(s)
            if not verify or _landed(after, text):
                typed = True
                detail["attempts"] = attempt
                break
    else:
        if not _has_keyboard(s):
            raise PhoneError("要发中文但没装 ADBKeyboard：先跑 wincontrol phone keyboard")
        if _set_ime(s, _ADBKEY_BOARD):
            time.sleep(0.3)
        for attempt in range(1, 4):
            # Focus AFTER the IME swap: swapping tears down the InputConnection,
            # so a field focused earlier has no receiver and the broadcast
            # evaporates while `am broadcast` still reports success.
            _tap(s, box["x"], box["y"])
            time.sleep(0.8)
            if not box.get("empty") or attempt > 1:
                _sh("am broadcast -a ADB_CLEAR_TEXT", s, check=False)
                time.sleep(0.3)
            _sh(f"am broadcast -a ADB_INPUT_TEXT --es msg {_q(text)}", s,
                check=False)
            time.sleep(1.0)
            after = _scan(s)
            if not verify or _landed(after, text):
                typed = True
                detail["attempts"] = attempt
                break
    if verify and not typed:
        if prev_ime and not ascii_only:
            _set_ime(s, prev_ime)
        raise PhoneError("三遍都没把文字写进输入框（输入法被杀 / 页面刚跳转 / 屏幕被按着）。")
    mark("写入文字", t)

    if not send:
        if prev_ime and not ascii_only:
            _set_ime(s, prev_ime)
        return {"ok": True, "sent": False, "to": to, "chars": len(text),
                "steps": steps, "total_ms": int((time.time() - t_all) * 1000),
                **detail}

    # 3 -- send: white on green, so OCR can never find it
    t = time.time()
    w, h = _shape(s)
    try:
        pos = tap_color("green", ser=s, png=(after or scan)["png"],
                        region=[int(w * 0.6), int(h * 0.78), w, h])
        detail["send_at"] = [pos["x"], pos["y"]]
    except PhoneError:
        _inject("input keyevent KEYCODE_ENTER", s)
        detail["send_at"] = "ENTER"
    time.sleep(1.3)
    mark("按发送", t)

    # 4 -- prove it left the composer
    t = time.time()
    ok = True
    if verify:
        final = _scan(s)
        probe = _norm(text[:8])
        still_there = any(probe in _norm(l["text"]) for l in final["lines"]
                          if l["y"] > final["h"] * 0.85)
        ok = not still_there
        mark("回读确认已发出", t, ok)

    if prev_ime and not ascii_only:
        _set_ime(s, prev_ime)
        detail["ime_restored"] = prev_ime

    return {"ok": ok, "sent": ok, "to": to, "chars": len(text),
            "steps": steps, "total_ms": int((time.time() - t_all) * 1000),
            **detail}


def _landed(scan: dict, text: str) -> bool:
    """Read the composer back — the only honest proof that typing worked."""
    band = "".join(_norm(l["text"]) for l in scan["lines"]
                   if l["y"] > scan["h"] * 0.80)
    probe = _norm(text[:6])
    return bool(probe) and probe in band
