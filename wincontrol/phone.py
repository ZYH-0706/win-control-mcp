"""Android phone control over adb — the same idea as the Windows side, different OS.

Design choices, all of them paid for:

  * **No app to install.** ``screencap`` / ``uiautomator dump`` / ``input`` are
    on every Android since 4.1. Anything heavier (uiautomator2, Appium,
    Airtest/maestro) buys convenience but needs a service binary or APK pushed
    to the device and dies quietly on heavily skinned ROMs.
  * **UI tree is the source of truth, pixels are the fallback.** ``uiautomator
    dump`` gives real text + bounds, so a tap can target a control instead of a
    guessed pixel. Screenshot + local OCR covers the screens where the dump
    returns "null root node" (video players, some lock screens).
  * **Coordinates go stale.** Showing or hiding the soft keyboard reflows the
    whole window, so every dump is timestamped and a tap on a cached index
    older than a few seconds warns loudly.
  * **Chinese cannot be typed with ``input text``.** Android's ``input`` only
    speaks ASCII. ADBKeyboard (github.com/senzhk/ADBKeyBoard) injects UTF-8 via
    broadcast; we switch the IME to it for the injection and switch it back, so
    the user's Sogou/iFlytek keyboard still works afterwards.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

from .core import data_dir

# ---------------------------------------------------------------------------
# adb plumbing
# ---------------------------------------------------------------------------
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_ADB_CACHE: str | None = None
_FALLBACK_ADB = [
    r"C:\Users\%s\AppData\Local\Microsoft\WinGet\Packages"
    r"\Google.PlatformTools_Microsoft.Winget.Source_8wekyb3d8bbwe\platform-tools\adb.exe"
    % os.environ.get("USERNAME", ""),
    r"C:\platform-tools\adb.exe",
    "/usr/local/bin/adb",
]
_ADBKEY_BOARD = "com.android.adbkeyboard/.AdbIME"
_ADBKEY_PKG = "com.android.adbkeyboard"
_ADBKEY_URLS = [
    # raw.githubusercontent.com is unreachable from a lot of CN networks; the
    # jsDelivr mirror serves the same bytes from the same repo.
    "https://cdn.jsdelivr.net/gh/senzhk/ADBKeyBoard@master/ADBKeyboard.apk",
    "https://ghproxy.net/https://raw.githubusercontent.com/senzhk/ADBKeyBoard/master/ADBKeyboard.apk",
    "https://github.com/senzhk/ADBKeyBoard/raw/master/ADBKeyboard.apk",
]

# last UI dump per serial, so phone_tap(idx=..) works without a second dump
_LAST: dict[str, dict[str, Any]] = {}


class PhoneError(RuntimeError):
    """Anything the caller should read instead of a traceback."""


def adb_path() -> str:
    global _ADB_CACHE
    if _ADB_CACHE:
        return _ADB_CACHE
    env = os.environ.get("ADB") or os.environ.get("ANDROID_ADB")
    if env and os.path.exists(env):
        _ADB_CACHE = env
        return env
    found = shutil.which("adb")
    if found:
        _ADB_CACHE = found
        return found
    for cand in _FALLBACK_ADB:
        if os.path.exists(cand):
            _ADB_CACHE = cand
            return cand
    raise PhoneError(
        "找不到 adb。装一个 Android Platform Tools 就行：winget install Google.PlatformTools，"
        "或者把 adb.exe 路径写进环境变量 ADB。")


def _run(args: list[str], timeout: float = 25.0, binary: bool = False) -> bytes:
    cmd = [adb_path()] + args
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=_CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired as e:
        raise PhoneError(f"adb 超时（{timeout}s）：{' '.join(args[:4])}") from e
    if p.returncode != 0:
        msg = (p.stderr or p.stdout).decode("utf-8", "replace").strip()
        raise PhoneError(f"adb 失败（exit {p.returncode}）：{msg[:400]}")
    return p.stdout if binary else p.stdout


def _text(args: list[str], timeout: float = 25.0) -> str:
    return _run(args, timeout=timeout).decode("utf-8", "replace")


def devices() -> list[dict[str, str]]:
    """Every attached device, including wireless ones."""
    out = _text(["devices", "-l"])
    rows = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line or line.startswith("*"):
            continue
        parts = line.split()
        serial, state = parts[0], parts[1] if len(parts) > 1 else "unknown"
        extra = " ".join(parts[2:])
        model = ""
        m = re.search(r"model:(\S+)", extra)
        if m:
            model = m.group(1).replace("_", " ")
        rows.append({"serial": serial, "state": state, "model": model})
    return rows


def _is_mdns_alias(ser: str) -> bool:
    """adb lists the same phone twice: `ip:port` and the mDNS service name.

    Both are usable, but they are one device — counting them as two makes the
    "give me a serial" check fire when there is nothing ambiguous at all.
    """
    return ser.endswith("._adb-tls-connect._tcp") or ".tcp" in ser


def _state_file() -> str:
    return os.path.join(data_dir(), "phone.json")


def _remember(ser: str) -> None:
    """Keep the last working address so a dead adb server can be revived."""
    if not ser or ":" not in ser:
        return
    try:
        with open(_state_file(), "w", encoding="utf-8") as f:
            import json as _json
            _json.dump({"last": ser, "when": time.strftime("%Y-%m-%d %H:%M:%S")}, f)
    except Exception:
        pass


def _recall() -> str:
    try:
        import json as _json
        with open(_state_file(), encoding="utf-8") as f:
            return _json.load(f).get("last") or ""
    except Exception:
        return ""


def _reconnect() -> list[str]:
    """Bring a dead adb server back and re-attach the phone.

    The service on 127.0.0.1:5037 can be reclaimed by the OS (or killed by a
    parent process) at any moment, and when it dies the wireless transport dies
    with it. Pairing survives in ~/.android/adbkey, so a plain `connect` is
    enough — we just have to remember *where*.
    """
    tried: list[str] = []
    cands = [os.environ.get("WINCONTROL_PHONE") or "", _recall()]
    try:
        out = _text(["mdns", "services"], timeout=8)
        for line in out.splitlines():
            if "_adb-tls-connect" in line:
                cands.append(line.split()[-1])
    except PhoneError:
        pass
    for a in cands:
        if a and ":" in a and a not in tried:
            tried.append(a)
            try:
                _text(["connect", a], timeout=15)
            except PhoneError:
                pass
    return tried


def _wait_online(timeout: float = 5.0) -> list[dict[str, str]]:
    """Poll until something reports state=device (connect is not instant)."""
    deadline = time.time() + timeout
    rows = devices()
    while time.time() < deadline:
        if any(r["state"] == "device" for r in rows):
            return rows
        time.sleep(0.4)
        rows = devices()
    return rows


def serial(use: str | None = None) -> str:
    """Pick the device to talk to: explicit > env > the only online one."""
    want = use or os.environ.get("WINCONTROL_PHONE")
    rows = devices()
    online = [r for r in rows if r["state"] == "device"]
    # collapse mDNS aliases: IP:port is stable and survives an adb restart
    ip_form = [r for r in online if not _is_mdns_alias(r["serial"])]
    if ip_form:
        online = ip_form
    if not online:
        _reconnect()
        rows = _wait_online()
        online = [r for r in rows if r["state"] == "device"]
        ip_form = [r for r in online if not _is_mdns_alias(r["serial"])]
        if ip_form:
            online = ip_form
    if want:
        for r in rows:
            if r["serial"] == want and r["state"] == "device":
                _remember(want)
                return want
        raise PhoneError(f"设备 {want} 不在线。当前：{[r['serial'] + '(' + r['state'] + ')' for r in rows] or '一个都没有'}")
    if not online:
        offline = [r for r in rows if r["state"] != "device"]
        hint = "（有设备但状态是 " + ",".join(r["state"] for r in offline) + "，手机上可能没点『允许调试』）" if offline else ""
        raise PhoneError("没有在线的安卓设备。" + hint +
                         " 用数据线插上并开 USB 调试，或者用 phone connect 连无线调试。")
    if len(online) > 1:
        raise PhoneError("连着多台设备：" + ", ".join(r["serial"] for r in online) +
                         "，请用 serial= 指定一台。")
    _remember(online[0]["serial"])
    return online[0]["serial"]


def _sh(cmd: str, ser: str | None = None, timeout: float = 25.0) -> str:
    """Run a shell string *on the device* (adb joins argv, so send one string)."""
    s = ser or serial()
    try:
        return _text(["-s", s, "shell", cmd], timeout=timeout)
    except PhoneError as e:
        msg = str(e).lower()
        if "not found" in msg or "offline" in msg or "no devices" in msg:
            # the transport dropped mid-flight: rebuild it and retry once
            _reconnect()
            s = serial(s)
            return _text(["-s", s, "shell", cmd], timeout=timeout)
        raise


def _q(s: str) -> str:
    """POSIX single-quote for the device shell."""
    return "'" + s.replace("'", "'\\''") + "'"


# ---------------------------------------------------------------------------
# connection
# ---------------------------------------------------------------------------
def connect(address: str | None = None, pair: str | None = None,
            code: str | None = None) -> dict[str, Any]:
    """Wireless debugging: `pair host:port code` once, then `connect host:port`."""
    out: dict[str, Any] = {}
    if pair:
        if not code:
            raise PhoneError("配对需要 6 位配对码：connect(pair='IP:端口', code='123456')")
        out["pair"] = _text(["pair", pair, code], timeout=40).strip()
    if address:
        res = _text(["connect", address], timeout=20).strip()
        out["connect"] = res
        if "connected" not in res.lower():
            raise PhoneError(f"连接失败：{res}。确认手机和电脑在同一 WiFi，且无线调试里显示的端口没变。")
    out["devices"] = devices()
    return out


def status(ser: str | None = None) -> dict[str, Any]:
    s = serial(ser)
    props = {}
    for key, cmd in (("model", "ro.product.model"), ("brand", "ro.product.brand"),
                     ("android", "ro.build.version.release"),
                     ("sdk", "ro.build.version.sdk")):
        try:
            props[key] = _sh(f"getprop {cmd}", s).strip()
        except PhoneError:
            props[key] = ""
    size = _sh("wm size", s).strip()
    dense = _sh("wm density", s).strip()
    m = re.findall(r"(\d+)x(\d+)", size)
    width, height = (int(m[-1][0]), int(m[-1][1])) if m else (0, 0)
    focus = ""
    try:
        d = _sh("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'", s)
        mm = re.search(r"([\w.]+/[\w.$]+)", d)
        focus = mm.group(1) if mm else d.strip()[:120]
    except PhoneError:
        pass
    awake = "?"
    try:
        p = _sh("dumpsys power | grep -E 'mWakefulness='", s)
        awake = "Awake" in p
    except PhoneError:
        pass
    return {
        "serial": s, "model": props.get("model"), "brand": props.get("brand"),
        "android": props.get("android"), "sdk": props.get("sdk"),
        "screen": {"width": width, "height": height},
        "density": dense, "focus": focus, "awake": awake,
        "adb": adb_path(), "keyboard": _current_ime(s),
        "adbkeyboard": _has_keyboard(s),
        "devices": devices(),
    }


def wake(ser: str | None = None) -> dict[str, Any]:
    """Turn the screen on and try to get past the keyguard.

    A sleeping phone makes `uiautomator dump` fail 100% of the time with
    "null root node", which looks exactly like "this app can't be read".
    """
    s = serial(ser)
    _sh("input keyevent KEYCODE_WAKEUP", s)
    time.sleep(0.35)
    _sh("wm dismiss-keyguard", s)
    time.sleep(0.35)
    return {"ok": True, "serial": s}


# ---------------------------------------------------------------------------
# screenshot
# ---------------------------------------------------------------------------
def screenshot(path: str | None = None, ser: str | None = None,
               save: bool = True) -> dict[str, Any]:
    """Native-resolution PNG straight out of the framebuffer.

    Deliberately *not* downscaled: every tap coordinate is derived from these
    pixels, so a 1400px thumbnail would put taps on the wrong row.
    """
    s = serial(ser)
    t0 = time.time()
    png = _run(["-s", s, "exec-out", "screencap", "-p"], binary=True, timeout=30)
    if not png.startswith(b"\x89PNG"):
        # a few ROMs prefix the stream; find the real header
        i = png.find(b"\x89PNG")
        if i < 0:
            raise PhoneError("截图失败：手机返回的不是 PNG（可能息屏了）")
        png = png[i:]
    from io import BytesIO
    from PIL import Image
    img = Image.open(BytesIO(png))
    w, h = img.size
    out: dict[str, Any] = {"width": w, "height": h, "bytes": len(png),
                           "elapsed_ms": int((time.time() - t0) * 1000)}
    if save:
        if not path:
            d = os.path.join(data_dir(), "shots")
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, time.strftime("phone_%Y%m%d_%H%M%S.png"))
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        with open(path, "wb") as f:
            f.write(png)
        out["image"] = os.path.abspath(path)
        out["note"] = "坐标就是这张图的像素坐标，直接喂给 phone_tap"
    else:
        out["png"] = png
    return out


# ---------------------------------------------------------------------------
# UI tree
# ---------------------------------------------------------------------------
_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def _w(s: str) -> int:
    """Display width (CJK counts as 2) — keeps the map columns aligned."""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def _pad(s: str, n: int) -> str:
    return s + " " * max(0, n - _w(s))


def _dump_xml(ser: str | None = None, max_tries: int = 3) -> str:
    s = serial(ser)
    remote = "/data/local/tmp/wc_ui.xml"
    _sh(f"rm -f {remote}", s)
    last = ""
    for attempt in range(max_tries):
        try:
            _sh(f"uiautomator dump {remote}", s, timeout=45)
            xml = _sh(f"cat {remote}", s, timeout=45)
        except PhoneError as e:
            xml, last = "", str(e)
        if xml.lstrip().startswith("<?xml") or "<hierarchy" in xml:
            return xml
        last = last or xml.strip()[:200]
        # The classic failure is a sleeping/dimming screen or an animating page.
        wake(s)
        time.sleep(0.6 + 0.4 * attempt)
    raise PhoneError(
        "读不到界面树（null root node）。这不是代码问题，是这台手机这个界面不开放无障碍节点。"
        f" 已重试 {max_tries} 次：{last}\n"
        " 处理办法：① phone_key('back') 退回上一屏再读；② 锁屏/息屏先 phone_status 看 awake；"
        "③ 这个界面就改用 phone_shot + phone_ocr（像素兜底）。")


def ui(ser: str | None = None, clickable_only: bool = False,
       named_only: bool = True, limit: int = 400,
       compressed: bool = False, save_raw: bool = False,
       xml: str | None = None) -> dict[str, Any]:
    """Read the accessibility tree and return a numbered tap map.

    ``xml=`` skips adb entirely — used by the offline self-test.
    """
    s = serial(ser) if xml is None else (ser or "offline")
    t0 = time.time()
    if xml is None:
        xml = _dump_xml(s)
    items, snap_map = _parse(xml, clickable_only, named_only, limit)
    snap = {
        "serial": s, "count": len(items), "elapsed_ms": int((time.time() - t0) * 1000),
        "map": snap_map, "items": items,
        "note": "C=可点 E=可输入 S=可滚动；动作：phone_tap(idx=..)。"
                "键盘弹出后坐标会变，重新 phone_ui 再点。",
    }
    if save_raw:
        snap["xml"] = xml[:200000]
    _LAST[s] = {"items": items, "ts": time.time()}
    return snap


def _parse(xml: str, clickable_only: bool = False, named_only: bool = True,
           limit: int = 400) -> tuple[list[dict[str, Any]], str]:
    """Turn a uiautomator dump into flat, tappable rows."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        raise PhoneError(f"界面树 XML 解析失败：{e}")

    items: list[dict[str, Any]] = []
    stack: list[tuple[ET.Element, int]] = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        for k in reversed(list(node)):
            stack.append((k, depth + 1))
        if node.tag != "node":
            continue
        a = node.attrib
        text = (a.get("text") or "").strip()
        desc = (a.get("content-desc") or "").strip()
        rid = a.get("resource-id") or ""
        cls = (a.get("class") or "").split(".")[-1]
        clickable = a.get("clickable") == "true"
        if named_only and not (text or desc or rid):
            continue
        if clickable_only and not clickable:
            continue
        m = _BOUNDS.search(a.get("bounds") or "")
        if not m:
            continue
        x1, y1, x2, y2 = (int(v) for v in m.groups())
        if x2 <= x1 or y2 <= y1:
            continue
        items.append({
            "idx": 0,  # filled after filtering
            "text": text, "desc": desc, "id": rid.rsplit("/", 1)[-1],
            "class": cls, "pkg": a.get("package") or "",
            "bounds": [x1, y1, x2, y2],
            "x": (x1 + x2) // 2, "y": (y1 + y2) // 2,
            "clickable": clickable,
            "long_clickable": a.get("long-clickable") == "true",
            "scrollable": a.get("scrollable") == "true",
            "editable": "EditText" in cls,
            "checked": a.get("checked") == "true",
            "focused": a.get("focused") == "true",
            "enabled": a.get("enabled") == "true",
            "depth": depth,
        })
        if len(items) >= limit:
            break
    for i, it in enumerate(items, 1):
        it["idx"] = i

    lines = []
    for it in items:
        label = it["text"] or it["desc"]
        if not label and it["id"]:
            label = "#" + it["id"]
        flags = "".join([
            "C" if it["clickable"] else "-",
            "E" if it["editable"] else "-",
            "S" if it["scrollable"] else "-",
        ])
        idpart = f" id={it['id']}" if it["id"] else ""
        lines.append(f"[{it['idx']:>3}] {flags} {_pad(it['class'], 16)} "
                     f"{_pad(chr(34) + label[:28] + chr(34), 32)} "
                     f"@({it['x']},{it['y']}){idpart}")
    return items, "\n".join(lines)


