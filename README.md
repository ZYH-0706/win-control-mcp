# wincontrol

> A lightweight, open-source Windows computer-use MCP server.
> 让 AI 真正控制 Windows 电脑——最小依赖，句柄优先，可审计。

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

📖 **中文使用说明书**：[docs/使用说明书.html](docs/使用说明书.html)（含界面截图、每个按钮用法、实战例子、安全须知、FAQ）

## 🆕 v0.6 安卓手机：同一套思路，换了个操作系统

Windows 那套靠 UI Automation 读控件树；手机上 Adb 提供了完全对应的三件套，
所以 `wincontrol phone ...` 是把同一件事在安卓上再做一遍，**不是录屏 + 视觉猜坐标**：

| 要做的事 | Windows | Android（新增） |
|---|---|---|
| 看屏幕 | `screenshot` | `phone_shot`（`screencap` 原生分辨率） |
| 读界面 | `ui_map`（UIA 控件树） | `phone_ui`（`uiautomator dump`） |
| 点 | `ui_click(idx)` | `phone_tap(idx=..)` |
| 打字 | `type_text` | `phone_text`（中文走 ADBKeyboard 注入） |
| 读不到时 | 本地 OCR | `phone_ocr`（同一套 Windows.Media.Ocr） |

```bash
wincontrol phone status                 # 连上没有／型号／分辨率／当前前台 App
wincontrol phone ui --clickable         # 这一屏哪些东西能点
wincontrol phone tap "发送"              # 按文字点，不写坐标
wincontrol phone text "你好" --submit    # 输入并回车
wincontrol phone open com.tencent.mm    # 把微信调到前台
wincontrol phone say "王小明" "在路上"   # 一条命令跑完全程：找人→打字→发送→回读确认
```

### 为什么是 `say` 而不是一串小命令（都是量出来的）

第一版把"发一条微信"拆成十几个小命令，一次要 **5 分钟**。慢的不是某一步，
是四件事叠在一起：

| 浪费 | 实测 | 改法 | 现在 |
|---|---|---|---|
| 看一屏用 `uiautomator dump` | 2500–5700 ms | 一律改成截图 + 本地 OCR | ~1500 ms |
| 每步都要重新解析设备 | 314 ms × 十几次 | 结果缓存 15 秒，断线即失效 | ~0 |
| 启动应用用 `monkey` | 7029 ms | `am start` + 已在前台就跳过 | 778 ms |
| 为了读前台再调 `status()` | 4230 ms | 只读 `dumpsys window` 的一行 | ~350 ms |
| 清通知栏两次往返 | 1628 ms | 合成一条 shell | 1012 ms |

再加上两条结构性改动：**每张截图同时回答"我在哪个页面 + 输入框在哪 +
字有没有进去"**（原来一个截图只答一个问题），以及**每一步都回读校验、失败只重试
那一步**（原来是失败就整条重来、还要我人工判断）。

结果：同一条消息 **36 s → 12–20 s**，一次成功，全程有回读证据。
`python -m wincontrol.phone_selftest` 12 项离线断言仍全过。

这套骨架是**通用的**，不含任何微信专属逻辑：读一屏 → 判断在哪 → 点一下 → 回读。
微信只是第一个拿来标定的样板（它的界面最难：无障碍树是空的、发送键是白字绿底）。

**连接方式**（手机上不用装 App，只开系统自带的调试开关）：

1. 设置 → 关于手机 → 连点「版本号」7 次 → 开发者选项
2. 开发者选项 → **USB 调试** 打开 → 插数据线（首次手机上点「允许」）
3. 想无线：开发者选项 → **无线调试** → 「使用配对码配对设备」拿到 `IP:端口` + 6 位码
   ```bash
   wincontrol phone pair 192.168.1.7:37261 123456
   wincontrol phone connect 192.168.1.7:5555
   ```

**四条实测踩出来的实话**（小米 15 + HyperOS 3.0 + Android 16 上一条条试出来的）：

- **中文打不进去是安卓的限制，不是 bug。** `adb input text` 只认 ASCII，中文要么被丢掉
  要么变成问号。解法是 ADBKeyboard（开源、17KB）：`wincontrol phone keyboard` 装上，
  之后我只在注入那一刻把输入法切过去、完事切回你原来的输入法。
