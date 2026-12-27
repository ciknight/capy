"""命令行入口：监听 Claude Code 会话的任务内容和状态。

数据来源:
  ~/.claude/projects/<项目>/<sessionId>.jsonl   会话转录，逐行追加
  ~/.claude/tasks/<sessionId>/*.json            任务清单（如果存在，作为补充）
  ~/.claude/.capy/data/prompt-templates.json 常用提示词模板（网页或手工维护）
  ~/.claude/.capy/data/project-stars.json   项目星标（侧栏置顶顺序）
  ~/.claude/.capy/                                  Capy 凭据、profile、base 与备份（网页管理）

接口 (默认监听 http://127.0.0.1:8765，本机访问 http://127.0.0.1:8765):
  GET /                       网页看板：左侧项目列表，右侧会话列表/对话视图，自动刷新可开关
  GET /sessions               所有会话概览（?full=1 时含任务、子代理、最近事件等完整信息）
  GET /sessions/<id>          按 id 取单个会话完整信息
  GET /sessions/<id>/messages 按需解析对话；?limit=100&before=N 向前分页，?from=N 增量追加
  GET /sessions/<id>/tool-result?ref=<full_ref> 读取长工具结果全文（纯文本）
  GET /interactions           待审批的权限请求（?session=<id> 可过滤）
  POST /interactions/<id>/respond 审批 {"behavior":"allow|deny","scope":"once|always"}
  GET /projects/starred       项目星标列表（含 revision）
  POST /projects/starred      切换项目星标 {"cwd": "...", "starred": true|false}
  GET /prompt-templates       常用提示词模板列表
  POST /prompt-templates      新建/更新模板 {"id"?: "...", "title": "...", "text": "..."}
  DELETE /prompt-templates/<id> 删除模板
  POST /sessions/<id>/interrupt   中断托管会话当前回合并清空排队消息
  POST /sessions/<id>/approval    设置审批模式 {"approval":"ask|auto|full|plan|acceptEdits"}
  POST /sessions/<id>/resume       重新托管没跑完的托管回合并发送续跑提示（同会话 5 分钟内最多 3 次）
  POST /sessions/<id>/dismiss-interrupted  忽略"没跑完的托管回合"（服务重启后会话卡片标"被中断"）
  POST /sessions/<id>/effort      设置托管思考档位 {"effort":"low|medium|high|xhigh|max|default"}
  POST /sessions/<id>/fast        切换托管会话 fast mode {"fast":true|false}（会话级，不持久化）
  GET /static/<file>          前端静态资源（marked / DOMPurify）
  GET /events                 SSE 实时事件流（?session=<id> 可过滤；首帧为 snapshot，
                              流式文本为 transient turn_delta）
  POST /hook/PreToolUse       AskUserQuestion 的 hook 回调（仅回环 + X-Monitor-Token）
  GET /healthz                健康检查（scan_alive、last_scan_success）
  GET /system                宿主机 CPU/内存利用率快照（psutil 采样，缺依赖时 503）
  POST /system/power         电源操作 {"action": "restart|shutdown|sleep"}，仅前端 confirm 防误触
  POST /system/sleep-timer   定时睡眠 {"minutes": 0-720}（0 取消，服务端计时，重启不恢复）
  GET /profiles               Capy 配置管理页（HTML；初始化、凭据、profile、base、同步、全局）
  GET /cc-switch[?cwd=]       Capy 状态（无 cwd 只给全局；带 cwd 校验已知项目并附 local 目标）
  GET /cc-switch/profile?name=         profile 模型/effort 脱敏摘要
  GET /cc-switch/profile/edit?name=    脱敏后的 profile 内容与 revision（占位符保留密钥原值）
  GET/POST /cc-switch/base              读取/保存脱敏 base.json 模板
  POST /cc-switch/init                初始化/替换凭据 {"token","base_url","confirm"}
  POST /cc-switch/sync                同步内置 profile 模板
  POST /cc-switch/profiles            新建 profile {"name","content"}
  POST /cc-switch/profiles/update     更新 profile {"name","content","revision"}
  DELETE /cc-switch/profiles/<name>   删除自定义 profile（内置拒绝）
  POST /cc-switch/global              应用 profile 到全局 ~/.claude/settings.json {"profile","confirm"}
  POST /cc-switch/local               应用 profile 到项目 local 配置（带 confirm/revision 与 Git 保护）
  POST /cc-switch/project             设置项目默认 {"cwd","profile","model"}（env 方式，不写项目文件）
  POST /cc-switch/invalidate          仅回环：命令模式直接改配置后通知看板标记存活托管失效
                                      {"scope":"global|local|profiles","cwd"?,"profiles"?}
  POST /sessions/<id>/profile         设置会话级 profile 覆盖 {"profile","model"?}（可清空模型）
  /new、/hosted body 可选 profile：显式选择 profile 启动，缺省跟随项目默认；有 profile 时通过
  临时 0600 --settings 文件注入，不改项目 local 设置；会话/项目 profile 解析优先级为会话 > 项目 > 无

hook 子命令（由托管进程的内联 --settings 调用，不面向用户）:
  python -I -m capy hook --port <port> --token <token>

Capy 配置命令（也可用 `uv run capy ...`，直接复用 cc_switch.py）:
  capy init | sync
  capy list
  capy status
  capy use [--apply-template] <profile> [--local]
  capy local [--apply-template] <profile>
  capy env [--print] <profile> [args...]   临时 settings 启动终端 claude
  capy add <name>
  capy edit <profile> | --base | --private
  capy remove <profile>
  全局选项 --url（或环境变量 CLAUDE_SESSIONS_URL）指定服务地址；切换成功后通知
  POST /cc-switch/invalidate 标记存活托管进程 needs_rehost，服务未运行则跳过。

远程发消息:
  POST /sessions/<id>/message  给会话发消息 {"text": "...", "force": false}，返回 job_id。
                               可选 expected_hosted_id（指定进程 ID 或 null 表示一次性），不匹配返回 409。
                               可选 images: [{"media_type":"image/png","data":"<纯 base64>"}]
                               内部执行 `claude -p --resume <id>`（工作目录取会话的 cwd，
                               保留用户配置的环境变量，所以自建 API / ANTHROPIC_BASE_URL 同样适用）
  GET /jobs/<job_id>           查询发消息任务的状态和回复 (queued / running / done / failed)
  POST /new                    {"cwd": "<目录>", "text": "首条消息"} 在该目录跑一轮全新会话
                               （不托管，每条消息重启一次 claude）；job 完成后
                               result_session_id 即新会话 id
  POST /sessions/reload         重新扫描转录目录：登记新路径、移除已不在原路径的会话。
                                异步执行，返回 202；完成后通过 SSE sessions_reloaded 通知。

托管会话（常驻 claude 进程，后续消息直接写 stdin，不再每次重启）:
  POST /hosted                 {"resume_id": "<已有会话id>" 或 "cwd": "<新建会话的目录>",
                               "text": "第一条消息", "force": false,
                               "approval": "ask|auto|full|plan|acceptEdits"}
                               之后给该会话 POST /sessions/<id>/message 会自动走常驻进程，
                               消息立即写入常驻进程 stdin；模型忙时由 CLI 排队，
                               并在工具轮之间把新消息折叠进当前回合
  GET /hosted                  托管会话列表页（HTML）
  GET /hosted/list             托管进程列表（状态、是否忙、排队数、审批模式、轮数、
                               last_rate_limit / last_conversation_reset）
  DELETE /hosted/<hid>         正常退出（做完当前一轮）；加 ?kill=1 立即终止
  托管进程带 --permission-prompt-tool stdio：ask 在网页审批，auto 交给 CLI 权限模式，
  full 自动放行，plan 只读规划（计划经网页审批卡批准，批准后档位随命令行实际上报的模式同步），
  acceptEdits 自动放行文件修改；超时（--permission-timeout，默认 1800 秒）自动拒绝。
  服务在回合没跑完时退出：重启后该会话标"被中断"，POST /sessions/<id>/resume 一键重新托管续跑。
  ExitPlanMode 显示计划卡片；AskUserQuestion 通过 PreToolUse hook 在网页回答。
  命令执行期间网页实时显示输出末尾：stdout 的 system/task_started → 跟读任务输出文件 →
  transient 事件 tool_output；详情接口与会话快照带 live_outputs。
  Windows 上没给 CLAUDE_CODE_GIT_BASH_PATH 时，服务从 PATH 推导 Git Bash 并带给子进程
  （命令行只认默认安装位置，Git 装在别处时托管会话会少掉 Bash 工具）。
  注意: 要托管已有会话，先在终端里把它退出，避免两个进程同时写一个会话。

接口无鉴权，发消息/托管可远程执行 claude，请只在可信网络内暴露。

每个会话可展示的信息（均解析自转录文件）:
  标题(ai-title)、项目目录(cwd)、git 分支、模型、Claude 版本、
  首/末事件时间(时长)、用户/助手消息数、token 用量(input/output/cache)、
  工具调用统计、子代理(Agent 工具)列表、任务清单(TaskCreate/TaskUpdate 或 tasks 目录)

会话状态:
  working  有用户输入/工具调用/子代理活动，或仍有未完成的工具调用
  idle     收到 system/turn_duration（托管、SDK 或未见该标记时使用 stop_reason=end_turn）
  stale    超过 --stale 秒没有任何内容事件
  双时钟: last_input_ts 只由真实用户输入推进；last_event_ts 取最后一条带时间戳的事件。

用法:
  capy serve                      # 监听默认目录
  capy serve --port 9000 --stale 600
  capy serve --scan-subagents     # 启动时连带扫描子代理转录（默认懒加载）
  capy serve --webhook http://localhost:3000/hook   # 事件同时 POST 出去
"""
import argparse
import os
import shlex
import sys
import threading

