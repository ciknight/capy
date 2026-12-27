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

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def ignore(self, rules):
        (self.repo / ".gitignore").write_text(rules, encoding="utf-8")

    def test_init_refuses_unignored_private_file(self):
        with self.assertRaisesRegex(SwitchError, "忽略"):
            self.app.init(TOKEN, None)
        self.assertFalse((self.app.config_dir / "private.json").exists())
        self.assertFalse((self.app.config_dir / "base.json").exists())

    def test_replace_private_refuses_unignored_backup(self):
        self.ignore(".capy/\n")
        self.app.init(TOKEN, None)
        private = self.app.config_dir / "private.json"
        before = private.read_bytes()
        self.ignore("private.json\n")
        with self.assertRaisesRegex(SwitchError, "忽略"):
            self.app.init("fake-replacement", None, confirm=True)
        self.assertEqual(private.read_bytes(), before)
        self.assertFalse((self.app.config_dir / "backups").exists())

    def test_profile_and_base_refuse_force_added_files(self):
        self.ignore(".capy/\n")
        self.app.init(TOKEN, None)
        self.git("add", "-f", "--", str(self.app.config_dir / "base.json"),
                 str(self.app.profile_dir / "glm.json"))
        base = self.app.base_get()
        profile = self.app.profile_edit("glm")
        for write in (
            lambda: self.app.base_save({"model": "opus"}, base["revision"]),
            lambda: self.app.profile_save("glm", {"model": "opus"}, revision=profile["revision"]),
        ):
            with self.subTest(write=write), self.assertRaisesRegex(SwitchError, "跟踪"):
                write()
        self.assertEqual(self.app.base_get(), base)
        self.assertEqual(self.app.profile_edit("glm"), profile)

    def test_profile_create_refuses_unignored_file(self):
        self.ignore(".capy/\n")
        self.app.init(TOKEN, None)
        self.ignore("")
        with self.assertRaisesRegex(SwitchError, "忽略"):
            self.app.profile_save("custom", {"env": {"API_TOKEN": TOKEN}}, create=True)
        self.assertFalse((self.app.profile_dir / "custom.json").exists())

    def test_global_use_requires_ignored_untracked_settings(self):
        self.ignore(".capy/\n")
        self.app.init(TOKEN, None)
        with self.assertRaisesRegex(SwitchError, "忽略"):
            self.app.apply_global("glm", confirm=True)
        self.assertFalse(self.app.settings_path.exists())
        self.ignore(".capy/\nsettings.json\n")
        self.app.apply_global("glm", confirm=True)
        self.git("add", "-f", "--", str(self.app.settings_path))
        before = self.app.settings_path.read_bytes()
        with self.assertRaisesRegex(SwitchError, "跟踪"):
            self.app.apply_global("gpt", confirm=True)
        self.assertEqual(self.app.settings_path.read_bytes(), before)
        self.assertFalse((self.app.config_dir / "backups").exists())

    @unittest.skipUnless(os.name == "nt", "测试 Windows 不区分大小写的路径")
    def test_global_use_refuses_alternate_casing_in_git_index(self):
        self.ignore(".capy/\nsettings.json\n")
        self.app.init(TOKEN, None)
        alternate = self.app.settings_path.with_name("SETTINGS.JSON")
        alternate.write_text('{"model":"old"}', encoding="utf-8")
        self.git("add", "-f", "--", str(alternate))
        with self.assertRaisesRegex(SwitchError, "跟踪"):
            self.app.apply_global("glm", confirm=True)
        self.assertEqual(json.loads(alternate.read_bytes()), {"model": "old"})

    def test_global_use_does_not_copy_existing_settings_into_unignored_backup(self):
        self.ignore(".capy/\nsettings.json\n")
        self.app.init(TOKEN, None)
        self.app.apply_global("glm", confirm=True)
        self.ignore("settings.json\n")
        before = self.app.settings_path.stat()
        contents = self.app.settings_path.read_bytes()
        with self.assertRaisesRegex(SwitchError, "忽略"):
            self.app.apply_global("gpt", confirm=True)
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
        self.app.init(TOKEN, None)
        target = self.app.profile_dir / 'glm.json'
        revision = self.app.profile_edit('glm')['revision']
        self.assert_external_edit_preserved('check_git_target', target, target, lambda:
            self.app.profile_save('glm', {'model': 'opus'}, revision=revision))

    def test_profile_create_rejects_external_creation_during_git_check(self):
        self.ignore('.capy/\n')
        self.app.init(TOKEN, None)
        target = self.app.profile_dir / 'custom.json'
        self.assert_external_edit_preserved('check_git_target', target, target, lambda:
            self.app.profile_save('custom', {'model': 'opus'}, create=True))

    def test_base_save_rejects_external_change_during_backup(self):
        self.ignore('.capy/\n')
        self.app.init(TOKEN, None)
        target = self.app.config_dir / 'base.json'
        revision = self.app.base_get()['revision']
        self.assert_external_edit_preserved('_backup', target, target, lambda:
            self.app.base_save({'model': 'opus'}, revision))

    def test_global_use_rejects_external_change_during_backup(self):
        self.ignore('.capy/\nsettings.json\n')
        self.app.init(TOKEN, None)
        self.app.apply_global('glm', confirm=True)
        target = self.app.settings_path
        self.assert_external_edit_preserved('_backup', target, target, lambda:
            self.app.apply_global('gpt', confirm=True))

    def test_local_use_rejects_external_creation_during_git_check(self):
        self.ignore('.capy/\n/.claude/settings.local.json\n')
        self.app.init(TOKEN, None)
        target = self.repo / '.claude' / 'settings.local.json'
        target.parent.mkdir()
        self.assert_external_edit_preserved('check_git_target', target, target, lambda:
            self.app.apply_local(str(self.repo), 'glm', 'absent', confirm=True))

    def test_init_rejects_external_creation_of_base_during_git_check(self):
        self.ignore('.capy/\n')
        private = self.app.config_dir / 'private.json'
        base = self.app.config_dir / 'base.json'
        self.assert_external_edit_preserved('check_git_target', private, base, lambda:
            self.app.init(TOKEN, None))
        self.assertFalse(private.exists())

    def test_init_rejects_external_change_of_private_during_backup(self):
        self.ignore('.capy/\n')
        self.app.init(TOKEN, 'https://old.example.invalid')
        target = self.app.config_dir / 'private.json'
        self.assert_external_edit_preserved('_backup', target, target, lambda:
            self.app.init('new-fake-token', None, confirm=True, preserve_base_url=True))

    def test_local_stage_is_git_protected_with_only_target_ignored(self):
        rules = '.capy/\n/.claude/settings.local.json\n'
        self.ignore(rules)
        self.app.init(TOKEN, None)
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
            self.app.apply_local(str(self.repo), 'glm', 'absent', confirm=True)
        self.assertEqual(len(observed), 1)
        self.assertFalse(observed[0].exists())
        self.assertEqual(exclude.read_bytes(), before)
        self.assertEqual((self.repo / '.gitignore').read_text(encoding='utf-8'), rules)
        self.assertEqual(json.loads(target.read_bytes())['env']['ANTHROPIC_AUTH_TOKEN'], TOKEN)

    def test_local_rechecks_original_after_staging_even_with_same_size_and_mtime(self):
        self.ignore('.capy/\n/.claude/settings.local.json\n')
        self.app.init(TOKEN, None)
        target = self.repo / '.claude' / 'settings.local.json'
        target.parent.mkdir()
        target.write_bytes(b'{"model":"old"}')
        revision = hashlib.sha256(target.read_bytes()).hexdigest()
        stamp = target.stat()
        original = storage._stage

        @contextlib.contextmanager
        def change_after(*args):
            with original(*args) as stream:
                yield stream
            target.write_bytes(b'{"model":"new"}')
            os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

        with patch.object(storage, '_stage', change_after), self.assertRaises(SwitchError) as caught:
            self.app.apply_local(str(self.repo), 'glm', revision, confirm=True)
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(target.read_bytes(), b'{"model":"new"}')
        self.assertEqual(list(target.parent.iterdir()), [target])
        self.assertFalse(list((self.repo / '.git').glob('.capy-*.tmp')))

    def test_failed_cleanup_keeps_git_protection_for_residual_stage(self):
        self.ignore('.capy/\n/.claude/settings.local.json\n')
        self.app.init(TOKEN, None)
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
            self.app.apply_local(str(self.repo), 'glm', 'absent', confirm=True)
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
        self.app.init(TOKEN, None)
        with patch("capy.cc_switch.subprocess.run", side_effect=AssertionError("只读状态不应运行 Git")):
            self.assertTrue(self.app.status()["initialized"])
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
            app.init(TOKEN, None)
            app.apply_global("glm", confirm=True)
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
        mon = SimpleNamespace(cc_switch=CCSwitch(self.root_a), lock=threading.Lock(), hosted={1: self.host})
        mon.mark_affected_hosted = Monitor.mark_affected_hosted.__get__(mon)
        mon.mark_hosted_for_cwd = Monitor.mark_hosted_for_cwd.__get__(mon)
        self.handler = make_handler(mon, 1)

    def request(self, payload):
        # 直接调用实际路由，不启动监听器，也不创建托管进程。
        wire = json.dumps(payload).encode()
        response = []
        handler = self.handler.__new__(self.handler)
        handler.path = "/cc-switch/invalidate"
        handler.command = "POST"
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {"Content-Type": "application/json", "Content-Length": str(len(wire))}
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

    def test_matching_and_legacy_notifications_still_mark_host(self):
        for payload in ({"scope": "global", "config_root": root_id(self.root_a)}, {"scope": "global"}):
            self.host.needs_rehost = False
            self.assertEqual(self.request(payload), (200, {"affected_hosted": 1}))
            self.assertTrue(self.host.needs_rehost)

    def test_present_but_invalid_fingerprint_is_not_legacy(self):
        for value in (None, 1, "", "/root", "é" * 64):
            with self.subTest(value=value):
                response, _ = self.request({"scope": "global", "config_root": value})
                self.assertEqual(response, 400)
                self.assertFalse(self.host.needs_rehost)

    def test_cli_sends_normalized_root_of_its_config_not_receiver(self):
        app = CCSwitch(self.root_b / ".." / "root-b")
        app.init(TOKEN, None)
        calls = []

        def notify(url, payload):
            calls.append(self.request(payload)[0])
            self.assertEqual(payload.get("config_root"), root_id(self.root_b))

        with (patch.object(config, "CLAUDE_DIR", self.root_a),
              patch.object(cc_switch_cli, "_notify_server", notify),
              patch.object(cc_switch_cli, "version", return_value="0.0.0")):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cc_switch_cli.main(["use", "glm"], cc=app, cwd=self.root,
                                                     notify_url="http://127.0.0.1:8765"), 0)
        self.assertEqual(calls, [409])
        self.assertFalse(self.host.needs_rehost)
