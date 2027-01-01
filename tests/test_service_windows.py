"""Windows 服务契约：模拟本地任务适配器，不访问实际计划任务。"""
import base64
import json
import os
from dataclasses import replace
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

import psutil

from capy.service import common, windows

SID = 'S-1-5-21-11-22-33-1001'
ACCOUNT = 'TESTPC\\user'
NS = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}


class FakeScheduler:
    def __init__(self):
        self.task = None
        self.changes = []
        self.inspections = 0
        self.fail = None
        self.enable_noop = False

    def call(self, op, *, sid=None, xml=None, timeout=10):
        if op == 'owner':
            return {'sid': SID, 'account': ACCOUNT}
        if sid != SID:
            raise AssertionError('目标不是当前用户')
        if op == 'inspect':
            self.inspections += 1
            if self.task is None:
                return {'task': None}
            return {'task': {'executing': self.task['running'], **self.task}}
        self.changes.append(op)
        if self.fail == op:
            raise common.ServiceError('任务操作失败；可用 capy serve 前台运行')
        if op == 'install':
            if self.task is not None:
                raise AssertionError('覆盖了现有任务')
            self.task = {'xml': xml, 'running': False, 'enabled': True}
        else:
            if self.task['xml'] != xml:
                raise AssertionError('未把核验过的定义交给变更操作')
            if op == 'start':
                self.task = dict(self.task, running=True)
            elif op == 'enable':
                if not self.enable_noop:
                    self.task = dict(self.task, enabled=True)
            elif op == 'delete':
                if self.task['running']:
                    raise AssertionError('任务未退出')
                self.task = None
            else:
                raise AssertionError(f'不能调用原生停止：{op}')
        return {'ok': True}


class WindowsServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve() / "中文 家目录 &($)';"
        home.mkdir()
        python = home / 'venv' / 'python.exe'
        python.parent.mkdir()
        python.touch()
        python.with_name('pythonw.exe').touch()
        self.spec = common.ServiceSpec(home / 'Claude 根', python, home, SID)
        self.scheduler = FakeScheduler()
        self.backend = windows.WindowsBackend(self.scheduler)
        # 默认还未启动，不允许在测试中查看进程或其运行记录。
        self.instance = self.enter_patch(patch.object(common, 'read_instance', return_value=None))

    def enter_patch(self, manager):
        value = manager.start()
        self.addCleanup(manager.stop)
        return value

    def test_logon_task_contract(self):
        self.assertEqual(self.backend.owner(), SID)
        self.backend.install(self.spec)
        self.backend.install(self.spec)
        self.assertEqual(self.scheduler.changes, ['install'])
        self.assertEqual(self.backend.inspect(), common.Registration(self.spec, True, False))
        task_xml = self.scheduler.task['xml']
        tree = ET.fromstring(task_xml)

        def field(tag):
            return tree.findtext('t:' + '/t:'.join(tag.split('/')), namespaces=NS)

        trigger_user = field('Triggers/LogonTrigger/UserId')
        execution_limit = field('Settings/ExecutionTimeLimit')
        current_sid = SID
        self.assertEqual(trigger_user, current_sid)
        self.assertEqual(execution_limit, 'PT0S')
        self.assertNotIn('Password', task_xml)
        for tag, value in {
            'Principals/Principal/UserId': current_sid,
            'Principals/Principal/LogonType': 'InteractiveToken',
            'Principals/Principal/RunLevel': 'LeastPrivilege',
            'Settings/DisallowStartIfOnBatteries': 'false',
            'Settings/StopIfGoingOnBatteries': 'false',
            'Settings/MultipleInstancesPolicy': 'IgnoreNew',
            'Settings/RestartOnFailure/Interval': 'PT1M',
            'Settings/RestartOnFailure/Count': '3',
            'Actions/Exec/Command': str(self.spec.python.with_name('pythonw.exe')),
            'Actions/Exec/Arguments': '-I -m capy _service --root "' + str(self.spec.root) + '"',
            'Actions/Exec/WorkingDirectory': str(self.spec.cwd),
        }.items():
            with self.subTest(tag=tag):
                self.assertEqual(field(tag), value)
        self.assertEqual(len(tree.find('t:Triggers', NS)), 1)
        self.assertEqual(len(tree.find('t:Actions', NS)), 1)

    def test_foreign_task_untouched(self):
        self.scheduler.task = {'xml': '<Task />', 'running': True, 'enabled': True}
        self.assertEqual(self.backend.inspect(), common.Registration(None, True, True))
        for op in ('install', 'start', 'stop', 'uninstall'):
            with self.subTest(op=op), self.assertRaises(common.ServiceError):
                getattr(self.backend, op)(self.spec)
        self.assertEqual(self.scheduler.changes, [])

    def test_different_root_does_not_change_or_relabel_existing_registration(self):
        self.backend.install(self.spec)
        other = replace(self.spec, root=self.spec.root / 'other')
        self.assertEqual(self.backend.inspect().spec, self.spec)
        for op in ('install', 'start', 'stop', 'uninstall'):
            with self.subTest(op=op), self.assertRaises(common.ServiceError):
                getattr(self.backend, op)(other)
        self.assertEqual(self.scheduler.changes, ['install'])

    def test_edited_action_or_principal_is_not_owned(self):
        self.backend.install(self.spec)
        original = self.scheduler.task['xml']
        for old, new in [('Claude 根', '另一个根'), ('pythonw.exe', 'other.exe'),
                         ('InteractiveToken', 'S4U'), ('LeastPrivilege', 'HighestAvailable'),
                         ('</Principal>', '<GroupId>S-1-5-32-544</GroupId></Principal>'),
                         ('</Actions>', '<Exec><Command>other.exe</Command></Exec></Actions>')]:
            with self.subTest(old=old):
                self.scheduler.task['xml'] = original.replace(old, new, 1)
                self.assertIsNone(self.backend.inspect().spec)
                with self.assertRaises(common.ServiceError):
                    self.backend.uninstall(self.spec)
        self.assertEqual(self.scheduler.changes, ['install'])

    def test_windows_quoting(self):
        # 含引号是 argv 测试，不是合法的 Windows 路径。尾部反斜杠须在引号前加倍。
        self.assertEqual(windows._quote_args(['中文 空 格\\', 'say"hi', "&($)';%"]),
                         '"中文 空 格\\\\" say\\"hi &($)\';%')
        for part in ('%USERPROFILE%', '"bad"', 'bad\nname'):
            with self.subTest(part=part), self.assertRaises(common.ServiceError):
                self.backend.install(replace(self.spec, root=self.spec.root / part))
        self.assertEqual(self.scheduler.changes, [])

    def test_missing_windowless_interpreter_does_not_register(self):
        self.spec.python.with_name('pythonw.exe').unlink()
        with self.assertRaisesRegex(common.ServiceError, 'pythonw.exe.*capy serve'):
            self.backend.install(self.spec)
        self.assertEqual(self.scheduler.changes, [])

    def test_start_failure_does_not_change_registration(self):
        self.backend.install(self.spec)
        self.scheduler.fail = 'start'
        with self.assertRaisesRegex(common.ServiceError, 'capy serve'):
            self.backend.start(self.spec)
        self.assertEqual(self.backend.inspect(), common.Registration(self.spec, True, False))
        self.assertEqual(self.scheduler.changes, ['install', 'start'])

    def test_reinstall_enables_without_running_or_replacing_the_task(self):
        self.backend.install(self.spec)
        xml = self.scheduler.task['xml']
        self.scheduler.task['enabled'] = False
        self.backend.install(self.spec)
        self.assertEqual(self.backend.inspect(), common.Registration(self.spec, True, False))
        self.assertEqual(self.scheduler.task['xml'], xml)
        self.assertEqual(self.scheduler.changes, ['install', 'enable'])

    def test_disabled_or_expired_logon_trigger_is_not_installed_over(self):
        from capy.service.commands import status
        from contextlib import redirect_stdout
        from io import StringIO

        self.backend.install(self.spec)
        original = self.scheduler.task['xml']
        for extra in ('<Enabled>false</Enabled>', '<Enabled>0</Enabled>',
                      '<EndBoundary>2000-01-01T00:00:00</EndBoundary>',
                      '<StartBoundary>2099-01-01T00:00:00</StartBoundary>'):
            with self.subTest(extra=extra):
                edited = original.replace('</LogonTrigger>', extra + '</LogonTrigger>')
                self.scheduler.task.update(xml=edited, enabled=extra != '<Enabled>0</Enabled>')
                self.assertFalse(self.backend.inspect().enabled)
                output = StringIO()
                with redirect_stdout(output):
                    self.assertFalse(status(self.backend, self.spec))
                self.assertIn('触发器', output.getvalue())
                with self.assertRaisesRegex(common.ServiceError, '触发器.*任务计划程序'):
                    self.backend.install(self.spec)
                self.assertEqual(self.scheduler.task['xml'], edited)
                self.assertEqual(self.scheduler.changes, ['install'])

    def test_missing_or_changed_logon_trigger_is_diagnosed_without_claiming_ownership(self):
        from capy.service.commands import main
        from contextlib import redirect_stderr
        from io import StringIO

        self.backend.install(self.spec)
        original = self.scheduler.task['xml']
        for edited in (original.replace('LogonTrigger', 'BootTrigger'),
                       original.replace('<UserId>' + SID + '</UserId>', '', 1),
                       original.replace('</Triggers>', '<LogonTrigger/></Triggers>')):
            self.scheduler.task['xml'] = edited
            self.assertIsNone(self.backend.inspect().spec)
            for action in ('status', 'install'):
                output = StringIO()
                with redirect_stderr(output):
                    self.assertEqual(main([action], backend=self.backend), 1)
                self.assertIn('触发器', output.getvalue())
            self.assertEqual(self.scheduler.changes, ['install'])

    def test_logon_trigger_userid_normalized_to_account_name_is_owned(self):
        # 任务计划程序注册时会把登录触发器的 SID 归一成账户名，归属仍应成立。
        self.backend.install(self.spec)
        original = self.scheduler.task['xml']
        trigger_sid = '<UserId>' + SID + '</UserId></LogonTrigger>'
        self.assertIn(trigger_sid, original)
        for account in (ACCOUNT, ACCOUNT.upper()):
            with self.subTest(account=account):
                normalized = original.replace(
                    trigger_sid, '<UserId>' + account + '</UserId></LogonTrigger>')
                self.scheduler.task['xml'] = normalized
                self.assertEqual(self.backend.inspect(), common.Registration(self.spec, True, False))
                self.backend.install(self.spec)
                self.assertEqual(self.scheduler.task['xml'], normalized)
        self.assertEqual(self.scheduler.changes, ['install'])

    def test_logon_trigger_for_another_account_is_not_owned(self):
        self.backend.install(self.spec)
        original = self.scheduler.task['xml']
        edited = original.replace(
            '<UserId>' + SID + '</UserId></LogonTrigger>',
            '<UserId>OTHERPC\\other</UserId></LogonTrigger>')
        self.scheduler.task['xml'] = edited
        self.assertFalse(self.backend.inspect().enabled)
        for op in ('install', 'start', 'stop', 'uninstall'):
            with self.subTest(op=op), self.assertRaisesRegex(common.ServiceError, '触发器.*任务计划程序'):
                getattr(self.backend, op)(self.spec)
        self.assertEqual(self.scheduler.task['xml'], edited)
        self.assertEqual(self.scheduler.changes, ['install'])

    def test_install_verifies_task_was_actually_enabled(self):
        self.backend.install(self.spec)
        self.scheduler.task['enabled'] = False
        self.scheduler.enable_noop = True
        with self.assertRaisesRegex(common.ServiceError, '启用'):
            self.backend.install(self.spec)

    def test_manual_shutdown_is_private_and_uninstall_waits_for_both_exits(self):
        self.backend.install(self.spec)
        self.backend.start(self.spec)
        self.backend.start(self.spec)
        instance = common.Instance(1234, 45.0, 8765, 'a' * 32)
        self.instance.return_value = instance
        self.spec.runtime.mkdir(parents=True)
        old = common.stop_path(self.spec, replace(instance, nonce='b' * 32))
        old.write_bytes(b'old')
        signal = common.stop_path(self.spec, instance)
        calls = []

        def tick(_delay):
            self.assertEqual(signal.read_bytes(), b'')
            self.assertEqual(old.read_bytes(), b'old')
            self.assertEqual(self.scheduler.changes, ['install', 'start'])
            if not calls:
                # 运行记录先移除，但原进程和计划任务尚未退出。
                self.instance.return_value = None
            elif len(calls) == 1:
                self.scheduler.task['running'] = False
            calls.append('tick')

        with patch.object(windows, '_same_process', side_effect=lambda _: len(calls) < 3), \
                patch.object(windows.time, 'sleep', side_effect=tick):
            self.backend.uninstall(self.spec)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.scheduler.changes, ['install', 'start', 'delete'])
        self.assertIsNone(self.backend.inspect())

    @unittest.skipUnless(os.name == 'nt', '需要 Windows 路径大小写规则')
    def test_stop_verifies_argv_with_original_root_spelling(self):
        self.backend.install(self.spec)
        self.backend.start(self.spec)
        caller = replace(self.spec, root=self.spec.root.with_name('cLAUDE 根'))
        self.assertEqual(caller, self.spec)
        self.assertNotEqual(str(caller.root), str(self.spec.root))
        instance = common.Instance(1234, 45.0, 8765, 'a' * 32)
        self.spec.runtime.mkdir(parents=True)
        signal = common.stop_path(self.spec, instance)

        def read(spec):
            self.assertEqual(str(spec.root), str(self.spec.root))
            return instance if self.scheduler.task['running'] else None

        def tick(_delay):
            self.assertTrue(signal.is_file())
            self.scheduler.task['running'] = False

        self.instance.side_effect = read
        with patch.object(windows, '_same_process', return_value=False), \
                patch.object(windows.time, 'sleep', side_effect=tick):
            self.backend.stop(caller)
        self.assertEqual(self.scheduler.changes, ['install', 'start'])

    def test_unknown_running_instance_times_out_without_delete(self):
        self.backend.install(self.spec)
        self.backend.start(self.spec)
        elapsed = [0]

        def advance(delay):
            self.assertGreater(delay, 0)
            elapsed[0] += delay

        with patch.object(windows.time, 'monotonic', side_effect=lambda: elapsed[0]), \
                patch.object(windows.time, 'sleep', side_effect=advance):
            with self.assertRaisesRegex(common.ServiceError, '35 秒'):
                self.backend.uninstall(self.spec)
        self.assertEqual(elapsed, [35])
        # 查询会启动 PowerShell；35 秒内不应每 250ms 发起一次。
        self.assertLessEqual(self.scheduler.inspections, 38)
        self.assertFalse(self.spec.runtime.exists())
        self.assertEqual(self.scheduler.changes, ['install', 'start'])
        self.assertTrue(self.backend.inspect().running)

    def test_queued_task_does_not_signal_an_independent_instance(self):
        self.backend.install(self.spec)
        self.scheduler.task.update(running=True, executing=False)
        self.instance.return_value = common.Instance(1234, 45.0, 8765, 'a' * 32)
        self.spec.runtime.mkdir(parents=True)
        with self.assertRaises(common.ServiceError):
            self.backend.stop(self.spec)
        self.assertEqual(list(self.spec.runtime.iterdir()), [])
        self.assertEqual(self.scheduler.changes, ['install'])

    def test_idle_task_does_not_signal_an_independent_instance(self):
        self.backend.install(self.spec)
        self.instance.return_value = common.Instance(1234, 45.0, 8765, 'a' * 32)
        self.spec.runtime.mkdir(parents=True)
        with self.assertRaises(common.ServiceError):
            self.backend.stop(self.spec)
        self.assertEqual(list(self.spec.runtime.iterdir()), [])
        self.assertEqual(self.scheduler.changes, ['install'])

    def test_idle_task_does_not_start_over_an_independent_instance(self):
        self.backend.install(self.spec)
        self.instance.return_value = common.Instance(1234, 45.0, 8765, 'a' * 32)
        with self.assertRaises(common.ServiceError):
            self.backend.start(self.spec)
        self.assertEqual(self.scheduler.changes, ['install'])

    def test_pid_reuse_does_not_keep_stop_waiting(self):
        instance = common.Instance(1234, 45.0, 8765, 'a' * 32)
        with patch.object(psutil, 'Process', autospec=True) as process:
            process.return_value.create_time.return_value = instance.created + 1
            self.assertFalse(windows._same_process(instance))
            # 权限拒绝不是进程已退出。
            process.return_value.create_time.side_effect = psutil.AccessDenied(instance.pid)
            with self.assertRaises(common.ServiceError):
                windows._same_process(instance)

    def test_logs_reject_hardlink_to_a_different_file(self):
        other = self.spec.cwd / 'other.log'
        other.write_bytes(b'private')
        log = self.spec.root / '.capy' / 'logs' / 'capy.log'
        log.parent.mkdir(parents=True)
        try:
            os.link(other, log)
        except (OSError, NotImplementedError):
            self.skipTest('临时目录不支持硬链接')
        with self.assertRaisesRegex(common.ServiceError, '无法读取'):
            self.backend.logs(self.spec, 10)

    def test_logs_read_only_the_limited_tail(self):
        self.assertEqual(self.backend.logs(self.spec, 2), '')
        path = self.spec.root / '.capy' / 'logs' / 'capy.log'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'a' * (1024 * 1024) + '\n第二行\r\n最后一行\n'.encode('utf8'))
        self.assertEqual(self.backend.logs(self.spec, 10), '第二行\n最后一行')
        self.assertEqual(self.backend.logs(self.spec, 1), '最后一行')
        self.assertEqual(self.backend.logs(self.spec, 0), '')
        self.assertEqual(self.scheduler.changes, [])


