"""wincontrol 图形控制面板。

双击即可使用，所有 MCP 工具都封装成了按钮。
AI 通过 MCP 调用的底层函数和这里的按钮完全一致（都来自 core.py）。
"""
from __future__ import annotations

import os
import sys
import time
import subprocess
from datetime import datetime

import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from wincontrol.core import (
    list_windows, get_foreground, screenshot, screen_info,
    activate_window, close_window, click, hotkey, type_text, launch_app,
)

SHOT_DIR = os.path.join(PROJECT_ROOT, "shots")


class WinControlApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("wincontrol 控制台  ·  AI 电脑控制")
        self.root.geometry("1080x760")
        self.root.minsize(920, 660)

        icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.ico")
        if os.path.exists(icon):
            try:
                self.root.iconbitmap(icon)
            except Exception:
                pass

        self.window_map: dict[str, str] = {}
        self.fg_text = tk.StringVar(value="检测中…")
        self.target_var = tk.StringVar()
        self.text_var = tk.StringVar()
        self.hotkey_var = tk.StringVar(value="ctrl+s")
        self.x_var = tk.StringVar(value="960")
        self.y_var = tk.StringVar(value="540")
        self.app_var = tk.StringVar(value="notepad.exe")

        self._build_ui()
        self.refresh_windows()
        self._log("控制台已启动。选中目标窗口后，右侧按钮即可操作它。")
        self._tick()

    # ---------- UI ----------
    def _build_ui(self) -> None:
        st = ttk.Style()
        try:
            st.theme_use("clam")
        except Exception:
            pass
        st.configure("Title.TLabel", font=("Microsoft YaHei UI", 17, "bold"), foreground="#2c3e50")
        st.configure("Sub.TLabel", font=("Microsoft YaHei UI", 9), foreground="#7f8c8d")
        st.configure("Live.TLabel", font=("Microsoft YaHei UI", 10, "bold"), foreground="#16a085")
        st.configure("TButton", font=("Microsoft YaHei UI", 10), padding=6)
        st.configure("TEntry", font=("Microsoft YaHei UI", 10))
        st.configure("TLabel", font=("Microsoft YaHei UI", 10))

        top = ttk.Frame(self.root, padding=(18, 14, 18, 6))
        top.pack(fill=tk.X)
        ttk.Label(top, text="wincontrol 控制台", style="Title.TLabel").pack(anchor=tk.W)
        ttk.Label(top, text="AI 电脑控制 · 每个按钮调用的正是 MCP 工具", style="Sub.TLabel").pack(anchor=tk.W, pady=(2, 8))
        ttk.Label(top, textvariable=self.fg_text, style="Live.TLabel").pack(anchor=tk.W)

        main = ttk.Frame(self.root, padding=(18, 10, 18, 16))
        main.pack(fill=tk.BOTH, expand=True)

        left = ttk.Frame(main)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 14))
        right = ttk.Frame(main)
        right.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

        # 左侧按钮分组
        g1 = ttk.LabelFrame(left, text="  感知  ", padding=10)
        g1.pack(fill=tk.X, pady=(0, 10))
        ttk.Button(g1, text="📷  截屏并打开", command=self.on_shot, width=23).pack(pady=3)
        ttk.Button(g1, text="🪟  刷新窗口列表", command=self.refresh_windows, width=23).pack(pady=3)
        ttk.Button(g1, text="ℹ️  屏幕信息", command=self.on_info, width=23).pack(pady=3)

        g2 = ttk.LabelFrame(left, text="  窗口控制  ", padding=10)
        g2.pack(fill=tk.X, pady=(0, 10))
        ttk.Button(g2, text="🎯  激活选中窗口", command=self.on_activate, width=23).pack(pady=3)
        ttk.Button(g2, text="📝  演示：新记事本打字", command=self.on_demo, width=23).pack(pady=3)
        ttk.Button(g2, text="❌  关闭选中窗口", command=self.on_close, width=23).pack(pady=3)

        g3 = ttk.LabelFrame(left, text="  输入控制  ", padding=10)
        g3.pack(fill=tk.X, pady=(0, 10))
        ttk.Button(g3, text="⌨️  发送文字", command=self.on_type, width=23).pack(pady=3)
        ttk.Button(g3, text="🔑  执行快捷键", command=self.on_hotkey, width=23).pack(pady=3)
        ttk.Button(g3, text="🖱️  鼠标点击", command=self.on_click, width=23).pack(pady=3)

        g4 = ttk.LabelFrame(left, text="  系统  ", padding=10)
        g4.pack(fill=tk.X)
        ttk.Button(g4, text="🚀  启动应用", command=self.on_launch, width=23).pack(pady=3)

        # 右侧：目标窗口
        tf = ttk.LabelFrame(right, text="  目标窗口（操作前先选中）  ", padding=10)
        tf.pack(fill=tk.X, pady=(0, 10))
        self.target_combo = ttk.Combobox(tf, textvariable=self.target_var, state="readonly")
        self.target_combo.pack(fill=tk.X)

        # 右侧：参数输入
        pf = ttk.LabelFrame(right, text="  参数  ", padding=10)
        pf.pack(fill=tk.X, pady=(0, 10))
        self._param_row(pf, "文字：", self.text_var)
        self._param_row(pf, "快捷键：", self.hotkey_var)
        self._param_row(pf, "坐标 X：", self.x_var)
        self._param_row(pf, "坐标 Y：", self.y_var)
        self._param_row(pf, "应用：", self.app_var)

        # 右侧：日志
        lf = ttk.LabelFrame(right, text="  执行日志  ", padding=10)
        lf.pack(fill=tk.BOTH, expand=True)
        self.log_text = scrolledtext.ScrolledText(lf, font=("Consolas", 10), wrap=tk.WORD)
        self.log_text.pack(fill=tk.BOTH, expand=True)
        btn_bar = ttk.Frame(lf)
        btn_bar.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(btn_bar, text="清空日志", command=self.on_clear_log).pack(side=tk.RIGHT)

    def _param_row(self, parent: ttk.Frame, label: str, var: tk.StringVar) -> None:
        row = ttk.Frame(parent)
        row.pack(fill=tk.X, pady=3)
        ttk.Label(row, text=label, width=10).pack(side=tk.LEFT)
        ttk.Entry(row, textvariable=var).pack(side=tk.LEFT, fill=tk.X, expand=True)

    # ---------- 日志 ----------
    def _log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_text.insert(tk.END, f"[{ts}] {msg}\n")
        self.log_text.see(tk.END)

    def on_clear_log(self) -> None:
        self.log_text.delete("1.0", tk.END)

    # ---------- 状态 ----------
    def _tick(self) -> None:
        try:
            fg = get_foreground()
            title = fg.get("title") or "(无标题)"
            self.fg_text.set(f"● 当前前台：{title}  [{fg['hwnd']}]")
        except Exception:
            pass
        self.root.after(1200, self._tick)

    def _hwnd(self) -> str | None:
        return self.window_map.get(self.target_var.get())

    def refresh_windows(self) -> None:
        wins = list_windows()["windows"]
        self.window_map = {}
        labels = []
        for w in wins:
            if "wincontrol 控制台" in w["title"]:
                continue  # 不让自己成为操作目标
            label = f'{w["hwnd"]}  {w["title"][:64]}'
            self.window_map[label] = w["hwnd"]
            labels.append(label)
        self.target_combo["values"] = labels
        if labels:
            fg = get_foreground()
            match = next((l for l in labels if l.startswith(fg["hwnd"])), None)
            self.target_var.set(match or labels[0])
        self._log(f"窗口列表已刷新，共 {len(labels)} 个窗口")

    # ---------- 工具按钮 ----------
    def on_shot(self) -> None:
        try:
            os.makedirs(SHOT_DIR, exist_ok=True)
            p = os.path.join(SHOT_DIR, f"shot_{datetime.now():%Y%m%d_%H%M%S}.png")
            r = screenshot(p, max_width=2000)
            self._log(f"截图已保存：{r['path']}（原始 {r['original_size']}）")
            subprocess.Popen(["explorer.exe", os.path.normpath(r["path"])])
        except Exception as e:
            self._log(f"截图失败：{e}")

    def on_info(self) -> None:
        try:
            self._log(f"屏幕信息：{screen_info()}")
        except Exception as e:
            self._log(f"读取失败：{e}")

    def on_activate(self) -> None:
        hwnd = self._hwnd()
        if not hwnd:
            self._log("请先在上方选中一个目标窗口")
            return
        try:
            r = activate_window(hwnd)
            self._log(f"已激活：{r['title']}（前台={r['foreground']}）")
        except Exception as e:
            self._log(f"激活失败：{e}")

    def on_demo(self) -> None:
        def is_notepad(w: dict) -> bool:
            t = w["title"].lower()
            return "notepad" in t or "记事本" in t

        try:
            existing = {w["hwnd"] for w in list_windows()["windows"] if is_notepad(w)}
            subprocess.Popen(["notepad.exe"])
            time.sleep(1.6)
            fresh = [w for w in list_windows()["windows"] if is_notepad(w) and w["hwnd"] not in existing]
            if not fresh:
                self._log("未检测到新记事本窗口")
                return
            target = fresh[0]
            activate_window(target["hwnd"])
            type_text("Hello from wincontrol MCP!\n这是从图形控制面板发出的演示。")
            self._log(f"演示完成：已在 {target['hwnd']} 写入中英文内容")
            self.refresh_windows()
        except Exception as e:
            self._log(f"演示失败：{e}")

    def on_close(self) -> None:
        hwnd = self._hwnd()
        if not hwnd:
            self._log("请先选中目标窗口")
            return
        disp = self.target_var.get()
        if not messagebox.askyesno("确认关闭", f"确定关闭这个窗口吗？\n\n{disp}\n\n未保存的内容可能丢失。"):
            return
        try:
            r = close_window(hwnd)
            self._log(f"已关闭：{r['closed']}")
            self.refresh_windows()
        except Exception as e:
            self._log(f"关闭失败：{e}")

    def on_type(self) -> None:
        hwnd = self._hwnd()
        text = self.text_var.get()
        if not text:
            self._log("请先在“文字”框里填写内容")
            return
        if not hwnd:
            self._log("请先选中目标窗口")
            return
        try:
            activate_window(hwnd)
            time.sleep(0.3)
            type_text(text)
            self._log(f"已向 {hwnd} 输入 {len(text)} 个字符")
        except Exception as e:
            self._log(f"输入失败：{e}")

    def on_hotkey(self) -> None:
        hwnd = self._hwnd()
        combo = self.hotkey_var.get().strip()
        if not hwnd:
            self._log("请先选中目标窗口")
            return
        try:
            activate_window(hwnd)
            time.sleep(0.3)
            hotkey(combo)
            self._log(f"已在 {hwnd} 执行快捷键：{combo}")
        except Exception as e:
            self._log(f"快捷键失败：{e}")

    def on_click(self) -> None:
        try:
            x, y = int(self.x_var.get()), int(self.y_var.get())
        except ValueError:
            self._log("坐标必须是数字")
            return
        try:
            click(x, y)
            self._log(f"已点击屏幕坐标 ({x}, {y})")
        except Exception as e:
            self._log(f"点击失败：{e}")

    def on_launch(self) -> None:
        target = self.app_var.get().strip()
        if not target:
            return
        try:
            r = launch_app(target)
            self._log(f"启动 {target}：{r}")
            time.sleep(1.0)
            self.refresh_windows()
        except Exception as e:
            self._log(f"启动失败：{e}")


def main() -> None:
    root = tk.Tk()
    WinControlApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
