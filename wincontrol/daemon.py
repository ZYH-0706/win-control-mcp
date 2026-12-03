"""Headless daemon server for wincontrol — always-on background service.

Features:
  * REST API for submitting commands and reading state/events (real-time polling).
  * Task queue executed in a worker thread; each step checks the interrupt flag.
  * Read tools never touch the mouse. Write tools go through arbitration.
  * Global emergency-stop hotkey (Ctrl+Alt+Shift+Backspace).
  * No console window when launched via pythonw.

Endpoints:
  GET  /state              -> current daemon + arbitration state
  GET  /events?since=N     -> events after sequence N (for live panel)
  POST /command            -> submit a single command (immediate)
  POST /task               -> submit a multi-step task (queued, interruptible)
  POST /interrupt          -> interrupt current task
  POST /pause | /resume    -> emergency stop / resume
  POST /config             -> arbitration config
  GET  /tools              -> list all available tools
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse, parse_qs

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from .core import call_tool, TOOL_DEFS, start_guard, stop_guard
from .reader import TOOL_DEFS as READER_DEFS, call_reader
from .ui import UI_DEFS, call_ui
from .anchors import ANCHOR_DEFS, call_anchor
from .ocr import OCR_DEFS, call_ocr
from .see import SEE_DEFS, call_see
from .phone import PHONE_DEFS, call_phone
from .arbitration import STATE

HERE = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(HERE, "daemon_panel.html")
SHOT_DIR = os.path.join(PROJECT_ROOT, "shots")
os.makedirs(SHOT_DIR, exist_ok=True)

READ_TOOLS = {
    "list_windows", "get_foreground", "screenshot", "crop_shot", "grid_shot", "screen_info",
    "guard_status",
    "read_document", "search_files",
    # accessibility-tree reads: no mouse, no screenshot
    "ui_status", "ui_tree", "ui_map", "ui_find", "ui_text", "ui_wait",
    "msaa_read",
    # local OCR reads: pixels, but no mouse and no network
    "ocr_map", "ocr_read", "ocr_find",
    # the unified "look at it" entry point
    "see",
    "anchor_get", "anchor_list",
    # phone reads: adb, no local mouse involved
    "phone_status", "phone_shot", "phone_ui", "phone_find", "phone_apps",
    "phone_ocr", "phone_wake", "phone_connect",
}
# UIA actions act on the control itself via a pattern, so they never move the
# cursor -> they must NOT be gated on user mouse activity.
UI_ACTION_TOOLS = {"ui_click", "ui_set_value", "ui_focus"}
ANCHOR_TOOLS = {"anchor_set", "anchor_delete"}
MOUSE_TOOLS = {"move", "click", "click_image", "scroll", "anchor_click",
               "ocr_click"}
# Phone actions never touch the local cursor either, so they must not be
# suppressed just because the user is moving their mouse.
PHONE_ACTION_TOOLS = {"phone_tap", "phone_swipe", "phone_long_press",
                      "phone_key", "phone_text", "phone_keyboard", "phone_open"}
READER_TOOLS = {"read_document", "search_files"}
ALL_TOOLS = {t["name"]: t for t in (TOOL_DEFS + READER_DEFS + UI_DEFS
                                    + ANCHOR_DEFS + OCR_DEFS + SEE_DEFS
                                    + PHONE_DEFS)}


class Daemon:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._events: deque[dict[str, Any]] = deque(maxlen=500)
        self._seq = 0
        self._queue: deque[dict[str, Any]] = deque()
        self._queue_event = threading.Event()
        self._worker = threading.Thread(target=self._run_queue, daemon=True, name="task-worker")
        self._worker.start()

    # ---- events -----------------------------------------------------------
    def emit(self, kind: str, message: str, **extra: Any) -> None:
        with self._lock:
            self._seq += 1
            ev = {"seq": self._seq, "t": time.time(), "kind": kind,
                  "message": message, **extra}
            self._events.append(ev)

    def events_since(self, since: int) -> list[dict[str, Any]]:
        with self._lock:
            return [e for e in self._events if e["seq"] > since]

    def state(self) -> dict[str, Any]:
        st = STATE.stats()
        with self._lock:
            st.update({
                "queue_length": len(self._queue),
                "event_seq": self._seq,
                "tools": sorted(ALL_TOOLS.keys()),
            })
        return st

    # ---- dispatch ---------------------------------------------------------
    def dispatch(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        start = time.time()
        self.emit("info", f"call {tool}")
        try:
            if tool in READ_TOOLS:
                STATE.set_step(f"reading: {tool}")
                STATE.count_read()
                if tool.startswith("ui_"):
                    result = call_ui(tool, args)
                elif tool.startswith("ocr_"):
                    result = call_ocr(tool, args)
                elif tool == "see":
                    result = call_see(args)
                elif tool.startswith("anchor_"):
                    result = call_anchor(tool, args)
                elif tool in READER_TOOLS:
                    result = call_reader(tool, args)
                elif tool.startswith("phone_"):
                    result = call_phone(tool, args)
                else:
                    result = call_tool(tool, args)
            elif tool in ANCHOR_TOOLS:
                if not STATE.gate(block_if_user_active=False):
                    return {"ok": False, "skipped": True,
                            "reason": "blocked by arbitration (paused/interrupted)"}
                STATE.set_step(f"anchor: {tool}")
                result = call_anchor(tool, args)
            elif tool in UI_ACTION_TOOLS:
                # Pattern-based action: precise, no cursor movement, so it is
                # only blocked by the global kill switch / interrupt, never by
                # the user merely moving the mouse.
                if not STATE.gate(block_if_user_active=False):
                    self.emit("blocked", f"{tool} blocked (paused/interrupted)", tool=tool)
                    return {"ok": False, "skipped": True,
                            "reason": "blocked by arbitration (paused/interrupted)"}
                STATE.set_step(f"acting: {tool}")
                STATE.count_write()
                result = call_ui(tool, args)
            elif tool in PHONE_ACTION_TOOLS:
                # Driving the phone never moves the local cursor, so the same
                # reasoning as UI_ACTION_TOOLS applies: only the kill switch
                # and interrupt may stop it.
                if not STATE.gate(block_if_user_active=False):
                    self.emit("blocked", f"{tool} blocked (paused/interrupted)", tool=tool)
                    return {"ok": False, "skipped": True,
                            "reason": "blocked by arbitration (paused/interrupted)"}
                STATE.set_step(f"phone: {tool}")
                STATE.count_write()
                result = call_phone(tool, args)
            else:
                # WRITE path: go through arbitration gate
                if not STATE.gate(block_if_user_active=tool in MOUSE_TOOLS):
                    self.emit("blocked", f"{tool} blocked by arbitration", tool=tool)
                    return {"ok": False, "skipped": True,
                            "reason": "blocked by arbitration (paused/interrupted/user mouse active)"}
                STATE.set_step(f"writing: {tool}")
                STATE.count_write()
                # Mark self-moving while we control the cursor so the monitor
                # doesn't mistake our own movement for user activity.
                if tool in MOUSE_TOOLS:
                    STATE.mark_self_moving(True)
                try:
                    if tool.startswith("ocr_"):
                        result = call_ocr(tool, args)
                    else:
                        result = call_tool(tool, args)
                finally:
                    if tool in MOUSE_TOOLS:
                        # Settle briefly, then clear so subsequent user motion is seen
                        time.sleep(0.15)
                        STATE.mark_self_moving(False)
            self.emit("result", f"{tool} ok", tool=tool,
                      elapsed=round(time.time() - start, 3))
            return {"ok": True, "result": result}
        except Exception as e:
            detail = traceback.format_exc(limit=3)
            self.emit("error", f"{tool} failed: {e}", tool=tool)
            return {"ok": False, "error": str(e), "detail": detail}

    # ---- queue ------------------------------------------------------------
    def submit_task(self, name: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
        with self._lock:
            task = {"name": name, "steps": steps, "id": int(time.time() * 1000)}
            self._queue.append(task)
        self._queue_event.set()
        self.emit("task", f"queued: {name}", steps=len(steps))
        return {"ok": True, "task_id": task["id"], "steps": len(steps)}

    def _run_queue(self) -> None:
        while True:
            self._queue_event.wait()
            self._queue_event.clear()
            while True:
                with self._lock:
                    if not self._queue:
                        break
                    task = self._queue.popleft()
                STATE.begin_task(task["name"])
                self.emit("task_start", f"started: {task['name']}")
                results = []
                guard_on = False
                for i, step in enumerate(task["steps"]):
                    if STATE.is_interrupted():
                        self.emit("interrupt", "task interrupted by user")
                        break
                    tool = step.get("tool", "")
                    args = step.get("args", {}) or {}
                    STATE.set_step(f"[{i+1}/{len(task['steps'])}] {tool}")
                    res = self.dispatch(tool, args)
                    results.append({"step": i + 1, "tool": tool, "result": res})
                    # Once a window is bound, keep it foreground-maximized for the
                    # rest of the sequence so the hosting IDE cannot steal focus.
                    if not guard_on and tool in ("activate_window", "set_target") and res.get("ok"):
                        start_guard()
                        guard_on = True
                        self.emit("info", "foreground guard engaged")
                    # Small yield so interrupt config can take effect between steps
                    time.sleep(0.02)
                if guard_on:
                    stop_guard()
                STATE.end_task()
                self.emit("task_done", f"finished: {task['name']}", results=len(results))


DAEMON = Daemon()


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, ctype: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: dict[str, Any], code: int = 200) -> None:
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_OPTIONS(self) -> None:
        self._send(200, "text/plain", b"")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/panel"):
            try:
                with open(HTML_PATH, "rb") as f:
                    self._send(200, "text/html; charset=utf-8", f.read())
            except Exception as e:
                self._json({"error": str(e)}, 500)
        elif path == "/state":
            self._json(DAEMON.state())
        elif path == "/events":
            since = int(parse_qs(parsed.query).get("since", ["0"])[0])
            self._json({"seq": DAEMON.state()["event_seq"],
                        "events": DAEMON.events_since(since)})
        elif path == "/tools":
            self._json({"ok": True, "tools": list(ALL_TOOLS.values())})
        elif path.startswith("/image/"):
            name = os.path.basename(path[len("/image/"):])
            fp = os.path.join(SHOT_DIR, name)
            if os.path.exists(fp):
                with open(fp, "rb") as f:
                    self._send(200, "image/png", f.read())
            else:
                self._json({"error": "not found"}, 404)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            data = self._body()
            if path == "/command":
                tool = data.get("tool", "")
                args = data.get("args", {}) or {}
                # screenshot paths need parent dirs
                if tool == "screenshot" and args.get("path"):
                    os.makedirs(os.path.dirname(os.path.abspath(args["path"])), exist_ok=True)
                self._json(DAEMON.dispatch(tool, args))
            elif path == "/task":
                self._json(DAEMON.submit_task(
                    data.get("name", "untitled task"),
                    data.get("steps", [])))
            elif path == "/interrupt":
                STATE.interrupt()
                DAEMON.emit("interrupt", "interrupt requested via API")
                self._json({"ok": True, "interrupted": True})
            elif path == "/pause":
                STATE.pause()
                DAEMON.emit("pause", "emergency pause")
                self._json({"ok": True, "paused": True})
            elif path == "/resume":
                STATE.resume()
                DAEMON.emit("resume", "resumed")
                self._json({"ok": True, "paused": False})
            elif path == "/config":
                if "idle_threshold" in data:
                    STATE.set_idle_threshold(float(data["idle_threshold"]))
                if "enabled" in data:
                    STATE.set_enabled(bool(data["enabled"]))
                self._json({"ok": True, "state": STATE.stats()})
            else:
                self._json({"error": "not found"}, 404)
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 500)

    def log_message(self, *_args: Any) -> None:
        pass


def main() -> None:
    # Start arbitration: cursor monitoring + global hotkey
    STATE.start()
    hotkey_ok = STATE.register_hotkey()

    port = 8766
    srv = None
    for candidate in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", candidate), Handler)
            port = candidate
            break
        except OSError:
            continue
    if srv is None:
        print("No available port.")
        return

    DAEMON.emit("daemon", f"daemon listening on {port}", port=port)

    # pythonw.exe has sys.stdout = None — print() would raise AttributeError
    # and kill the background service right after startup.
    def _say(msg: str) -> None:
        if sys.stdout is not None:
            try:
                print(msg, flush=True)
            except Exception:
                pass

    _say(f"wincontrol daemon running at http://127.0.0.1:{port}")
    _say(f"hotkey registered: {hotkey_ok}")
    _say(f"panel: http://127.0.0.1:{port}/panel")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STATE.shutdown()
        srv.server_close()


if __name__ == "__main__":
    main()