- **切输入法和点输入框有严格先后：先切输入法，再点输入框。** 切换 IME 会拆掉
  `InputConnection`；如果先聚焦再切，焦点还在但连接已经没了，广播就此蒸发。
- **`am broadcast` 永远返回成功**，哪怕没人在听。所以 `phone_text` 打完一定会回读界面，
  读不到就重新聚焦再打一次（最多三次），绝不拿"命令成功"当"字打进去了"。
- **有两种界面读不到控件树，处理方式不同**：
  - *微信*这类**故意反抓取**的：整个聊天页只返回 2 个空壳节点。`phone_ui` 会自动改走
    OCR（返回里 `backend` 标成 `ocr`），一行一坐标，照样能点。这是微信，不是故障。
  - *小米便签正文*这类**自绘控件**：里面根本没有 `EditText`，自动找焦点会失败。这时用
    `phone_text("内容", x=600, y=900)` 直接给坐标。
- **通知横幅会毁掉一次输入，还会让你点错地方。** 横幅弹出时抢走焦点，广播就没人接；
  它盖住标题栏时，你点"搜索"其实点在横幅上（我点出过一次微信跳转到设置）。
  `phone_text` 注入前会先收起通知栏；重要操作前建议直接开勿扰。
- **ADBKeyboard 会被 HyperOS 当后台应用清掉。** 它死了以后 `am broadcast` 依然返回成功，
  输入框就是空的——最难查的一类失败。`phone_text` 现在每次注入前先 `ps` 确认它还活着，
  死了就自动拉起来。
- **微信的"发送"是白字绿底，OCR 读不出、控件树里也没有。** 用 `phone_tap_color("green")`
  按像素找那个绿色块再点；`dry_run=true` 可以只定位不点。

想让手机安静地让我干活，开工前先关掉勿扰之外的一切打扰：

```bash
adb shell cmd notification set_dnd on     # 干活期间别弹横幅
adb shell cmd notification set_dnd off    # 干完恢复
```

离线自检（不插手机也能跑，验证解析与坐标换算）：
`python -m wincontrol.phone_selftest`

### 小米 / 红米（HyperOS）必看的两个开关

这是实测踩出来的：**"USB 调试"打开 ≠ 能用**。HyperOS 把 adb 的能力拆成了三个开关，
少一个就有一个具体动作失效，而且报错信息看起来跟权限毫无关系：

| 你看到的现象 | 实际原因 | 要打开的开关 |
|---|---|---|
| 截图/读界面都正常，一点就报 `SecurityException: Injecting input events requires ... INJECT_EVENTS permission` | 系统禁止 adb 注入触摸事件 | 开发者选项 → **USB 调试（安全设置）** |
| 装 APK 报 `INSTALL_FAILED_USER_RESTRICTED: Install canceled by user` | 系统禁止 adb 安装应用 | 开发者选项 → **USB 安装** |

两个开关在小米上都**要求先登录小米账号**（部分机型还要插卡联网），登录后才会从灰变亮。
打开之后不用重启任何东西，下一条命令就生效。

`wincontrol phone` 已经能识别第一种情况，会把 Java 堆栈翻译成上面这句人话，不会让你去猜。

### 无线调试老是掉？三个办法，从省事到最稳

手机连上无线调试后，通知栏会出现一条**「已连接到无线调试 / 点按即可关闭无线调试功能」**——
别点它，一点就断（我实测掉过一次就是它干的）。

真掉了也不慌：**配对钥匙存在电脑里，重开无线调试不用再输配对码**。

`wincontrol phone` 的自愈顺序是：

1. 用上次成功的地址重连；
2. 不行就问 mDNS（手机在局域网上广播自己）；
3. 还不行就扫一遍 30000–62000 端口，哪个能连上就试哪个（约 12 秒）。

端口每次重启都会变，所以第 3 步是必须的。想彻底免掉这套麻烦，**插一次数据线**做固定端口：

