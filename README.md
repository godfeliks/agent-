# AI 工作，抖音自动开关（Edge + AI 窗口联动）

这个程序实现一个具体的桌面工作流：

- **AI 开始工作时**：用 Edge 打开网页端抖音，等抖音窗口出现后，自动最小化 AI 窗口；
- **AI 需要人工授权时**：自动最大化 AI 窗口并切到前台，方便你点“允许/拒绝”；
- **完成授权后**：AI 继续工作，AI 窗口再次自动最小化，让抖音重新露出来；
- **AI 完成工作任务后**：自动关闭抖音窗口，并将 AI 窗口最大化并切到前台。

默认监视 **DeepSeek Harness（DSH）** 里的 AI 会话。工作状态来自 DSH 会话缓存，
人工授权状态来自 DSH 的会话审计日志；不需要抓取网页，也不需要远程登录令牌。
同时支持监视其他 AI 程序、AI 命令或外部状态文件。

## 环境要求

- Windows 10/11（AI 窗口自动最小化/最大化仅支持 Windows）
- Python 3.10 及以上
- **Microsoft Edge**（默认使用；也可用 `--browser chrome` 切换 Chrome）
- 监视 DSH 时需要本机有 DSH 的会话缓存和会话日志
- 授权自动检测需要带 zstd 支持的 Node.js（DSH 自带的 Node 运行时即可，通常无需额外安装）

## 直接运行（监视 DSH）

在 PowerShell 中进入本目录：

```powershell
cd "C:\Users\19281\Documents\deepseek-harness\default-workspace\douyin-ai-break"
py douyin_ai_break.py
```

预期流程：

1. 程序启动后轮询 DSH 会话缓存，并检查最近的会话审计日志；
2. 当任意 DSH 会话进入“运行中”，约 0.5 秒后用 Edge 打开一个独立的抖音窗口；
3. Edge 窗口出现后，程序自动最小化 DSH 窗口；
4. 如果 DSH 写入了一条尚未决定的授权请求（`approval/asked`），程序会把 DSH 窗口最大化并切到前台；
5. 你完成授权后，DSH 写入 `approval/decided`，程序自动再次最小化 DSH 窗口；
6. 当所有被监视的 DSH 会话都空闲，约 1 秒后关闭抖音窗口，并将 DSH 窗口最大化并切到前台；
7. 按 `Ctrl+C` 停止监视，程序会关闭由它打开的抖音窗口，并尽量恢复 AI 窗口。

也可以双击 `run.cmd` 启动（它会优先使用 `py -3`）。

### 只监视某一个 DSH 会话

如果后台还有其他 DSH 会话在跑，而你只想让“当前这个”会话控制抖音：

```powershell
py douyin_ai_break.py --session-id d2589c82-35d9-48e4-8bd2-2b16f90a5441
```

填入会话 ID 的任意唯一片段即可，`session-` 前缀可以省略。
授权检测也只检查这个会话。

### 先确认监视是否生效

```powershell
py douyin_ai_break.py --check
```

输出以下三种之一，检查一次后退出，不会打开浏览器，也不会移动窗口：

- `AI 正在工作`
- `AI 正在等待人工授权`
- `AI 空闲`

### 先看动作流程，不真正动窗口

```powershell
py douyin_ai_break.py --dry-run
```

`--dry-run` 会打印本应执行的“打开抖音 / 最小化 AI 窗口 / 最大化 AI 窗口”等动作，
但不会启动浏览器，也不会操作任何窗口。适合先确认监视是否正常。

## AI 窗口识别

默认会寻找：

- 进程为 `DeepSeek Harness.exe` 的窗口；
- 如果进程匹配不到，会回退到标题中包含 `DeepSeek Harness` 的顶层窗口。

如果这些默认条件在你的机器上找不到 AI 窗口，可以手动指定：

```powershell
# 只按进程查找
py douyin_ai_break.py --ai-process "DeepSeek Harness.exe"

# 只按窗口标题的一部分查找
py douyin_ai_break.py --ai-window-title "DeepSeek Harness"

# 同时给出时，先按进程找，找不到再按标题找
py douyin_ai_break.py --ai-process "DeepSeek Harness.exe" --ai-window-title "DeepSeek Harness"

# 如果你的 AI 窗口是别的软件
py douyin_ai_break.py --ai-process "ChatGPT.exe"

# 完全关闭 AI 窗口的自动最小化/最大化，只控制抖音
py douyin_ai_break.py --no-ai-window
```

说明：

- 只指定 `--ai-process` 时，只用进程条件；
- 只指定 `--ai-window-title` 时，只用标题条件；
- 两个都不指定时，才使用默认的 DSH 进程 + DSH 标题回退；
- 多个窗口符合条件时，程序会选面积最大的那个窗口，并在后续操作中沿用同一个窗口句柄。