def find(text: str | None = None, ser: str | None = None, rid: str | None = None,
         cls: str | None = None, index: int = 0, exact: bool = False,
         clickable_only: bool = False) -> list[dict[str, Any]]:
    """Locate controls by visible text / content-desc / resource-id / class."""
    snap = ui(ser, named_only=True, clickable_only=clickable_only, limit=2000)
    needle = (text or "").lower()
    hits = []
    for it in snap["items"]:
        if text is not None:
            hay = (it["text"] + " " + it["desc"]).lower()
            if not (hay == needle if exact else needle in hay):
                continue
        if rid and rid.lower() not in it["id"].lower():
            continue
        if cls and cls.lower() not in it["class"].lower():
            continue
        hits.append(it)
    return hits


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------
_INJECT_HINT = (
    "手机拒绝了模拟触摸（INJECT_EVENTS 权限被拦）。这不是代码问题：\n"
    "  HyperOS / MIUI 需要额外打开 开发者选项 → 『USB 调试（安全设置）』，\n"
    "  该开关通常要求登录小米账号（部分机型还要插卡联网）才能打开。\n"
    "  打开后重试即可；只开『USB 调试』是不够的。"
)


def _inject(cmd: str, ser: str | None = None) -> str:
    """Run an `input ...` command, translating the MIUI security block."""
    try:
        return _sh(cmd, ser)
    except PhoneError as e:
        msg = str(e)
        if "INJECT_EVENTS" in msg or "SecurityException" in msg:
            raise PhoneError(_INJECT_HINT) from e
        raise


