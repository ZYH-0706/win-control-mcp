"""Create a Windows desktop shortcut for the wincontrol control panel.

Uses raw COM (IShellLinkW + IPersistFile) via ctypes — no pywin32 needed.
Run: python create_shortcut.py
"""
from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes, byref, POINTER, c_void_p, c_wchar_p, c_int, c_ulong

ole32 = ctypes.windll.ole32


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid(s: str) -> GUID:
    s = s.strip("{}")
    p = s.split("-")
    g = GUID()
    g.Data1 = int(p[0], 16)
    g.Data2 = int(p[1], 16)
    g.Data3 = int(p[2], 16)
    raw = bytes.fromhex(p[3]) + bytes.fromhex(p[4])
    for i, b in enumerate(raw):
        g.Data4[i] = b
    return g


CLSID_ShellLink = _guid("00021401-0000-0000-C000-000000000046")
IID_IShellLinkW = _guid("000214F9-0000-0000-C000-000000000046")
IID_IPersistFile = _guid("0000010B-0000-0000-C000-000000000046")


def _call_vtbl(ptr: c_void_p, index: int, restype, argtypes, *args):
    vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
    return proto(vtbl[index])(ptr, *args)


def create(project_dir: str, shortcut_name: str = "wincontrol 控制台") -> str:
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    icon = os.path.join(project_dir, "wincontrol", "app.ico")
    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    lnk = os.path.join(desktop, f"{shortcut_name}.lnk")

    ole32.CoInitialize(None)
    shell = c_void_p()
    hr = ole32.CoCreateInstance(byref(CLSID_ShellLink), None, 1,
                                byref(IID_IShellLinkW), byref(shell))
    if hr != 0 or not shell.value:
        raise RuntimeError(f"CoCreateInstance failed: {hr:#x}")

    HRESULT = ctypes.c_long
    _call_vtbl(shell, 20, HRESULT, [c_wchar_p], pyw)                         # SetPath
    _call_vtbl(shell, 11, HRESULT, [c_wchar_p], "-m wincontrol.webui")       # SetArguments
    _call_vtbl(shell, 9, HRESULT, [c_wchar_p], project_dir)                  # SetWorkingDirectory
    _call_vtbl(shell, 7, HRESULT, [c_wchar_p], "wincontrol - AI 电脑控制面板")  # SetDescription
    if os.path.exists(icon):
        _call_vtbl(shell, 17, HRESULT, [c_wchar_p, c_int], icon, 0)          # SetIconLocation

    persist = c_void_p()
    hr = _call_vtbl(shell, 0, HRESULT, [POINTER(GUID), POINTER(c_void_p)],
                    byref(IID_IPersistFile), byref(persist))                 # QueryInterface
    if hr != 0 or not persist.value:
        raise RuntimeError(f"QueryInterface(IPersistFile) failed: {hr:#x}")

    hr = _call_vtbl(persist, 6, HRESULT, [c_wchar_p, wintypes.BOOL],
                    os.path.abspath(lnk), 1)                                # Save
    if hr != 0:
        raise RuntimeError(f"Save failed: {hr:#x}")

    return lnk


if __name__ == "__main__":
    root = os.path.dirname(os.path.abspath(__file__))
    path = create(root)
    print(f"CREATED: {path}")
    print(f"SIZE: {os.path.getsize(path)} bytes")
