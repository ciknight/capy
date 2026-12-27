"""Capy 自定义根、敏感路径和私有存储；不使用真实 home。"""
import json
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import ProxyHandler, build_opener

from capy import cc_launch, config
from capy.cc_switch import CCSwitch, SwitchError
from capy.core import Monitor
from capy.http_api import make_handler


class CapyStorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.home = self.temp / 'home'
        self.root = self.temp / 'custom-claude'
        self.config = self.root / '.capy'
        self.home.mkdir()
        self.root.mkdir()
        for patcher in (patch.object(Path, 'home', return_value=self.home),
                        patch.object(config, 'CLAUDE_DIR', self.root),
                        patch.object(config, 'TOOL_TASKS_ROOT', self.temp / 'tool-tasks')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_custom_root_never_writes_home(self):
        old_settings = self.home / '.claude' / 'settings.json'
        old_private = self.home / '.cc-switch' / 'private.json'
        for path in (old_settings, old_private):
            path.parent.mkdir()
            path.write_bytes(b'home sentinel')
        cc = CCSwitch(self.root, home=self.home)
        self.assertFalse(cc.status()['initialized'])
        self.assertFalse(self.config.exists())
        self.assertEqual(cc.settings_path, self.root / 'settings.json')
        self.assertEqual(cc.config_dir, self.config)
        cc.init('fake-isolated-token', 'https://example.invalid')
        self.assertTrue(cc.status()['available'])
        cc.sync()
        cc.apply_global('kimi', confirm=True)
        project = self.temp / 'project'
        project.mkdir()
        cc.apply_local(str(project), 'kimi', 'absent', confirm=True)
        self.assertEqual(json.loads(cc.settings_path.read_bytes())['_ccSwitchProfile'], 'kimi')
        self.assertEqual(cc.status(str(project))['current_profile'], 'kimi')
        self.assertEqual(cc.load_env_settings('kimi')['env']['ANTHROPIC_AUTH_TOKEN'],
                         'fake-isolated-token')
        self.assertEqual(old_settings.read_bytes(), b'home sentinel')
        self.assertEqual(old_private.read_bytes(), b'home sentinel')
        self.assertCountEqual([p.name for p in old_private.parent.iterdir()], ['private.json'])

    def test_settings_cleanup_is_scoped(self):
        self.assertEqual(cc_launch.sweep_stale_settings(), 0)
        self.assertFalse(self.config.exists())
        old = cc_launch.write_temp_settings({'env': {'TOKEN': 'fake-token'}})
        self.addCleanup(cc_launch.remove_temp_settings, old)
        self.assertEqual(old.parent, self.config / 'runtime' / 'settings')
        lock = self.config / 'runtime' / 'service.lock'
        stop = self.config / 'runtime' / 'stop.json'
        legacy = self.root / 'claude-sessions' / 'cc-switch-env' / 'env-old.json'
        legacy.parent.mkdir(parents=True)
        for path in (lock, stop, legacy):
            path.write_bytes(b'sentinel')
        fresh = cc_launch.write_temp_settings({})
        self.addCleanup(cc_launch.remove_temp_settings, fresh)
        for path in (old, lock, stop, legacy):
            os.utime(path, (time.time() - 90000,) * 2)
        unrelated = old.parent / 'unrelated.txt'
        unrelated.write_bytes(b'unrelated')
        os.utime(unrelated, (time.time() - 90000,) * 2)
        self.assertEqual(cc_launch.sweep_stale_settings(), 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.is_file())
        for path in (lock, stop, legacy, unrelated):
            self.assertTrue(path.is_file())

    def test_denies_legacy_and_current_downloads(self):
        paths = (self.home / '.cc-switch' / 'private.json',
                 self.home / '.claude' / 'settings.json',
                 self.config / 'private.json',
                 self.root / 'claude-sessions' / 'old.json')
        for file in paths:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b'download sentinel')
        self._assert_downloads_denied(paths)

    def test_denies_legacy_and_current_links_pointing_outside(self):
        outside = self.temp / 'outside'
        outside.mkdir()
        (outside / 'private.json').write_bytes(b'download sentinel')
        legacy = self.home / '.cc-switch'
        self._make_directory_link(legacy, outside)
        self._make_directory_link(self.config, outside)
        self._assert_downloads_denied((legacy / 'private.json', self.config / 'private.json'))

    def test_denies_current_file_link_pointing_outside(self):
        self.config.mkdir()
        outside = self.temp / 'outside.txt'
        outside.write_bytes(b'download sentinel')
        link = self.config / 'private.json'
        try:
            link.symlink_to(outside)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f'当前平台不能创建文件符号链接：{exc}')
        self._assert_downloads_denied((link,))

    def test_monitor_ignores_legacy_preference_and_saves_under_data(self):
        legacy = self.root / 'claude-sessions' / 'preferences.json'
        legacy.parent.mkdir()
        original = b'{"version":1,"models":{"sid":"legacy-model"}}'
        legacy.write_bytes(original)
        monitor = Monitor(600)
        self.assertFalse(self.config.exists())
        self.assertIsNone(monitor.preferences.get('sid'))
        monitor.preferences.set('sid', 'new-model')
        new = self.config / 'data' / 'preferences.json'
        self.assertTrue(new.is_file())
        self.assertEqual(Monitor(600).preferences.get('sid'), 'new-model')
        self.assertEqual(legacy.read_bytes(), original)

    def _assert_downloads_denied(self, paths):
        server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(Monitor(600), 3))
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        opener = build_opener(ProxyHandler({}))
        for path in paths:
            url = f'http://127.0.0.1:{server.server_port}/file?download=1&path={quote(str(path))}'
            with self.subTest(path=path), self.assertRaises(HTTPError) as exc:
                with opener.open(url, timeout=3):
                    pass
            self.assertEqual(exc.exception.code, 403)
            exc.exception.close()

    def _make_directory_link(self, link, target):
        try:
            if os.name == 'nt':
                import _winapi
                _winapi.CreateJunction(str(target), str(link))
            else:
                link.symlink_to(target, target_is_directory=True)
        except (AttributeError, NotImplementedError, OSError) as exc:
            self.skipTest(f'当前平台不能创建目录联接/符号链接：{exc}')

    def test_profile_read_rejects_redirected_capy_ancestor(self):
        other_root = self.temp / 'other-claude'
        other_root.mkdir()
        other = CCSwitch(other_root, home=self.home)
        other.init('fake-outside-token', 'https://example.invalid')
        cc = CCSwitch(self.root, home=self.home)
        self._make_directory_link(self.config, other.config_dir)
        self.assertFalse(cc.status()['initialized'])
        self.assertEqual(cc.status()['profiles'], [])
        with self.assertRaises(SwitchError):
            cc.profile_edit('kimi')
        with self.assertRaises(SwitchError):
            cc.init('new-token', 'https://example.invalid', confirm=True)
        self.assertEqual(other.load_env_settings('kimi')['env']['ANTHROPIC_AUTH_TOKEN'],
                         'fake-outside-token')

    @unittest.skipUnless(os.name == 'nt', 'Windows 更新访问时间不改变创建时间')
    def test_private_write_tolerates_access_time_change(self):
        from capy import storage

        path = self.config / 'profiles.manifest.json'
        storage.write_private(path, b'old')
        stamp = path.stat()

        def read_during_replace():
            os.utime(path, ns=(stamp.st_atime_ns - 5_000_000_000, stamp.st_mtime_ns))

        storage.write_private(path, b'new', before_replace=read_during_replace)
        self.assertEqual(path.read_bytes(), b'new')

    def test_private_write_detects_same_second_external_change(self):
        from capy import storage

        path = self.config / 'state.json'
        storage.write_private(path, b'old')
        stamp = path.stat()
        second = stamp.st_mtime_ns // 1_000_000_000
        os.utime(path, ns=(stamp.st_atime_ns, second * 1_000_000_000))

        def edit_during_replace():
            path.write_bytes(b'ext')
            os.utime(path, ns=(stamp.st_atime_ns, second * 1_000_000_000 + 10_000_000))

        with self.assertRaises(storage.UnsafePath):
            storage.write_private(path, b'new', before_replace=edit_during_replace)
        self.assertEqual(path.read_bytes(), b'ext')

    def test_private_write_and_read_only_check(self):
        from capy import storage

        target = self.config / 'runtime' / 'run.json'
        self.assertIsNone(storage.check_private_dir(target.parent))
        self.assertFalse(self.config.exists())
        self.assertEqual(storage.private_dir(target.parent), target.parent)
        storage.write_private(target, b'old')
        storage.write_private(target, b'new')
        self.assertEqual(target.read_bytes(), b'new')
        self.assertEqual(list(target.parent.iterdir()), [target])
        if os.name != 'nt':
            for folder in (self.config, target.parent):
                self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    @unittest.skipIf(os.name == 'nt', 'POSIX mode 验证；Windows 走 ACL')
    def test_sensitive_storage_refuses_existing_shared_file_without_chmod(self):
        from capy import storage

        storage.private_dir(self.config)
        path = self.config / 'private.json'
        old = b'{"ANTHROPIC_AUTH_TOKEN":"fake-token"}'
        path.write_bytes(old)
        path.chmod(0o640)
        with self.assertRaises(PermissionError):
            storage.read_text(path)
        with self.assertRaises(PermissionError):
            storage.write_private(path, b'new')
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

    @unittest.skipIf(os.name == 'nt', 'POSIX mode 验证；Windows 走 ACL')
    def test_nonsensitive_json_retains_read_write_compatibility(self):
        from capy import storage

        storage.private_dir(self.config)
        path = self.config / 'state.json'
        path.write_text('{"activeProfile":"glm"}', encoding='utf-8')
        path.chmod(0o644)
        self.assertEqual(json.loads(storage.read_text(path)), {'activeProfile': 'glm'})
        storage.write_json(path, {'activeProfile': 'kimi'})
        self.assertEqual(json.loads(storage.read_text(path)), {'activeProfile': 'kimi'})

    def test_private_write_rejects_link_and_keeps_original(self):
        from capy import storage

        outside = self.temp / 'outside'
        outside.mkdir()
        sentinel = outside / 'run.json'
        sentinel.write_bytes(b'outside')
        storage.private_dir(self.config)
        self._make_directory_link(self.config / 'runtime', outside)
        with self.assertRaises(OSError):
            storage.write_private(self.config / 'runtime' / 'run.json', b'intrusion')
        self.assertEqual(sentinel.read_bytes(), b'outside')
        target = self.config / 'run.json'
        try:
            target.symlink_to(sentinel)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f'当前平台不能创建文件符号链接：{exc}')
        with self.assertRaises(OSError):
            storage.write_private(target, b'intrusion')
        self.assertTrue(target.is_symlink())
        self.assertEqual(sentinel.read_bytes(), b'outside')

    @unittest.skipUnless(os.name == 'nt', 'Windows DACL 验证')
    def test_windows_acl_rejects_shared_root_without_modifying_it(self):
        from capy import storage

        self.config.mkdir()
        # 使用 SID，避免依赖系统语言；仅修改测试目录。
        subprocess.run(['icacls.exe', str(self.config), '/grant', '*S-1-1-0:(OI)(CI)R'],
                       check=True, capture_output=True)
        before = subprocess.check_output(['icacls.exe', str(self.config)])
        with self.assertRaises(PermissionError):
            storage.private_dir(self.config / 'runtime')
        self.assertEqual(subprocess.check_output(['icacls.exe', str(self.config)]), before)
        self.assertFalse((self.config / 'runtime').exists())

    @unittest.skipIf(os.name == 'nt', 'POSIX mode 验证；Windows 走 ACL')
    def test_private_directory_rejects_shared_permissions_without_chmod(self):
        from capy import storage

        self.config.mkdir()
        self.config.chmod(0o755)
        with self.assertRaises(PermissionError):
            storage.private_dir(self.config / 'runtime')
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o755)
        self.assertFalse((self.config / 'runtime').exists())