def tap(x: int | None = None, y: int | None = None, idx: int | None = None,
        text: str | None = None, ser: str | None = None,
        exact: bool = False) -> dict[str, Any]:
    """Tap by pixels, by index from the last phone_ui, or by visible text."""
    s = serial(ser)
    target: dict[str, Any] = {}
    if text is not None:
        hits = find(text, ser=s, exact=exact)
        if not hits:
            raise PhoneError(f"界面上找不到文字「{text}」。先 phone_ui 看一眼有哪些可点项。")
        target = hits[0]
        x, y = target["x"], target["y"]
    elif idx is not None:
        cached = _LAST.get(s)
        if not cached:
            raise PhoneError("还没有读过界面（phone_ui），idx 没有依据。")
        age = time.time() - cached["ts"]
        pool = {it["idx"]: it for it in cached["items"]}
        if idx not in pool:
            raise PhoneError(f"idx={idx} 超出范围（上次读到 {len(pool)} 项）。重新 phone_ui。")
        target = pool[idx]
        x, y = target["x"], target["y"]
        if age > 8:
            target = dict(target, stale_warning=f"这份界面是 {age:.0f}s 前的，键盘一弹坐标就会偏")
    if x is None or y is None:
        raise PhoneError("给 x,y 或 idx= 或 text=。")
    _inject(f"input tap {int(x)} {int(y)}", s)
    out: dict[str, Any] = {"ok": True, "x": int(x), "y": int(y), "serial": s}
    if target:
        out["target"] = {k: target.get(k) for k in ("text", "desc", "class", "id", "bounds") if target.get(k)}
        if target.get("stale_warning"):
            out["warning"] = target["stale_warning"]
    return out


