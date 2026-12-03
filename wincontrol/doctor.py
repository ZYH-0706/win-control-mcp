"""One-shot environment check: "why can't the agent use this thing?"

Run it after installing, or after a host-app upgrade, or on a new machine:

    wincontrol-doctor
    python -m wincontrol.doctor

It answers four questions and nothing else:
  1. Is the package installed, and from where?
  2. Which executable should a host app point at?
  3. Is that executable actually registered in the host's MCP config?
  4. Do the optional backends (accessibility tree, offline OCR) import?
"""

from __future__ import annotations

import json
import os
import socket
import sys
from typing import Any

OK = "[ok]  "
WARN = "[warn]"
BAD = "[FAIL]"


def _line(tag: str, text: str) -> None:
    print(f"{tag} {text}")


def _server_exe() -> str:
    """Path a host app should use as ``command``."""
    for name in ("wincontrol-server.exe", "wincontrol-server"):
        cand = os.path.join(os.path.dirname(sys.executable), name)
        if os.path.exists(cand):
            return os.path.abspath(cand)
        cand = os.path.join(os.path.dirname(sys.executable), "Scripts", name)
        if os.path.exists(cand):
            return os.path.abspath(cand)
    import shutil

    return shutil.which("wincontrol-server") or ""


def _host_config() -> str:
    return os.path.join(os.path.expanduser("~"), ".workbuddy", "mcp.json")


def _check_daemon(port: int = 8766, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except Exception:
        return False


def _import(name: str) -> tuple[bool, str]:
    try:
        mod = __import__(name)
        return True, getattr(mod, "__version__", "")
    except Exception as exc:  # pragma: no cover - environment dependent
        return False, str(exc)[:80]


def report() -> dict[str, Any]:
    out: dict[str, Any] = {}

    # ---- 1. package -------------------------------------------------------
    try:
        import wincontrol

        pkg_dir = os.path.dirname(os.path.abspath(wincontrol.__file__))
        version = getattr(wincontrol, "__version__", "")
        _line(OK, f"wincontrol {version or '(no __version__)'} @ {pkg_dir}")
        out["package"] = {"version": version, "path": pkg_dir}
    except Exception as exc:
        _line(BAD, f"wincontrol 无法导入: {exc}")
        out["package"] = {"error": str(exc)}
        pkg_dir = ""

    # ---- 2. entry point --------------------------------------------------
    exe = _server_exe()
    if exe:
        _line(OK, f"MCP 入口: {exe}")
    else:
        _line(
            BAD,
            "找不到 wincontrol-server。装了吗？  pip install -e \".[uia,ocr]\"",
        )
    out["server_exe"] = exe

    # ---- 3. host registration -------------------------------------------
    cfg_path = _host_config()
    registered = False
    if not os.path.exists(cfg_path):
        _line(WARN, f"没有 {cfg_path} —— 宿主还没登记过任何 MCP 服务")
    else:
        try:
            cfg = json.load(open(cfg_path, encoding="utf-8"))
        except Exception as exc:
            cfg = {}
            _line(BAD, f"{cfg_path} 不是合法 JSON: {exc}")
        entry = (cfg.get("mcpServers") or {}).get("wincontrol")
        if not entry:
            _line(WARN, f"{cfg_path} 里没有 wincontrol 条目，需要手工加一条")
        else:
            cmd = entry.get("command", "")
            exists = os.path.exists(cmd) or cmd.lower().endswith(
                ("wincontrol-server", "wincontrol-server.exe")
            )
            if exists:
                _line(OK, f"已登记: {cmd}")
                registered = True
            else:
                _line(
                    BAD,
                    f"登记了但路径不存在: {cmd}\n"
                    f"       八成是宿主换了 Python 版本，改成: {exe}",
                )
    out["registered"] = registered

    # ---- 4. backends -----------------------------------------------------
    for mod, hint in (
        ("comtypes", "uia 后端(读控件树) 不可用：pip install comtypes"),
        ("winrt.windows.media.ocr", "OCR 后端不可用：pip install \"wincontrol[ocr]\""),
        ("PIL", "连 Pillow 都没有，截图不可用"),
    ):
        good, info = _import(mod)
        _line(OK if good else WARN, f"{mod}: {'可用' if good else hint + ' | ' + info}")
        out[mod] = good

    # ---- 5. paths & daemon ----------------------------------------------
    try:
        from . import core

        _line(OK, f"数据目录: {core.data_dir()}")
        _line(OK, f"截图目录: {core.shot_dir()}")
        out["data_dir"] = core.data_dir()
    except Exception as exc:
        _line(BAD, f"core 导入失败: {exc}")

    running = _check_daemon()
    _line(
        OK if running else WARN,
        "daemon 127.0.0.1:8766: "
        + ("正在跑" if running else "没在跑（可选，只影响网页面板和急停热键）"),
    )
    out["daemon"] = running

    # ---- 5. android ------------------------------------------------------
    phone_info: dict[str, Any] = {}
    try:
        from . import phone

        adb = phone.adb_path()
        _line(OK, f"adb: {adb}")
        devs = phone.devices()
        online = [d for d in devs if d["state"] == "device"]
        if online:
            d = online[0]
            _line(OK, f"手机: {d['serial']} {d['model'] or ''} 已连接"
                      f"{'（还有 %d 台）' % (len(online) - 1) if len(online) > 1 else ''}")
        elif devs:
            _line(WARN, f"手机: 有 {len(devs)} 台但状态是 {devs[0]['state']}，"
                        "手机上可能没点『允许 USB 调试』")
        else:
            _line(WARN, "手机: 没连上（可选）。要用就开开发者选项+USB调试，"
                        "或 wincontrol phone connect 连无线调试")
        phone_info = {"adb": adb, "devices": devs}
    except Exception as exc:  # noqa: BLE001
        _line(WARN, f"adb: 没有（可选，只影响 phone_* 工具）：{exc}")
        phone_info = {"error": str(exc)}
    out["phone"] = phone_info

    # ---- verdict ---------------------------------------------------------
    print()
    if registered and exe:
        print("结论: 宿主下次启动时会拉起这个服务。")
        print("      改完配置后必须【重启宿主程序】，并在连接器管理页点【信任】。")
    else:
        print("结论: 现在还不能用。先解决上面 [FAIL] / [warn] 的两项。")
    return out


def main() -> None:
    if "--json" in sys.argv:
        print(json.dumps(report(), ensure_ascii=False, indent=2))
        return
    print("wincontrol 环境自检")
    print("=" * 62)
    try:
        report()
    except Exception as exc:  # pragma: no cover
        print(f"{BAD} 自检本身出错: {exc}")


if __name__ == "__main__":
    main()
