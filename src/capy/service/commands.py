"""当前用户的服务管理。只让平台适配器操作已核验的原生注册。"""
import argparse
import http.client
from pathlib import Path
import sys
import time

import psutil

from .. import config, settings, util
from .common import Backend, ServiceError, ServiceSpec, read_instance, require_owned


def backend_for_system() -> Backend:
    if sys.platform == 'win32':
        from .windows import WindowsBackend
        return WindowsBackend()
    if sys.platform.startswith('linux'):
        from .linux import LinuxBackend
        return LinuxBackend()
    raise ServiceError('此系统不支持登录自启，可使用 capy serve')


def current_spec(backend):
    return ServiceSpec(config.CLAUDE_DIR.expanduser().resolve(), Path(util.console_python()),
                       Path.home().resolve(), backend.owner())


def _reachable(entry):
    """确认回环监听者再发无凭据 HTTP 请求；不跟随重定向、不经过代理。"""
    connection = http.client.HTTPConnection('127.0.0.1', entry.port, timeout=1)
    try:
        proc = psutil.Process(entry.pid)
        if proc.create_time() != entry.created:
            return False
        if not any(c.status == psutil.CONN_LISTEN and c.laddr.port == entry.port
                   and c.laddr.ip in ('127.0.0.1', '0.0.0.0') for c in proc.net_connections('tcp4')):
            return False
        connection.request('GET', '/')
        return connection.getresponse().status == 200 and proc.is_running()
    except (OSError, psutil.Error, http.client.HTTPException):
        return False
    finally:
        connection.close()


def status(backend, spec):
    registration = backend.inspect()
    if registration is None:
        print('登录自启：未注册')
        return False
    require_owned(spec, registration)
    print('登录自启：' + (registration.login_detail or ('已启用' if registration.enabled else '已禁用')))
    if not registration.running:
        print('服务：已停止')
        return False
    entry = read_instance(spec)
    if not entry or (registration.pid and registration.pid != entry.pid):
        print('服务：进程身份尚未确认')
        return False
    print(f'服务：运行中（PID {entry.pid}）')
    if not _reachable(entry):
        print('看板：无法确认响应')
        return False
    print(f'看板：可达 http://127.0.0.1:{entry.port}')
    return True


def _change(action, backend, spec):
    if action == 'status':
        return 0 if status(backend, spec) else 1
    reg = backend.inspect()
    if reg is not None:
        require_owned(spec, reg)
    if action == 'install':
        if not reg or not reg.enabled:
            settings.load_options(config.capy_root() / 'config.toml', {})
            backend.install(spec)
        print('已启用登录自启；立即启动请运行 capy service start')
        return 0
    if reg is None and action in ('stop', 'uninstall'):
        print('尚未注册，无需操作')
        return 0
    require_owned(spec, reg)
    if action == 'logs':
        print(backend.logs(spec, 100))
        return 0
    if action in ('start', 'restart'):
        settings.load_options(config.capy_root() / 'config.toml', {})
    if action in ('stop', 'restart', 'uninstall') and reg.running:
        backend.stop(spec)
        reg = backend.inspect()
        require_owned(spec, reg)
        if reg.running:
            raise ServiceError('服务尚未停止，未继续操作')
    if action == 'uninstall':
        backend.uninstall(spec)
        print('已移除登录自启，数据和日志保留')
    elif action == 'stop':
        print('服务已停止')
    else:
        if not reg.running:
            backend.start(spec)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if read_instance(spec) is not None:
                break
            time.sleep(0.25)
        if not status(backend, spec):
            raise ServiceError('未确认服务就绪，请运行 capy service logs 或 capy doctor')
    return 0


def main(argv, *, backend=None) -> int:
    parser = argparse.ArgumentParser(prog='capy service', description='管理当前用户的登录自启服务')
    parser.add_argument('action', choices=('install', 'uninstall', 'start', 'stop', 'restart', 'status', 'logs'),
                        help='注册、卸载、启动、停止、重启、状态或最近 100 行日志')
    action = parser.parse_args(argv).action
    try:
        backend = backend or backend_for_system()
        return _change(action, backend, current_spec(backend))
    except (ServiceError, settings.ConfigError) as exc:
        print(f'Capy：{exc}', file=sys.stderr)
    except OSError:
        print('Capy：无法访问用户服务或配置目录，请检查权限，也可使用 capy serve', file=sys.stderr)
    return 1