## 人工授权自动检测

DSH 会把每次授权请求成对写入会话审计日志：

- `approval/asked`：请求出现；
- `approval/decided`：用户处理完成（允许、拒绝、取消或不可用）。

程序读取本机会话日志，如果存在尚未配对的 `approval/asked`，就认为 AI 正在等待人工授权。
授权检测依赖 zstd 解压，程序会自动寻找可用的 Node.js：

1. `--node-exe` 指定的可执行文件；
2. `.dsh/dsh-runtimes/*/dependencies/node/bin/node.exe`（DSH 安装自带的 Node）；
3. PATH 中的 `node`；
4. DSH 桌面程序本体（以 `ELECTRON_RUN_AS_NODE=1` 方式调用）。

如果自动找不到 Node，启动时会提示“无法自动检测人工授权”，
其余功能（打开/关闭抖音、AI 窗口最小化/最大化）仍可用。可以手动指定：

```powershell
py douyin_ai_break.py --node-exe "C:\Users\你的用户名\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe"
```

如果你的 DSH 会话日志不在默认位置：

```powershell
py douyin_ai_break.py --dsh-sessions-dir "C:\Users\你的用户名\.dsh\sessions"
```

注意：

- 自动授权检测目前只对 DSH 监视模式生效；
- `--wrap`、`--process`、`--status-file` 模式只会根据工作/空闲自动开关抖音和最小化/最大化 AI 窗口，
  不会识别第三方软件的授权请求；
- 一个会话里如果授权已经处理完毕，窗口会在下一次状态检查时自动最小化；
- 如果多个被监视会话同时有授权请求，任意一个未处理请求都会让 AI 窗口最大化。

## 监视其他 AI 程序

如果不使用 DSH，而是某个桌面 AI 应用，例如 ChatGPT、豆包等，可以用进程名监视：

```powershell
py douyin_ai_break.py --process "ChatGPT.exe" --ai-process "ChatGPT.exe"
py douyin_ai_break.py --process "ChatGPT.exe" --process "Doubao.exe" --ai-process "ChatGPT.exe"
```

只要这些进程还在，抖音窗口就会保持打开、AI 窗口会保持最小化；进程退出后关闭抖音并最大化 AI 窗口。
注意：

- 这种方式不会识别人工授权；
- 监视其他软件时，记得用 `--ai-process` / `--ai-window-title` 指定它的窗口，否则程序会去找默认的 DSH 窗口；
- 如果 AI 软件完成任务后进程依然常驻，这种方式不会知道它“已经干完活”，更适合使用下面的 `--wrap` 或 `--status-file`。

### 监视一条 AI 命令 / 一个 AI 脚本

这种方式最可靠：命令在跑 = AI 在工作，命令退出 = AI 完成。

```powershell
py douyin_ai_break.py --wrap "py my_ai_agent.py --task 今天的任务"
```

命令运行期间会自动打开抖音、最小化 AI 窗口；命令结束后关闭抖音、最大化 AI 窗口，然后本程序退出。
如果命令是交互式的，它仍然共享当前终端。命令需在前台一直运行到任务结束；
如果它在后台启动一个子进程后立刻退出，程序无法跟踪那个子进程。

### 监视外部状态文件

如果你的“前台 AI”是自己写的服务或数字员工，可以让它在状态变化时写一个文件：

```powershell
py douyin_ai_break.py --status-file "C:\ai\frontdesk_status.json" --ai-process "FrontDeskAI.exe"
```

文件内容支持简单文本：

```text
working
```

或：

```text
idle
```

也支持 JSON：

```json
{"state": "working"}
```

```json
{"state": "idle"}
```

也支持 `{"working": true}`、`{"busy": false}` 以及“工作 / 空闲”等中文值。
状态文件不存在时视为空闲。外部系统更新文件时建议原子写入，避免程序读到半截 JSON。
这种方式同样不识别授权请求。

## Edge 抖音窗口说明

- 程序不会操作你平时用的浏览器标签页，而是使用**独立配置目录**，通过 Edge 的
  `--app` 模式启动一个独立抖音窗口（默认 `https://www.douyin.com/`）。
- 首次打开需要在该独立窗口里登录抖音，之后会记住登录状态。
- Edge 窗口真正出现后，程序才会最小化 AI 窗口，避免出现“AI 窗口先没了、抖音还没出来”的空档。
- 关闭时只会结束这个独立窗口，不会关闭其他浏览器页面。
- 如果 Edge 无法启动，请确认安装了 Edge，或用 `--browser-path` 指定 `msedge.exe` 的完整路径：

  ```powershell
  py douyin_ai_break.py --browser-path "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
  ```

- 如果想静音打开（避免工作时突然有声音）：

  ```powershell
  py douyin_ai_break.py --mute-audio
  ```