```bash
adb tcpip 5555            # 让手机永远监听 5555
adb connect 192.168.1.114:5555
```

之后拔掉线，地址就固定成 `IP:5555`，重启也不变。

## 🆕 常驻后台 Daemon（实时交互 + 鼠标仲裁 + 无截图读取）

v0.2 新增一个**常驻后台服务**，把"一次性命令"升级成"实时可控的 AI 操作底座"：

- **后台常驻**：`pythonw -m wincontrol.daemon`，无控制台窗口，开机可自启。
- **实时交互**：面板通过事件流实时显示 AI 在做什么；可随时提交命令、提交多步任务、**一键中断**。
- **鼠标仲裁**（不抢鼠标的核心）：
  - 读操作（列窗口 / 读文件 / 截屏）**完全不碰鼠标**；
  - 写操作（点击 / 移动 / 输入）在你正在动鼠标时**自动让位**——检测到你移动光标超过 3px，`idle_threshold`（默认 0.8 秒）内 AI 不碰鼠标；
  - 全局急停热键 **Ctrl+Alt+Shift+Backspace**，一键暂停所有写操作。
- **无截图读取**：`read_document` 直接解析 pptx/docx/xlsx 的 XML，**不截屏、不切窗口、不碰鼠标**——一条命令读完整份 PPT 的所有页。
- **可审计**：每一步操作都进事件流，带时间戳和结果。

启动（Windows）：
```
双击 启动后台服务.bat      # 后台启动 + 自动打开面板
双击 停止后台服务.bat      # 停止
```
面板地址：`http://127.0.0.1:8766/panel`

API（任何语言都能调）：
```
GET  /state              # daemon + 仲裁状态
GET  /events?since=N     # 实时事件流（增量）
POST /command            # {"tool":"read_document","args":{"path":"..."}}
POST /task               # {"name":"...","steps":[{"tool":..,"args":..}]}
POST /interrupt          # 中断当前任务
POST /pause | /resume    # 急停 / 恢复
POST /config             # {"enabled":true,"idle_threshold":0.8}
```

## 🆕 v0.5 两个翻案：Electron 其实读得到，微信改用本地 OCR

v0.4 里有两句话是错的，v0.5 把它们改正了。

### 翻案一：不是"读不到"，是"读法不对"

v0.4 用 `GetFirstChildElement` / `GetNextSiblingElement` 一层层往下走。**每走一步都是一次跨进程 COM 调用**，600 个控件就是两三千次，于是慢到只能截断，最后得出"Electron 读不到"的错误结论。

改成一次 `FindAllBuildCache`：**一次调用把整棵子树 + 指定属性全部拿回来**。同一个嘉立创 EDA（Electron/Chromium）：

| 读法 | 结果 | 耗时 |
|------|------|------|
| 逐层遍历（v0.4） | 15 个节点，全是壳 | 139-294 ms |
| 一次批量读（v0.5） | **584 个节点 / 198 个有名控件** | **~250 ms** |

真实读出来的东西（节选）：

```jsonc
  0 Pane      "高速无线DAP调试器 | 嘉立创EDA(专业版) - V4.1.60" @0,0 3072x1824
  2   Text    "文件" @260,16 56x31
  4   Text    "编辑" @399,16 57x31
 26   Hyperlink"通知" @2322,10 37x54
 33   Group   "切换亮度" @1056,76 165x40
```

顺带修掉一个隐蔽 bug：comtypes 把缓存的矩形返回成 `(x, y, 宽, 高)`，不是 `(左, 上, 右, 下)`。按后者解析，每个控件的宽高都是负数——之前 WPS 里那些 `-936x50` 就是这么来的。

### 还有个坑：Chromium 的树是懒加载的，而且会自己关

同一个 WorkBuddy 窗口，我先读到 **564 个节点 / 467 个有名控件**（一次 1.7 秒），五分钟后同一个窗口只剩 **9 个节点**。原因不在读法：Chromium 只在有辅助技术客户端请求时才建树，建完需要几秒到十几秒，客户端长时间不来又会关掉。

