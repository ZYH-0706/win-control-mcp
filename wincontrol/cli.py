"""CLI for direct testing without an MCP client.

Usage:
    python -m wincontrol.cli list
    python -m wincontrol.cli fg
    python -m wincontrol.cli shot
    python -m wincontrol.cli activate "Edge"
    python -m wincontrol.cli click 100 200
    python -m wincontrol.cli hotkey ctrl+s
    python -m wincontrol.cli type "你好"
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


def main() -> None:
    argv = sys.argv[1:]
    if not argv:
        names = ", ".join(ALIASES)
        print(f"Usage: python -m wincontrol.cli <command> [args]\nCommands: {names}")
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
