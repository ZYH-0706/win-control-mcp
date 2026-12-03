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


def _run(args: list[str], timeout: float = 25.0, binary: bool = False,
         check: bool = True) -> bytes:
    cmd = [adb_path()] + args
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=_CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired as e:
        raise PhoneError(f"adb 超时（{timeout}s）：{' '.join(args[:4])}") from e
    if check and p.returncode != 0:
        msg = (p.stderr or p.stdout).decode("utf-8", "replace").strip()
        # the cached serial is worthless once the transport is gone
        if any(k in msg for k in ("device offline", "device not found",
                                  "no devices", "closed")):
            _SERIAL_CACHE["value"] = ""
        raise PhoneError(f"adb 失败（exit {p.returncode}）：{msg[:400]}")
    return p.stdout


def _text(args: list[str], timeout: float = 25.0, check: bool = True) -> str:
    return _run(args, timeout=timeout, check=check).decode("utf-8", "replace")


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


def _scan_ports(ip: str, lo: int = 30000, hi: int = 62000) -> list[int]:
    """Find the wireless-debugging port when the phone forgot ours.

    The port is random and changes on every reboot / toggle, so a remembered
    address can go stale. mDNS would solve this, but it needs Bonjour, which a
    plain Windows box usually does not have. A scan of the ephemeral range takes
    ~12s and is the reliable fallback.
    """
    import asyncio

    async def probe(port: int, sem, out: list[int]) -> None:
        async with sem:
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection(ip, port), 0.4)
                w.close()
                out.append(port)
            except Exception:  # noqa: BLE001 - closed port, that is the point
                pass

    async def run() -> list[int]:
        sem = asyncio.Semaphore(1500)
        out: list[int] = []
        await asyncio.gather(*[probe(p, sem, out) for p in range(lo, hi)])
        return sorted(out)

    try:
        return asyncio.run(run())
    except RuntimeError:
        return []          # already inside an event loop; caller can retry later


