"""当前用户的 Windows 登录任务；不通过任务计划程序强制停止进程。"""
import base64
import ctypes
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from xml.etree import ElementTree as ET

import psutil

from . import common
from .common import Registration, ServiceError, ServiceSpec, require_owned


_NS = 'http://schemas.microsoft.com/windows/2004/02/mit/task'
_SID = re.compile(r'S-1-(?:[0-9]+-)*[0-9]+')
_LOG_BYTES = 256 * 1024
_NATIVE_TIMEOUT = 10
_STOP_TIMEOUT = 35
_STOP_POLL = 1.0  # 每次快照都启动 PowerShell 并连接任务计划程序。
_UNAVAILABLE = '无法操作 Windows 任务计划程序，请检查组件或系统策略；可用 capy serve 前台运行'
_CHANGED = '计划任务归属或定义已变化，未修改任务'
_INVALID_LOGON = ('登录触发器已禁用或配置不符；请在任务计划程序中恢复当前用户的常开登录触发器后重试，'
                  '也可用 capy serve 前台运行')
_STOP_FAILED = '35 秒内未能确认 Capy 进程和计划任务均已退出，未强制停止'

# Windows PowerShell 5.1：脚本固定；只经 stdin 接收 JSON，stdout 返回 UTF-8 JSON。
# 变更前在同一次 COM 连接中核对原始 XML。创建使用 TASK_CREATE（不是覆盖）。
_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
try {
    $request = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $sid = $identity.User.Value
    $account = $identity.Name
    $reply = & {
        if ($request.op -eq 'owner') { return @{sid = $sid; account = $account} }
        if ($request.sid -cne $sid) { return @{error = 'changed'} }
        $name = 'Capy-' + $sid
        $scheduler = New-Object -ComObject Schedule.Service
        $scheduler.Connect()
        $folder = $scheduler.GetFolder('\')
        if ($request.op -eq 'install') {
            [void] $folder.RegisterTask($name, $request.xml, 2, $sid, $null, 3, $null)
            return @{ok = $true}
        }
        $task = $null
        try {
            $task = $folder.GetTask($name)
        } catch {
            $failure = $_.Exception
            while ($null -ne $failure.InnerException) { $failure = $failure.InnerException }
            if ($failure.HResult -ne -2147024894) { throw }  # ERROR_FILE_NOT_FOUND
        }
        if ($null -eq $task) {
            if ($request.op -eq 'inspect') { return @{task = $null} }
            return @{error = 'changed'}
        }
        $xml = $task.Xml
        if ($request.op -ne 'inspect' -and
            ![string]::Equals($xml, $request.xml, [StringComparison]::Ordinal)) {
            return @{error = 'changed'}
        }
        $state = [int] $task.State
        if ($state -notin (1, 2, 3, 4)) { throw 'Unknown task state' }
        $instances = $task.GetInstances(0)
        $busy = $state -in (2, 4) -or $instances.Count -gt 0
        switch ($request.op) {
            'inspect' {
                $executing = $state -eq 4
                for ($i = 1; !$executing -and $i -le $instances.Count; $i++) {
                    $executing = [int] $instances.Item($i).State -eq 4
                }
                return @{task = @{xml = $xml; enabled = [bool] $task.Enabled;
                                  running = $busy; executing = $executing}}
            }
            'enable' { $task.Enabled = $true }
            'start' {
                if (!$task.Enabled) { return @{error = 'disabled'} }
                if (!$busy -and $null -eq $task.Run($null)) { throw 'Task did not start' }
            }
            'delete' {
                if ($busy) { return @{error = 'busy'} }
                [void] $folder.DeleteTask($name, 0)
            }
            default { throw 'Unknown operation' }
        }
        return @{ok = $true}
    }
    [Console]::WriteLine(($reply | ConvertTo-Json -Compress -Depth 4))
} catch {
    exit 1
}
'''
_COMMAND = base64.b64encode(_SCRIPT.encode('utf-16-le')).decode('ascii')


def _powershell_path():
    # 从 Windows 查询系统目录，不信任 PATH 或可被覆盖的 SystemRoot。
    if os.name != 'nt':
        raise ServiceError(_UNAVAILABLE)
    buf = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
    if not 0 < length < len(buf):
        raise ServiceError(_UNAVAILABLE)
    return Path(buf.value) / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'


class _TaskScheduler:
    def call(self, op, *, sid=None, xml=None, timeout=_NATIVE_TIMEOUT):
        payload = json.dumps({'op': op, 'sid': sid, 'xml': xml}).encode('ascii')
        try:
            proc = subprocess.run(
                [str(_powershell_path()), '-NoLogo', '-NoProfile', '-NonInteractive',
                 '-EncodedCommand', _COMMAND], input=payload, capture_output=True, check=True,
                timeout=timeout, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            reply = json.loads(proc.stdout.decode('utf-8'))
            if proc.returncode or not isinstance(reply, dict):
                raise ValueError
        except (OSError, subprocess.SubprocessError, ValueError):
            raise ServiceError(_UNAVAILABLE) from None
        if 'error' in reply:
            code = reply['error']
            if code == 'changed':
                raise ServiceError(_CHANGED)
            if code == 'busy':
                raise ServiceError('计划任务仍在执行或排队，未删除任务')
            if code == 'disabled':
                raise ServiceError('计划任务已禁用，请先重新启用；也可用 capy serve 前台运行')
            raise ServiceError(_UNAVAILABLE)
        return reply


def _quote_args(args):
    return subprocess.list2cmdline(args)


def _action(spec):
    argv = spec.argv(windowless=True)
    for path in (spec.root, spec.python, spec.cwd):
        # 任务计划程序会展开 Exec 字段中的 %变量%，即使该段参数有引号。
        if (not path.is_absolute() or re.search(r'[\x00-\x1f"]|%[^%]+%', str(path))):
            raise ServiceError('计划任务需要绝对路径，且路径不能含引号、控制字符或 %变量% 写法；可用 capy serve 前台运行')
    return {'Command': argv[0], 'Arguments': _quote_args(argv[1:]),
            'WorkingDirectory': str(spec.cwd)}


def _task_xml(spec):
    action = _action(spec)
    task = ET.Element('Task', xmlns=_NS, version='1.2')

    def fields(parent, values):
        for key, value in values.items():
            ET.SubElement(parent, key).text = value

    fields(ET.SubElement(task, 'RegistrationInfo'), {
        'Source': 'Capy/1:' + spec.owner,
        'Description': json.dumps([str(spec.root), str(spec.python), str(spec.cwd)]),
    })
    trigger = ET.SubElement(ET.SubElement(task, 'Triggers'), 'LogonTrigger')
    fields(trigger, {'UserId': spec.owner})
    principal = ET.SubElement(ET.SubElement(task, 'Principals'), 'Principal', id='Capy')
    fields(principal, {'UserId': spec.owner, 'LogonType': 'InteractiveToken', 'RunLevel': 'LeastPrivilege'})
    settings = ET.SubElement(task, 'Settings')
    fields(settings, {'MultipleInstancesPolicy': 'IgnoreNew', 'DisallowStartIfOnBatteries': 'false',
                      'StopIfGoingOnBatteries': 'false', 'Enabled': 'true', 'ExecutionTimeLimit': 'PT0S'})
    fields(ET.SubElement(settings, 'RestartOnFailure'), {'Interval': 'PT1M', 'Count': '3'})
    fields(ET.SubElement(ET.SubElement(task, 'Actions', Context='Capy'), 'Exec'), action)
    return ET.tostring(task, encoding='unicode')


def _same_owner(value, sid, account):
    """任务计划程序注册时会把登录触发器的 SID 归一成机器\\用户账户名。"""
    if value == sid:
        return True
    return (isinstance(account, str) and bool(account) and isinstance(value, str)
            and value.casefold() == account.casefold())


def _task_definition(xml, sid, account=None):
    """核验任务归属；另行判断登录触发器是否满足常开约定。"""
    if len(xml) > 128 * 1024:
        return None
    ns = {'': _NS}
    try:
        task = ET.fromstring(xml)
        if task.tag != '{' + _NS + '}Task':
            return None
        info = task.find('RegistrationInfo', ns)
        if info is None or info.findtext('Source', namespaces=ns) != 'Capy/1:' + sid:
            return None
        paths = json.loads(info.findtext('Description', namespaces=ns))
        if not isinstance(paths, list) or len(paths) != 3 or not all(isinstance(p, str) for p in paths):
            return None
        root, python, cwd = map(Path, paths)
        spec = ServiceSpec(root, python, cwd, sid)
        principals = task.find('Principals', ns)
        actions = task.find('Actions', ns)
        if principals is None or len(principals) != 1 or actions is None or len(actions) != 1:
            return None
        principal = principals.find('Principal', ns)
        action = actions.find('Exec', ns)
        if (principal is None or principal.get('id') != 'Capy' or actions.get('Context') != 'Capy'
                or action is None or len(action) != 3):
            return None
        # 允许系统省略默认运行级别，不接受其它身份或额外权限。
        prefix = '{' + _NS + '}'
        identity = {prefix + 'UserId': sid, prefix + 'LogonType': 'InteractiveToken'}
        if principal.find('RunLevel', ns) is not None:
            identity[prefix + 'RunLevel'] = 'LeastPrivilege'
        if len(principal) != len(identity) or {child.tag: child.text for child in principal} != identity:
            return None
        if any(action.findtext(key, namespaces=ns) != value for key, value in _action(spec).items()):
            return None
        triggers = task.find('Triggers', ns)
        trigger = triggers.find('LogonTrigger', ns) if triggers is not None and len(triggers) == 1 else None
        if trigger is None or not _same_owner(trigger.findtext('UserId', namespaces=ns), sid, account):
            return None, False
        # Capy 注册的是常开触发器。系统可省略 Enabled 或写成 true；
        # 不猜测边界、延迟、重复等手工定义是否仍有效。
        fields = {child.tag for child in trigger}
        valid = (fields <= {prefix + 'UserId', prefix + 'Enabled'} and len(fields) == len(trigger)
                 and trigger.findtext('Enabled', default='true', namespaces=ns) in ('true', '1'))
        return spec, valid
    except (ET.ParseError, ServiceError, TypeError, ValueError):
        return None


def _same_process(instance):
    """运行记录可先被清掉；等原 PID/创建时间对应的进程实际退出。"""
    try:
        return psutil.Process(instance.pid).create_time() == instance.created
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError):
        raise ServiceError('无法确认 Capy 进程已退出，未强制停止') from None


def _private_path(path, *, directory):
    attrs = path.lstat()
    matches = stat.S_ISDIR if directory else stat.S_ISREG
    if (not matches(attrs.st_mode)
            or getattr(attrs, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError('unexpected path type')


def _request_stop(spec, instance):
    path = common.stop_path(spec, instance)
    try:
        for folder in (spec.root, spec.root / '.capy', spec.runtime):
            _private_path(folder, directory=True)
        try:
            with path.open('xb'):
                pass
        except FileExistsError:
            # 同一实例已有请求；不打开、更不覆盖现有文件。
            _private_path(path, directory=False)
    except OSError:
        raise ServiceError('无法写入私有停机请求，未强制停止') from None


class WindowsBackend:
    def __init__(self, scheduler=None):
        self._scheduler = _TaskScheduler() if scheduler is None else scheduler
        self._sid = None
        self._account = None

    def owner(self):
        if self._sid is None:
            reply = self._scheduler.call('owner')
            sid = reply.get('sid')
            if not isinstance(sid, str) or not _SID.fullmatch(sid):
                raise ServiceError(_UNAVAILABLE)
            account = reply.get('account')
            self._account = account if isinstance(account, str) and account else None
            self._sid = sid
        return self._sid

    def _snapshot(self, *, timeout=_NATIVE_TIMEOUT):
        sid = self.owner()
        reply = self._scheduler.call('inspect', sid=sid, timeout=timeout)
        if 'task' in reply and reply['task'] is None:
            return None, None, False
        task = reply.get('task')
        if (not isinstance(task, dict) or not isinstance(task.get('xml'), str)
                or any(type(task.get(key)) is not bool for key in ('enabled', 'running', 'executing'))
                or (task['executing'] and not task['running'])):
            raise ServiceError(_UNAVAILABLE)
        xml = task['xml']
        definition = _task_definition(xml, sid, self._account)
        if definition is None:
            registration = Registration(None, task['enabled'], task['running'])
        else:
            bound, logon_ok = definition
            registration = Registration(bound, task['enabled'] and logon_ok, task['running'],
                                        login_detail=None if logon_ok else _INVALID_LOGON)
        return registration, xml, task['executing']

    def inspect(self):
        return self._snapshot()[0]

    def _check_owner(self, spec):
        if spec.owner != self.owner():
            raise ServiceError(_CHANGED)

    def _change(self, op, spec, xml):
        if self._scheduler.call(op, sid=spec.owner, xml=xml).get('ok') is not True:
            raise ServiceError(_UNAVAILABLE)

    @staticmethod
    def _check_interpreter(spec):
        try:
            if spec.python.is_file() and Path(spec.argv(windowless=True)[0]).is_file():
                return
        except OSError:
            pass
        raise ServiceError('当前 Python 环境缺少 python.exe 或 pythonw.exe；可用 capy serve 前台运行')

    def install(self, spec):
        self._check_owner(spec)
        registration, xml, _ = self._snapshot()
        if registration is not None:
            require_owned(spec, registration)
            if registration.login_detail:
                raise ServiceError(registration.login_detail)
            if registration.enabled:
                return
            self._check_interpreter(spec)
            self._change('enable', spec, xml)
        else:
            xml = _task_xml(spec)
            self._check_interpreter(spec)
            self._change('install', spec, xml)
        state = self.inspect()
        require_owned(spec, state)
        if not state.enabled:
            raise ServiceError(state.login_detail or '未能确认登录自启已启用，请检查任务计划程序')

    def start(self, spec):
        self._check_owner(spec)
        registration, xml, _ = self._snapshot()
        require_owned(spec, registration)
        if registration.login_detail:
            raise ServiceError(registration.login_detail)
        if not registration.running:
            if common.read_instance(registration.spec) is not None:
                raise ServiceError('已有同一配置根的 Capy 实例，未启动任务')
            self._check_interpreter(spec)
            self._change('start', spec, xml)

    def _stop(self, spec):
        deadline = time.monotonic() + _STOP_TIMEOUT
        self._check_owner(spec)
        requested = None
        first = True
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ServiceError(_STOP_FAILED)
            registration, xml, executing = self._snapshot(timeout=min(_NATIVE_TIMEOUT, remaining))
            if first and registration is None:
                return None
            require_owned(spec, registration)
            bound = registration.spec  # 进程参数按原登记拼写逐字校验
            instance = common.read_instance(bound)
            if requested is None and not executing and instance is not None:
                raise ServiceError('计划任务未执行，不能确认该进程属于任务；未请求停止')
            if requested is not None and instance is not None and instance != requested:
                raise ServiceError('Capy 实例已变化，未请求停止新实例')
            if not registration.running and instance is None and (
                    requested is None or not _same_process(requested)):
                return xml
            if executing and instance is not None and requested is None:
                _request_stop(bound, instance)
                requested = instance
            first = False
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(_STOP_POLL, remaining))

    def stop(self, spec):
        self._stop(spec)

    def uninstall(self, spec):
        xml = self._stop(spec)
        if xml is not None:
            self._change('delete', spec, xml)

    def logs(self, spec, limit):
        if limit <= 0:
            return ''
        folder = spec.root / '.capy' / 'logs'
        path = folder / 'capy.log'
        try:
            for directory in (spec.root, folder.parent, folder):
                _private_path(directory, directory=True)
            _private_path(path, directory=False)
            with path.open('rb') as log:
                opened = os.fstat(log.fileno())
                if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                    raise OSError('unexpected log file type')
                start = max(0, log.seek(0, os.SEEK_END) - _LOG_BYTES)
                log.seek(start - 1 if start else 0)
                data = log.read(_LOG_BYTES + bool(start))
            if start:
                data = data.partition(b'\n')[2]  # 不显示被字节上限截断的首行
            return '\n'.join(data.decode('utf-8', errors='replace').splitlines()[-limit:])
        except FileNotFoundError:
            return ''
        except OSError:
            raise ServiceError('无法读取 Capy 日志') from None
