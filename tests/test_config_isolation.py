import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from capy import cc_launch, cc_switch, cc_switch_cli, config, storage
from capy.cc_switch import CCSwitch, SwitchError
from capy.core import Monitor
from capy.http_api import make_handler


TOKEN = "fake-config-isolation-token"


def root_id(root):
    return hashlib.sha256(os.fsencode(os.path.normcase(str(root)))).hexdigest()


@unittest.skipUnless(shutil.which("git"), "需要本地 Git")
class ConfigGitIsolationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.config_root = self.repo / "配置 [B]" / "claude"
        self.app = CCSwitch(self.config_root)
        env = patch.dict(os.environ, {
            "HOME": str(self.root), "USERPROFILE": str(self.root),
            "GIT_CONFIG_GLOBAL": str(self.root / "no-global-git-config"),
            "GIT_CONFIG_NOSYSTEM": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        self.git("init", "-q")

    def apply_snapshot(self, scope, profile):
        from capy.terminal_snapshot import snapshot_change
        operation = {'scope': scope, 'action': 'apply', 'profile': profile}
        preview = snapshot_change(self.app, str(self.repo), operation)
        return snapshot_change(self.app, str(self.repo), operation, ticket=preview['ticket'])

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def ignore(self, rules):
        (self.repo / ".gitignore").write_text(rules, encoding="utf-8")

    def test_init_refuses_unignored_private_file(self):
        with self.assertRaisesRegex(SwitchError, "忽略"):
            self.app.init(TOKEN, 'https://example.invalid')
        self.assertFalse((self.app.config_dir / "private.json").exists())
        self.assertFalse((self.app.config_dir / "base.json").exists())

    def test_replace_private_refuses_unignored_backup(self):
        self.ignore(".capy/\n")
        self.app.init(TOKEN, 'https://example.invalid')
        private = self.app.config_dir / "private.json"
        before = private.read_bytes()
        self.ignore("private.json\n")
        with self.assertRaisesRegex(SwitchError, "忽略"):
            revision = self.app.catalog()['connections'][0]['revision']
            self.app.connection_save('default', 'https://example.invalid', 'fake-replacement', revision=revision)
        self.assertEqual(private.read_bytes(), before)
        self.assertFalse((self.app.config_dir / "backups").exists())

    def test_profile_and_base_refuse_force_added_files(self):
        self.ignore(".capy/\n")
        self.app.init(TOKEN, 'https://example.invalid')
        from capy.environment_edits import template_get, template_save
        initial = template_get(self.app)
        template_save(self.app, {'version': 2, 'language': '中文'}, initial['revision'])
        self.git("add", "-f", "--", str(self.app.config_dir / "base.json"),
                 str(self.app.profile_dir / "glm.json"))
        base = template_get(self.app)
        profile = self.app.profile_edit("glm")
        for write in (
            lambda: template_save(self.app, {'version': 2, 'language': 'English'}, base['revision']),
            lambda: self.app.profile_save("glm", {"version": 2, "connection": "default", "model": "opus"}, revision=profile["revision"]),
        ):
            with self.subTest(write=write), self.assertRaisesRegex(SwitchError, "跟踪"):
                write()
        self.assertEqual(template_get(self.app), base)
        self.assertEqual(self.app.profile_edit("glm"), profile)

    def test_profile_create_refuses_unignored_file(self):
        self.ignore(".capy/\n")
        self.app.init(TOKEN, 'https://example.invalid')
        self.ignore("")
        with self.assertRaisesRegex(SwitchError, "忽略"):
            self.app.profile_save("custom", {"version": 2, "connection": "default", "model": "opus"}, create=True)
        self.assertFalse((self.app.profile_dir / "custom.json").exists())

    def test_global_use_requires_ignored_untracked_settings(self):
        self.ignore(".capy/\n")
        self.app.init(TOKEN, 'https://example.invalid')
        with self.assertRaisesRegex(SwitchError, "忽略"):
            self.apply_snapshot('user', 'glm')
        self.assertFalse(self.app.settings_path.exists())
        self.ignore(".capy/\nsettings.json\n")
        self.apply_snapshot('user', 'glm')
        self.git("add", "-f", "--", str(self.app.settings_path))
        before = self.app.settings_path.read_bytes()
        with self.assertRaisesRegex(SwitchError, "跟踪"):
            self.apply_snapshot('user', 'gpt')
        self.assertEqual(self.app.settings_path.read_bytes(), before)
        self.assertFalse((self.app.config_dir / "backups").exists())

    @unittest.skipUnless(os.name == "nt", "测试 Windows 不区分大小写的路径")
    def test_global_use_refuses_alternate_casing_in_git_index(self):
        self.ignore(".capy/\nsettings.json\n")
        self.app.init(TOKEN, 'https://example.invalid')
        alternate = self.app.settings_path.with_name("SETTINGS.JSON")
        alternate.write_text('{"model":"old"}', encoding="utf-8")
        self.git("add", "-f", "--", str(alternate))
        with self.assertRaisesRegex(SwitchError, "跟踪"):
            self.apply_snapshot('user', 'glm')
        self.assertEqual(json.loads(alternate.read_bytes()), {"model": "old"})

    def test_global_use_does_not_copy_existing_settings_into_unignored_backup(self):
        self.ignore(".capy/\nsettings.json\n")
        self.app.init(TOKEN, 'https://example.invalid')
        self.apply_snapshot('user', 'glm')
        self.ignore("settings.json\n")
        before = self.app.settings_path.stat()
        contents = self.app.settings_path.read_bytes()
        with self.assertRaisesRegex(SwitchError, "忽略"):
            self.apply_snapshot('user', 'gpt')
        self.assertEqual(self.app.settings_path.read_bytes(), contents)
        self.assertTrue(os.path.samestat(before, self.app.settings_path.stat()))
        self.assertFalse((self.app.config_dir / "backups").exists())

    def assert_external_edit_preserved(self, boundary, watched, target, write):
        external = b'{"external":true}'
        original = getattr(cc_switch, boundary)

        def change_after(*args, **kwargs):
            result = original(*args, **kwargs)
            if Path(args[0] if boundary == 'check_git_target' else args[1]) == watched:
                target.write_bytes(external)
            return result

        with patch.object(cc_switch, boundary, side_effect=change_after):
            with self.assertRaises(SwitchError) as caught:
                write()
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(target.read_bytes(), external)

    def test_profile_edit_rejects_external_change_during_git_check(self):
        self.ignore('.capy/\n')
        self.app.init(TOKEN, 'https://example.invalid')
        target = self.app.profile_dir / 'glm.json'
        revision = self.app.profile_edit('glm')['revision']
        self.assert_external_edit_preserved('check_git_target', target, target, lambda:
            self.app.profile_save('glm', {'version': 2, 'connection': 'default', 'model': 'opus'}, revision=revision))

    def test_profile_create_rejects_external_creation_during_git_check(self):
        self.ignore('.capy/\n')
        self.app.init(TOKEN, 'https://example.invalid')
        target = self.app.profile_dir / 'custom.json'
        self.assert_external_edit_preserved('check_git_target', target, target, lambda:
            self.app.profile_save('custom', {'version': 2, 'connection': 'default', 'model': 'opus'}, create=True))

    def test_base_save_rejects_external_change_during_backup(self):
        self.ignore('.capy/\n')
        self.app.init(TOKEN, 'https://example.invalid')
        from capy.environment_edits import template_get, template_save
        initial = template_get(self.app)
        template_save(self.app, {'version': 2, 'language': '中文'}, initial['revision'])
        target = self.app.config_dir / 'base.json'
        revision = template_get(self.app)['revision']
        self.assert_external_edit_preserved('_backup', target, target, lambda:
            template_save(self.app, {'version': 2, 'language': 'English'}, revision))

    def test_global_use_rejects_external_change_during_backup(self):
        self.ignore('.capy/\nsettings.json\n')
        self.app.init(TOKEN, 'https://example.invalid')
        self.apply_snapshot('user', 'glm')
        target = self.app.settings_path
        self.assert_external_edit_preserved('_backup', target, target, lambda:
            self.apply_snapshot('user', 'gpt'))

    def test_local_use_rejects_external_creation_during_git_check(self):
        self.ignore('.capy/\n/.claude/settings.local.json\n')
        self.app.init(TOKEN, 'https://example.invalid')
        target = self.repo / '.claude' / 'settings.local.json'
        target.parent.mkdir()
        self.assert_external_edit_preserved('check_git_target', target, target, lambda:
            self.apply_snapshot('local', 'glm'))

    def test_init_rejects_external_creation_of_private_during_git_check(self):
        self.ignore('.capy/\n')
        private = self.app.config_dir / 'private.json'
        self.assert_external_edit_preserved('check_git_target', private, private, lambda:
            self.app.init(TOKEN, 'https://example.invalid'))

    def test_connection_rejects_external_change_of_private_during_backup(self):
        self.ignore('.capy/\n')
        self.app.init(TOKEN, 'https://old.example.invalid')
        target = self.app.config_dir / 'private.json'
        revision = self.app.catalog()['connections'][0]['revision']
        self.assert_external_edit_preserved('_backup', target, target, lambda:
            self.app.connection_save('default', 'https://example.invalid', 'new-fake-token', revision=revision))

    def test_local_stage_is_git_protected_with_only_target_ignored(self):
        rules = '.capy/\n/.claude/settings.local.json\n'
        self.ignore(rules)
        self.app.init(TOKEN, 'https://example.invalid')
        target = self.repo / '.claude' / 'settings.local.json'
        observed = []
        replace = os.replace
        exclude = self.repo / '.git' / 'info' / 'exclude'
        before = exclude.read_bytes()

        def inspect_stage(source, dest):
            if Path(dest) == target:
                observed.append(Path(source))
                untracked = self.git('ls-files', '--others', '--exclude-standard', '-z').stdout
                relative = Path(source).relative_to(self.repo).as_posix().encode()
                self.assertNotIn(relative, untracked.split(b'\0'))
            return replace(source, dest)

        with patch.object(storage.os, 'replace', side_effect=inspect_stage):
            self.apply_snapshot('local', 'glm')
        self.assertEqual(len(observed), 1)
        self.assertFalse(observed[0].exists())
        self.assertEqual(exclude.read_bytes(), before)
        self.assertEqual((self.repo / '.gitignore').read_text(encoding='utf-8'), rules)
        self.assertEqual(json.loads(target.read_bytes())['env']['ANTHROPIC_AUTH_TOKEN'], TOKEN)

    def test_local_rechecks_original_after_staging_even_with_same_size_and_mtime(self):
        self.ignore('.capy/\n/.claude/settings.local.json\n')
        self.app.init(TOKEN, 'https://example.invalid')
        target = self.repo / '.claude' / 'settings.local.json'
        target.parent.mkdir()
        storage.write_settings(target, b'{"language":"one"}')
        stamp = target.stat()
        original = storage._stage

        @contextlib.contextmanager
        def change_after(*args):
            with original(*args) as stream:
                yield stream
            if args[1] == target:
                target.write_bytes(b'{"language":"two"}')
                os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

        with patch.object(storage, '_stage', change_after), self.assertRaises(SwitchError) as caught:
            self.apply_snapshot('local', 'glm')
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(target.read_bytes(), b'{"language":"two"}')
        self.assertEqual(list(target.parent.iterdir()), [target])
        self.assertFalse(list((self.repo / '.git').glob('.capy-*.tmp')))

    def test_failed_cleanup_keeps_git_protection_for_residual_stage(self):
        self.ignore('.capy/\n/.claude/settings.local.json\n')
        self.app.init(TOKEN, 'https://example.invalid')
        target = self.repo / '.claude' / 'settings.local.json'
        replace, unlink = os.replace, Path.unlink
        residual = []

        def refuse_replace(source, dest):
            if Path(dest) == target:
                residual.append(Path(source))
                raise PermissionError('测试：不能替换文件')
            return replace(source, dest)

        def refuse_cleanup(path, *args, **kwargs):
            if path in residual:
                raise PermissionError('测试：不能删除暂存文件')
            return unlink(path, *args, **kwargs)

        with (patch.object(storage.os, 'replace', side_effect=refuse_replace),
              patch.object(Path, 'unlink', refuse_cleanup), self.assertRaises(SwitchError)):
            self.apply_snapshot('local', 'glm')
        self.assertFalse(target.exists())
        self.assertEqual(len(residual), 1)
        self.assertTrue(residual[0].is_file())
        self.git('check-ignore', '--', str(residual[0]))

    def test_env_stage_never_writes_secret_to_unignored_path(self):
        self.ignore('env-*.json\n')
        original = storage._stage

        @contextlib.contextmanager
        def inspect_stage(path, source):
            self.git('check-ignore', '--', str(path))
            with original(path, source) as stream:
                yield stream

        with patch.object(storage, '_stage', inspect_stage), patch.object(config, 'CLAUDE_DIR', self.config_root):
            path = cc_launch.write_temp_settings({'env': {'API_TOKEN': TOKEN}})
            self.addCleanup(cc_launch.remove_temp_settings, path)
        self.assertEqual(json.loads(path.read_bytes())['env']['API_TOKEN'], TOKEN)

    def test_read_only_status_does_not_require_git(self):
        self.ignore(".capy/\n")
        self.app.init(TOKEN, 'https://example.invalid')
        with patch("capy.cc_switch.subprocess.run", side_effect=AssertionError("只读状态不应运行 Git")):
            self.assertEqual(self.app.catalog()['state'], 'ready')
            self.assertTrue(self.app.profile_edit("glm")["revision"])

    def test_temporary_settings_require_git_ignore_at_actual_location(self):
        with patch.object(config, "CLAUDE_DIR", self.config_root):
            with self.assertRaisesRegex(SwitchError, "忽略"):
                path = cc_launch.write_temp_settings({"env": {"API_TOKEN": TOKEN}})
                self.addCleanup(cc_launch.remove_temp_settings, path)
            self.ignore(".capy/\n")
            path = cc_launch.write_temp_settings({"env": {"API_TOKEN": TOKEN}})
            self.addCleanup(cc_launch.remove_temp_settings, path)
            self.assertEqual(json.loads(path.read_bytes())["env"]["API_TOKEN"], TOKEN)
            self.git("check-ignore", "--", str(path))

    def test_outside_repository_does_not_require_git(self):
        root = self.root / "standalone"
        app = CCSwitch(root)
        with patch.dict(os.environ, {"PATH": ""}), patch.object(config, "CLAUDE_DIR", root):
            from capy.terminal_snapshot import snapshot_change
            app.init(TOKEN, 'https://example.invalid')
            operation = {'scope': 'user', 'action': 'apply', 'profile': 'glm'}
            preview = snapshot_change(app, str(root), operation)
            snapshot_change(app, str(root), operation, ticket=preview['ticket'])
            path = cc_launch.write_temp_settings({})
            self.addCleanup(cc_launch.remove_temp_settings, path)
        self.assertTrue(app.settings_path.is_file())


class ConfigNotificationIsolationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.root_a = self.root / "root-a"
        self.root_b = self.root / "root-b"
        self.root_b.mkdir()
        self.host = SimpleNamespace(status="idle", profile="glm", cwd=str(self.root), needs_rehost=False)
        with patch.object(config, 'CLAUDE_DIR', self.root_a):
            mon = Monitor(600)
        mon.hosted[1] = self.host
        mon.emit = lambda *args, **kwargs: None
        self.handler = make_handler(mon, 1)

    def request(self, payload):
        # 直接调用实际路由，不启动监听器，也不创建托管进程。
        wire = json.dumps(payload).encode()
        response = []
        handler = self.handler.__new__(self.handler)
        handler.path = "/config/invalidate"
        handler.command = "POST"
        handler.client_address = ("127.0.0.1", 12345)
        from email.message import Message
        handler.headers = Message()
        handler.headers['Content-Type'] = 'application/json'
        handler.headers['Content-Length'] = str(len(wire))
        handler.connection = SimpleNamespace(gettimeout=lambda: None, settimeout=lambda value: None)
        handler.rfile = io.BytesIO(wire)
        handler._json = lambda body, code=200, **kwargs: response.append((code, body))
        with contextlib.redirect_stdout(io.StringIO()):
            handler.do_POST()
        return response.pop()

    def test_mismatched_root_rejected_before_any_scope_marks_host(self):
        for params in ({"scope": "global"}, {"scope": "profiles", "profiles": ["glm"]},
                       {"scope": "local", "cwd": str(self.root)}):
            with self.subTest(params=params):
                response, _ = self.request(dict(params, config_root=root_id(self.root_b)))
                self.assertEqual(response, 409)
                self.assertFalse(self.host.needs_rehost)

    def test_matching_notification_marks_host_and_missing_root_is_rejected(self):
        self.assertEqual(self.request({'scope': 'global', 'config_root': root_id(self.root_a)}),
                         (200, {'ok': True, 'affected_hosted': 1}))
        self.assertTrue(self.host.needs_rehost)
        self.host.needs_rehost = False
        self.assertEqual(self.request({'scope': 'global'})[0], 400)
        self.assertFalse(self.host.needs_rehost)

    def test_present_but_invalid_fingerprint_is_not_legacy(self):
        for value in (None, 1, "", "/root", "é" * 64):
            with self.subTest(value=value):
                response, _ = self.request({"scope": "global", "config_root": value})
                self.assertEqual(response, 400)
                self.assertFalse(self.host.needs_rehost)

    def test_cli_sends_normalized_root_of_its_config_not_receiver(self):
        app = CCSwitch(self.root_b / ".." / "root-b")
        app.init(TOKEN, 'https://example.invalid')
        calls = []

        def notify(url, payload):
            calls.append(self.request(payload)[0])
            self.assertEqual(payload.get("config_root"), root_id(self.root_b))

        with (patch.object(config, "CLAUDE_DIR", self.root_a),
              patch.object(cc_switch_cli, "_notify_server", notify),
              patch.object(cc_switch_cli, "version", return_value="0.0.0")):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cc_switch_cli.main(["remove", "glm"], cc=app, cwd=self.root,
                                                     notify_url="http://127.0.0.1:8765"), 0)
        self.assertEqual(calls, [409])
        self.assertFalse(self.host.needs_rehost)
