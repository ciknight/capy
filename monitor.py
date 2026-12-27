#!/usr/bin/env python3
"""monitor.py — 监听 Claude Code 会话的任务内容和状态（入口与兼容层）。

实现按职责拆在 capy 包中：
  core.py       Monitor：会话注册表、轮询扫描、远程消息/队列、审批协调、事件分发
  hosted.py     Hosted：常驻 claude 进程（stream-json 双向）
  session.py    Session：单个转录的累计状态与对外投影
  transcript.py 转录行解析（对话消息提取）
  http_api.py   HTTP/SSE 层
  interactions.py / system.py / commands.py / prompts.py / util.py / config.py / hook.py / app.py
  cc_switch_cli.py  Capy 配置命令（capy / monitor.py cc-switch）

本文件 re-export 公共符号，保持 `import monitor` 的旧用法可用；
完整接口与用法说明见 src/capy/app.py 的模块文档。

用法:
  uv run monitor.py                    # 启动服务（默认 http://127.0.0.1:8765）
  uv run monitor.py --port 9000 --stale 600
  uv run monitor.py --webhook http://localhost:3000/hook
"""
import sys

from capy.config import (CLAUDE_DIR, TEMPLATE_DIR, STATIC_DIR,
                                    MSG_TAIL_BYTES, MSG_CHUNK_BYTES,
                                    SCAN_CACHE_SAVE_SECONDS, SCAN_CACHE_SAVE_SUBAGENTS_SECONDS,
                                    SCAN_TAIL_SAMPLE_BYTES, REMOTE_QUEUE_LIMIT,
                                    MSG_CACHE_SESSION_LIMIT, WEBHOOK_QUEUE_LIMIT)
from capy.util import now_ts, clip, project_root, path_is_within, strip_ansi
from capy.system import SystemInfoUnavailable, system_snapshot, power_command, spawn_power
from capy.commands import scan_slash_commands
from capy.session import Session
from capy.transcript import classify_user_line, parse_tool_result, parse_msg_line
from capy.interactions import Interaction, permission_preview
from capy.hosted import Hosted
from capy.core import Monitor
from capy.http_api import make_handler
from capy.hook import hook_client
from capy.app import main
from capy.session_preferences import UNSET

if __name__ == "__main__":
    sys.exit(main())
