"""Capy 控制台入口。只解析第一层，避免吞掉传给 claude 的参数。"""
import sys
from importlib.metadata import version
from typing import Optional, Sequence


def main(argv: Optional[Sequence[str]] = None) -> int:
    # Windows 非中文区域的管道可能默认 CP1252；重定向的 CLI 文本统一 UTF-8。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure') and not stream.isatty():
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ('-h', '--help'):
        print('''Capy — Claude Code 会话看板与配置管理

用法：capy <命令> [选项]
  serve                      启动网页看板
  service                    管理登录自启和后台服务
  doctor                     只读检查环境
  init / sync                初始化凭据 / 同步内置配置
  list / status              列出 profile / 查看当前设置
  default [--project] <选择> 设置 Capy 默认，不写原生设置
  use / local <profile>      预览并确认全局 / 项目终端快照
  env <profile> [args...]    用临时配置启动 Claude Code
  add / edit / remove        管理 profile
  connection                 管理连接
  environment                编辑原生工作环境
  template apply             预览并应用全局环境模板
  --url URL                  指定切换配置后通知的本机看板地址
  --version                  显示版本

运行 capy <命令> --help 查看详细用法。''')
        return 0
    if args == ['--version']:
        print('capy', version('capy'))
        return 0
    if args[0] == 'service':
        from .service import commands
        return commands.main(args[1:])
    if args[0] == 'doctor':
        import argparse
        parser = argparse.ArgumentParser(prog='capy doctor', description='只读检查运行环境')
        parser.parse_args(args[1:])
        from . import doctor
        return doctor.run()
    if args[0] == '_service':
        import os
        from pathlib import Path
        if len(args) != 3 or args[1] != '--root' or not Path(args[2]).is_absolute():
            return 2
        # 必须在首次导入配置模块之前绑定注册的 Claude 根。
        root = Path(args[2]).resolve()
        os.environ['CLAUDE_CONFIG_DIR'] = str(root)
        from .service import runner
        try:
            return runner.run(root)
        except OSError:
            return 1
    if args[0] == 'serve':
        from .app import serve
        return serve(args[1:])
    if args[0] == 'hook':
        from .hook import hook_client
        return hook_client(args[1:])
    from . import cc_switch_cli
    return cc_switch_cli.main(args)
