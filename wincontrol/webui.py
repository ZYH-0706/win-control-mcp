"""Browser-based control panel for wincontrol — no tkinter required.

Double-click 启动控制台.bat -> local HTTP server -> browser opens the panel.
All buttons call the exact same core functions as the MCP server.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from .core import call_tool

HERE = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(HERE, "webui.html")
SHOT_DIR = os.path.join(PROJECT_ROOT, "shots")
os.makedirs(SHOT_DIR, exist_ok=True)
PORT = 8765


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, ctype: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: dict, code: int = 200) -> None:
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                with open(HTML_PATH, "rb") as f:
                    self._send(200, "text/html; charset=utf-8", f.read())
            except Exception as e:
                self._json({"error": str(e)}, 500)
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
        if path == "/api/call":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                tool = data.get("tool", "")
                args = data.get("args", {}) or {}
                if tool == "screenshot" and args.get("path"):
                    os.makedirs(os.path.dirname(os.path.abspath(args["path"])), exist_ok=True)
                result = call_tool(tool, args)
                self._json({"ok": True, "result": result})
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
        else:
            self._json({"error": "not found"}, 404)

    def log_message(self, *_args) -> None:
        pass  # 静默，不刷屏


def main() -> None:
    # 端口被占用时自动顺延，保证双击启动永远成功
    port = PORT
    srv = None
    for candidate in range(PORT, PORT + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", candidate), Handler)
            port = candidate
            break
        except OSError:
            continue
    if srv is None:
        print(f"端口 {PORT}-{PORT + 19} 都被占用，无法启动。")
        return
    url = f"http://127.0.0.1:{port}"
    print(f"wincontrol panel running at {url}")
    print("Close this window or press Ctrl+C to stop.")
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
