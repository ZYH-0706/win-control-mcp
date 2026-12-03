"""CLI for direct testing without an MCP client.

Usage:
    python -m wincontrol.cli list
    python -m wincontrol.cli fg
    python -m wincontrol.cli shot
    python -m wincontrol.cli activate "Edge"
    python -m wincontrol.cli click 100 200
    python -m wincontrol.cli hotkey ctrl+s
    python -m wincontrol.cli type "你好"

    # Android (adb) — same ideas, different device
    wincontrol phone status
    wincontrol phone shot
    wincontrol phone ui --clickable
    wincontrol phone tap "发送"
    wincontrol phone text "你好，我是 workbuddy" --submit
    wincontrol phone connect 192.168.1.7:5555
"""

from __future__ import annotations

import json
import sys

from .core import call_tool

ALIASES = {
    "list": "list_windows",
    "fg": "get_foreground",
    "shot": "screenshot",
    "info": "screen_info",
    "activate": "activate_window",
    "close": "close_window",
    "move": "move",
    "click": "click",
    "scroll": "scroll",
    "hotkey": "hotkey",
    "type": "type_text",
    "launch": "launch_app",
}

PHONE_HELP = """用法：wincontrol phone <命令> [参数]

  status                      手机是否连上 / 型号 / 分辨率 / 当前前台应用
  setup [配对码]               一键连接：自动找手机、自动配对、自动转无线
  connect <IP:端口>            无线调试连接（先 pair 再 connect）
  pair <IP:端口> <配对码>      首次无线配对
  shot [保存路径]              原生分辨率截图
  ui [--clickable] [--all]     读界面控件树（默认只列有名字的）
  find <文字>                  按文字找控件
  tap <x> <y>                  按坐标点
  tap idx=<n>                  按上次 ui 的编号点（不用算坐标）
  tap "<文字>"                 按可见文字点
  tapcolor green [--dry]       按颜色点按钮（微信发送键是白字绿底，OCR 读不出）
  swipe <x1> <y1> <x2> <y2> [ms]
  key <home|back|enter|...>    按键
  text "<内容>" [--submit] [--clear]
  say "联系人" "内容" [--dry]   一条命令跑完：找聊天→打字→发送→回读确认
  ocr                          界面读不出树时用本地 OCR 兜底
  wake                         点亮并解锁
  apps [关键字]                已安装第三方应用
  open <包名或片段>            把应用调到前台
  keyboard                     安装 ADBKeyboard（打中文才需要）
"""