def _reconnect() -> list[str]:
    """Bring a dead adb server back and re-attach the phone.

    The service on 127.0.0.1:5037 can be reclaimed by the OS (or killed by a
    parent process) at any moment, and when it dies the wireless transport dies
    with it. Pairing survives in ~/.android/adbkey, so a plain `connect` is
    enough — we just have to remember *where*. If the phone was rebooted the
    port moved, so fall back to scanning.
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

    if not any(r["state"] == "device" for r in devices()):
        ip = (tried[0] if tried else _recall()).split(":")[0]
        if ip and ip.count(".") == 3:
            for p in _scan_ports(ip):
                addr = f"{ip}:{p}"
                if addr in tried:
                    continue
                tried.append(addr)
                try:
                    _text(["connect", addr], timeout=8)
                except PhoneError:
                    continue
                if any(r["state"] == "device" for r in devices()):
                    break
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


_SERIAL_CACHE: dict[str, Any] = {"value": "", "ts": 0.0}
_SERIAL_TTL = 15.0


def serial(use: str | None = None, fresh: bool = False) -> str:
    """Pick the device to talk to: explicit > env > the only online one.

    Resolving it costs one `adb devices` (about 300 ms). A whole flow calls
    this a dozen times, so the answer is cached for a few seconds; a failed
    command invalidates the cache instead of retrying blindly.
    """
    want = use or os.environ.get("WINCONTROL_PHONE")
    if not want and not fresh and _SERIAL_CACHE["value"]:
        if time.time() - _SERIAL_CACHE["ts"] < _SERIAL_TTL:
            return _SERIAL_CACHE["value"]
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
                _SERIAL_CACHE.update(value=want, ts=time.time())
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
    _SERIAL_CACHE.update(value=online[0]["serial"], ts=time.time())
    return online[0]["serial"]


def _sh(cmd: str, ser: str | None = None, timeout: float = 25.0,
        check: bool = True) -> str:
    """Run a shell string *on the device* (adb joins argv, so send one string).

    ``check=False`` matters for anything that pipes into grep: no match means
    exit 1, and a diagnostic probe must not be mistaken for a broken device.
    """
    s = ser or serial()
    try:
        return _text(["-s", s, "shell", cmd], timeout=timeout, check=check)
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
        d = _sh("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'", s, check=False)
        mm = re.search(r"([\w.]+/[\w.$]+)", d)
        focus = mm.group(1) if mm else d.strip()[:120]
    except PhoneError:
        pass
    awake = "?"
    try:
        p = _sh("dumpsys power | grep -E 'mWakefulness='", s, check=False)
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
    from_device = xml is None          # capture before we overwrite it
    s = serial(ser) if from_device else (ser or "offline")
    t0 = time.time()
    if from_device:
        xml = _dump_xml(s)
    items, snap_map = _parse(xml, clickable_only, named_only, limit)

    # Some apps hand back an empty shell on purpose (WeChat is the worst: two
    # nodes for a whole chat page). Rather than reporting "nothing there",
    # fall back to reading the pixels -- the caller does not have to know.
    if from_device and len(items) < 5:
        try:
            o = ocr(s)
            if o["count"] > len(items):
                return {
                    "serial": s, "backend": "ocr", "ui_count": len(items),
                    "count": o["count"],
                    "elapsed_ms": int((time.time() - t0) * 1000),
                    "image": o["image"], "map": o["map"], "items": o["items"],
                    "note": ("无障碍树几乎是空的（这个界面反抓取，微信聊天页就是这样），"
                             "已自动改用 OCR 看屏幕。下面 idx 对应 OCR 行，"
                             "坐标已是手机真实分辨率，可直接 phone_tap(idx=..)。"),
                }
        except Exception as e:  # noqa: BLE001 - OCR is optional, never fatal
            snap_err = str(e)[:150]
        else:
            snap_err = None
    else:
        snap_err = None

    snap = {
        "serial": s, "backend": "ui", "count": len(items),
        "elapsed_ms": int((time.time() - t0) * 1000),
        "map": snap_map, "items": items,
        "note": "C=可点 E=可输入 S=可滚动；动作：phone_tap(idx=..)。"
                "键盘弹出后坐标会变，重新 phone_ui 再点。",
    }
    if snap_err:
        snap["ocr_error"] = snap_err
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


def tap_color(color: str = "green", ser: str | None = None,
              region: list[int] | None = None, dry_run: bool = False,
              png: bytes | None = None) -> dict[str, Any]:
    """Tap a solid-colour button by finding its colour instead of its text.

    WeChat's send button is white text on WeChat-green: OCR returns nothing for
    it, so there is no text to search for and no node in the tree. Colour is the
    only reliable handle. ``region`` defaults to the bottom half of the screen,
    where send buttons live.
    """
    import io as _io
    try:
        from PIL import Image
    except ImportError as e:
        raise PhoneError("需要 Pillow 才能按颜色找按钮：pip install pillow") from e

    s = serial(ser)
    # a caller that already captured the screen passes the PNG in: one
    # screenshot is ~1 s on this phone, not worth paying twice
    data = png if png is not None else screenshot(ser=s, save=False)["png"]
    im = Image.open(_io.BytesIO(data) if isinstance(data, (bytes, bytearray))
                    else data).convert("RGB")
    W, H = im.size
    left, top, right, bottom = (region if region else [0, H // 2, W, H])
    px = im.load()

    def _is_green(r: int, g: int, b: int) -> bool:
        return g > 120 and r < 110 and g - r > 50 and b < 150

    def _is_red(r: int, g: int, b: int) -> bool:
        return r > 150 and g < 100 and r - g > 70

    test = {"green": _is_green, "red": _is_red}.get(color)
    if not test:
        raise PhoneError(f"支持的颜色：green / red，不支持 {color}")

    pts = [(x, y) for y in range(top, bottom, 2) for x in range(left, right, 2)
           if test(*px[x, y])]
    if len(pts) < 50:
        raise PhoneError(f"屏幕{region or '下半部分'}里没找到{color}色按钮（只命中 {len(pts)} 像素）。"
                         "换个 region，或先 phone_shot 看一眼。")
    cx = sum(q[0] for q in pts) // len(pts)
    cy = sum(q[1] for q in pts) // len(pts)
    out: dict[str, Any] = {"ok": True, "color": color, "x": cx, "y": cy,
                           "pixels": len(pts)}
    if not dry_run:
        _inject(f"input tap {cx} {cy}", s)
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


def _ime_state(ser: str) -> dict[str, Any]:
    """Best-effort read of the input-method state.

    Android 16 renamed the fields (``mServedInputConnection`` is gone, it is
    ``fallbackInputConnection`` now), so this is a *hint* only -- the real
    proof of a successful injection is reading the text back.
    """
    try:
        raw = _sh("dumpsys input_method | grep -E 'InputConnection=|"
                  "mCurMethodId=|mInputShown='", ser, check=False)
    except PhoneError:
        return {"has_conn": None, "shown": None, "method": "", "raw": ""}
    m = re.search(r"mCurMethodId=(\S+)", raw)
    conns = [ln for ln in raw.splitlines() if "InputConnection=" in ln]
    has_conn: bool | None = None
    if conns:
        has_conn = not all("=null" in ln for ln in conns)
    return {"has_conn": has_conn, "shown": "mInputShown=true" in raw,
            "method": m.group(1) if m else "", "raw": raw.strip()[:300]}


def _ensure_keyboard_alive(ser: str) -> bool:
    """ADBKeyboard is a normal background app, so HyperOS eventually kills it.

    A dead IME is the worst kind of failure: `am broadcast` still reports
    success, the field just stays empty. Check the process and revive it.
    """
    out = _sh("ps -A | grep com.android.adbkeyboard", ser, check=False)
    if "com.android.adbkeyboard" in out:
        return True
    _sh("am force-stop com.android.adbkeyboard", ser, check=False)
    _sh(f"ime set {_ADBKEY_BOARD}", ser, check=False)
    time.sleep(1.6)
    out = _sh("ps -A | grep com.android.adbkeyboard", ser, check=False)
    return "com.android.adbkeyboard" in out


def _quiet_notifications(ser: str) -> None:
    """Dismiss heads-up popups.

    A notification banner sliding in *during* typing takes focus away from the
    field and the injection is silently dropped. It also covers the title bar,
    which is how a tap on WeChat's search icon ended up opening Settings.
    """
    # one round trip instead of two: each adb call costs ~0.8 s here
    _sh("cmd statusbar expand-notifications; sleep 0.3; cmd statusbar collapse",
        ser, check=False)


def _set_ime(ser: str, board: str, settle: float = 0.8) -> bool:
    """Switch the default IME and *wait until it actually took effect*.

    ``ime enable`` + ``ime set`` go out as one shell line (each adb round trip
    is ~0.5 s here), and the settle is a fixed wait followed by a single check
    rather than a poll loop that costs a round trip per iteration.
    """
    _sh(f"ime enable {board}; ime set {board}", ser, check=False)
    time.sleep(settle)
    for _ in range(4):
        if _current_ime(ser).strip() == board:
            return True
        time.sleep(0.3)
    return False


def _broadcast(ser: str, action: str, extra: str = "") -> str:
    return _sh(f"am broadcast -a {action}{extra}", ser, check=False)


def _editable_target(ser: str) -> dict[str, Any] | None:
    """The field to type into: the focused one, else the biggest EditText."""
    snap = ui(ser, named_only=False, limit=1200)
    cands = [i for i in snap["items"] if i.get("editable")]
    if not cands:
        return None
    pool = [i for i in cands if i.get("focused")] or cands
    return max(pool, key=lambda i: (i["bounds"][2] - i["bounds"][0]) *
               (i["bounds"][3] - i["bounds"][1]))


def text(content: str, ser: str | None = None, submit: bool = False,
         clear: bool = False, verify: bool = True, x: int | None = None,
         y: int | None = None) -> dict[str, Any]:
    """Type into the current input field — and prove it landed.

    Two rules learned the hard way on a real Xiaomi 15:

    1. **Switch the IME first, then tap the field.** Switching IME tears down
       the InputConnection; a field focused *before* the switch has nothing
       attached and the broadcast evaporates.
    2. **``am broadcast`` returns success even when nobody is listening**, so a
       send is only real if the text can be read back. If it cannot, focus and
       broadcast again — a single miss must not end the attempt.

    ``input text`` cannot carry non-ASCII on any Android, so Chinese has to go
    through ADBKeyboard.
    """
    s = serial(ser)
    if not content:
        raise PhoneError("要输入的内容是空的。")
    ascii_only = all(ord(c) < 128 for c in content)
    info: dict[str, Any] = {"serial": s, "chars": len(content), "ascii": ascii_only}

    if x is not None and y is not None:
        target: dict[str, Any] = {"x": int(x), "y": int(y), "class": "(指定坐标)"}
    else:
        got = _editable_target(s)
        if got is None:
            raise PhoneError(
                "这一屏没有输入框（没有 EditText），我没法自动找焦点。\n"
                "  办法：先 phone_ui 看清输入区位置，再 phone_text(..., x=.., y=..) 指定坐标。")
        target = got

    if ascii_only:
        _inject(f"input tap {target['x']} {target['y']}", s)
        time.sleep(0.5)
        _inject(f"input text {_q(content.replace(' ', '%s'))}", s)
        info["method"] = "input text"
    else:
        if not _has_keyboard(s):
            raise PhoneError(
                "中文没法用 adb 的 input text 打进去（它只认 ASCII）。两条路：\n"
                "  ① 运行 phone_keyboard 装 ADBKeyboard（开源、17KB、一次就好），之后中文随便打；\n"
                "  ② 你自己用手机输入法打，我只负责点。")
        _ensure_keyboard_alive(s)
        _quiet_notifications(s)
        prev = _current_ime(s)
        switched = prev != _ADBKEY_BOARD
        if switched:
            if not _set_ime(s, _ADBKEY_BOARD):
                info["ime_warning"] = f"输入法切到 ADBKeyboard 没生效（现在 {_current_ime(s)}）"
        info["ime_during"] = _current_ime(s)

        attempts = 3 if verify else 1
        for attempt in range(1, attempts + 1):
            # tap *after* the switch: that is what (re)attaches the connection
            _inject(f"input tap {target['x']} {target['y']}", s)
            time.sleep(1.0)
            if clear and attempt == 1:
                _broadcast(s, "ADB_CLEAR_TEXT")
                time.sleep(0.5)
            elif attempt > 1:
                # a failed attempt may have left half the text behind
                _broadcast(s, "ADB_CLEAR_TEXT")
                time.sleep(0.5)
            _broadcast(s, "ADB_INPUT_TEXT", f" --es msg {_q(content)}")
            time.sleep(1.4)
            if not verify:
                break
            res = _verify_text(s, content)
            info["attempts"] = attempt
            if res.get("landed"):
                info.update(res)
                break
            info.update(res)
            if attempt < attempts:
                time.sleep(0.6)
        info["method"] = "ADBKeyboard broadcast"
        if switched and prev:
            _sh(f"ime set {prev}", s, check=False)
            time.sleep(0.3)
            info["ime_restored"] = prev
        else:
            info["ime_restored"] = "（本来就是它）"

    if submit:
        time.sleep(0.3)
        _inject("input keyevent KEYCODE_ENTER", s)
        info["submitted"] = True

    if verify and "landed" not in info:
        info.update(_verify_text(s, content))
    return {"ok": bool(info.get("landed", not verify)),
            "field": {"x": target["x"], "y": target["y"],
                      "class": target.get("class", "")}, **info}


def _verify_text(ser: str, content: str) -> dict[str, Any]:
    """Read the field back: a send that did not change anything is a failure."""
    probe = content.strip()[:6]
    if not probe:
        return {}
    try:
        snap = ui(ser, named_only=False, limit=1200)
    except PhoneError:
        return {"verified": None, "note": "读不回界面，无法确认是否写入"}
    for it in snap["items"]:
        hay = (it.get("text") or "") + (it.get("desc") or "")
        if probe in hay:
            return {"verified": True, "landed": True,
                    "field": {"class": it["class"], "text": hay[:80],
                              "bounds": it["bounds"]}}
    return {"verified": False, "landed": False,
            "note": "广播返回成功但界面上找不到这段文字 —— 大概率没有真正写入。"}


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


_COMPONENTS: dict[str, str] = {}


def _focus_line(s: str) -> str:
    """~350 ms, and the only cheap way to ask 'is this app in front'."""
    return _sh("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'",
               s, check=False)


def _launcher_component(s: str, pkg: str) -> str:
    """Resolve the launcher activity once and remember it.

    ``monkey -p`` works but costs ~1.6 s and is deprecated on newer Androids;
    ``am start -n`` costs ~0.4 s once the component is known.
    """
    if pkg in _COMPONENTS:
        return _COMPONENTS[pkg]
    out = _sh(f"cmd package resolve-activity --brief "
              f"-c android.intent.category.LAUNCHER {pkg}", s, check=False)
    comp = ""
    for line in reversed(out.strip().splitlines()):
        line = line.strip()
        if "/" in line and not line.startswith("priority") and "=" not in line:
            comp = line
            break
    _COMPONENTS[pkg] = comp
    return comp


def open_app(package: str, ser: str | None = None,
             wait: float = 0.8) -> dict[str, Any]:
    """Bring an app to the front by package name (or a package substring).

    If it is already in front this returns immediately: in a multi-step flow
    the previous step usually left the app there, and re-launching it costs
    seconds for nothing.
    """
    s = serial(ser)
    pkg = package.strip()
    if "." not in pkg or len(pkg) < 4:
        hits = apps(s, third_party=False, filter=pkg)["packages"]
        hits = [h for h in hits if pkg.lower() in h.lower()]
        if not hits:
            raise PhoneError(f"没找到包名含「{package}」的应用。用 phone_apps 看列表。")
        pkg = hits[0]

    if pkg in _focus_line(s):
        return {"ok": True, "package": pkg, "already_front": True, "focus": pkg}

    comp = _launcher_component(s, pkg)
    if comp:
        _sh(f"am start -a android.intent.action.MAIN "
            f"-c android.intent.category.LAUNCHER -n {comp}", s, check=False)
    else:
        _sh(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1", s,
            check=False)
    time.sleep(wait)
    return {"ok": True, "package": pkg, "component": comp or "monkey",
            "focus": _focus_line(s).strip()[:120]}


# ---------------------------------------------------------------------------
# OCR fallback
# ---------------------------------------------------------------------------
def ocr(ser: str | None = None, scale: float = 1.0,
        region: list[int] | None = None) -> dict[str, Any]:
    """Read the screen with local OCR — for UIs that expose no accessibility tree.

    WeChat is the reason this exists: its chat page returns an empty tree, so
    the only way to see who said what is pixels. Coordinates come back in the
    phone's real resolution, so they can be fed straight back to ``tap``.
    """
    from . import ocr as ocr_mod
    s = serial(ser)
    shot = screenshot(ser=s, save=False)
    t0 = time.time()
    res = ocr_mod.ocr_image(shot["png"], scale=scale, region=region)
    raw_lines = res.get("lines") or []

    items: list[dict[str, Any]] = []
    for l in raw_lines:
        text = (l.get("text") or "").strip()
        if not text:
            continue
        rect = l.get("rect") or [0, 0, 0, 0]
        cx, cy = l.get("center") or [(rect[0] + rect[2]) // 2,
                                     (rect[1] + rect[3]) // 2]
        items.append({
            "idx": len(items) + 1, "text": text, "desc": "",
            "class": "Text", "id": "",
            "bounds": [int(v) for v in rect],
            "x": int(cx), "y": int(cy),
            "clickable": True, "long_clickable": False, "scrollable": False,
            "editable": False, "checked": False, "focused": False,
            "enabled": True, "depth": 0,
        })
    for i, it in enumerate(items, 1):
        it["idx"] = i

    lines = [f"[{it['idx']:>3}] {_pad(chr(34) + it['text'][:30] + chr(34), 34)} "
             f"@({it['x']},{it['y']})" for it in items]
    _LAST[s] = {"items": items, "ts": time.time()}
    return {"serial": s, "count": len(items),
            "elapsed_ms": int((time.time() - t0) * 1000),
            "image": {"width": shot["width"], "height": shot["height"]},
            "map": "\n".join(lines), "items": items,
            "note": "像素兜底：坐标已是手机真实分辨率，可直接 phone_tap(idx=..)。"}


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
     "description": "读手机界面控件树，返回带编号的可点/可输入/可滚动列表（含文字、类型、坐标、资源 id）。优先用它，比截图省事且精准。若某界面反抓取（微信聊天页只给 2 个空壳节点），会自动改用 OCR 并把 backend 标成 ocr。",
     "inputSchema": {"type": "object", "properties": {
         "clickable_only": {"type": "boolean", "default": False},
         "named_only": {"type": "boolean", "default": True},
         "limit": {"type": "integer", "default": 400},
         "save_raw": {"type": "boolean", "default": False},
         "serial": {"type": "string"}}}},

    {"name": "phone_tap_color",
     "description": "按颜色点按钮（绿/红）。微信等 App 的发送键是白字绿底，OCR 读不出文字、控件树里也没有，只能靠颜色。默认在下半屏找。",
     "inputSchema": {"type": "object", "properties": {
         "color": {"type": "string", "enum": ["green", "red"], "default": "green"},
         "region": {"type": "array", "items": {"type": "integer"},
                    "description": "[left, top, right, bottom]，默认下半屏"},
         "dry_run": {"type": "boolean", "default": False,
                     "description": "只找位置不点击"},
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
     "description": "往当前输入框打字，打完读回验证（中文自动切 ADBKeyboard 注入并还原你的输入法）。输入框不是 EditText 的界面（如小米便签正文）用 x/y 指定坐标。",
     "inputSchema": {"type": "object", "properties": {
         "content": {"type": "string"}, "submit": {"type": "boolean", "default": False},
         "clear": {"type": "boolean", "default": False},
         "x": {"type": "integer", "description": "输入框中心 x（界面没有 EditText 时必填）"},
         "y": {"type": "integer", "description": "输入框中心 y"},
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

    {"name": "phone_say",
     "description": "一条命令干完一件事：打开微信→找到联系人→进聊天→打字→发送→回读确认。"
                    "内部自带重试与校验，比手工串 phone_ui/phone_tap 快 3 倍以上。"
                    "send=false 只打字不发送（留给你确认）。",
     "inputSchema": {"type": "object", "properties": {
         "to": {"type": "string", "description": "联系人名字，如「王小明」"},
         "text": {"type": "string", "description": "要发的话"},
         "send": {"type": "boolean", "default": True},
         "serial": {"type": "string"}}, "required": ["to", "text"]}},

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
    "phone_tap_color": tap_color,
    "phone_long_press": long_press, "phone_key": key, "phone_text": text,
    "phone_keyboard": install_keyboard, "phone_apps": apps,
    "phone_open": open_app, "phone_ocr": ocr, "phone_wake": wake,
    "phone_say": None,          # filled in below; lives in phone_flow
}


def _lazy_say(**kw):
    """phone_flow imports this module, so it is imported on demand."""
    from .phone_flow import say
    return say(**kw)


def call_phone(name: str, args: dict[str, Any]) -> dict[str, Any]:
    fn = _DISPATCH.get(name)
    if name == "phone_say":
        fn = _lazy_say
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
