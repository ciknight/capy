"""跨平台服务契约与实例身份核验。注册、进程、监听是三个独立信号。"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
from typing import List, Optional, Protocol

import psutil


class ServiceError(Exception):
    """可在终端展示的固定错误，不拼接命令或环境。"""


@dataclass(frozen=True)
class ServiceSpec:
    root: Path  # Claude 根，不是 .capy
    python: Path
    cwd: Path
    owner: str

    def argv(self, *, windowless=False) -> List[str]:
        exe = self.python.with_name('pythonw.exe') if windowless else self.python
        return [str(exe), '-I', '-m', 'capy', '_service', '--root', str(self.root)]

    @property
    def runtime(self) -> Path:
        return self.root / '.capy' / 'runtime'


@dataclass(frozen=True)
class Registration:
    # spec=None：有同名任务，但无法安全确认其归属。
    spec: Optional[ServiceSpec]
    enabled: bool  # 已核验为持久且有效的登录自启
    running: bool
    pid: Optional[int] = None
    login_detail: Optional[str] = None  # 只允许平台适配器生成固定诊断


class Backend(Protocol):
    def owner(self) -> str: ...
    def inspect(self) -> Optional[Registration]: ...
    def install(self, spec: ServiceSpec) -> None: ...
    def uninstall(self, spec: ServiceSpec) -> None: ...
    def start(self, spec: ServiceSpec) -> None: ...
    def stop(self, spec: ServiceSpec) -> None: ...
    def logs(self, spec: ServiceSpec, limit: int) -> str: ...


def require_owned(spec: ServiceSpec, registration: Optional[Registration]) -> None:
    if registration is None:
        raise ServiceError('尚未注册，请先运行 capy service install')
    if registration.spec is None and registration.login_detail:
        raise ServiceError(registration.login_detail)
    if registration.spec != spec:
        raise ServiceError('已有同名服务，归属或安装环境不符；请在原环境核对并卸载，未修改服务')


@dataclass(frozen=True)
class Instance:
    pid: int
    created: float
    port: int
    nonce: str


def stop_path(spec: ServiceSpec, instance: Instance) -> Path:
    if not re.fullmatch('[0-9a-f]{32}', instance.nonce):
        raise ServiceError('无效的服务实例标识')
    return spec.runtime / ('stop-' + instance.nonce)


def read_instance(spec: ServiceSpec) -> Optional[Instance]:
    """运行文件只是线索；再次核验 PID、时间、用户、解释器和完整启动参数。"""
    try:
        path = spec.runtime / 'service.json'
        if path.is_symlink() or path.stat().st_size > 4096:
            return None
        entry = Instance(**json.loads(path.read_text(encoding='utf-8')))
        if (type(entry.pid) is not int or entry.pid <= 0 or type(entry.port) is not int
                or not 1 <= entry.port <= 65535 or not re.fullmatch('[0-9a-f]{32}', entry.nonce)):
            return None
        proc = psutil.Process(entry.pid)
        if proc.create_time() != entry.created or proc.username() != psutil.Process().username():
            return None
        expected = spec.argv(windowless=sys.platform == 'win32')
        argv = proc.cmdline()
        if not argv or argv[1:] != expected[1:]:
            return None
        launcher = Path(expected[0])
        actual = Path(proc.exe()).resolve()
        if os.name == 'nt':
            # Windows venv 的重定向器保留为父进程，真正监听的是基础 pythonw。
            base = Path(sys._base_executable).with_name('pythonw.exe').resolve()
            if actual != launcher.resolve():
                parent = proc.parent()
                if (actual != base or not parent or Path(parent.exe()).resolve() != launcher.resolve()
                        or parent.cmdline()[1:] != expected[1:] or parent.username() != proc.username()):
                    return None
                return entry
        if actual != launcher.resolve() or Path(argv[0]) != launcher:
            return None
        return entry
    except (psutil.Error, OSError, TypeError, ValueError, OverflowError, RuntimeError):
        return None
