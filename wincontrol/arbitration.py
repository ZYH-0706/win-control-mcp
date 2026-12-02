"""Input arbitration layer — the key to 'AI operations without stealing your mouse'.

Design:
  * READ tools (perception/file parsing) never touch the mouse and run freely.
  * WRITE tools (click/move/type/hotkey) go through arbitration:
      - A global kill-switch hotkey (Ctrl+Alt+Shift+Backspace) pauses ALL writes.
      - User mouse activity detection: if the cursor moved recently, writes are
        deferred until the user has been idle for `idle_threshold` seconds.
      - Each write checks an interrupt flag between atomic steps.
  * All state is observable so the panel can show what the AI is doing.

This module is deliberately dependency-free (ctypes only) so the daemon can
run in the background with minimal footprint.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
import time
from typing import Any, Callable

u32 = ctypes.windll.user32

# Virtual key codes
VK_CONTROL = 0x11
VK_MENU = 0x12       # Alt
VK_SHIFT = 0x10
VK_BACK = 0x08
VK_PAUSE = 0x13

# Hotkey id for the global emergency stop
_HOTKEY_ID = 0xB0B
WM_HOTKEY = 0x0312
MOD_CTRL = 0x0002
MOD_ALT = 0x0001
MOD_SHIFT = 0x0004


class ArbitrationState:
    """Singleton holding all arbitration state."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.paused = False                 # kill-switch: blocks all writes
        self.interrupted = False            # one-shot interrupt for current task
        self.last_user_input = time.time()  # timestamp of detected user mouse activity
        self.user_moves_seen = 0            # how many times real user motion was detected
        self.idle_threshold = 0.8           # seconds of user idle before AI may write
        self.enabled = True                 # master switch for arbitration
        self.current_task = ""              # description of the running task
        self.current_step = ""              # description of the current step
        self.running = False                # whether a task is in progress
        self._last_cursor = None            # last observed cursor position
        self._self_moving = False           # True while daemon itself moves cursor
        self._total_writes = 0
        self._total_reads = 0
        self._total_blocked = 0
        self._hotkey_registered = False
        self._listener_thread = None
        self._stop_event = threading.Event()

    # ---- statistics -------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "paused": self.paused,
                "interrupted": self.interrupted,
                "arbitration_enabled": self.enabled,
                "user_idle_seconds": round(time.time() - self.last_user_input, 2),
                "user_moves_seen": self.user_moves_seen,
                "idle_threshold": self.idle_threshold,
                "running": self.running,
                "current_task": self.current_task,
                "current_step": self.current_step,
                "writes": self._total_writes,
                "reads": self._total_reads,
                "blocked": self._total_blocked,
                "hotkey_registered": self._hotkey_registered,
                "hotkey": "Ctrl+Alt+Shift+Backspace",
            }

    def count_read(self) -> None:
        with self._lock:
            self._total_reads += 1

    def count_write(self) -> None:
        with self._lock:
            self._total_writes += 1

    def count_blocked(self) -> None:
        with self._lock:
            self._total_blocked += 1

    # ---- task lifecycle ---------------------------------------------------
    def begin_task(self, name: str) -> None:
        with self._lock:
            self.running = True
            self.current_task = name
            self.current_step = ""
            self.interrupted = False

    def set_step(self, step: str) -> None:
        with self._lock:
            self.current_step = step

    def end_task(self) -> None:
        with self._lock:
            self.running = False
            self.current_task = ""
            self.current_step = ""
            self.interrupted = False

    # ---- control ----------------------------------------------------------
    def pause(self) -> None:
        """Emergency stop: block all writes until resumed."""
        with self._lock:
            self.paused = True
            self.interrupted = True

    def resume(self) -> None:
        with self._lock:
            self.paused = False
            self.interrupted = False

    def interrupt(self) -> None:
        """Interrupt the current task (one shot)."""
        with self._lock:
            self.interrupted = True

    def is_interrupted(self) -> bool:
        with self._lock:
            return self.interrupted

    def set_enabled(self, value: bool) -> None:
        with self._lock:
            self.enabled = value

    def set_idle_threshold(self, seconds: float) -> None:
        with self._lock:
            self.idle_threshold = max(0.0, float(seconds))

    # ---- user activity detection -----------------------------------------
    def _poll_cursor(self) -> None:
        """Background thread sampling cursor position to detect user activity."""
        while not self._stop_event.is_set():
            pt = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            pos = (pt.x, pt.y)
            with self._lock:
                if self._last_cursor is not None:
                    dx = pos[0] - self._last_cursor[0]
                    dy = pos[1] - self._last_cursor[1]
                    # Ignore sub-pixel jitter / tiny vibrations (< 3px total)
                    moved = (dx * dx + dy * dy) >= 9
                    if moved and not self._self_moving:
                        self.last_user_input = time.time()
                        self.user_moves_seen += 1
                self._last_cursor = pos
            self._stop_event.wait(0.05)  # 20 Hz sampling

    def mark_self_moving(self, value: bool) -> None:
        with self._lock:
            self._self_moving = value

    def user_is_active(self) -> bool:
        with self._lock:
            if not self.enabled:
                return False
            return (time.time() - self.last_user_input) < self.idle_threshold

    # ---- the gate ---------------------------------------------------------
    def gate(self, block_if_user_active: bool = True) -> bool:
        """Check whether a write operation may proceed.

        Returns True if allowed. Increments blocked counter otherwise.
        """
        with self._lock:
            if self.paused:
                self._total_blocked += 1
                return False
            if self.interrupted:
                self._total_blocked += 1
                return False
            if block_if_user_active and self.enabled:
                if (time.time() - self.last_user_input) < self.idle_threshold:
                    self._total_blocked += 1
                    return False
        return True

    # ---- global hotkey ----------------------------------------------------
    def register_hotkey(self) -> bool:
        """Register Ctrl+Alt+Shift+Backspace as a global emergency stop."""
        try:
            ok = u32.RegisterHotKey(None, _HOTKEY_ID,
                                    MOD_CTRL | MOD_ALT | MOD_SHIFT, VK_BACK)
            if ok:
                self._hotkey_registered = True
                self._start_hotkey_listener()
            return bool(ok)
        except Exception:
            return False

    def _start_hotkey_listener(self) -> None:
        def listen() -> None:
            msg = wintypes.MSG()
            while not self._stop_event.is_set():
                ret = u32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == WM_HOTKEY and msg.wParam == _HOTKEY_ID:
                    self.pause()
            # unregister on exit
            try:
                u32.UnregisterHotKey(None, _HOTKEY_ID)
            except Exception:
                pass

        t = threading.Thread(target=listen, daemon=True, name="hotkey-listener")
        t.start()
        self._listener_thread = t

    def start(self) -> None:
        """Start cursor monitoring. Call once at daemon startup."""
        if self._listener_thread is None:
            t = threading.Thread(target=self._poll_cursor, daemon=True, name="cursor-monitor")
            t.start()
            self._listener_thread = t

    def shutdown(self) -> None:
        self._stop_event.set()
        try:
            u32.UnregisterHotKey(None, _HOTKEY_ID)
        except Exception:
            pass


# Global singleton
STATE = ArbitrationState()


def read_guard(fn: Callable) -> Callable:
    """Decorator: mark a function as a read operation (no mouse, always allowed)."""
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        STATE.count_read()
        return fn(*args, **kwargs)
    wrapper.__name__ = getattr(fn, "__name__", "read")
    wrapper.__doc__ = fn.__doc__
    return wrapper


def write_guard(block_if_user_active: bool = True) -> Callable:
    """Decorator: gate a write operation through arbitration."""
    def decorator(fn: Callable) -> Callable:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not STATE.gate(block_if_user_active):
                return {"skipped": True,
                        "reason": "blocked by arbitration (paused/interrupted/user active)",
                        "tool": getattr(fn, "__name__", "write")}
            STATE.count_write()
            return fn(*args, **kwargs)
        wrapper.__name__ = getattr(fn, "__name__", "write")
        wrapper.__doc__ = fn.__doc__
        return wrapper
    return decorator