from . import config
from .hook import hook_client


def main():
    """源码兼容：旧的 monitor.py 没有 serve 子命令。"""
    argv = sys.argv[1:]
    if argv[:1] == ['hook']:
        return hook_client(argv[1:])
    if argv[:1] == ['cc-switch']:
        from .cc_switch_cli import main as profiles
        return profiles(argv[1:])
    return serve(argv)


def parse_options(argv):
    from . import settings
    ap = argparse.ArgumentParser(prog='capy serve', argument_default=argparse.SUPPRESS)
    ap.add_argument('--host')
    ap.add_argument('--port', type=int)
    ap.add_argument('--interval', type=float, help='轮询间隔(秒)')
    ap.add_argument('--refresh', type=float, help='网页自动刷新间隔(秒)')
    ap.add_argument('--stale', type=int, help='多少秒无更新视为 stale')
    ap.add_argument('--webhook', help='把每个事件 POST 到该 URL')
    ap.add_argument('--claude-bin', help='claude 命令路径')
    ap.add_argument('--claude-args', help='发消息时附加给 claude 的参数')
    ap.add_argument('--msg-timeout', dest='message_timeout', type=int)
    ap.add_argument('--permission-timeout', type=int, help='审批等待秒数，0 表示无限等待')
    ap.add_argument('--scan-subagents', action='store_true')
    overrides = vars(ap.parse_args(argv))
    if 'claude_args' in overrides:
        try:
            overrides['claude_args'] = shlex.split(overrides['claude_args'])
        except ValueError:
            ap.error('--claude-args 格式无效')
    try:
        return settings.load_options(config.capy_root() / 'config.toml', overrides)
    except settings.ConfigError as exc:
        ap.error(str(exc))


def serve(argv):
    from . import server
    from .service.common import ServiceError
    args = parse_options(argv)
    try:
        # 派生进程（如冷回填）直接继承环境；后台入口已用注册根设置它。
        os.environ['CLAUDE_CONFIG_DIR'] = str(config.canonical_claude_root())
        return server.run(args, stop=threading.Event())
    except ServiceError as exc:
        print(f'Capy：{exc}', file=sys.stderr)
    except OSError:
        print('Capy：启动失败，请检查数据目录和监听权限（capy doctor）', file=sys.stderr)
    return 1