def long_press(x: int, y: int, ms: int = 700, ser: str | None = None) -> dict[str, Any]:
    s = serial(ser)
    _inject(f"input swipe {int(x)} {int(y)} {int(x)} {int(y)} {int(ms)}", s)
    return {"ok": True, "x": x, "y": y, "ms": ms}


def swipe(x1: int, y1: int, x2: int, y2: int, ms: int = 300,
          ser: str | None = None) -> dict[str, Any]:
    s = serial(ser)
    _inject(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(ms)}", s)
    return {"ok": True, "from": [x1, y1], "to": [x2, y2], "ms": ms}


KEYS = {
    "home": "KEYCODE_HOME", "back": "KEYCODE_BACK", "enter": "KEYCODE_ENTER",
    "recents": "KEYCODE_APP_SWITCH", "menu": "KEYCODE_MENU",
    "power": "KEYCODE_POWER", "wake": "KEYCODE_WAKEUP", "sleep": "KEYCODE_SLEEP",
    "volume_up": "KEYCODE_VOLUME_UP", "volume_down": "KEYCODE_VOLUME_DOWN",
    "delete": "KEYCODE_DEL", "tab": "KEYCODE_TAB", "escape": "KEYCODE_ESCAPE",
    "search": "KEYCODE_SEARCH", "camera": "KEYCODE_CAMERA",
    "down": "KEYCODE_DPAD_DOWN", "up": "KEYCODE_DPAD_UP",
    "left": "KEYCODE_DPAD_LEFT", "right": "KEYCODE_DPAD_RIGHT",
    "ok": "KEYCODE_DPAD_CENTER", "notification": "KEYCODE_NOTIFICATION",
}


