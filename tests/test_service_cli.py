"""通过内存注册表验证安装、幂等与停止的前置条件。"""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from capy import config
from capy.service.common import Registration, ServiceError


class Registry:
    def __init__(self):
        self.reg = None
        self.changes = []

    def owner(self):
        return 'test'

    def inspect(self):
        return self.reg

    def install(self, spec):
        self.reg = Registration(spec, True, False)
        self.changes.append('install')

    def start(self, spec):
        self.reg = replace(self.reg, running=True)
        self.changes.append('start')

    def stop(self, spec):
        self.reg = replace(self.reg, running=False)
        self.changes.append('stop')

    def uninstall(self, spec):
        self.reg = None
        self.changes.append('uninstall')

    def logs(self, spec, limit):
        return str(limit)


class ServiceCommandsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = patch.object(config, 'CLAUDE_DIR', Path(tmp.name))
        root.start()
        self.addCleanup(root.stop)
        self.fake = Registry()
        self.output = io.StringIO()

    def command(self, action):
        from capy.service.commands import main
        with redirect_stderr(self.output), redirect_stdout(self.output):
            return main([action], backend=self.fake)

    def test_install_without_start(self):
        self.assertEqual(self.command('install'), 0)
        self.assertEqual(self.command('install'), 0)
        self.assertEqual(self.fake.changes, ['install'])
        self.assertEqual(self.command('logs'), 0)
        self.assertIn('100', self.output.getvalue())

    def test_bad_config_can_uninstall(self):
        self.command('install')
        self.fake.start(self.fake.reg.spec)
        path = config.capy_root() / 'config.toml'
        from capy import storage
        storage.write_private(path, b'broken secret-content')
        self.assertEqual(self.command('uninstall'), 0)
        self.assertEqual(self.command('uninstall'), 0)
        self.assertEqual(self.fake.changes, ['install', 'start', 'stop', 'uninstall'])
        self.assertNotIn('secret-content', self.output.getvalue())
        self.assertTrue(path.exists())

    def test_foreign_or_failed_stop_preserves_registration(self):
        self.command('install')
        self.fake.start(self.fake.reg.spec)
        with patch.object(self.fake, 'stop', side_effect=ServiceError('超时')):
            self.assertNotEqual(self.command('uninstall'), 0)
            self.assertNotEqual(self.command('restart'), 0)
        self.fake.reg = Registration(None, True, True)
        for action in ('install', 'start', 'stop', 'restart', 'uninstall', 'logs'):
            self.assertNotEqual(self.command(action), 0)
        self.assertEqual(self.fake.changes, ['install', 'start'])

    def test_no_positive_status_for_unrelated_listener(self):
        self.command('install')
        self.fake.start(self.fake.reg.spec)
        self.assertNotEqual(self.command('status'), 0)
        self.assertNotIn('看板：可达', self.output.getvalue())
