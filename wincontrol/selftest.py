"""Self-test: measure what this machine can actually read and how fast.

Run it any time:

    python -m wincontrol.selftest          # console report
    python -m wincontrol.selftest --json   # machine-readable

It answers, per running app:
  * does the app expose an accessibility tree (and how rich is it)?
  * how long does a full read take?
  * how fast is local OCR on the same screen?
  * can the control be invoked without moving the mouse?

Nothing here changes app state except one UIA menu-invoke probe, which is
skipped unless ``--actions`` is passed.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import platform
import sys
import time

from . import core, ocr, ui


def _hms(ms: int | None) -> str:
    return "-" if ms is None else f"{ms}ms"


def env_report() -> dict:
    import ctypes
    u32 = ctypes.windll.user32
    info = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "screen": [u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)],
        "virtual_screen": [u32.GetSystemMetrics(78), u32.GetSystemMetrics(79)],
        "process_dpi_aware": bool(ctypes.windll.shcore and True),
    }
    for mod in ("comtypes", "winrt-runtime"):
        try:
            m = __import__(mod.split("-")[0])
            info[mod] = getattr(m, "__version__", "installed")
        except Exception:
            info[mod] = None
    info["uia"] = ui.available()
    info["ocr"] = ocr.available()
    return info


def _locked() -> bool:
    """A locked session paints LogonUI over everything; screenshots go black."""
    try:
        from PIL import Image
        shot = core.screenshot(max_width=400)
        img = Image.open(shot["path"])
        lo, hi = img.convert("L").getextrema()
        try:
            os.remove(shot["path"])
        except OSError:
            pass
        return hi == 0 and lo == 0
    except Exception:
        return False


def window_report(limit: int = 12) -> list[dict]:
    rows = []
    wins = core.list_windows()["windows"]
    wins = [w for w in wins if w["rect"][0] > -30000][:limit]
    for w in wins:
        hwnd = w["hwnd_int"]
        row = {"title": w["title"][:46], "class": w["class"], "hwnd": w["hwnd"]}
        try:
            st = ui.ui_status(hwnd)
            row.update({"usable": st.get("usable"), "nodes": st.get("nodes"),
                        "named": st.get("actionable_named_controls"),
                        "read_ms": st.get("elapsed_ms")})
        except Exception as e:
            row.update({"usable": False, "error": str(e)})
        rows.append(row)
    return rows


def ocr_benchmark() -> dict:
    """"Deterministic" OCR numbers: re-run on saved screenshots when possible,
    otherwise on the live screen."""
    shots = sorted(glob.glob(os.path.join("shots", "*.png")))
    out = {"live": None, "files": []}
    try:
        shot = core.screenshot(max_width=2600)
        t0 = time.time()
        res = ocr.ocr_image(shot["path"], scale=1.0)
        out["live"] = {"size": shot["saved_size"], "lines": res["count"],
                       "ms": round((time.time() - t0) * 1000)}
        try:
            os.remove(shot["path"])
        except OSError:
            pass
    except Exception as e:
        out["live"] = {"error": str(e)}
    for p in shots[-3:]:
        try:
            t0 = time.time()
            res = ocr.ocr_image(p, scale=1.0)
            out["files"].append({"file": os.path.basename(p),
                                 "lines": res["count"],
                                 "ms": round((time.time() - t0) * 1000)})
        except Exception:
            pass
    return out


def action_probe() -> dict:
    """Invoke one menu item through UIA and confirm new controls appeared."""
    wins = [w for w in core.list_windows()["windows"]
            if "记事本" in w["title"] or "Notepad" in w["title"]]
    if not wins:
        return {"skipped": "no Notepad window"}
    hwnd = wins[0]["hwnd_int"]
    base = ui.ui_map(hwnd)
    t0 = time.time()
    r = ui.ui_click(hwnd, name="文件")
    ms = round((time.time() - t0) * 1000)
    time.sleep(0.3)
    after = ui.ui_map(hwnd)["count"]
    import ctypes
    u32 = ctypes.windll.user32
    u32.keybd_event(0x1B, 0, 0, 0)
    u32.keybd_event(0x1B, 0, 2, 0)
    return {"ok": r.get("ok"), "method": r.get("method"), "ms": ms,
            "controls_before": base["count"], "controls_after": after,
            "menu_opened": after > base["count"]}


def phone_report() -> dict:
    """Android side: is adb there, is a device attached, what does it say."""
    try:
        from . import phone as ph

        adb = ph.adb_path()
        devs = ph.devices()
        online = [d for d in devs if d["state"] == "device"]
        out: dict = {"adb": adb, "devices": devs, "connected": bool(online)}
        if online:
            st = ph.status(online[0]["serial"])
            out.update({"model": st["model"], "android": st["android"],
                        "screen": st["screen"], "focus": st["focus"],
                        "awake": st["awake"], "adbkeyboard": st["adbkeyboard"]})
            try:
                t0 = time.time()
                m = ph.ui(online[0]["serial"], limit=600)
                out["ui_controls"] = m["count"]
                out["ui_ms"] = round((time.time() - t0) * 1000)
            except Exception as e:  # noqa: BLE001
                out["ui_error"] = str(e)[:160]
        return out
    except Exception as e:  # noqa: BLE001
        return {"adb": None, "connected": False, "error": str(e)[:160]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="wincontrol.selftest")
    ap.add_argument("--json", action="store_true", help="print JSON only")
    ap.add_argument("--actions", action="store_true",
                    help="also run a UIA invoke probe (opens/closes a menu)")
    args = ap.parse_args(argv)

    env = env_report()
    locked = _locked()
    rows = window_report()
    bench = ocr_benchmark()
    ph = phone_report()
    report = {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "env": env,
              "locked_session": locked, "windows": rows, "ocr": bench,
              "phone": ph}
    if args.actions:
        report["action_probe"] = action_probe()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0

    print("=" * 78)
    print(f"wincontrol self-test   {report['when']}")
    print("=" * 78)
    print(f"python      {env['python']}   screen {env['screen'][0]}x{env['screen'][1]}"
          f"   virtual {env['virtual_screen'][0]}x{env['virtual_screen'][1]}")
    print(f"uia         {env['uia'].get('available')}  {env['uia'].get('backend', '')}")
    o = env["ocr"]
    print(f"ocr         {o.get('available')}  languages={o.get('languages')}"
          f"  {o.get('error', '')[:60]}")
    if locked:
        print("session     LOCKED — windows are not painted; pixel reads are black")
    print()
    print(f"{'window':<48}{'tree':>6}{'nodes':>7}{'named':>7}{'read':>8}")
    print("-" * 78)
    for r in rows:
        print(f"{r['title'][:46]:<48}{'yes' if r.get('usable') else 'no':>6}"
              f"{r.get('nodes', 0):>7}{r.get('named', 0):>7}"
              f"{_hms(r.get('read_ms')):>8}")
    print()
    print("local OCR (Windows.Media.Ocr)")
    for k, v in (("live screen", bench["live"]),):
        if v and "error" not in v:
            print(f"  {k:<20} {v['size'][0]}x{v['size'][1]}  {v['lines']:>4} lines"
                  f"  {v['ms']:>5} ms")
        elif v:
            print(f"  {k:<20} error: {v['error'][:50]}")
    for f in bench["files"]:
        print(f"  {f['file']:<20} {f['lines']:>4} lines  {f['ms']:>5} ms")
    print()
    if ph.get("connected"):
        print(f"android     {ph.get('model')}  Android {ph.get('android')}  "
              f"{ph['screen']['width']}x{ph['screen']['height']}  "
              f"awake={ph.get('awake')}")
        if "ui_controls" in ph:
            print(f"phone tree  {ph['ui_controls']} controls  {ph['ui_ms']} ms"
                  f"   focus={ph.get('focus') or '-'}")
        elif ph.get("ui_error"):
            print(f"phone tree  unreadable: {ph['ui_error'][:90]}")
        print(f"adbkeyboard {'installed' if ph.get('adbkeyboard') else 'not installed (Chinese input needs it)'}")
    elif ph.get("adb"):
        print(f"android     adb ok, no device attached  ({ph['adb']})")
    else:
        print(f"android     adb unavailable: {ph.get('error')}")
    if "action_probe" in report:
        a = report["action_probe"]
        print()
        print(f"action probe: ok={a.get('ok')} method={a.get('method')} "
              f"{a.get('ms')}ms controls {a.get('controls_before')}"
              f" -> {a.get('controls_after')} menu_opened={a.get('menu_opened')}")
    out = os.path.join("shots", f"selftest_{time.strftime('%Y%m%d_%H%M%S')}.json")
    try:
        os.makedirs("shots", exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
        print(f"\nreport saved: {out}")
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