def key(name: str | int, ser: str | None = None) -> dict[str, Any]:
    s = serial(ser)
    code = KEYS.get(str(name).lower(), name)
    if isinstance(code, int) or str(code).isdigit():
        _inject(f"input keyevent {int(code)}", s)
        return {"ok": True, "key": int(code)}
    _inject(f"input keyevent {code}", s)
    return {"ok": True, "key": code}


# ---------------------------------------------------------------------------
# text input
# ---------------------------------------------------------------------------
def _current_ime(ser: str) -> str:
    try:
        return _sh("settings get secure default_input_method", ser).strip()
    except PhoneError:
        return ""


def _has_keyboard(ser: str) -> bool:
    try:
        return _ADBKEY_PKG in _sh(f"pm list packages {_ADBKEY_PKG}", ser)
    except PhoneError:
        return False


def install_keyboard(ser: str | None = None, url: str | None = None) -> dict[str, Any]:
    """Install + enable ADBKeyboard so Chinese can be injected. ~17 KB, open source."""
    s = serial(ser)
    dest = os.path.join(data_dir(), "ADBKeyboard.apk")
    if not os.path.exists(dest) or os.path.getsize(dest) < 5000:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        last = ""
        for u in ([url] if url else _ADBKEY_URLS):
            try:
                with urllib.request.urlopen(u, timeout=45) as r, open(dest, "wb") as f:
                    f.write(r.read())
                if os.path.getsize(dest) > 5000:
                    break
            except Exception as e:  # noqa: BLE001
                last = f"{u} -> {e}"
        if not os.path.exists(dest) or os.path.getsize(dest) < 5000:
            raise PhoneError(f"下载 ADBKeyboard.apk 失败（{last}）。可手动下载后放这里：{dest}")
    out = _text(["-s", s, "install", "-r", dest], timeout=120).strip()
    _sh(f"ime enable {_ADBKEY_BOARD}", s)
    ok = "Success" in out
    res: dict[str, Any] = {"ok": ok, "install": out[-300:], "apk": dest,
                           "board": _ADBKEY_BOARD}
    if not ok:
        res["hint"] = ("小米/红米会拦 adb 安装：设置 → 开发者选项 → 打开『USB 安装』"
                       "（可能要求登录小米账号），手机上弹出确认框时点允许。")
    return res