- 浏览器配置目录默认在 `%LOCALAPPDATA%\DouyinAIBreak\browser-profile`，可用
  `--profile-dir` 修改。删除这个目录可以重置抖音登录。
- 切换到 Chrome 也可以，但默认和推荐使用 Edge：

  ```powershell
  py douyin_ai_break.py --browser chrome
  ```

## 常用参数

| 参数 | 作用 |
| --- | --- |
| `--wrap "命令"` | 以一条命令的生命周期作为 AI 工作状态 |
| `--process NAME` | 以进程是否存在作为 AI 工作状态，可重复 |
| `--status-file PATH` | 以状态文件作为 AI 工作状态 |
| `--session-id ID` | 只监视指定 DSH 会话（含授权检测） |
| `--dsh-cache-dir PATH` | DSH 会话缓存目录不是默认位置时使用 |
| `--dsh-sessions-dir PATH` | DSH 会话日志目录不是默认位置时使用 |
| `--node-exe PATH` | 指定用于读取授权日志的 Node.js（一般无需设置） |
| `--ai-process NAME` | 指定 AI 窗口所属进程名，可重复 |
| `--ai-window-title TEXT` | 按标题包含的文字查找 AI 窗口，可重复 |
| `--no-ai-window` | 不自动最小化/最大化 AI 窗口 |
| `--url URL` | 自定义打开的网址，默认 `https://www.douyin.com/` |
| `--browser edge/chrome` | 指定浏览器，默认 `edge` |
| `--browser-path PATH` | 指定浏览器可执行文件 |
| `--mute-audio` | 静音打开抖音 |
| `--start-delay 0.5` | AI 开始工作后延迟多久打开抖音 |
| `--end-delay 1.0` | AI 完成后延迟多久关闭抖音 |
| `--poll 0.5` | 状态检查间隔 |
| `--check` | 只检查一次当前工作/授权状态，不移动任何窗口 |
| `--dry-run` | 只打印动作，不真正启动/关闭浏览器、不操作 AI 窗口 |
| `--keep-open-on-exit` | 本程序退出时保留抖音窗口（AI 窗口仍会尽量恢复） |

## 常见问题

**`python` 命令提示找不到或弹出应用商店？**

Windows 上的 `python` 可能被 Microsoft Store 的占位程序占用。可以改用
`py douyin_ai_break.py`，或使用本机真实的 `python.exe` 完整路径。

**程序说找不到 DSH 会话缓存目录？**

先打开 DSH 并进入一个会话，让缓存生成。若你的 DSH 数据目录不在默认位置：

```powershell
py douyin_ai_break.py --dsh-cache-dir "C:\Users\你的用户名\.dsh\storages\session_projcache\sessions"
```

**程序找不到 AI 窗口，或者窗口没有最小化/最大化？**

先确认 DSH 窗口的进程名和标题。默认按 `DeepSeek Harness.exe` 查找，找不到时会回退到标题中的
`DeepSeek Harness`。如果仍然不行，用自己机器上的实际值：

```powershell
py douyin_ai_break.py --ai-process "DeepSeek Harness.exe"
py douyin_ai_break.py --ai-window-title "DeepSeek Harness"
```

也可以先用 `--dry-run` 观察程序是否在正确时机发出窗口动作。

**提示“无法自动检测人工授权”怎么办？**

说明系统里没找到带 zstd 支持的 Node.js。可以安装 Node.js 22.15+ / 24+，
或者直接用 DSH 自带的 Node：

```powershell
py douyin_ai_break.py --node-exe "C:\Users\你的用户名\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe"
```

如果会话日志不在默认目录，再加：

```powershell
--dsh-sessions-dir "C:\Users\你的用户名\.dsh\sessions"
```

**为什么 AI 一停，抖音就关了？**

DSH 的一个会话里，AI 完成当前一轮任务后会把 `turnOpen` 置为 `false`，程序据此关闭抖音。
如果你希望多轮任务之间保持打开，可以把 `--end-delay` 调大，或者在外部用状态文件控制。

**授权处理完后，为什么 AI 窗口又最小化了？**

这是预期行为：授权期间 AI 窗口需要露出来给你操作；授权结束后 AI 继续工作，
程序会把 AI 窗口重新最小化，让抖音回到视野中。任务彻底结束后则会最大化 AI 窗口。

**手动关掉抖音窗口后会怎样？**

在本轮 AI 工作期间不会强行重开；等下一轮 AI 开始工作时会重新打开。

**程序异常退出后窗口还开着？**

下次启动时会先关闭遗留的独立抖音窗口，再按 AI 状态正常打开。
如果程序被强制结束，AI 窗口可能保持最小化，手动还原即可。

## 退出码

- `0`：正常结束或 `--check` 执行成功
- `2`：配置错误（找不到 DSH 缓存目录、找不到浏览器、找不到指定 Node、参数不合法等）