class PowerShellAdapterTests(unittest.TestCase):
    def test_fixed_script_and_structured_io(self):
        # 只拦截 subprocess 边界，不能启动 PowerShell 或访问真实任务。
        response = subprocess.CompletedProcess([], 0, '{"ok":true}\n'.encode('utf8'), b'')
        data = "中文 ' \" ` $ ; & ()"
        with patch.object(windows, '_powershell_path', return_value=Path('system/powershell.exe')), \
                patch.object(windows.subprocess, 'run', return_value=response) as run:
            self.assertEqual(windows._TaskScheduler().call('install', sid=SID, xml=data), {'ok': True})
        args, = run.call_args.args
        self.assertEqual(args[0], str(Path('system/powershell.exe')))
        self.assertEqual(args[1:-1], ['-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand'])
        self.assertEqual(len(args), 6)
        self.assertNotIn(data, base64.b64decode(args[-1]).decode('utf-16-le'))
        self.assertEqual(json.loads(run.call_args.kwargs['input']), {'op': 'install', 'sid': SID, 'xml': data})

    def test_adapter_errors_do_not_echo_native_output_or_environment(self):
        for response in (
            subprocess.CompletedProcess([], 1, b'private-command', b'private-error'),
            subprocess.CompletedProcess([], 0, b'private-invalid-json', b''),
            subprocess.CompletedProcess([], 0, b'{"error":"private-scheduler-error"}', b''),
        ):
            with self.subTest(response=response), \
                    patch.object(windows, '_powershell_path', return_value=Path('system/powershell.exe')), \
                    patch.object(windows.subprocess, 'run', return_value=response):
                with self.assertRaisesRegex(common.ServiceError, 'capy serve') as error:
                    windows._TaskScheduler().call('owner')
                self.assertNotIn('private', str(error.exception))


if __name__ == '__main__':
    unittest.main()