def text(content: str, ser: str | None = None, submit: bool = False,
         clear: bool = False) -> dict[str, Any]:
    """Type into whatever is focused.

    ASCII goes through ``input text``. Anything non-ASCII goes through
    ADBKeyboard's broadcast (``input text`` would silently drop or mangle it).
    """
    s = serial(ser)
    if not content:
        raise PhoneError("要输入的内容是空的。")
    ascii_only = all(ord(c) < 128 for c in content)
    info: dict[str, Any] = {"serial": s, "chars": len(content), "ascii": ascii_only}

    if ascii_only:
        payload = content.replace(" ", "%s")
        _inject(f"input text {_q(payload)}", s)
        info["method"] = "input text"
    else:
        if not _has_keyboard(s):
            raise PhoneError(
                "中文没法用 adb 的 input text 打进去（它只认 ASCII）。两条路：\n"
                "  ① 运行 phone_keyboard 装 ADBKeyboard（开源、50KB、一次就好），之后中文随便打；\n"
                "  ② 你自己用手机输入法打，我只负责点。")
        prev = _current_ime(s)
        switched = prev != _ADBKEY_BOARD
        try:
            if switched:
                _sh(f"ime enable {_ADBKEY_BOARD}", s)
                _sh(f"ime set {_ADBKEY_BOARD}", s)
                time.sleep(0.45)
            if clear:
                _sh("am broadcast -a ADB_CLEAR_TEXT", s)
            _sh(f"am broadcast -a ADB_INPUT_TEXT --es msg {_q(content)}", s)
        finally:
            if switched and prev:
                _sh(f"ime set {prev}", s)
        info["method"] = "ADBKeyboard broadcast"
        info["ime_restored"] = prev if switched else "（本来就是它）"
    if submit:
        time.sleep(0.25)
        _inject("input keyevent KEYCODE_ENTER", s)
        info["submitted"] = True
    return {"ok": True, **info}


