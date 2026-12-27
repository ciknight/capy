import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from capy.service.common import ServiceError, ServiceSpec


class LinuxServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.home)}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.spec = ServiceSpec(self.home / 'root % $ "', self.home / 'venv' / 'python', self.home, '123')
        self.path = self.home / 'systemd' / 'user' / 'capy.service'
        self.calls = []
        self.active = False
        self.enabled = False
        self.runtime_enabled = False
        self.enable_noop = False
        self.failure = None
        self.dropins = ''
        self.owner_patch = mock.patch('capy.service.linux.LinuxBackend.owner', return_value='123')
        self.owner_patch.start()
        self.addCleanup(self.owner_patch.stop)
        self.patch = mock.patch('subprocess.run', side_effect=self.run_command)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def run_command(self, args, **kwargs):
        self.calls.append(args)
        cmd = args[2] if args[0] == 'systemctl' else 'journal'
        if self.failure == cmd:
            if cmd == 'enable': self.enabled = True  # enable 可能部分成功后报错
            return subprocess.CompletedProcess(args, 1, '', 'failed')
        if cmd == 'show':
            if '--all' not in args:
                return subprocess.CompletedProcess(args, 1, '', 'missing --all')
            fragment = str(self.path) if self.path.exists() else ''
            text = ('LoadState=' + ('loaded' if fragment else 'not-found') + '\n'
                    + 'FragmentPath=' + fragment + '\nDropInPaths=' + self.dropins + '\nNeedDaemonReload=no\n'
                    + 'ActiveState=' + ('active' if self.active else 'inactive') + '\n'
                    + 'UnitFileState=' + ('enabled' if self.enabled else
                                          'enabled-runtime' if self.runtime_enabled else 'disabled') + '\nMainPID=0\n')
            return subprocess.CompletedProcess(args, 0 if fragment else 4, text, '')
        if cmd == 'enable' and not self.enable_noop:
            if '--runtime' in args:
                self.runtime_enabled = True
            else:
                self.enabled = True
        if cmd == 'disable': self.enabled = False
        if cmd == 'start': self.active = True
        if cmd == 'stop': self.active = False
        return subprocess.CompletedProcess(args, 0, 'journal text', '')

    def test_unit_path_escaping(self):
        from capy.service.linux import render_unit
        unit = render_unit(self.spec)
        self.assertIn('WantedBy=default.target', unit)
        self.assertIn('%%', unit)
        self.assertIn('$$', unit)
        self.assertIn('\\"', unit)
        self.assertIn('WorkingDirectory=' + str(self.home) + '\n', unit)
        special = ServiceSpec(self.spec.root, self.spec.python, self.spec.root, '123')
        self.assertIn('WorkingDirectory=' + str(self.spec.root).replace('%', '%%') + '\n', render_unit(special))
        self.assertNotIn('sentinel-credential', unit)
        with self.assertRaises(ServiceError):
            render_unit(ServiceSpec(self.home / 'bad\npath', self.spec.python, self.home, '123'))

    def test_executable_dollar_is_literal(self):
        from capy.service.linux import render_unit
        python = self.home / 'capy $ dir' / 'python'
        text = render_unit(ServiceSpec(self.spec.root, python, self.home, '123'))
        command = text.split('ExecStart=')[1].splitlines()[0]
        self.assertIn('capy $ dir', command)
        self.assertIn('%% $$', command)

    def test_stop_targets_parent_and_waits_for_grace_period(self):
        from capy.service.linux import LinuxBackend, render_unit
        self.assertIn('KillMode=mixed\n', render_unit(self.spec))
        backend = LinuxBackend()
        backend.install(self.spec)
        with mock.patch('subprocess.run', side_effect=self.run_command) as run:
            backend.stop(self.spec)
        calls = [call for call in run.call_args_list if call.args[0][2] == 'stop']
        self.assertGreater(calls[0].kwargs['timeout'], 40)

    def test_no_user_bus(self):
        from capy.service.linux import LinuxBackend
        self.failure = 'show'
        with self.assertRaises(ServiceError): LinuxBackend().install(self.spec)
        self.assertFalse(self.path.exists())

    def test_foreign_unit_untouched(self):
        from capy.service.linux import LinuxBackend
        self.path.parent.mkdir(parents=True)
        self.path.write_text('foreign', encoding='utf-8')
        with self.assertRaises(ServiceError): LinuxBackend().install(self.spec)
        self.assertEqual(self.path.read_text(encoding='utf-8'), 'foreign')

    def test_lifecycle_and_repeat(self):
        from capy.service.linux import LinuxBackend
        backend = LinuxBackend()
        backend.install(self.spec)
        backend.install(self.spec)
        self.assertNotIn('--now', [x for call in self.calls for x in call])
        self.assertEqual(backend.inspect().spec, self.spec)
        backend.start(self.spec)
        self.assertTrue(backend.inspect().running)
        self.assertEqual(backend.logs(self.spec, 100), 'journal text')
        backend.uninstall(self.spec)
        self.assertFalse(self.path.exists())
        backend.uninstall(self.spec)

    def test_runtime_enable_is_not_persistent_and_install_upgrades_it(self):
        from capy.service import commands
        from capy.service.linux import LinuxBackend
        from contextlib import redirect_stdout
        from io import StringIO

        backend = LinuxBackend()
        backend.install(self.spec)
        self.enabled = False
        self.runtime_enabled = True
        output = StringIO()
        with redirect_stdout(output):
            commands.status(backend, self.spec)
        self.assertIn('临时', output.getvalue())
        self.assertFalse(backend.inspect().enabled)
        with mock.patch.object(commands.config, 'CLAUDE_DIR', self.home), redirect_stdout(output):
            self.assertEqual(commands._change('install', backend, self.spec), 0)
        self.assertTrue(self.enabled)
        self.assertTrue(backend.inspect().enabled)
        self.assertFalse(self.active)

    def test_install_requires_persistent_enable_to_be_confirmed(self):
        from capy.service.linux import LinuxBackend
        self.enable_noop = True
        with self.assertRaises(ServiceError):
            LinuxBackend().install(self.spec)
        self.assertFalse(self.path.exists())

    def test_failed_persistent_upgrade_does_not_remove_runtime_enable(self):
        from capy.service.linux import LinuxBackend
        backend = LinuxBackend()
        backend.install(self.spec)
        self.enabled = False
        self.runtime_enabled = True
        self.failure = 'enable'
        self.calls.clear()
        with self.assertRaises(ServiceError):
            backend.install(self.spec)
        self.assertTrue(self.path.exists())
        self.assertTrue(self.runtime_enabled)
        self.assertFalse(self.enabled)

    def test_enable_failure_rolls_back(self):
        from capy.service.linux import LinuxBackend
        self.failure = 'enable'
        with self.assertRaises(ServiceError): LinuxBackend().install(self.spec)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.enabled)

    def test_existing_disabled_enable_failure_rolls_back(self):
        from capy.service.linux import LinuxBackend
        backend = LinuxBackend()
        backend.install(self.spec)
        self.enabled = False
        self.failure = 'enable'
        with self.assertRaises(ServiceError): backend.install(self.spec)
        self.assertTrue(self.path.exists())
        self.assertFalse(self.enabled)

    def test_dropin_refuses_actions(self):
        from capy.service.linux import LinuxBackend
        backend = LinuxBackend()
        backend.install(self.spec)
        self.dropins = '/tmp/override.conf'
        for action in (backend.start, backend.stop, backend.uninstall):
            with self.assertRaises(ServiceError): action(self.spec)
        self.assertTrue(self.path.exists())

    def test_stop_failure_preserves_registration(self):
        from capy.service.linux import LinuxBackend
        backend = LinuxBackend()
        backend.install(self.spec)
        self.active = True
        self.failure = 'stop'
        with self.assertRaises(ServiceError): backend.uninstall(self.spec)
        self.assertTrue(self.path.exists())


if __name__ == '__main__': unittest.main()