所以读取时多了 `settle`：首读只拿到外壳就每 0.3 秒重读、最多等 8 秒，并把"等了几轮 / 第一轮几个"写进结果，上层能据此判断"这应用就是没开无障碍"，而不是瞎等：

```jsonc
{ "count": 0,
  "settle": { "rounds": 3, "first_named": 0, "waited_ms": 1108, "class": "Chrome_WidgetWin_1" },
  "verdict": "Electron/Chromium window whose accessibility is off ... relaunch it with --force-renderer-accessibility" }
```

### 翻案二：微信能读——但不是读控件，是读像素

微信 4.x 把整个界面画在一块 Direct2D 画布（`MMUIRenderSubWindowHW`）上，MSAA 只能问到 2 个子节点，UIA 是 0。这是应用自己的设计，没有第三条路。

但"读像素"不等于"必须调用视觉大模型"。Windows 自带 OCR 引擎（照片/截图工具用的那个），**离线、免费、带每个词的矩形**。之前卡在 Python 3.13 没有 `winsdk` 轮子——换成拆分的 `winrt-*` 包就通了：

```
pip install winrt-runtime winrt-Windows.Media.Ocr winrt-Windows.Graphics.Imaging
pip install winrt-Windows.Storage winrt-Windows.Storage.Streams
pip install winrt-Windows.Globalization winrt-Windows.Foundation
```

实测同一张微信聊天截图（3072×1920）：

| 方式 | 拿到什么 | 耗时 | 联网 |
|------|----------|------|------|
| 截图 + 视觉大模型（v0.4） | 一句描述，坐标靠模型猜 | 2-5 s | 要 |
| 截图 + Windows OCR（v0.5） | **107 行文字，每行精确矩形** | **0.4-0.7 s** | 不要 |

```jsonc
// ocr_map("微信") 的真实输出（节选）
 12 "下半年积极分子培训第二组" @147,283 211x17
 13 "25级自动化3班牟游：谢谢"   @148,307 208x17
 14 "第三期积极分子培训负责人"   @147,364 210x17
```

### 一个新的入口：`see()`

不用再记"这个软件该用哪个后端"。`see(window)` 自己判断：能读树就读树（0.2 s，带名字），读不到就本地 OCR（0.4 s，带文字），两种情况都返回**编号地图**，下一步动作完全一样：

```jsonc
see("微信")        // { backend: "ocr", count: 107, map: " 12 \"...\" @147,283 ..." }
ocr_click(idx=12)  // 直接点第 12 行文字的中心

see("嘉立创EDA")   // { backend: "uia", count: 198, map: " 26 Hyperlink \"通知\" ..." }
ui_click(idx=26)   // 按编号走 UIA pattern，光标不动
```

**"看一次，点多次"**：快照里的控件引用留在进程内，所以一次 0.2 s 的读之后，后面每次点击都是几十毫秒，不用重新扫。

### 自检：这台机器现在到底能干什么

```
python -m wincontrol.selftest          # 打印能力矩阵
python -m wincontrol.selftest --json   # 机器可读
```

真实输出（本机，2026-12-02）：

```
window                                            tree  nodes  named    read
------------------------------------------------------------------------------
主机弹出窗口                                          yes     26     26    46ms
*FOCUS GUARD OK - Notepad                          yes     56     54   160ms
主文件夹 - 文件资源管理器                                 yes     95     68   535ms
高速无线DAP调试器 | 嘉立创EDA(专业版) - V4.1.60            yes    198    186   234ms
Main_PCB1_2026-12-02.xlsx - WPS Office             yes     21      5   443ms
微信                                                  no      2      0    22ms
WorkBuddy (Electron, 未开 a11y)                      no      0      0    83ms

local OCR (Windows.Media.Ocr, zh-Hans-CN)
  wx_sent_full.png      107 lines    423 ms
  wx_typed.png           66 lines    439 ms
```

### 能力边界（说清楚，不吹）

