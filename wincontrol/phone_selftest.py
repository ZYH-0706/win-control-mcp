"""Offline checks for the Android backend — run this before touching a phone.

Everything here is deterministic: a hand-written uiautomator dump goes in, the
parsed rows come out. If this passes, a failure on a real device is the device
(or its ROM), not our parser.

    python -m wincontrol.phone_selftest
"""

from __future__ import annotations

import sys

from . import phone

SAMPLE = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.tencent.mm" content-desc="" clickable="false" enabled="true" focused="false" bounds="[0,0][1080,2400]">
    <node index="0" text="" resource-id="" class="android.widget.LinearLayout" package="com.tencent.mm" content-desc="" clickable="false" enabled="true" bounds="[0,80][1080,2400]">
      <node index="0" text="Re." resource-id="com.tencent.mm:id/kbq" class="android.widget.TextView" package="com.tencent.mm" content-desc="" clickable="false" enabled="true" bounds="[420,110][660,180]" />
      <node index="1" text="" resource-id="com.tencent.mm:id/back" class="android.widget.ImageButton" package="com.tencent.mm" content-desc="返回" clickable="true" enabled="true" bounds="[0,100][120,200]" />
      <node index="2" text="" resource-id="com.tencent.mm:id/bkk" class="androidx.recyclerview.widget.RecyclerView" package="com.tencent.mm" content-desc="" clickable="false" scrollable="true" enabled="true" bounds="[0,200][1080,2100]" />
      <node index="3" text="" resource-id="com.tencent.mm:id/bkk" class="android.widget.EditText" package="com.tencent.mm" content-desc="" clickable="true" enabled="true" focused="true" bounds="[120,2160][880,2300]" />
      <node index="4" text="发送" resource-id="com.tencent.mm:id/send_btn" class="android.widget.Button" package="com.tencent.mm" content-desc="" clickable="true" enabled="true" bounds="[900,2160][1060,2300]" />
      <node index="5" text="" resource-id="" class="android.view.View" package="com.tencent.mm" content-desc="" clickable="false" enabled="true" bounds="[0,0][0,0]" />
    </node>
  </node>
</hierarchy>"""


def main() -> int:
    fails = 0

    def check(name: str, ok: bool, detail: str = "") -> None:
        nonlocal fails
        print(f"{'PASS' if ok else 'FAIL'}  {name}{('  ' + detail) if detail else ''}")
        if not ok:
            fails += 1

    out = phone.ui(xml=SAMPLE)
    items = {it["text"] or it["desc"]: it for it in out["items"]}

    check("解析出 5 个有名字的控件（零面积节点被丢弃）", out["count"] == 5,
          f"实际 {out['count']}")

    send = items.get("发送")
    check("『发送』中心点 = (980, 2230)",
          send is not None and (send["x"], send["y"]) == (980, 2230),
          f"实际 {send and (send['x'], send['y'])}")
    check("『发送』标记为可点", bool(send and send["clickable"]))

    box = [it for it in out["items"] if it["class"] == "EditText"]
    check("找到输入框并标记 E(可输入)", len(box) == 1 and box[0]["editable"],
          f"实际 {len(box)}")

    back = items.get("返回")
    check("content-desc 也能当标签（返回键）", back is not None)
    check("标题『Re.』被读到", items.get("Re.") is not None)

    scroll = [it for it in out["items"] if it["scrollable"]]
    check("滚动容器标记 S", len(scroll) == 1, f"实际 {len(scroll)}")
    check("资源 id 只留后半段", send and send["id"] == "send_btn",
          f"实际 {send and send['id']}")

    only_click = phone.ui(xml=SAMPLE, clickable_only=True)
    check("clickable_only 过滤后只剩 3 个", only_click["count"] == 3,
          f"实际 {only_click['count']}")

    # taps must resolve the cached index to coordinates *before* it needs a
    # device, so we stub the two things that would touch hardware.
    sent: list[str] = []
    phone._sh = lambda cmd, ser=None, timeout=25.0: (sent.append(cmd) or "")
    phone.serial = lambda use=None: "offline"
    tapped = phone.tap(idx=1)
    check("idx=1 换算成屏幕坐标 (60,150)",
          (tapped.get("x"), tapped.get("y")) == (60, 150),
          f"{(tapped.get('x'), tapped.get('y'))}")
    check("真的下发了 input tap", sent and sent[-1] == "input tap 60 150",
          f"实际 {sent[-1] if sent else '无'}")

    # tap(text=..) deliberately re-dumps (the list may be stale), so stub the
    # dump as well and keep the whole check offline.
    phone._dump_xml = lambda ser=None, max_tries=3: SAMPLE
    by_text = phone.tap(text="发送")
    check("按文字点击落在按钮中心", (by_text["x"], by_text["y"]) == (980, 2230),
          f"{(by_text['x'], by_text['y'])}")

    print()
    print("map 输出预览：")
    print(out["map"])
    print()
    if fails:
        print(f"{fails} 项失败")
    else:
        print("全部通过")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
