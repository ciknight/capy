"""systemd 当前用户服务；不调用 shell，也不保存环境变量。"""
import json
import os
from pathlib import Path
import subprocess

from .common import Registration, ServiceError, ServiceSpec, require_owned


_UNIT = 'capy.service'
_MARKER = '# capy-service-v1 '


def _quote(value, exec_arg=False):
    value = str(value)
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ServiceError('服务路径不能包含控制字符')
    value = value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
    if exec_arg:
        value = value.replace('$', '$$')
    return '"' + value + '"'


def render_unit(spec: ServiceSpec) -> str:
    if not all(p.is_absolute() for p in (spec.root, spec.python, spec.cwd)):
        raise ServiceError('服务路径必须为绝对路径')
    cwd = str(spec.cwd)
    if any(ord(c) < 32 or ord(c) == 127 for c in cwd):
        raise ServiceError('服务路径不能包含控制字符')
    cwd = cwd.replace('%', '%%')
    marker = json.dumps([str(spec.root), str(spec.python), str(spec.cwd), spec.owner], ensure_ascii=True)
    return (_MARKER + marker + '\n'
            '[Unit]\nDescription=Capy\nStartLimitIntervalSec=120s\nStartLimitBurst=4\n'
            '[Service]\nType=simple\nWorkingDirectory=' + cwd + '\n'
            # systemd 只在参数中展开环境变量，可执行文件路径中的 $ 本来就是字面值。
            'ExecStart=' + ' '.join(_quote(a, exec_arg=i > 0) for i, a in enumerate(spec.argv())) + '\n'
            'Restart=on-failure\nRestartSec=10s\nKillMode=mixed\nTimeoutStopSec=40s\n'
            '[Install]\nWantedBy=default.target\n')


class LinuxBackend:
    def owner(self):
        return str(os.getuid())

    def _path(self):
        root = os.environ.get('XDG_CONFIG_HOME')
        return (Path(root) if root and Path(root).is_absolute() else Path.home() / '.config') / 'systemd' / 'user' / _UNIT

    def _run(self, args, allow_not_found=False):
        try:
            result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding='utf-8', errors='replace',
                                    timeout=45 if args[:3] == ['systemctl', '--user', 'stop'] else 30)
        except (OSError, subprocess.SubprocessError):
            raise ServiceError('无法调用 systemd 用户服务；请确认 systemd 和用户总线可用') from None
        if result.returncode and not (allow_not_found and 'LoadState=not-found' in result.stdout.splitlines()):
            raise ServiceError('systemd 用户服务操作失败；请确认用户总线可用并检查服务状态')
        return result.stdout

    def _ctl(self, *args):
        return self._run(['systemctl', '--user'] + list(args))

    def _local_spec(self, path):
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
                return None
            text = path.read_text(encoding='utf-8')
            first = text.splitlines()[0]
            if not first.startswith(_MARKER):
                return None
            values = json.loads(first[len(_MARKER):])
            if not isinstance(values, list) or len(values) != 4 or not all(isinstance(x, str) for x in values):
                return None
            spec = ServiceSpec(Path(values[0]), Path(values[1]), Path(values[2]), values[3])
            return spec if render_unit(spec) == text else None
        except (OSError, ValueError, IndexError, ServiceError):
            return None

    def inspect(self):
        path = self._path()
        output = self._run(['systemctl', '--user', 'show', _UNIT, '--all',
                            '--property=LoadState,FragmentPath,DropInPaths,NeedDaemonReload,ActiveState,UnitFileState,MainPID'],
                           allow_not_found=True)
        props = dict(line.split('=', 1) for line in output.splitlines() if '=' in line)
        exists = path.exists() or path.is_symlink()
        if props.get('LoadState') == 'not-found' and not props.get('FragmentPath'):
            return Registration(None, False, False) if exists else None
        if not all(k in props for k in ('LoadState', 'FragmentPath', 'DropInPaths', 'NeedDaemonReload', 'ActiveState', 'UnitFileState', 'MainPID')):
            raise ServiceError('无法核验 systemd 服务状态')
        fragment = props['FragmentPath']
        spec = self._local_spec(path) if exists else None
        if (not fragment or Path(fragment) != path or props['LoadState'] != 'loaded'
                or props['DropInPaths'] or props['NeedDaemonReload'] != 'no'):
            spec = None
        try:
            pid = int(props['MainPID'])
            if pid < 0:
                raise ValueError
        except ValueError:
            raise ServiceError('无法核验 systemd 服务状态') from None
        unit_state = props['UnitFileState']
        detail = ('仅临时启用（本次用户管理器运行期间）；运行 capy service install 持久启用'
                  if unit_state == 'enabled-runtime' else None)
        return Registration(spec, unit_state == 'enabled',
                            props['ActiveState'] not in ('inactive', 'failed'), pid or None, detail)

    def _enable(self, spec):
        self._ctl('enable', _UNIT)  # 不用 --runtime 或 --now：只建立持久注册，不启动服务。
        state = self.inspect()
        require_owned(spec, state)
        if not state.enabled:
            raise ServiceError('未能确认持久启用，请检查 systemd 用户服务状态')

    def install(self, spec):
        if spec.owner != self.owner():
            raise ServiceError('服务用户不匹配，未修改服务')
        content = render_unit(spec)
        existing = self.inspect()
        if existing is not None:
            require_owned(spec, existing)
            if not existing.enabled:
                try:
                    self._enable(spec)
                except ServiceError:
                    try:
                        state = self.inspect()
                        require_owned(spec, state)
                        if state.enabled:
                            self._ctl('disable', _UNIT)  # 不带 --runtime，不移除临时注册。
                    except ServiceError:
                        pass
                    raise
            return
        path = self._path()
        created = False
        enabling = False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('x', encoding='utf-8', newline='\n') as f:
                created = True
                f.write(content)
            self._ctl('daemon-reload')
            enabling = True
            self._enable(spec)
        except (OSError, ServiceError):
            if created:
                try:
                    if self._local_spec(path) == spec:
                        if enabling:
                            self._ctl('disable', _UNIT)
                        path.unlink()
                    self._ctl('daemon-reload')
                except (OSError, ServiceError):
                    pass
            raise ServiceError('注册用户服务失败；已尽力回滚本次修改') from None

    def start(self, spec):
        require_owned(spec, self.inspect())
        self._ctl('start', _UNIT)

    def stop(self, spec):
        require_owned(spec, self.inspect())
        self._ctl('stop', _UNIT)
        state = self.inspect()
        require_owned(spec, state)
        if state.running or state.pid:
            raise ServiceError('服务尚未停止，未继续卸载')

    def uninstall(self, spec):
        state = self.inspect()
        if state is None:
            return
        require_owned(spec, state)
        self.stop(spec)
        self._ctl('disable', _UNIT)
        require_owned(spec, self.inspect())
        try:
            self._path().unlink()
        except OSError:
            raise ServiceError('无法移除用户服务文件') from None
        self._ctl('daemon-reload')

    def logs(self, spec, limit):
        require_owned(spec, self.inspect())
        if type(limit) is not int or not 1 <= limit <= 10000:
            raise ServiceError('日志行数无效')
        return self._run(['journalctl', '--user', '-u', _UNIT, '-n', str(limit), '--no-pager'])