| 软件类型 | 例子 | 能读到什么 | 靠什么 |
|----------|------|-----------|--------|
| Win32 / WPF / UWP | 资源管理器、记事本、系统对话框 | 全部控件 + 名字 + 矩形 | UIA 批量读 |
| Electron（应用开了 a11y） | 嘉立创 EDA 专业版 | 584 个节点，菜单/按钮/面板全有 | UIA 批量读 |
| Electron（应用关了 a11y） | WorkBuddy 本身 | 只有窗口壳 | 本地 OCR（或在快捷方式加 `--force-renderer-accessibility` 重启） |
| Qt 自绘 | 微信 4.x、WPS 表格区 | 只有标题栏按钮 | 本地 OCR |
| 游戏 / CAD 画布 | — | 只有像素 | 本地 OCR |

**一句话**：能读控件就读控件（准、快、不动鼠标），读不到就读像素（本地 OCR，0.4 s）；两条都不通的情况，才轮到截图 + 视觉模型。

## v0.4 不截图、不靠视觉模型：直接读可访问性树（UI Automation）

截图 + 视觉模型能用，但慢（每次 2-5 秒）且不准（估像素会差一行）。Windows 本身就把每个控件的**角色、名字、自动化 ID、精确矩形、当前值**放在 UI Automation 里。读这棵树，同样的活从"秒级 + 可能点偏"变成"毫秒级 + 精确"。

```jsonc
// ui_tree("运行") 的真实输出（273ms / 26 个节点）
Window   '运行'
  Text     'Windows 将根据你所输入的名称，为你打开相应的程序'
  Text     '打开(O):'
  ComboBox '打开(O):'  value='cmd'
    Edit   '打开(O):'  id=1001  rect=[158,1596,753,1629]   // ← 输入框
  Button   '确定'      id=1     rect=[243,1718,418,1772]
  Button   '取消'      id=2     rect=[432,1718,607,1772]
  Button   '浏览(B)...' id=12288
```

**每个框是干嘛的、在哪个像素，一次读全，不用看图。**

| 工具 | 作用 |
|------|------|
| `ui_status(window)` | 体检：这个窗口到底能不能读树、该不该退回截图 |
| `ui_tree(window, depth)` | 整棵控件树（角色/名字/ID/值/矩形） |
| `ui_find(window, name/role/auto_id/value)` | 按名字找控件，返回精确矩形和中心点 |
| `ui_text(window)` | 把一个窗口里所有可见文字按位置读出来（列表、聊天、对话框正文） |
| `ui_click(window, name)` | 按名字激活控件：Invoke / Select / Toggle / Expand |
| `ui_set_value(window, value, name)` | 用 ValuePattern 直接写入，不敲键盘 |
| `ui_focus(window, name)` | 只把焦点移过去，不点 |
| `ui_wait(window, name, timeout)` | 等控件出现，替代盲等 `sleep` |

实测（本机 3072×1920）：

| 操作 | 耗时 | 鼠标 |
|------|------|------|
| 读"运行"对话框 26 个控件 | 273 ms | 不动 |
| `ui_set_value` 写入输入框 | 289 ms | 不动 |
| `ui_click('取消')` 关闭对话框 | 104 ms | 不动（`Invoke` 模式） |
| `ui_status` 判断窗口是否可读 | 35-164 ms | 不动 |

> **关键**：`ui_click` / `ui_set_value` 走的是控件自身的 UIA 模式，**根本不移动光标**——不是"点了没抢到"，而是压根没碰鼠标。仲裁层因此也不会因为你动鼠标而拦它。

### 哪些应用能用？（重要，别抱错期待）

可访问性树是**应用自己实现的**，不是操作系统凭空生成的：

| 类型 | 代表软件 | 能否读树 |
|------|----------|----------|
| Win32 / WinForms / WPF / UWP | 系统对话框、资源管理器、记事本、Office | ✅ 完整 |
| Chromium 系（开了无障碍） | Edge、Chrome | ✅ 通常可用 |
| Qt 自绘 | **微信（Weixin 4.x）** | ❌ 只有窗口/面板外壳，0 个可交互控件 |
| Electron（关闭了 a11y） | WorkBuddy 自身 | ❌ 只有窗口壳 → 用 `ocr_map` |
| Electron（应用开了 a11y） | **嘉立创 EDA 专业版** | ✅ 584 个节点（v0.5 实测） |