# ---------------------------------------------------------------------------
# apps
# ---------------------------------------------------------------------------
def apps(ser: str | None = None, third_party: bool = True,
         filter: str | None = None) -> dict[str, Any]:
    s = serial(ser)
    flag = "-3" if third_party else ""
    out = _sh(f"pm list packages {flag}", s)
    pkgs = sorted(p.split(":", 1)[1].strip() for p in out.splitlines() if ":" in p)
    if filter:
        pkgs = [p for p in pkgs if filter.lower() in p.lower()]
    return {"serial": s, "count": len(pkgs), "packages": pkgs}


def open_app(package: str, ser: str | None = None,
             wait: float = 1.2) -> dict[str, Any]:
    """Bring an app to the front by package name (or a package substring)."""
    s = serial(ser)
    pkg = package.strip()
    if "." not in pkg or len(pkg) < 4:
        hits = apps(s, third_party=False, filter=pkg)["packages"]
        hits = [h for h in hits if pkg.lower() in h.lower()]
        if not hits:
            raise PhoneError(f"没找到包名含「{package}」的应用。用 phone_apps 看列表。")
        pkg = hits[0]
    _sh(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1", s)
    time.sleep(wait)
    focus = ""
    try:
        focus = status(s)["focus"]
    except PhoneError:
        pass
    return {"ok": True, "package": pkg, "focus": focus}


# ---------------------------------------------------------------------------
# OCR fallback
# ---------------------------------------------------------------------------
def ocr(ser: str | None = None, scale: float = 1.0,
        region: list[int] | None = None) -> dict[str, Any]:
    """Read the screen with local OCR — for UIs that expose no accessibility tree."""
    from . import ocr as ocr_mod
    shot = screenshot(ser=ser, save=False)
    t0 = time.time()
    res = ocr_mod.ocr_image(shot["png"], scale=scale, region=region)
    lines = res.get("lines") or res.get("items") or []
    tappable = [l for l in lines if (l.get("text") or "").strip()]
    out_lines = []
    for i, l in enumerate(tappable, 1):
        l["idx"] = i
        out_lines.append(f"[{i:>3}] {_pad('\"' + l['text'][:30] + '\"', 34)} "
                         f"@({l['x']},{l['y']})")
    _LAST[serial(ser)] = {"items": [dict(l, clickable=True, class_="Text")
                                    for l in tappable], "ts": time.time()}
    return {"serial": serial(ser), "count": len(tappable),
            "elapsed_ms": int((time.time() - t0) * 1000),
            "image": {"width": shot["width"], "height": shot["height"]},
            "map": "\n".join(out_lines), "items": tappable,
            "note": "像素兜底：坐标已换算回手机真实分辨率，可直接 phone_tap(idx=..)。"}


# ---------------------------------------------------------------------------
# MCP tool definitions
# ---------------------------------------------------------------------------
PHONE_DEFS = [
    {"name": "phone_status",
     "description": "安卓手机状态：是否连上、型号、Android 版本、屏幕分辨率、当前前台应用、屏幕是否亮着。动手前先看这个。",
     "inputSchema": {"type": "object", "properties": {
         "serial": {"type": "string", "description": "多台设备时指定序列号"}}}},

    {"name": "phone_connect",
     "description": "无线调试连接手机。首次需要 pair（IP:端口 + 6 位配对码），之后只需要 address。手机须与电脑同一 WiFi。",
     "inputSchema": {"type": "object", "properties": {
         "address": {"type": "string", "description": "如 192.168.1.7:5555"},
         "pair": {"type": "string", "description": "配对用 IP:端口，来自『无线调试-使用配对码配对』"},
         "code": {"type": "string", "description": "6 位配对码"}}}},

    {"name": "phone_shot",
     "description": "手机整屏原生分辨率截图，返回本地图片路径。图上的像素坐标就是可点击坐标。",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string"}, "serial": {"type": "string"}}}},

    {"name": "phone_ui",
     "description": "读手机界面控件树，返回带编号的可点/可输入/可滚动列表（含文字、类型、坐标、资源 id）。优先用它，比截图省事且精准。",
     "inputSchema": {"type": "object", "properties": {
         "clickable_only": {"type": "boolean", "default": False},
         "named_only": {"type": "boolean", "default": True},
         "limit": {"type": "integer", "default": 400},
         "save_raw": {"type": "boolean", "default": False},
         "serial": {"type": "string"}}}},

    {"name": "phone_find",
     "description": "在手机界面里按文字 / content-desc / 资源 id / 控件类型查找控件，返回坐标。",
     "inputSchema": {"type": "object", "properties": {
         "text": {"type": "string"}, "rid": {"type": "string"},
         "cls": {"type": "string"}, "exact": {"type": "boolean", "default": False},
         "clickable_only": {"type": "boolean", "default": False},
         "serial": {"type": "string"}}}},

    {"name": "phone_tap",
     "description": "点手机屏幕。可给坐标 (x,y)，或给上次 phone_ui 的 idx，或直接给可见文字 text（自动定位后点）。",
     "inputSchema": {"type": "object", "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "idx": {"type": "integer"}, "text": {"type": "string"},
         "exact": {"type": "boolean", "default": False},
         "serial": {"type": "string"}}}},

    {"name": "phone_swipe",
     "description": "在手机上滑动/拖动（ms 越大越慢，长按用 phone_long_press）。",
     "inputSchema": {"type": "object", "properties": {
         "x1": {"type": "integer"}, "y1": {"type": "integer"},
         "x2": {"type": "integer"}, "y2": {"type": "integer"},
         "ms": {"type": "integer", "default": 300}, "serial": {"type": "string"}},
         "required": ["x1", "y1", "x2", "y2"]}},

    {"name": "phone_long_press",
     "description": "长按手机屏幕某点（默认 700ms）。",
     "inputSchema": {"type": "object", "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "ms": {"type": "integer", "default": 700}, "serial": {"type": "string"}},
         "required": ["x", "y"]}},

    {"name": "phone_key",
     "description": "按手机物理/导航键：home / back / enter / recents / power / volume_up / volume_down / delete / notification 等。",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string"}, "serial": {"type": "string"}},
         "required": ["name"]}},

    {"name": "phone_text",
     "description": "往当前焦点输入框打字（中文自动走 ADBKeyboard 注入）。submit=true 打完按回车。",
     "inputSchema": {"type": "object", "properties": {
         "content": {"type": "string"}, "submit": {"type": "boolean", "default": False},
         "clear": {"type": "boolean", "default": False},
         "serial": {"type": "string"}}, "required": ["content"]}},

    {"name": "phone_keyboard",
     "description": "安装并启用 ADBKeyboard（开源 50KB），用于注入中文。只在打中文时需要，装一次就够。",
     "inputSchema": {"type": "object", "properties": {
         "url": {"type": "string"}, "serial": {"type": "string"}}}},

    {"name": "phone_apps",
     "description": "列出手机已安装应用包名（默认只看第三方应用）。",
     "inputSchema": {"type": "object", "properties": {
         "third_party": {"type": "boolean", "default": True},
         "filter": {"type": "string", "description": "按包名关键字过滤，如 wechat"},
         "serial": {"type": "string"}}}},

    {"name": "phone_open",
     "description": "按包名（或包名片段）把手机上的应用调到前台。",
     "inputSchema": {"type": "object", "properties": {
         "package": {"type": "string"}, "wait": {"type": "number", "default": 1.2},
         "serial": {"type": "string"}}, "required": ["package"]}},

    {"name": "phone_ocr",
     "description": "对手机屏幕做本地 OCR，返回带编号的文字与坐标——界面读不出无障碍树时的兜底（视频页、游戏、部分自绘界面）。",
     "inputSchema": {"type": "object", "properties": {
         "scale": {"type": "number", "default": 1.0},
         "region": {"type": "array", "items": {"type": "integer"},
                    "description": "[left, top, right, bottom]"},
         "serial": {"type": "string"}}}},

    {"name": "phone_wake",
     "description": "点亮屏幕并尝试解锁（读不到界面时先做这个）。",
     "inputSchema": {"type": "object", "properties": {
         "serial": {"type": "string"}}}},
]

_DISPATCH = {
    "phone_status": status, "phone_connect": connect, "phone_shot": screenshot,
    "phone_ui": ui, "phone_find": find, "phone_tap": tap, "phone_swipe": swipe,
    "phone_long_press": long_press, "phone_key": key, "phone_text": text,
    "phone_keyboard": install_keyboard, "phone_apps": apps,
    "phone_open": open_app, "phone_ocr": ocr, "phone_wake": wake,
}


def call_phone(name: str, args: dict[str, Any]) -> dict[str, Any]:
    fn = _DISPATCH.get(name)
    if not fn:
        raise PhoneError(f"未知的 phone 工具：{name}")
    kw = {k: v for k, v in (args or {}).items() if v is not None}
    if name == "phone_find":
        hits = find(**kw)
        return {"count": len(hits), "items": hits[:50],
                "note": "用 phone_tap(x=.., y=..) 落在返回的 x/y 上" if hits else "没找到"}
    if name == "phone_shot":
        return screenshot(**kw)
    return fn(**kw)
