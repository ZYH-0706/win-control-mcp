"""End-to-end demo: perceive -> decide -> act -> verify.

This mirrors the workflow the agent used in the real session:
  1. Re-perceive (foreground + screenshot) instead of trusting stale state.
  2. Locate the target window by title/HWND, not by blind coordinates.
  3. Act (activate + type).
  4. Verify by re-reading state and taking a new screenshot.

SAFETY: This demo ALWAYS opens a brand-new Notepad instance and types into
that. It never reuses an existing Notepad window, so it cannot modify a file
the user already has open.
"""

from __future__ import annotations

import sys
import os
import time
import subprocess

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wincontrol.core import (  # noqa: E402
    get_foreground, list_windows, activate_window, type_text,
    screenshot, screen_info,
)


def is_notepad(w: dict) -> bool:
    t = w["title"].lower()
    return "notepad" in t or "记事本" in t


def main() -> None:
    print("[1/5] Screen info")
    print("   ", screen_info())

    print("[2/5] Foreground BEFORE action")
    print("   ", get_foreground())

    print("[3/5] Visible windows (before)")
    wins = list_windows()
    existing = {w["hwnd"] for w in wins["windows"] if is_notepad(w)}
    for w in wins["windows"][:8]:
        print(f"    {w['hwnd']}  {w['title'][:60]}")

    print("[4/5] Open a FRESH Notepad and type into it")
    # Record existing notepad HWNDs, launch a new one, then pick a HWND that
    # did not exist before — this guarantees we never touch the user's files.
    subprocess.Popen(["notepad.exe"])
    time.sleep(1.8)
    wins2 = list_windows()
    fresh = [w for w in wins2["windows"] if is_notepad(w) and w["hwnd"] not in existing]
    if not fresh:
        raise RuntimeError("No new Notepad window detected")
    target = fresh[0]
    print(f"    target: {target['hwnd']} {target['title']}")
    activate_window(target["hwnd"])
    type_text("Hello from wincontrol MCP!\n这是一个真正控制电脑的演示。")

    print("[5/5] Verify: foreground AFTER + screenshot")
    print("   ", get_foreground())
    shot = screenshot(os.path.join(os.getcwd(), "demo_result.png"))
    print("    screenshot:", shot)


if __name__ == "__main__":
    main()
