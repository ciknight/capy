"""CLI 配置作用域、只读预览与敏感信息隔离。"""
import contextlib
import io
import urllib.parse
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from capy import cc_switch_cli as cli, config
from capy.cc_switch import CCSwitch, SwitchError

SECRET = 'fake-cli-test-token-123456'
BASE_URL = 'https://api.example.invalid/private-path'


def capture(fn):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = fn()
    return code, out.getvalue(), err.getvalue()


class CCSwitchCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.project = self.home / 'project'
        self.project.mkdir()
        self.cc = CCSwitch(self.home / 'claude', home=self.home)
        self.cc.init(SECRET, BASE_URL)
        self.cc.profile_save('custom', {'version': 2, 'connection': 'default',
                                         'model': 'preview-model'}, create=True)

    def run_cli(self, args):
        return cli.main(args, cc=self.cc, cwd=self.project, notify_url='')

    def test_catalog_status_do_not_expose_credentials(self):
        for command in ('list', 'status'):
            code, out, err = capture(lambda: self.run_cli([command]))
            self.assertEqual(code, 0, err)
            self.assertIn('custom', out)
            for secret in (SECRET, 'private-path', 'secret=1'):
                self.assertNotIn(secret, out + err)

    def default(self, *args):
        return capture(lambda: cli.main(['default', *args], cc=self.cc, cwd=self.project,
                                        notify_url='http://127.0.0.1:8765'))

    def test_default_online_posts_seen_revision_and_merged_root(self):
        from capy.model_choices import ChoiceStore
        before = ChoiceStore(self.cc).snapshot()
        fingerprint = config.config_root_fingerprint(self.cc.claude_dir)
        for project in (False, True):
            state = {'config_root': fingerprint, 'revision': 'seen', 'root': str(self.home) if project else None}
            with patch('http.client.HTTPConnection') as factory:
                conn = factory.return_value
                conn.getresponse.return_value.status = 200
                conn.getresponse.return_value.length = 0
                conn.getresponse.return_value.read.side_effect = [json.dumps(state).encode(),
                                                                  b'{"ok":true,"revision":"saved"}']
                code, _, err = self.default('--project', 'glm') if project else self.default('glm')
                self.assertEqual(code, 0, err)
                self.assertEqual(ChoiceStore(self.cc).snapshot(), before)
                self.assertEqual(conn.request.call_count, 2)
                get, post = conn.request.call_args_list
                query = '?' + urllib.parse.urlencode({'cwd': str(self.project)}) if project else ''
                self.assertEqual(get.args[:2], ('GET', '/config/state' + query))
                self.assertEqual(post.args[:2], ('POST', '/config/choice'))
                payload = {'scope': 'project' if project else 'global', 'revision': 'seen',
                           'choice': {'mode': 'profile', 'profile': 'glm', 'model': None},
                           'config_root': fingerprint}
                if project:
                    payload['cwd'] = str(self.home)
                self.assertEqual(json.loads(post.args[2]), payload)
                self.assertEqual(ChoiceStore(self.cc).snapshot(), before)

    def test_default_never_writes_on_ambiguous_or_rejected_service(self):
        from capy.model_choices import ChoiceStore
        before = ChoiceStore(self.cc).snapshot()
        state = {'config_root': config.config_root_fingerprint(self.cc.claude_dir), 'revision': 'seen'}
        for status, body in [(302, b'{}'), (409, SECRET.encode()), (200, b'bad'), (200, b'{}'),
                             (200, json.dumps(dict(state, config_root='other')).encode()),
                             (200, TimeoutError()), (200, ConnectionRefusedError())]:
            with self.subTest(status=status, body=body), patch('http.client.HTTPConnection') as factory:
                conn = factory.return_value
                conn.getresponse.return_value.status = status
                conn.getresponse.return_value.length = 0
                conn.getresponse.return_value.read.side_effect = [body]
                code, out, err = self.default('glm')
                self.assertEqual(code, 1)
                self.assertNotIn(SECRET, out + err)
                self.assertEqual(ChoiceStore(self.cc).snapshot(), before)
        for failure in (TimeoutError(), ConnectionResetError()):
            with patch('http.client.HTTPConnection') as factory:
                factory.return_value.connect.side_effect = failure
                self.assertEqual(self.default('glm')[0], 1)
                self.assertEqual(ChoiceStore(self.cc).snapshot(), before)

    def test_default_never_retries_failed_post_offline(self):
        from capy.model_choices import ChoiceStore
        before = ChoiceStore(self.cc).snapshot()
        state = {'config_root': config.config_root_fingerprint(self.cc.claude_dir), 'revision': 'seen'}
        for failure in (ConnectionRefusedError(), TimeoutError(), b'{"ok":false}', b'{}'):
            with patch('http.client.HTTPConnection') as factory:
                conn = factory.return_value
                conn.getresponse.return_value.status = 200
                conn.getresponse.return_value.length = 0
                conn.getresponse.return_value.read.side_effect = [json.dumps(state).encode(), failure]
                self.assertEqual(self.default('glm')[0], 1)
                self.assertEqual(ChoiceStore(self.cc).snapshot(), before)

    def test_default_refuses_incomplete_state_and_nonlocal_url(self):
        from capy.model_choices import ChoiceStore
        before = ChoiceStore(self.cc).snapshot()
        state = {'config_root': config.config_root_fingerprint(self.cc.claude_dir), 'revision': 'seen'}
        with patch('http.client.HTTPConnection') as factory:
            response = factory.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(state).encode()
            response.length = len(response.read.return_value) + 1
            self.assertEqual(self.default('glm')[0], 1)
            self.assertEqual(factory.return_value.request.call_count, 1)
            factory.reset_mock()
            for url in ('http://example.invalid', 'http://127.0.0.1:0', 'http://127.0.0.1:'):
                code, _, _ = capture(lambda: cli.main(['default', 'glm'], cc=self.cc,
                                                       cwd=self.project, notify_url=url))
                self.assertEqual(code, 1)
            factory.assert_not_called()
        self.assertEqual(ChoiceStore(self.cc).snapshot(), before)

    def test_default_not_snapshot_and_local_decline(self):
        target = self.project / '.claude' / 'settings.local.json'
        with patch('http.client.HTTPConnection') as factory:
            factory.return_value.connect.side_effect = ConnectionRefusedError()
            code, _, err = self.default('--project', 'glm')
            self.assertEqual(code, 0, err)
            self.assertFalse(target.exists())
            with patch.object(cli, '_read_input', return_value='n'):
                code, out, err = capture(lambda: self.run_cli(['local', 'glm']))
        self.assertEqual(code, 2, err)
        self.assertIn('已取消', out)
        self.assertFalse(target.exists())
        from capy.model_choices import ChoiceStore
        data = ChoiceStore(self.cc).snapshot()
        self.assertEqual(next(iter(data['projects'].values()))['profile'], 'glm')

    def test_local_noninteractive_cannot_confirm(self):
        with patch('builtins.input', side_effect=EOFError), patch.object(cli, '_notify_server') as notify:
            code, out, err = capture(lambda: self.run_cli(['local', 'glm']))
        self.assertEqual(code, 1)
        self.assertFalse((self.project / '.claude' / 'settings.local.json').exists())
        self.assertNotIn(SECRET, out + err)
        notify.assert_not_called()

    def test_snapshot_confirmation_and_undo_preserve_unrelated(self):
        target = self.project / '.claude' / 'settings.local.json'
        target.parent.mkdir()
        from capy import storage
        storage.write_settings(target, json.dumps({'enabledPlugins': {'demo@market': False}}).encode('utf8'))
        with patch.object(cli, '_read_input', return_value='y'), patch.object(cli, '_notify_server'):
            code, out, err = capture(lambda: self.run_cli(['local', 'custom']))
            self.assertEqual(code, 0, err)
            self.assertIn(str(target), out)
            self.assertEqual(json.loads(target.read_text(encoding='utf8'))['enabledPlugins'], {'demo@market': False})
            code, out, err = capture(lambda: self.run_cli(['local', '--undo']))
            self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(target.read_text(encoding='utf8')), {'enabledPlugins': {'demo@market': False}})
        self.assertNotIn(SECRET, out + err)

    def test_env_same_plan_preview_and_materialization(self):
        before = set(self.home.rglob('*'))
        code, out, err = capture(lambda: self.run_cli(['env', '--print', 'custom']))
        self.assertEqual(code, 0, err)
        preview = json.loads(out)
        self.assertEqual(preview['profile'], 'custom')
        self.assertEqual(preview['model'], 'preview-model')
        self.assertEqual(before, set(self.home.rglob('*')))
        for secret in (SECRET, 'private-path', 'secret=1'):
            self.assertNotIn(secret, out + err)
        captured = {}
        def run(cmd, env):
            captured['cmd'], captured['env'] = cmd, env
            self.assertEqual(cmd.count('--settings'), 1)
            path = Path(cmd[cmd.index('--settings') + 1])
            captured['path'] = path
            captured['settings'] = json.loads(path.read_text(encoding='utf8'))
            return 7
        with patch.object(cli, '_run_claude', side_effect=run), \
                patch.object(cli.util, 'resolve_claude_bin', return_value='fake-claude'):
            code, out, err = capture(lambda: self.run_cli(['env', 'custom', '--resume', 'sid']))
        self.assertEqual(code, 7, err)
        self.assertEqual(captured['settings']['env']['ANTHROPIC_AUTH_TOKEN'], SECRET)
        self.assertEqual(captured['settings']['env']['ANTHROPIC_MODEL'], preview['model'])
        self.assertFalse(captured['path'].exists())
        self.assertNotIn(SECRET, out + err)
        self.assertEqual(captured['env']['CLAUDE_CONFIG_DIR'], str(self.cc.claude_dir))

    def test_env_rejects_duplicate_settings_and_token_never_printed(self):
        with patch.object(cli, '_run_claude') as run:
            code, out, err = capture(lambda: self.run_cli(['env', 'custom', '--settings', '{}', '--settings', '{}']))
        self.assertEqual(code, 1)
        run.assert_not_called()
        self.assertNotIn(SECRET, out + err)

    def test_profile_edit_uses_temporary_copy_and_validation(self):
        original = self.cc.profile_edit('custom')
        seen = []
        def editor(path):
            seen.append(Path(path))
            self.assertNotEqual(path, self.cc.profile_dir / 'custom.json')
            path.write_text('{"version":2,"connection":"default","model":"changed"}', encoding='utf8')
        with patch.object(cli, '_open_editor', side_effect=editor), patch.object(cli, '_notify_server'):
            code, _, err = capture(lambda: self.run_cli(['edit', 'custom']))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.cc.profile_edit('custom')['content']['model'], 'changed')
        self.assertFalse(seen[0].exists())
        with patch.object(cli, '_open_editor', side_effect=lambda path: path.write_text('{"env":{"TOKEN":"leak"}}', encoding='utf8')):
            code, out, err = capture(lambda: self.run_cli(['edit', 'custom']))
        self.assertEqual(code, 1)
        self.assertEqual(self.cc.profile_edit('custom')['content']['model'], 'changed')
        self.assertNotIn('leak', out + err)
        self.assertNotEqual(original['revision'], self.cc.profile_edit('custom')['revision'])

    def test_init_sync_add_and_remove_use_validated_backend(self):
        fresh = CCSwitch(self.home / 'fresh', home=self.home)
        with patch.object(cli, '_read_input', return_value='https://example.invalid'), \
                patch.object(cli, '_read_secret', return_value=SECRET), patch.object(cli, '_notify_server'):
            code, out, err = capture(lambda: cli.main(['init'], cc=fresh, cwd=self.project, notify_url=''))
            self.assertEqual(code, 0, err)
            self.assertNotIn(SECRET, out + err)
            code, _, err = capture(lambda: cli.main(['sync'], cc=fresh, cwd=self.project, notify_url=''))
            self.assertEqual(code, 0, err)
            with patch.object(cli, '_open_editor', return_value=None):
                code, _, err = capture(lambda: cli.main(['add', 'new'], cc=fresh, cwd=self.project, notify_url=''))
            self.assertEqual(code, 0, err)
            self.assertEqual(fresh.profile_edit('new')['content']['version'], 2)
            code, _, err = capture(lambda: cli.main(['remove', 'new'], cc=fresh, cwd=self.project, notify_url=''))
            self.assertEqual(code, 0, err)
            self.assertNotIn('new', [p['name'] for p in fresh.catalog()['profiles']])

    def test_connection_set_and_delete_referenced_profile(self):
        with patch.object(cli, '_read_input', return_value='https://new.example.invalid'), \
                patch.object(cli, '_read_secret', return_value=SECRET), patch.object(cli, '_notify_server'):
            code, out, err = capture(lambda: self.run_cli(['connection', 'set', 'new']))
        self.assertEqual(code, 0, err)
        self.assertNotIn(SECRET, out + err)
        with patch.object(cli, '_notify_server'):
            code, _, err = capture(lambda: self.run_cli(['connection', 'remove', 'default']))
        self.assertEqual(code, 1)
        self.assertNotIn(SECRET, err)

    def test_unchanged_commands_do_not_notify(self):
        from capy.environment_edits import template_get, template_save
        template_save(self.cc, {'version': 2, 'language': '中文'}, template_get(self.cc)['revision'])
        with patch.object(cli, '_notify_server') as notify, patch.object(cli, '_open_editor'), \
                patch.object(cli, '_read_input', return_value='y'):
            for args in (['sync'], ['edit', 'custom'], ['environment', 'user', '--edit'],
                         ['template', 'apply'], ['use', 'glm']):
                code, _, err = capture(lambda: self.run_cli(args))
                self.assertEqual(code, 0, err)
            notify.reset_mock()
            for args in (['sync'], ['edit', 'custom'], ['environment', 'user', '--edit'],
                         ['template', 'apply'], ['use', 'glm'], ['use', '--forget']):
                with self.subTest(args=args):
                    code, _, err = capture(lambda: self.run_cli(args))
                    self.assertEqual(code, 0, err)
                    notify.assert_not_called()
                    notify.reset_mock()

    def test_connection_notifies_only_referencing_profiles_on_real_change(self):
        self.cc.connection_save('other', BASE_URL, SECRET)
        self.cc.profile_save('other', {'version': 2, 'connection': 'other', 'model': 'sonnet'}, create=True)
        with patch.object(cli, '_notify_server') as notify, patch.object(cli, '_read_input', return_value=BASE_URL), \
                patch.object(cli, '_read_secret', return_value=SECRET) as token:
            args = ['connection', 'set', 'default']
            self.assertEqual(capture(lambda: self.run_cli(args))[0], 0)
            notify.assert_not_called()
            token.return_value = 'fake-new-token'
            self.assertEqual(capture(lambda: self.run_cli(args))[0], 0)
            self.assertEqual(notify.call_args.args[1], {'scope': 'profiles',
                'profiles': ['custom', 'glm', 'gpt', 'kimi'],
                'config_root': config.config_root_fingerprint(self.cc.claude_dir)})

    def test_env_preserves_claude_separator_after_cli_separator(self):
        with patch.object(cli, '_run_claude', return_value=0) as run, \
                patch.object(cli.util, 'resolve_claude_bin', return_value='fake-claude'):
            code, _, err = capture(lambda: self.run_cli(['env', 'custom', '--', '--', '--settings', 'prompt']))
            self.assertEqual(code, 0, err)
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[-3:], ['--', '--settings', 'prompt'])
            self.assertLess(cmd.index('--settings'), cmd.index('--'))

    def test_apply_template_option_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli._parser().parse_args(['local', '--apply-template', 'glm'])

    def test_environment_edit_targets_actual_scope(self):
        from capy import native_settings
        child = self.project / 'child'
        child.mkdir()
        opened = []
        with patch.object(native_settings, 'project_dir', return_value=self.project), \
                patch.object(cli, '_open_editor', side_effect=opened.append), patch.object(cli, '_notify_server'):
            for scope in ('local', 'project'):
                code, _, err = capture(lambda: cli.main(['environment', scope, '--edit'], cc=self.cc,
                                                        cwd=child, notify_url=''))
                self.assertEqual(code, 0, err)
        self.assertEqual(opened, [self.project / '.claude' / 'settings.local.json',
                                  child / '.claude' / 'settings.json'])

    def test_symlinked_native_directory_refused_before_editor(self):
        outside = self.home / 'outside'
        outside.mkdir()
        try:
            os.symlink(outside, self.project / '.claude', target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('平台不允许创建符号链接')
        with patch.object(cli, '_open_editor') as editor:
            code, out, err = capture(lambda: self.run_cli(['environment', 'project', '--edit']))
        self.assertEqual(code, 1)
        editor.assert_not_called()
        self.assertNotIn(SECRET, out + err)

    def test_notification_rejects_external_urls(self):
        for url in ('https://localhost', 'http://example.invalid', 'http://user@localhost', 'http://localhost/path'):
            with patch('urllib.request.build_opener') as opener:
                self.assertIsNone(cli._notify_server(url, {'scope': 'global'}))
                opener.assert_not_called()


if __name__ == '__main__':
    unittest.main()