对后者，`ui_status` 会明确告诉你 `usable: false`，并说明"退回截图 + click_image"。这是应用的限制，不是工具的缺陷——任何宣称"所有软件都能读控件"的项目，在这两个软件上同样读不到。

### 读了树也读不到的应用：锚点记忆

自绘界面的坐标其实**几乎不变**（尤其是我们现在默认最大化）。所以第一次用眼睛定位，然后把结果记下来：

```jsonc
anchor_set("微信", "输入框", rect=[700,1500,2400,1700])   // 定位一次
anchor_click("微信", "输入框")                            // 之后 140ms，零截图
```

锚点会记下当时的窗口尺寸和屏幕分辨率；分辨率变了、窗口不再最大化，它会报 `stale` 而不是默默点错位置。

| 工具 | 作用 |
|------|------|
| `anchor_set` / `anchor_get` / `anchor_list` / `anchor_delete` | 记/查/列/删锚点 |
| `anchor_click(window, name)` | 按锚点点击，无截图无视觉模型 |

## 🆕 v0.3 三个实战胜负手（坐标 / 焦点 / 窗口尺寸）

2026-12 用它在真实软件上跑任务（微信发消息、嘉立创EDA查元件）时，暴露出三个纯工程问题——都已修掉，跟模型能力无关：

**1. 坐标换算：不再手算，改成"所见即所点"**

截图会被缩放保存（3072×1920 → 1920×1200，scale 0.625），照着图片上的像素去点，必然偏移。
现在 `screenshot` 直接返回 `scale` + `origin`，并新增 **`click_image(x, y, image=路径)`**：

```python
m = screenshot("shots/a.png", max_width=1600)   # 只截某个窗口也行：window="记事本"
click_image(x=800, y=238, image=m["path"])      # 直接填图片上的像素，内部换算成物理坐标
```

图片像素 → 屏幕坐标的换算由库完成（`physical = origin + pixel / scale`），调用方永远不用乘 1.6。

**1.5 看清再点：放大裁剪 + 坐标网格**

坐标换算对了，仍然会点偏——因为"靠肉眼估像素"本身就不准，差一行就点到隔壁。两个工具解决它：

- **`crop_shot(x, y, width, height, zoom=3)`**：裁剪放大某个区域。放大图**自带坐标映射**，在放大图上读到的像素可以直接丢给 `click_image`，不用换算回原图。
- **`grid_shot(step=100)`**：在图上叠加带数字刻度的网格。有了刻度，"这一行在 y≈470"是读出来的，不是猜出来的。

实测：微信会话列表里，"爸爸"那一行用网格读出中心 y≈470，一次点击命中；此前纯靠目测 y 值，连续点错两行。

**2. 焦点抢夺：动手前自动把前台抢回来**

宿主 IDE 会在两次调用之间把窗口抢到前台，于是下一次点击落在 IDE 上。
现在改用**目标窗口绑定**：`activate_window` / `set_target` 之后，每次鼠标/键盘动作前都会重新确认目标窗口在前台（必要时用 `AttachThreadInput` + ALT 唤醒绕过前台锁），并可 `start_guard` 起一个后台线程持续看守：

```
POST /command {"tool":"set_target","args":{"window":"记事本","maximize":true}}
POST /command {"tool":"start_guard","args":{"interval":0.15}}
```

daemon 执行 `/task` 时会在绑定窗口后**自动开启守护线程**，任务结束自动关闭。

**3. 窗口尺寸不稳：默认一律最大化**

`activate_window` 的 `maximize` 默认改成 `true`；绑定的目标窗口在被重新置前时，若不是最大化状态会自动 `SW_MAXIMIZE`。坐标不会再因为"窗口一会儿大一会儿小"而失效。

## 为什么做这个

让 LLM 控制电脑时，最常翻车的地方不是"模型不够聪明"，而是：

1. **界面状态漂移** —— 你照着 1 秒前的截图点击，前台窗口已经换了。
2. **坐标 vs 分辨率** —— 高 DPI 屏幕上，截图是物理像素，鼠标 API 用逻辑像素，点击全部偏移。
3. **依赖太重** —— pyautogui / pywin32 装一堆东西，还经常和用户的 Python 环境打架。