def _phone_cli(argv: list[str]) -> None:
    from . import phone

    if not argv or argv[0] in ("help", "-h", "--help"):
        print(PHONE_HELP)
        return
    cmd, rest = argv[0], argv[1:]
    flags = {a.lstrip("-") for a in rest if a.startswith("--")}
    rest = [a for a in rest if not a.startswith("--")]
    kv = {}
    for a in list(rest):
        if "=" in a:
            k, v = a.split("=", 1)
            if k in ("idx", "limit", "scale", "serial", "wait", "ms", "x", "y"):
                kv[k] = _coerce(v)
                rest.remove(a)

    try:
        if cmd in ("status", "st"):
            out = phone.status(kv.get("serial"))
            print(f"设备    {out['serial']}  {out['brand']} {out['model']}")
            print(f"系统    Android {out['android']} (SDK {out['sdk']})")
            print(f"屏幕    {out['screen']['width']}x{out['screen']['height']}   "
                  f"{out['density']}")
            print(f"亮屏    {out['awake']}    前台 {out['focus'] or '-'}")
            print(f"输入法  {out['keyboard'] or '-'}"
                  f"{'  ✓ADBKeyboard 已装' if out['adbkeyboard'] else '  （未装 ADBKeyboard，打不了中文）'}")
            print(f"adb     {out['adb']}")
        elif cmd == "connect":
            print(json.dumps(phone.connect(address=rest[0] if rest else None,
                                           pair=kv.get("pair"),
                                           code=kv.get("code")),
                             ensure_ascii=False, indent=2))
        elif cmd == "setup":
            from .phone_setup import setup
            out = setup(code=rest[0] if rest else None,
                        address=rest[1] if len(rest) > 1 else None)
            if not out.get("ok"):
                sys.exit(1)
        elif cmd == "pair":
            print(json.dumps(phone.connect(pair=rest[0], code=rest[1]),
                             ensure_ascii=False, indent=2))
        elif cmd == "shot":
            out = phone.screenshot(rest[0] if rest else None)
            print(f"{out['image']}  {out['width']}x{out['height']}  "
                  f"{out['bytes'] // 1024}KB  {out['elapsed_ms']}ms")
        elif cmd == "ui":
            out = phone.ui(clickable_only="clickable" in flags,
                           named_only="all" not in flags,
                           limit=kv.get("limit", 400))
            print(out["map"] or "（这一屏没有任何带名字的控件）")
            print(f"\n{out['count']} 个控件，{out['elapsed_ms']}ms")
        elif cmd == "find":
            hits = phone.find(rest[0])
            if not hits:
                print("没找到")
            for h in hits[:20]:
                print(f"@{h['x']},{h['y']}  {h['class']}  "
                      f"{h['text'] or h['desc']}  id={h['id']}")
        elif cmd == "tapcolor":
            print(json.dumps(phone.tap_color(rest[0] if rest else "green",
                                             dry_run="dry" in flags),
                             ensure_ascii=False))
        elif cmd == "tap":
            if "idx" in kv:
                print(json.dumps(phone.tap(idx=kv["idx"]), ensure_ascii=False))
            elif len(rest) >= 2 and rest[0].lstrip("-").isdigit():
                print(json.dumps(phone.tap(int(rest[0]), int(rest[1])),
                                 ensure_ascii=False))
            elif rest:
                print(json.dumps(phone.tap(text=rest[0]), ensure_ascii=False))
            else:
                print("要 x y / idx=n / \"文字\"")
        elif cmd == "swipe":
            print(json.dumps(phone.swipe(int(rest[0]), int(rest[1]),
                                         int(rest[2]), int(rest[3]),
                                         int(rest[4]) if len(rest) > 4 else 300),
                             ensure_ascii=False))
        elif cmd == "key":
            print(json.dumps(phone.key(rest[0]), ensure_ascii=False))
        elif cmd == "text":
            print(json.dumps(phone.text(rest[0], submit="submit" in flags,
                                        clear="clear" in flags,
                                        x=kv.get("x"), y=kv.get("y")),
                             ensure_ascii=False))
        elif cmd == "ocr":
            out = phone.ocr(scale=kv.get("scale", 1.0))
            print(out["map"] or "（没识别到文字）")
            print(f"\n{out['count']} 行，{out['elapsed_ms']}ms")
        elif cmd == "wake":
            print(json.dumps(phone.wake(), ensure_ascii=False))
        elif cmd == "apps":
            out = phone.apps(filter=rest[0] if rest else None)
            print(f"{out['count']} 个：")
            print("\n".join(out["packages"]))
        elif cmd == "open":
            print(json.dumps(phone.open_app(rest[0]), ensure_ascii=False))
        elif cmd == "say":
            from .phone_flow import say
            if len(rest) < 2:
                print('用法：phone say "联系人" "要说的话"  [--dry 只打字不发送]')
                sys.exit(2)
            out = say(rest[0], " ".join(rest[1:]),
                      send="dry" not in flags)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            if not out.get("ok"):
                sys.exit(1)
        elif cmd == "keyboard":
            print(json.dumps(phone.install_keyboard(), ensure_ascii=False))
        else:
            print(f"不认识的命令：{cmd}\n\n{PHONE_HELP}")
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


def main() -> None:
    argv = sys.argv[1:]
    if argv and argv[0] in ("phone", "ph", "手机"):
        _phone_cli(argv[1:])
        return
    if not argv:
        names = ", ".join(ALIASES)
        print(f"Usage: python -m wincontrol.cli <command> [args]\nCommands: {names}"
              f"\n       python -m wincontrol.cli phone <status|ui|tap|text|...>")
        return
    cmd = argv[0]
    name = ALIASES.get(cmd, cmd)
    args: list = []
    kwargs: dict = {}
    for a in argv[1:]:
        if "=" in a:
            k, v = a.split("=", 1)
            kwargs[k] = _coerce(v)
        else:
            args.append(_coerce(a))
    if name == "activate_window" and args:
        kwargs["window"] = args[0]
    elif name == "close_window" and args:
        kwargs["window"] = args[0]
    elif name == "move" and len(args) >= 2:
        kwargs = {"x": args[0], "y": args[1]}
    elif name == "click" and len(args) >= 2:
        kwargs = {"x": args[0], "y": args[1]}
        if len(args) > 2:
            kwargs["button"] = args[2]
    elif name == "scroll" and len(args) >= 3:
        kwargs = {"x": args[0], "y": args[1], "amount": args[2]}
    elif name == "hotkey" and args:
        kwargs["combo"] = args[0]
    elif name == "type_text" and args:
        kwargs["text"] = args[0]
    elif name == "launch_app" and args:
        kwargs["target"] = args[0]
    elif name == "screenshot" and args:
        kwargs["path"] = args[0]

    try:
        out = call_tool(name, kwargs)
        print(json.dumps(out, ensure_ascii=False, indent=2))
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


def _coerce(v: str):
    low = v.lower()
    if low in ("true", "false"):
        return low == "true"
    try:
        return int(v)
    except ValueError:
        return v


if __name__ == "__main__":
    main()
