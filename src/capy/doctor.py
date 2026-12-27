"""只读环境诊断：不运行 claude，不输出配置原文。"""
import os
import platform
import shutil
from pathlib import Path

from . import config, settings, util
from .cc_switch import list_profiles
from .service import commands
from .service.common import ServiceError


def run() -> int:
    print('Python：', platform.python_version(), util.console_python())
    base = config.capy_root()
    print('Claude 配置根：', base.parent)
    print('Capy 数据：', base)
    ok = True
    existing = base
    while not existing.exists() and existing.parent != existing:
        existing = existing.parent
    if base.is_symlink() or not existing.is_dir() or not os.access(existing, os.R_OK | os.W_OK | os.X_OK):
        print('目录异常：请检查目录类型、链接或读写权限')
        return 1
    try:
        options = settings.load_options(base / 'config.toml', {})
        print('配置：正常（未指定的选项使用默认值）')
        if shutil.which(util.resolve_claude_bin(options.claude_bin)):
            print('Claude Code：可执行文件可用')
        else:
            print('Claude Code：未找到，仅看板可用；请指定 claude.bin')
    except settings.ConfigError as exc:
        print('配置错误：', exc)
        ok = False
    if os.name == 'nt':
        bash = os.environ.get('CLAUDE_CODE_GIT_BASH_PATH') or util.git_bash_from_path(os.environ)
        print('Git Bash：' + ('可用' if bash and Path(bash).is_file() else '未找到，可能影响托管'))
    print('profile 数量：', len(list_profiles(base / 'profiles')))
    try:
        backend = commands.backend_for_system()
        commands.status(backend, commands.current_spec(backend))
    except (ServiceError, OSError):
        print('登录自启：无法核验；仍可使用 capy serve')
    return 0 if ok else 1