`wincontrol` 针对这三点做了设计：

- **每次操作前重新感知**（`get_foreground` / `list_windows`），绝不依赖历史截图。
- **句柄优先**：用 HWND 定位窗口（`activate_window`），而不是盲点坐标。
- **进程级 DPI 感知**：启动时调用 `SetProcessDpiAwareness`，让鼠标坐标和截图像素对齐。
- **最小依赖**：只用 Python 标准库 + Pillow，不需要 pyautogui / pywin32。

## 功能

| 类别 | 工具 |
|------|------|
| **可访问性树** | `ui_status`、`ui_tree`、`ui_find`、`ui_text`、`ui_click`、`ui_set_value`、`ui_focus`、`ui_wait` |
| **锚点记忆** | `anchor_set`、`anchor_click`、`anchor_get`、`anchor_list`、`anchor_delete` |
| 感知 | `list_windows`、`get_foreground`、`screenshot`（可指定窗口）、`screen_info`、`guard_status` |
| 看准再点 | `crop_shot`（裁剪放大）、`grid_shot`（坐标网格） |
| 窗口控制 | `activate_window`（默认最大化）、`set_target`、`close_window` |
| 焦点守护 | `start_guard`、`stop_guard` |
| 鼠标 | `move`、`click`、`click_image`（截图坐标直点）、`scroll` |
| 键盘 | `hotkey`、`type_text`（支持中文等 Unicode） |
| 应用 | `launch_app` |
| 无截图读取 | `read_document`（pptx/docx/xlsx）、`search_files` |

共 32 个工具：可访问性树（毫秒级定位）+ 锚点记忆（自绘界面）+ 截图点击（兜底）+ 后台文件读取 + 焦点管理。

## 安装

```bash
git clone https://github.com/ZYH-0706/win-control-mcp.git
cd win-control-mcp
pip install -e ".[uia,ocr]"      # 装成全局命令 + 控件树/本地OCR 依赖
```

`-e` 会生成两个命令：`wincontrol`（CLI）和 `wincontrol-server`（MCP 服务）。
装完在**任何目录**都能启动，不必先 `cd` 进项目。

> 只要截图+点击？`pip install -e .` 就够（仅需 Pillow）。
> `uia` 装 comtypes（读控件树），`ocr` 装 winrt-*（离线把像素读成文字）。

需要 Windows 10 / 11，Python 3.10+。

