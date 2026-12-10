# 太极 AI 生图 MCP

Windows 本地生图服务，使用登录账户的网页额度。通过 Playwright 控制绘画页，提供 MCP stdio 接口或直接从终端运行，每次生成一张图片。

## 安装与登录

在 PowerShell 中进入解压后的项目目录。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe server.py login
```

使用本机 Edge 时，可省略 Chromium 安装步骤。在同一个 PowerShell 窗口运行 `$env:TAIJI_BROWSER_CHANNEL = 'msedge'` 后执行登录或生图命令。MCP 客户端可在服务配置中添加 `"env": {"TAIJI_BROWSER_CHANNEL": "msedge"}`。

在弹出的窗口登录并进入绘画页。登录状态保存在本机。若要在过期时自动进行密码登录，可向运行进程提供 `TAIJI_ACCOUNT`、`TAIJI_PASSWORD`，并在你确认并接受网站协议后设置 `TAIJI_ACCEPT_TERMS=1`。遇到额外验证时，请重新运行登录命令。不要把凭据或会话文件提交到 Git。

## 验证与接入

```powershell
.\.venv\Scripts\python.exe -X utf8 server.py options
.\.venv\Scripts\python.exe -X utf8 server.py options OpenAI "GPT-Image-2.6 Flare" "1:1"
# 确认报价后，把下面的积分替换为实际查询值
.\.venv\Scripts\python.exe -X utf8 server.py generate "一张浅灰背景的极简产品摄影，主体为绿色陶瓷杯" OpenAI "GPT-Image-2.6 Flare" "1:1" 300000
```

MCP 客户端若支持本地 stdio，可按其配置界面指定以下命令和参数。把路径改为解压后的实际路径。

```json
{
  "mcpServers": {
    "taiji-image": {
      "command": "C:/tools/taiji-image-mcp/.venv/Scripts/python.exe",
      "args": ["C:/tools/taiji-image-mcp/server.py"]
    }
  }
}
```

- `image_options` 无参数时列出网页模型和当日剩余积分。传入 `group` 与 `model` 后可查尺寸和当前默认设置，再传 `size` 可查所选尺寸的预计积分和余额是否足够。查询不会提交生图。
- `generate_image` 接收 `prompt`、`group`、`model`、`size` 和用户已确认的 `confirmed_credits`。使用普通参考图时，另传 `reference_images`，每项是 PNG、JPEG 或 WebP 文件的绝对路径。网站能接收的张数取决于模型。提交前重新核对实时价格和当日余额。图片保存到 `output` 目录。任务提交后超时，请先查看网页绘画历史。

在 TRAE 中可以说「用 taiji-image 帮我做一张白底台灯图，先问我选哪个模型和尺寸，给我报价和今天的剩余积分，等我确认再生成」。使用参考图时，请同时提供图片文件或它们的本地路径。

## 查看任务进度

每次调用在 `logs` 下产生一份以任务编号命名的 JSONL 日志。登录、提交、等待、下载和失败都会留下时间、阶段和已耗时。等待期间约每 15 秒追加一次记录。成功结果包含 `task_id` 和 `log_file`，错误也会附上任务编号和日志路径。日志不记录提示词、账号密码、会话或图片下载地址。

成功结果还会返回实际像素宽高。对于明确的宽高比，`requested_ratio_matches` 表示成图比例是否与选择相符。模型可能返回不同的比例，成图会照常保存。

提交任务后，在另一个 PowerShell 窗口进入项目目录，执行下列命令跟踪最近更新的日志。按 Ctrl+C 停止查看。

```powershell
$log = Get-ChildItem .\logs -Filter *.jsonl | Sort-Object LastWriteTime -Descending | Select-Object -First 1
Get-Content -LiteralPath $log.FullName -Encoding UTF8 -Tail 20 -Wait
```

## 验证范围

已在 Windows 的 Python 3.12 和 Edge 上验证密码登录、模拟失效会话后的自动续登，以及新进程复用续登后的会话。逐个核对了 18 个网页模型的尺寸与报价，17 个模型实际生成并下载了成图。GPT-Image-2.5 Sunburst 的测试请求被上游额度限制拒绝。报价变化、套餐余额不足、无效尺寸、缺失和重复的参考图均会在提交前拦截。网页报告上游模型额度不足时，会给出与套餐余额不足不同的错误。当前支持模型的预设尺寸，网页的自定义尺寸与风格参考图尚未接入。

GPT-Image-2 的两张普通参考图与 Nano Banana 2 的三张普通参考图均已实际合成。测试后每日套餐剩余 11,111 积分，尝试提交预计 300,000 积分的模型时得到余额不足提示。Nano Banana 2 的三参考图测试选择了 4:3，实际成图为 2752 × 1536。
