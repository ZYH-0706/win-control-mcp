"""One-command phone setup: find the phone, pair it, make the link permanent.

Why this exists: `adb connect` needs an IP *and* a port, and wireless-debugging
ports are random and change on every reboot. Asking a human to read two numbers
off a settings screen and type them into a terminal is exactly where this breaks
down. adb can announce itself over mDNS, so we ask the LAN instead of the human:
the only thing a human must supply is the 6-digit pairing code, because that is
generated on the phone and there is no legitimate way to bypass it.

Two paths, tried in this order:

  1. **USB** (fully automatic): cable plugged in -> `adb tcpip 5555` -> read the
     phone's WiFi IP -> `adb connect` -> unplug the cable, the link survives.
  2. **Wireless** (needs one 6-digit code): enable 无线调试, we discover the
     pairing port over mDNS, you type the code once.

Run:  wincontrol phone setup      |  python -m wincontrol.phone_setup
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from typing import Any

from . import phone


def _mdns() -> dict[str, list[str]]:
    """Discovered adb services on the LAN, grouped by service type."""
    out = phone._text(["mdns", "services"], timeout=15)
    found: dict[str, list[str]] = {"pairing": [], "connect": [], "other": []}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        name, svc, addr = parts[0], parts[1], parts[-1]
        if "_adb-tls-pairing" in svc:
            found["pairing"].append(addr)
        elif "_adb-tls-connect" in svc:
            found["connect"].append(addr)
        elif "_adb" in svc:
            found["other"].append(addr)
    return found


def _usb_serials() -> list[str]:
    return [d["serial"] for d in phone.devices()
            if d["state"] == "device" and ":" not in d["serial"]]


def _phone_ip(ser: str) -> str:
    """The phone's WiFi address as the phone itself sees it."""
    for cmd in ("ip route", "ip -4 addr show wlan0", "ip addr show wlan0"):
        try:
            txt = phone._sh(cmd, ser)
        except phone.PhoneError:
            continue
        m = re.search(r"src (\d+\.\d+\.\d+\.\d+)", txt)
        if m:
            return m.group(1)
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", txt)
        if m and not m.group(1).startswith("127."):
            return m.group(1)
    return ""


def _pc_ip() -> str:
    """This machine's LAN IP (for the 'same WiFi?' sanity check)."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        return s.getsockname()[0]
    except Exception:
        return ""
    finally:
        s.close()


def _ask_code() -> str:
    try:
        return input("  6 位配对码 > ").strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def setup(code: str | None = None, address: str | None = None,
          port: int = 5555) -> dict[str, Any]:
    """Do the whole dance and verify it at the end."""
    print("== 手机连接向导 ==")
    print(f"电脑 IP: {_pc_ip() or '未知'}   （手机必须和它在同一个 WiFi）")

    # ---- path 1: USB --------------------------------------------------
    usb = _usb_serials()
    if usb:
        ser = usb[0]
        print(f"\n[1/4] 发现 USB 连接的手机：{ser}")
        print("      把它切成无线模式（这样拔线也能用）…")
        try:
            print("      " + phone._text(["-s", ser, "tcpip", str(port)]).strip())
        except phone.PhoneError as e:
            print(f"      切无线失败：{e}（继续用 USB，不影响使用）")
        time.sleep(1.2)
        ip = _phone_ip(ser)
        if ip:
            print(f"[2/4] 手机 WiFi IP：{ip}")
            res = phone._text(["connect", f"{ip}:{port}"], timeout=20).strip()
            print(f"[3/4] {res}")
            time.sleep(0.8)
            dev = phone.devices()
            wire = [d for d in dev if f"{ip}:{port}" == d["serial"] and d["state"] == "device"]
            if wire:
                print("[4/4] 成功：现在拔掉数据线也还能控制。")
            else:
                print("[4/4] 无线没连上，但 USB 是好的，可以照常用。")
        else:
            print("[2/4] 读不到手机 WiFi IP（可能没连 WiFi，只有流量）")
        return {"ok": True, "path": "usb", "serial": ser, "ip": ip}

    print("\n[1/4] 没插数据线，走无线通道。正在监听局域网广播…")
    svc = _mdns()
    if not svc["pairing"] and not svc["connect"]:
        # give the phone a moment: enabling the toggle broadcasts within ~2 s
        for _ in range(6):
            time.sleep(1.5)
            svc = _mdns()
            if svc["pairing"] or svc["connect"]:
                break

    if svc["pairing"]:
        addr = address or svc["pairing"][0]
        print(f"[2/4] 找到配对端口：{addr}")
        print("      手机上应该显示着一个 6 位配对码（无线调试 → 使用配对码配对设备）")
        code = code or _ask_code()
        if not code:
            return {"ok": False, "error": "没有配对码，停下来等下一次。",
                    "hint": "在手机上点『使用配对码配对设备』，然后重跑本向导。"}
        print("      正在配对…")
        try:
            res = phone._text(["pair", addr, code], timeout=60).strip()
        except phone.PhoneError as e:
            return {"ok": False, "error": f"配对失败：{e}",
                    "hint": "配对码 60 秒就过期，且每次配对端口都会变——重开一次「使用配对码配对设备」。"}
        print(f"      {res}")
        if "successfully" not in res.lower():
            return {"ok": False, "error": res}
    elif svc["connect"]:
        print(f"[2/4] 发现已配对的设备：{svc['connect'][0]}")
        address = address or svc["connect"][0]
        print("[3/4] 不需要配对码，直接连…")
        phone._text(["connect", address], timeout=20)
    else:
        print("[2/4] 没发现任何广播。检查三件事：")
        print("      ① 开发者选项 → 无线调试 已打开（光开『USB 调试』不够）")
        print("      ② 手机和这台电脑在同一个 WiFi（不是手机热点、不是访客网络）")
        print("      ③ 电脑防火墙没拦 5037 端口")
        return {"ok": False, "error": "no device discovered"}

    # ---- connect ------------------------------------------------------
    print("[3/4] 建立连接…")
    svc = _mdns()
    candidates = []
    if address:
        candidates.append(address)
    candidates += svc["connect"]
    ip_hint = ""
    for a in candidates:
        ip_hint = a.split(":")[0]
        try:
            res = phone._text(["connect", a], timeout=20).strip()
            print(f"      {a} -> {res}")
            if "connected" in res.lower():
                break
        except phone.PhoneError as e:
            print(f"      {a} -> {e}")
    time.sleep(0.5)

    dev = phone.devices()
    online = [d for d in dev if d["state"] == "device"]
    if not online:
        print("[4/4] 连接没建立。手机可能弹了『允许无线调试？』，去点一下允许再重跑。")
        return {"ok": False, "devices": dev}

    print(f"[4/4] 已连上：{online[0]['serial']} {online[0]['model']}")
    try:
        st = phone.status(online[0]["serial"])
        print(f"      Android {st['android']}  屏幕 {st['screen']['width']}x"
              f"{st['screen']['height']}  前台 {st['focus'] or '-'}")
    except Exception as e:  # noqa: BLE001
        print(f"      （读状态失败：{e}）")
    return {"ok": True, "path": "wireless", "serial": online[0]["serial"]}


def main() -> None:
    args = sys.argv[1:]
    code = args[0] if args else None
    addr = args[1] if len(args) > 1 else None
    try:
        out = setup(code=code, address=addr)
    except Exception as e:  # noqa: BLE001
        print(f"\nERROR: {e}")
        sys.exit(1)
    if not out.get("ok"):
        sys.exit(1)


if __name__ == "__main__":
    main()
