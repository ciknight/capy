<div align="center">

# Capy

**你的 Claude Code 会话指挥中心。**

集中监控所有项目，随时了解 Claude 正在做什么，在浏览器里处理审批并推进对话——全部汇集在一个实时网页看板中。

[在线文档](https://ciknight.github.io/cc-session/zh-CN.html) · [English](README.md) · [简体中文](README.zh-CN.md)

[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Managed with uv](https://img.shields.io/badge/managed%20with-uv-6C4CF1)](https://docs.astral.sh/uv/)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)](#贡献)

</div>

## 为什么选择 Capy？

Claude Code 很擅长执行任务，但同时运行多个会话后，管理本身就成了难题：哪个还在工作？哪个需要审批？那个子代理完成了什么？之前的长对话又去了哪里？

**Capy 把这些答案集中到一个地方。** 它监听已有的 Claude Code 转录文件，将它们变成按项目组织的实时看板，并让你直接在浏览器中继续对话或启动托管会话。

- **全局状态一目了然** —— 会话按项目分组，清晰区分工作中、空闲和 stale 状态。
- **真正了解执行过程** —— 查看消息、工具调用、diff、任务、子代理、模型、Git 分支和 token 用量。
- **让工作持续前进** —— 发送追问、在 Claude 忙碌时排队消息、中断当前回合，或创建新会话。
- **复用常用提示词** —— 提示词模板保存在服务端，任意设备都能一键插入发送框。
- **始终保留控制权** —— 在浏览器里处理权限请求和 `AskUserQuestion` 提问。
- **在可信网络内随处使用** —— 响应式界面同时适配桌面和手机，通过 SSE 实时更新。
- **方便二次开发** —— 通过 JSON API、SSE 事件流或可选 webhook 接入自己的工具。

## 核心功能

| 能力 | 你能获得什么 |
| --- | --- |
| **实时会话看板** | 自动发现会话、增量更新、项目分组、项目星标置顶、搜索、筛选、新回复提示、会话置顶、别名和归档。 |
| **完整的对话视图** | 在易读的聊天界面中查看 Markdown 回复、用户消息、图片、工具结果、diff、任务清单和子代理活动。 |
| **常驻托管会话** | 常驻 `stream-json` Claude 进程，支持流式文本、图片附件、追问排队、模型选择、思考档位和中断。 |
| **灵活的审批方式** | 每个托管会话可选择网页审批、交给 Claude CLI 权限模式，或自动放行。 |
| **大型历史记录也高效** | 增量解析 JSONL、持久化扫描缓存、冷启动时多进程并行回填、子代理懒加载，以及按需分页的消息窗口。 |
| **自包含前端** | 前端依赖全部本地提供，不依赖外部 CDN；后端仅使用 Python、Jinja2 和 psutil。 |
| **提醒与提示音** | 新回复、待审批和任务失败的提醒：页面可见时显示站内提示条，隐藏时发浏览器通知（支持短回合过滤），并播放专门的提示音；标签页标题显示未读与待审批计数。 |
| **系统面板** | 查看宿主机 CPU 和内存，提供睡眠、定时睡眠、重启操作，以及干活时推迟睡眠（Windows）和残留进程清理。 |
| **配置管理** | 独立管理连接、模型、项目工作环境和可撤销的终端快照。为会话选模型不写项目文件；可按作用域查看和修改插件开关、权限与语言。 |

## 快速开始

需要 Python 3.9+；发送消息或托管会话才需要安装并配置 Claude Code。监控已有转录不会启动 Claude。

```bash
git clone https://github.com/ciknight/cc-session.git
cd cc-session
python -m venv .venv
# Linux：source .venv/bin/activate
# Windows PowerShell：.venv\Scripts\Activate.ps1
python -m pip install .
capy serve
```

打开 http://127.0.0.1:8765。只用看板不必初始化 profile，需要时再运行 `capy init`。也可在仓库目录用 `uv tool install .` 或 `pipx install .` 安装。离线分发需要本地构建的 wheel 及本地可用的依赖。本项目不发布到 PyPI，请勿按包名安装。

> 接口**没有身份认证**，可以执行工具、修改设置和控制宿主机电源。绝不可暴露到公网或不可信网络。需要可信局域网访问时显式运行 `capy serve --host 0.0.0.0`，并自行保护网络。

## 选择适合你的使用方式

| 模式 | 适用场景 | 工作方式 |
| --- | --- | --- |
| **监控** | 观察终端中已经在运行的会话 | 增量读取 Claude Code 转录文件，不修改原文件。 |
| **一次性消息** | 偶尔从浏览器发送追问 | 每条消息运行一轮 `claude -p --resume`，按会话自动排队。 |
| **托管会话** | 长时间、持续交互的任务 | 保持常驻 Claude 进程，支持流式输出、消息排队、审批和实时控制，命令执行期间网页实时显示它的输出末尾；忙碌时的追问会立即交给 CLI，在工具轮之间被吸收，无需等整轮跑完。 |

托管已有会话前，请先退出它原来的终端进程，避免两个进程同时写入同一会话。
忙碌时追问的即时吸收依赖较新的 Claude Code CLI；旧版会退化为 CLI 内部排队，发送仍然可用。

托管会话默认使用 **`full`** 审批模式，会自动批准权限请求。如果希望逐条审查，请在会话页切换为 **`ask`**；选择 **`auto`** 则交给 Claude Code 自己的权限模式处理；**`plan`** 是只读规划（计划以审批卡的形式送到网页）；**`acceptEdits`** 自动放行文件修改。`ask` 只会看到 Claude Code 自己会询问的请求：放行规则或 Claude Code 设置里的 `bypassPermissions` 默认模式下，不会有请求到达审批卡。

服务在托管回合没跑完时退出：重启后该会话标为**被中断**，会话页提供「重新托管并续跑」（重新托管并发一句续跑提示）或「忽略」。不会自动续跑。

## 配置

Claude 根由 `CLAUDE_CONFIG_DIR` 指定，默认 `~/.claude`。Capy 将 profile 和 `config.toml` 保存在 `<Claude 根>/.capy/`，持久看板状态存 `data/`，扫描缓存存 `cache/`，运行时文件存 `runtime/`，Windows 日志存 `logs/`。Claude 自有转录与设置仍留在原位置。旧 `~/.cc-switch` 和 `~/.claude/claude-sessions` 数据不会自动迁移或读取；切换前保留原件并单独规划离线搬迁。

建议首次运行 `capy serve` 创建私有目录后再编辑配置；Linux 下 `.capy` 及子目录权限应为 `0700`，敏感文件为 `0600`。`<Claude 根>/.capy/config.toml` 可选，优先级为显式命令行参数 > 文件 > 内置默认值；修改后重启。TOML 格式错误、未知键或值无效时拒绝启动，不回显配置值。

```toml
[server]
host = "127.0.0.1"
port = 8765
[monitor]
interval = 1.0
refresh = 3.0
stale = 300
scan_subagents = false
[claude]
bin = "claude"
args = []
message_timeout = 600
permission_timeout = 1800
[logging]
max_size_mb = 10
backup_count = 5
```

`CLAUDE_CONFIG_DIR` 中的相对路径按 **启动 Capy 的目录** 解析，切换项目不会改变子进程使用的根。Linux 下若编辑器重建了配置文件，请检查权限：`config.toml`、`base.json`、`private.json`、`profiles/` 中的文件、备份和临时设置不能向组或其他用户授权。Capy 不会静默修改已有私有文件的权限。

数值范围（含端点，时间单位为秒）：`interval` 0.1–3600、`refresh` 1–3600、`stale` 1–604800、`message_timeout` 1–86400、`permission_timeout` 0–86400（0 表示无限等待）。只有 `interval` 和 `refresh` 可用小数。Windows 日志单文件 `max_size_mb` 1–100 MiB，`backup_count` 1–20 份。

运行 `capy serve --help` 查看全部选项，包括 `--webhook` 和 `--claude-args`。`capy status` 查看模型配置，不是服务状态。

### 选模型，不改项目设置

新建会话初始为「默认」，已有会话记住各自的选择。**默认**不注入 Profile，由 Claude Code 加载自己的设置（不代表官方直连）；括号里的「项目」「全局」「多来源」只提示默认来源，无法确定时显示「默认（未知）」。发送框「模型选择」的默认项显示「默认（由 Claude 决定）」或解析出的默认模型；选择 Profile 后，下拉按该 Profile 的 `families` 映射列出 Opus、Sonnet、Haiku、Fable 系列选项（显示为「系列: 模型 ID」，相同 ID 的不同系列分别列出），仍可填自定义模型 ID。

要换平台，在「全局配置 → 连接」或用 `capy init` 设置配套的地址和令牌，在「模型配置」中新增或复制 Profile。每份只引用一个连接；不同平台可以使用相同模型 ID。接入千问等平台需提供 Claude Code 兼容接口，Capy 不转换协议。示例（名称和 ID 换成实际值）：

```json
{"version":2,"connection":"bailian","model":"model-a","families":{"opus":"model-a","sonnet":"model-b","haiku":"model-c","fable":"model-d"}}
```

`families` 的 opus、sonnet、haiku、fable 既写入 `ANTHROPIC_DEFAULT_<系列>_MODEL`，也作为发送框「模型选择」的系列选项；未填写的系列不显示，不填任何映射时下拉只有默认和自定义模型 ID。可选 `effort` 与四个运行参数见编辑页，不接受任意 settings。旧 v2 文件的 `models`、`subagentModel` 和 `options.API_TIMEOUT_MS` 已停用；读取不改文件，重新保存时移除。连接令牌不写入 Profile。

```bash
capy list                     # 列出配置
capy env --print gpt          # 脱敏预览，不启动
capy env gpt                  # 仅此次终端启动使用
```

在发送区选 Profile，切换时清除会话主模型覆盖；已托管需先退出托管。同一 Profile 下改模型下次发送生效。若报告模型或认证冲突，请核对原生文件、旧快照和额外 `--settings`，不要混用其他凭据。若首条消息已执行但配置绑定失败，**不要重发**，先查转录并明确重选。

**升级注意：** `capy default`、项目和全局默认选择已停用。旧值保留，仅用于判断启动目标是否变化。受影响的已有会话在发送、托管或续跑前必须确认所用配置；确认后按会话保存。新建不自动套用旧值。不要让新旧版本同时写同一个配置目录。

### 项目插件、权限与终端快照

「项目配置」编辑项目本地或共享层，「全局配置 → Claude 设置」编辑用户层。快照及诊断在对应的高级操作中，模板只在全局。

例如，想全局使用某插件、只在当前项目关闭：在项目工作环境中选择**项目本地**，将该插件设为「禁用」并核对预览。选「未设置」只删除本层的开关。文件推断按项目本地 → 项目共享 → 用户查找同一插件 ID；组织策略或显式启动参数仍可能改变实际结果。注意核对目标目录，项目共享文件可能随 Git 分发。权限按本层条目编辑；新增、编辑 Hook 用 `capy environment local --edit` 打开本机编辑器，用户和项目共享层分别把 `local` 换成 `user` 和 `project`。`base.json` 是独立的用户环境模板，`capy template apply` 不写项目，不随切换自动应用。

只有希望直接运行的 `claude` 也使用相同模型时，才用 `capy use <profile>`（用户）或 `capy local <profile>`（项目本地）。**这会将凭据写入原生文件**。确认前核对路径和变更；用对应命令的 `--undo` 恢复原值。若手工改动导致冲突，先备份核对；`--forget` 只放弃跟踪，**不删除文件中的凭据**。快照不是实时同步，连接或 profile 更新后需重新应用。

**从旧版升级**：不兼容旧的自由格式 profile，不自动迁移。先停服务并私下备份 `.capy/`、用户及项目原生设置，按提示移走旧 `private.json`、`profiles/`、`profiles.manifest.json` 和旧 `base.json`，再初始化并重新选择。不要删除整个 `.capy/`，其中还有看板状态。旧版已写进原生文件的配置不会自动消失；对照备份检查插件、权限、Hooks 和模型变量，尤其注意 `settings.local.json` 的值可能遮住共享文件。备份和 `snapshots/` 可能包含密钥，请按凭据保护。

建议把 `CLAUDE_CONFIG_DIR` 放在 Git 工作目录之外。若必须放在仓库内，先确认 `.capy/`（含备份）和含凭据的 `settings.json` 已被忽略且未被跟踪；项目的 `.claude/settings.local.json` 也要单独忽略。Capy 会检查敏感暂存文件的实际路径。若清理失败遗留 `.capy-*` 暂存目录，在安全处理其中的文件前不要删除目录内的 `.gitignore`。

保存或同步时遇到 `409`，请刷新并核对外部改动后再试。Capy 会在替换前复核文件版本，但复核与替换之间仍有极短的竞争窗口。初始化和同步涉及多个文件，冲突不会自动回滚已完成的写入。

## 登录自启与排错

安装不会自动注册服务。请先退出同一配置根的前台看板，再启动后台服务。

```sh
capy doctor
capy service install
capy service start
capy service status
capy service logs
```

`capy service install` 注册登录启动，`capy service start` 立即启动；`capy service status`、`logs`、`stop`、`restart`、`uninstall` 管理服务；`capy doctor` 只读诊断。Windows 使用当前用户计划任务；Linux 需要可用的 `systemctl --user` 用户总线，日志可用 `journalctl --user` 查看，不配置 sudo 或 linger。Windows 日志位于 `.capy/logs/`。

Linux 的「仅临时启用」不保证下次登录自启，重新执行 `capy service install` 可持久启用。Windows 若提示登录触发器已禁用或不符，请在任务计划程序中核对当前用户的登录触发器，Capy 不会直接覆盖手工修改的任务。

Windows 上 `config.toml` 的 `server.host` 不是 `127.0.0.1` 时，`capy doctor` 会只读检查当前端口是否已有适用于 Capy 的 Windows 防火墙入站放行规则；没有时会打印可在管理员 PowerShell 手动执行的 `New-NetFirewallRule` 命令。后台服务使用 `pythonw.exe`，只放行 `python.exe` 的规则不能让它通过；Capy 不会自动修改防火墙。

停止或重启时不再接收新任务，未派发的一次性消息会取消；执行中的一次性命令有约 3 秒自行结束，之后 Capy 会终止仍在运行的直属进程。收尾总预算为 30 秒，超时会报错。建议长任务结束后再重启。后台日志仅记录服务状态、固定路由类别、任务结果和错误类别，不保留原始请求、模型错误正文或任意标准输出；不会清理旧日志。

登录服务的 PATH 和代理环境可能不同于交互式 shell。必要时在 `[claude].bin` 指定可执行文件绝对路径，并确保服务能获得所需代理和 Windows Git Bash 配置。找不到 CLI 时不能托管发消息，但仍可监控转录。用户总线或计划任务不可用时可前台运行 `capy serve`；报告日志时不要分享凭据。

更换或删除服务绑定的 Python 环境前，先停止并卸载登录服务；更新安装后再注册。升级或卸载包不会自动删除 `.capy` 数据和日志；请安全备份，仅在确实需要时自行删除。切换前先停止旧版监控，旧版不识别新版单实例锁。

在同一虚拟环境升级或卸载（`capy service uninstall` 不会卸载 Python 包）：

```sh
capy service uninstall
# 从更新后的源码目录升级
python -m pip install --upgrade .
# 或卸载已安装的本项目（先用 pip show capy 核对安装位置）
# python -m pip uninstall capy
```

## JSON API、SSE 与 webhook

网页看板只是服务的一个客户端。你也可以把同样的实时数据用于脚本、通知工具或自己的界面。

| 接口 | 用途 |
| --- | --- |
| `GET /sessions` | 获取会话概览；`?full=1` 返回详情，`?include_subagents=1` 加载子代理。 |
| `GET /sessions/<id>` | 获取单个会话，包括任务、子代理、待处理交互、托管状态，以及正在执行的命令的实时输出（`live_outputs`）。 |
| `GET /sessions/<id>/messages` | 分页读取对话消息（`limit`、`before`、`from`）。 |
| `GET /events` | 订阅 SSE 事件流；`?session=<id>` 只接收单个会话。 |
| `GET /interactions` | 获取待处理的权限和提问交互。 |
| `GET /config/state?cwd=…` | 获取已登记工作目录或归并根的配置及新建候选 `launch_options`。 |
| `POST /sessions/<id>/message` | 发送或排队一条消息，传 `text` 和下述两个版本，可附带 `images`。 |
| `POST /new` | 在项目目录中创建新的一次性会话。 |
| `POST /hosted` | 创建或恢复常驻托管会话；同一会话启动中再次请求返回 409。 |
| `GET /hosted/list` | 托管进程 JSON 列表，包括最近退出的进程；`GET /hosted` 是网页。 |
| `GET /usage/stats` | 按天、模型、项目汇总；`warning` 表示历史不可用或旧汇总无法精确对账。 |
| `GET /file?path=…&download=1` | 下载完整的原始字节，不受文本预览截断限制。 |
| `GET /sessions/<id>/jobs` | 查看执行中、排队中和最近结束的任务。 |
| `POST /sessions/<id>/interrupt` | 中断当前托管回合并清空排队消息。 |
| `POST /sessions/<id>/approval` | 设置 `ask`、`auto`、`full`、`plan` 或 `acceptEdits` 审批模式。 |
| `POST /sessions/<id>/resume` | 重新托管没跑完的托管回合并发送续跑提示（同会话 5 分钟内最多 3 次）。 |
| `POST /sessions/<id>/dismiss-interrupted` | 忽略会话的"没跑完的托管回合"标记。 |
| `POST /sessions/<id>/effort` | 设置托管思考档位：`low`、`medium`、`high`、`xhigh`、`max` 或 `default`。 |
| `GET /jobs/<id>` | 查询发消息任务。 |
| `GET /healthz` | 轮询线程存活状态与最近一次成功扫描时间。 |
| `GET /projects/starred` | 读取项目星标（含 `revision`）；`POST` `{"cwd":"...","starred":true}` 切换。 |
| `GET /system` | 获取宿主机 CPU、内存、定时睡眠、推迟睡眠和残留进程状态。 |

`/new`、`/hosted` 和会话下的 `/message`、`/resume`、`/model` 要同时提交 `revision` 和 `launch_revision`。已有会话从 `GET /sessions/<id>` 取两个同名字段；新建从 `GET /config/state?cwd=…` 取 `revision`，再取 `launch_options` 中对应 `native` 或 `profile:名称` 的 `launch_revision`。`POST /config/choice` 只接受 `scope:session`、`sid`、`revision` 和 `choice`（`mode` 为 `native` 或 `profile`）。旧会话详情有 `legacy_change` 时，确认还须传 `confirm:true` 和对应 `confirmation_options` 的 `launch_revision`。版本为空时先处理配置问题；409 时刷新并核对目标，不要自动重试。

客户端可在 `/message` 传 `expected_hosted_id` 指定托管进程，传 `null` 要求一次性执行；不传沿用自动路由。模式不符会返回 409，不会切换执行方式。审批偏好损坏时须先修复文件并重启，再恢复托管。续跑和忽略可带 `started_at` 核对中断记录；历史回填期间不允许续跑。

消息接口的 `generation` 变化时应重取最近页。`reconcile` 可传以逗号分隔的工具 ID（最多 100 个），从 `updates` 获取已合并的工具结果，即使消息总数没有增加。

网页发送框支持选择或粘贴 PNG、JPEG、GIF、WebP 图片，新建、一次性和托管消息均可只发图片。
API 通过 `images: [{"media_type":"image/png","data":"<纯 base64>"}]` 附件；每次最多 8 张，
单张原始数据不超过 3.75 MiB，总计不超过 20 MiB。

例如：

```bash
curl http://127.0.0.1:8765/sessions
curl -N http://127.0.0.1:8765/events
```

## 工作原理

```text
~/.claude/projects/*/*.jsonl
              │
              ▼
        增量轮询 + 扫描缓存
              │
              ▼
         capy serve ──────────► JSON API / SSE / webhook
              │
              ▼
          响应式网页看板
              │
              ├──► claude -p --resume      （一次性消息）
              └──► 常驻 stream-json 进程   （托管会话）
```

Capy 读取 Claude Code 已经写入的转录文件。它维护每个文件的读取 offset，能够拼接不完整的行，通过校验扫描状态实现重启后的快速恢复，并且只在请求时解析对话消息。子代理转录默认按需加载。

监控流程不会改写你的转录。会话整理信息和网页偏好单独保存在 `<claude_dir>/.capy/data/` 下。

## 开发

安装依赖并启动服务：

```bash
uv sync
uv run capy serve --host 127.0.0.1
```

运行测试：

```bash
# Python
uv run python -m unittest discover -s tests -p 'test_*.py' -v

# 前端控件
node --test tests/test_frontend_controls.js
```

在 Windows PowerShell 中，运行相同的 Python 测试命令：

```powershell
uv run python -m unittest discover -s tests -p 'test_*.py' -v
```

项目刻意保持轻量：Python 标准库 HTTP 服务、Jinja2 模板、psutil 系统采样，以及自包含的 JavaScript 前端。

后端按 `capy` 包组织：`core`（扫描、任务、事件）、`hosted`（常驻 Claude 进程）、`session` 与 `transcript`（会话状态与消息解析）、`http_api`（REST/SSE），以及 `interactions`、`system`、`orphans`、`commands`、`util`、`config`、`hook`、`app` 等模块。

双语文档网站位于 [`docs/`](docs/)。当 `main` 分支上的站点文件发生变化时，[`.github/workflows/pages.yml`](.github/workflows/pages.yml) 会自动部署到 [GitHub Pages](https://ciknight.github.io/cc-session/zh-CN.html)。本地预览可以直接打开 `docs/index.html`，或使用任意静态 HTTP 服务托管该目录。

## 贡献

欢迎提交 issue、bug 报告、文档改进和 pull request。

1. 较大的改动请先创建 issue，以便讨论方案。
2. 保持改动聚焦，并维持项目轻量、本地优先的设计。
3. 运行相关的 Python 和前端测试。
4. 用户可见行为发生变化时，请同步更新中英文 README。

## 许可证

Capy 采用 [MIT 许可证](LICENSE)。在遵守许可证条款的前提下，你可以自由使用、修改和分发本项目。

## 安全说明

- 服务**没有身份认证，也没有多用户隔离**。只能在可信机器或私有网络中运行。
- 默认监听 `127.0.0.1`；显式指定 `0.0.0.0` 会监听所有网卡。
- 远程发消息会以你的本地权限和环境执行 Claude。
- 托管 **`full`** 模式会自动批准权限请求；需要人工审查时请使用 **`ask`**。
- 系统面板可以让宿主机睡眠或重启。浏览器确认提示不是安全边界。
- 如果要通过反向代理对外开放，必须自行添加适当的身份认证、授权、传输加密和请求防护。

---

Capy 是独立的社区项目，与 Anthropic 无隶属关系，也未获得其背书。

如果它让你的 Claude Code 工作流更轻松，欢迎为仓库点星并分享给更多人。