**截图和锚点存哪儿：** `%LOCALAPPDATA%\wincontrol\`（`shots/` 放截图，`anchors.json` 放锚点）。
可用 `WINCONTROL_HOME` 改位置、`WINCONTROL_SHOTS` 单独改截图目录。
**不再跟着当前工作目录跑**——MCP 服务是宿主程序从任意目录拉起来的，早先按 cwd 存图会把截图撒满磁盘，锚点也会"隔一个会话就丢"。

## 图形控制台（不用命令行）

不想敲命令？项目带了一个**浏览器版控制面板**，把所有工具做成了按钮：

**方法一：双击启动**
- 双击 `启动控制台.bat` —— 会自动启动本地服务并打开浏览器。

**方法二：桌面快捷方式**（Windows）
```bash
python create_shortcut.py     # 在桌面生成"wincontrol 控制台"快捷方式
```
之后双击桌面图标即可，和打开普通软件一样。

**手动启动**
```bash
python -m wincontrol.webui
# 浏览器打开 http://127.0.0.1:8765
```

面板功能：
- 📷 截屏并**直接在面板里预览**（不用再去找文件）
- 🪟 实时前台窗口监控（每 1.5 秒刷新）
- 目标窗口下拉选择，发送文字/快捷键会**先自动激活目标窗口**，避免打错地方
- 每个工具都有对应按钮和执行日志

> 说明：面板是本地 HTTP 服务（只监听 127.0.0.1），数据不联网。不依赖 tkinter，WorkBuddy 自带的 Python 也能跑。

## 怎么在别处调用它

三种情况，先对号入座。

### 情况一：同一台电脑，新开一个任务

装好后到 `~/.workbuddy/mcp.json` 登记一次（`command` 写**绝对路径**最稳）：

```json
{
  "mcpServers": {
    "wincontrol": {
      "command": "C:/Users/<你>/AppData/Roaming/Python/Scripts/wincontrol-server.exe",
      "args": []
    }
  }
}
```

之后**每个新会话、每个工作区**都能用，不管当前目录在哪。
如果 Scripts 目录已在 PATH 里，`command` 直接写 `wincontrol-server` 也行。

改完必须做两件事，否则工具列表里不会出现：
1. **重启宿主程序**（MCP 服务只在启动时加载）；
2. 到连接器管理页，在右上角自定义连接器里对它点**「信任」**。

### 情况二：换一台电脑

```bash
git clone https://github.com/ZYH-0706/win-control-mcp.git
cd win-control-mcp
pip install -e ".[uia,ocr]"
where wincontrol-server          # 拿到 exe 绝对路径，填进上面的 JSON
```

没装 Python？装个 [uv](https://docs.astral.sh/uv/) 可以免安装直接跑：

```bash
uvx --from git+https://github.com/ZYH-0706/win-control-mcp wincontrol-server
```

### 情况三：别的 MCP 客户端（Claude Desktop / Cursor / Codex）

同一个 exe，配置写法一致：

```json
{
  "mcpServers": {
    "wincontrol": { "command": "wincontrol-server", "args": [] }
  }
}
```

Claude Code 一行：

```bash
claude mcp add --transport stdio wincontrol -- wincontrol-server
```

### 装完／改完，先跑一次自检

```bash
wincontrol-doctor            # 或 python -m wincontrol.doctor
```

它会直接回答四件事：包从哪儿装的、宿主该指向哪个 exe、配置里是否登记了它、
comtypes/OCR 这些可选后端在不在。**路径失效、忘了重启、没点信任，都在这一步现形。**
双击项目里的 `诊断自检.bat` 也一样。

### 一句话记法

| 场景 | 要做什么 |
|------|----------|
| 同机、新任务 | 登记过一次 → 直接用 |
| 同机、但工具没出现 | 重启 + 在连接器里信任 |
| 换电脑 | clone → `pip install -e ".[uia,ocr]"` → 改 JSON 路径 |
| 不想装环境 | `uvx --from git+...` |
| 只想手动跑一次 | `wincontrol-server`、`python -m wincontrol.server`、或双击 `启动控制台.bat` |

## 直接用 CLI 测试

```bash
python -m wincontrol.cli list              # 列出所有窗口
python -m wincontrol.cli fg                # 当前前台窗口
python -m wincontrol.cli info              # 屏幕信息
python -m wincontrol.cli shot              # 截图
python -m wincontrol.cli activate "Edge"   # 按标题激活窗口
python -m wincontrol.cli click 100 200     # 点击
python -m wincontrol.cli hotkey ctrl+s     # 快捷键
python -m wincontrol.cli type "你好"       # 输入中文
```

## 端到端演示

```bash
python examples/demo.py
```

演示完整闭环：**感知 → 决策 → 执行 → 验证**。会自动打开记事本、写入中英双语内容、截图存为 `demo_result.png`。

## 给 Agent 的使用建议

1. **先感知再行动**：任何点击/输入前，先调 `get_foreground` 确认目标窗口。
2. **句柄优先**：能用 `activate_window` 就别用坐标点击。
3. **截图落盘再看**：`screenshot` 返回文件路径，用视觉工具读取，别让 base64 撑爆上下文。
4. **危险操作要确认**：`close_window` 会关闭窗口，执行前确认标题匹配。

## 安全

- 本工具以当前用户权限运行，可执行鼠标/键盘/窗口操作。
- 不包含 PowerShell、注册表、文件系统删除等高危工具（有意设计）。
- `type_text` 会向**当前前台窗口**输入文字。执行前务必用 `get_foreground` 确认目标，否则可能把内容打进用户已有的文档。
- `examples/demo.py` 刻意只操作**新启动**的记事本实例，避免误改用户已打开的文件。
- 建议在测试环境或你本人监督下使用。

## License

MIT © 2026 ZYH-0706
