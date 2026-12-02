# wincontrol

> A lightweight, open-source Windows computer-use MCP server.
> 让 AI 真正控制 Windows 电脑——最小依赖，句柄优先，可审计。

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

📖 **中文使用说明书**：[docs/使用说明书.html](docs/使用说明书.html)（含界面截图、每个按钮用法、实战例子、安全须知、FAQ）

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
| 感知 | `list_windows`、`get_foreground`、`screenshot`（可指定窗口）、`screen_info`、`guard_status` |
| 看准再点 | `crop_shot`（裁剪放大）、`grid_shot`（坐标网格） |
| 窗口控制 | `activate_window`（默认最大化）、`set_target`、`close_window` |
| 焦点守护 | `start_guard`、`stop_guard` |
| 鼠标 | `move`、`click`、`click_image`（截图坐标直点）、`scroll` |
| 键盘 | `hotkey`、`type_text`（支持中文等 Unicode） |
| 应用 | `launch_app` |
| 无截图读取 | `read_document`（pptx/docx/xlsx）、`search_files` |

共 21 个工具，覆盖日常桌面自动化 + 后台文件读取 + 前后台焦点管理。

## 安装

```bash
git clone https://github.com/ZYH-0706/win-control-mcp.git
cd win-control-mcp
pip install -r requirements.txt   # 仅 Pillow
```

需要 Windows 10 / 11，Python 3.10+。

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

## 作为 MCP Server 使用

### Claude Desktop / Codex / Gemini CLI

在对应配置里加入（把路径换成你的实际路径）：

```json
{
  "mcpServers": {
    "wincontrol": {
      "command": "python",
      "args": ["-m", "wincontrol.server"],
      "cwd": "C:\\path\\to\\win-control-mcp"
    }
  }
}
```

配置后重启客户端，`wincontrol` 会出现在工具列表里。

### WorkBuddy / Claude Code

```bash
claude mcp add --transport stdio wincontrol -- python -m wincontrol.server
```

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
