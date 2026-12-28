"""仅使用临时配置根和虚构凭据。"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from capy import environment_edits, storage, terminal_snapshot as snapshots
from capy.cc_switch import CCSwitch, SwitchError


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.cwd = Path(root.name) / 'project'
        self.cwd.mkdir()
        self.cc = CCSwitch(Path(root.name) / 'user')
        self.cc.init('test-credential-not-real', 'https://example.invalid')
        self.names = [p['name'] for p in self.cc.catalog()['profiles']]
        self.target = self.cc.claude_dir / 'settings.json'

    def change(self, action, profile=None, scope='user'):
        op = dict(action=action, scope=scope)
        if profile:
            op['profile'] = profile
        preview = snapshots.snapshot_change(self.cc, self.cwd, op)
        self.assertNotIn('test-credential', str(preview))
        return snapshots.snapshot_change(self.cc, self.cwd, op, ticket=preview['ticket'])

    def view(self, scope='user'):
        result = snapshots.snapshot_view(self.cc, self.cwd, scope)
        self.assertNotIn('test-credential', str(result))
        return result

    def test_undo_old_runtime_keys(self):
        from capy import model_catalog
        initial = {'env': {'API_TIMEOUT_MS': '123', 'CLAUDE_CODE_SUBAGENT_MODEL': 'original'}}
        storage.write_settings(self.target, json.dumps(initial).encode())
        compile_env = model_catalog.compile_env

        def old_compile(profile, record):
            return dict(compile_env(profile, record), API_TIMEOUT_MS='3000',
                        CLAUDE_CODE_SUBAGENT_MODEL='old-agent')

        with patch.object(model_catalog, 'compile_env', old_compile):
            self.change('apply', self.names[0])
        self.change('undo')
        self.assertEqual(json.loads(self.target.read_bytes()), initial)

    def test_restore_baseline(self):
        for initial in ({}, {'env': {}}, {'model': 'original', 'env': {'ANTHROPIC_AUTH_TOKEN': 'old'}}):
            with self.subTest(initial=initial):
                storage.write_settings(self.target, json.dumps(initial).encode())
                self.change('apply', self.names[0])
                self.change('apply', self.names[1])
                modified = json.loads(self.target.read_bytes())
                modified['enabledPlugins'] = {'off@market': False}
                self.target.write_text(json.dumps(modified), encoding='utf-8')
                self.change('undo')
                self.assertEqual(json.loads(self.target.read_bytes()),
                                 dict(initial, enabledPlugins={'off@market': False}))
                self.assertEqual(self.view()['state'], 'none')

    def test_final_sources_changed_before_replace(self):
        self.change('apply', self.names[0])
        before = self.target.read_bytes()
        name = self.names[1]
        write = storage.write_settings
        for source in ('layer', 'profile', 'connection', 'record'):
            with self.subTest(source=source):
                def race(path, raw, **kwargs):
                    if source == 'layer':
                        project = self.cwd / '.claude' / 'settings.json'
                        project.parent.mkdir(exist_ok=True)
                        project.write_text('{}')
                    elif source == 'record':
                        record = snapshots._file(self.cc, self.target)
                        storage.write_private(record, record.read_bytes() + b'\n')
                    else:
                        file = self.cc._profile_path(name) if source == 'profile' else self.cc.private_path
                        data = json.loads(file.read_bytes())
                        if source == 'profile':
                            data['model'] = 'changed-model'
                        else:
                            data['connections']['default']['token'] = 'changed-test-token'
                        storage.write_private(file, json.dumps(data).encode())
                    return write(path, raw, **kwargs)

                with patch.object(storage, 'write_settings', race), self.assertRaises(SwitchError) as error:
                    self.change('apply', name)
                self.assertEqual(error.exception.code, 409)
                self.assertEqual(self.target.read_bytes(), before)
                self.assertEqual(self.view()['profile'], self.names[0])
        self.change('undo')
        self.assertEqual(json.loads(self.target.read_bytes()), {})

    def test_recovery(self):
        for point in ('before', 'after', 'finish'):
            with self.subTest(point=point):
                write = snapshots.write_native

                def fail(*args, **kwargs):
                    if point == 'after':
                        write(*args, **kwargs)
                    raise OSError('模拟中断')

                hook = (patch.object(snapshots, '_finish', side_effect=OSError('模拟中断'))
                        if point == 'finish' else patch.object(snapshots, 'write_native', fail))
                with hook, self.assertRaises(SwitchError):
                    self.change('apply', self.names[0])
                self.cc = CCSwitch(self.cc.claude_dir)
                self.assertEqual(self.view()['state'], 'none' if point == 'before' else 'active')
                self.change('apply', self.names[1])
                self.change('undo')
                self.assertEqual(json.loads(self.target.read_bytes()), {})

    def plugin(self, ticket=None):
        return environment_edits.environment_change(self.cc, self.cwd,
            dict(action='plugin', scope='user', id='off@market', value=False), ticket=ticket)

    def test_editor_settles_interrupted_snapshot_before_unrelated_changes(self):
        from capy import cc_switch_cli as cli
        with patch.object(snapshots, '_finish', side_effect=OSError()), self.assertRaises(SwitchError):
            self.change('apply', self.names[0])

        def edit(path):
            data = json.loads(path.read_bytes())
            data['enabledPlugins'] = {'off@market': False}
            storage.write_settings(path, json.dumps(data).encode())

        with patch.object(cli, '_open_editor', side_effect=edit), patch.object(cli, '_notify_server'):
            self.assertEqual(cli.main(['environment', 'user', '--edit'], cc=self.cc, cwd=self.cwd, notify_url=''), 0)
        self.assertEqual(self.view()['state'], 'active')
        self.change('undo')
        self.assertEqual(json.loads(self.target.read_bytes()), {'enabledPlugins': {'off@market': False}})

    def test_environment_settles_interrupted_snapshot(self):
        for action in ('apply', 'undo'):
            for committed in (False, True):
                with self.subTest(action=action, committed=committed):
                    self.change('apply', self.names[0])
                    hook = '_finish' if committed else 'write_native'
                    with patch.object(snapshots, hook, side_effect=OSError()), self.assertRaises(SwitchError):
                        self.change(action, self.names[1] if action == 'apply' else None)
                    active = (self.names[0] if not committed else
                              self.names[1] if action == 'apply' else None)
                    self.assertEqual(self.view()['profile'], active)
                    self.plugin(self.plugin()['ticket'])
                    for name in self.names:
                        self.assertEqual(bool(snapshots.snapshot_references(self.cc, name)), name == active)
                    if active:
                        self.change('undo')
                    self.assertEqual(json.loads(self.target.read_bytes()), {'enabledPlugins': {'off@market': False}})

    def test_failed_recovery_keeps_native_file_and_rejects_old_tickets(self):
        with patch.object(snapshots, '_finish', side_effect=OSError()), self.assertRaises(SwitchError):
            self.change('apply', self.names[0])
        before = self.target.read_bytes()
        op = dict(action='undo', scope='user')
        undo = snapshots.snapshot_change(self.cc, self.cwd, op)['ticket']
        ticket = self.plugin()['ticket']
        with patch.object(snapshots, '_finish', side_effect=OSError()), self.assertRaises(SwitchError):
            self.plugin(ticket)
        self.assertEqual(self.target.read_bytes(), before)
        # 无实质改动也能收敛记录；即使原生文件字节不变，旧票据仍失效。
        edit = dict(action='language', scope='user', value=None)
        preview = environment_edits.environment_change(self.cc, self.cwd, edit)
        environment_edits.environment_change(self.cc, self.cwd, edit, ticket=preview['ticket'])
        with self.assertRaises(SwitchError):
            self.plugin(ticket)
        with self.assertRaises(SwitchError):
            snapshots.snapshot_change(self.cc, self.cwd, op, ticket=undo)
        self.assertEqual(self.target.read_bytes(), before)
        self.change('undo')

    def test_cancelled_first_apply_and_stale_environment_ticket(self):
        ticket = self.plugin()['ticket']
        with patch.object(snapshots, 'write_native', side_effect=OSError()), self.assertRaises(SwitchError):
            self.change('apply', self.names[0])
        with self.assertRaises(SwitchError):
            self.plugin(ticket)
        self.assertFalse(self.target.exists())
        self.plugin(self.plugin()['ticket'])
        self.assertFalse(snapshots.snapshot_references(self.cc, self.names[0]))
        self.assertEqual(self.view()['state'], 'none')

    def test_diverged(self):
        with patch.object(snapshots, '_finish', side_effect=OSError()), self.assertRaises(SwitchError):
            self.change('apply', self.names[0])
        self.target.write_bytes(b'{"model":"manual"}')
        self.assertEqual(self.view()['state'], 'conflict')
        self.assertIsNone(self.view()['profile'])
        with self.assertRaises(SwitchError):
            self.plugin(self.plugin()['ticket'])
        with self.assertRaises(SwitchError):
            self.change('undo')
        self.change('forget')
        self.assertEqual(self.target.read_bytes(), b'{"model":"manual"}')
        self.assertEqual(self.view()['state'], 'none')

    def test_modified_and_ticket(self):
        self.change('apply', self.names[0])
        op = dict(action='undo', scope='user')
        ticket = snapshots.snapshot_change(self.cc, self.cwd, op)['ticket']
        self.target.write_bytes(b'{"model":"manual"}')
        self.assertEqual(self.view()['state'], 'modified')
        with self.assertRaises(SwitchError) as error:
            snapshots.snapshot_change(self.cc, self.cwd, op, ticket=ticket)
        self.assertEqual(error.exception.code, 409)
        self.assertEqual(self.target.read_bytes(), b'{"model":"manual"}')
        self.assertTrue(snapshots.snapshot_references(self.cc, self.names[0]))

    def test_view_ignores_project_model_override(self):
        self.change('apply', self.names[0])
        project = self.cwd / '.claude' / 'settings.json'
        project.parent.mkdir()
        project.write_text('{"model":"manual"}')
        self.assertEqual(self.view()['state'], 'active')
        self.assertEqual(self.view()['profile'], self.names[0])
        project.unlink()
        self.assertEqual(self.view()['state'], 'active')
        self.change('undo')
        self.change('apply', self.names[0], 'local')
        self.target.write_text('{"env":{"ANTHROPIC_API_KEY":"private-value"}}')
        self.assertEqual(self.view('local')['state'], 'active')
        self.change('undo', scope='local')

    def test_user_snapshot_from_claude_parent_cwd(self):
        home = self.cwd.parent / 'home'
        (home / '.claude').mkdir(parents=True)
        cc = CCSwitch(home / '.claude')
        cc.init('test-credential-not-real', 'https://example.invalid')
        name = cc.catalog()['profiles'][0]['name']
        op = dict(action='apply', scope='user', profile=name)
        preview = snapshots.snapshot_change(cc, home, op)
        snapshots.snapshot_change(cc, home, op, ticket=preview['ticket'])
        self.assertEqual(snapshots.snapshot_view(cc, home, 'user')['state'], 'active')

    def test_cross_layer(self):
        self.change('apply', self.names[0], 'local')
        # 用户快照面向全局，不因当前目录已有 local 模型设置而拒绝，也不改动 local。
        self.change('apply', self.names[1])
        self.assertEqual(self.view()['state'], 'active')
        self.assertEqual(self.view()['profile'], self.names[1])
        self.assertEqual(self.view('local')['state'], 'active')
        self.assertEqual(self.view('local')['profile'], self.names[0])
        self.change('undo')
        self.assertEqual(self.view()['state'], 'none')
        self.assertEqual(self.view('local')['state'], 'active')
        self.change('undo', scope='local')

        self.change('apply', self.names[0])
        self.change('apply', self.names[0], 'local')
        local = Path(self.view('local')['target'])
        self.target.write_bytes(b'{"env":{"CLAUDE_CODE_USE_BEDROCK":"1"}}')
        self.change('apply', self.names[1], 'local')
        saved = json.loads(local.read_bytes())
        self.assertEqual(saved['env']['ANTHROPIC_BASE_URL'],
                         self.cc.bundle(self.names[1]).env['ANTHROPIC_BASE_URL'])
        self.assertEqual(json.loads(self.target.read_bytes())['env']['CLAUDE_CODE_USE_BEDROCK'], '1')

    def test_batch_view_reuses_layers_and_bundles(self):
        name = self.names[0]
        self.change('apply', name)
        layers = snapshots.read_layers(self.cc.claude_dir, self.cwd)
        bundles = {name: self.cc.bundle(name)}
        with patch.object(self.cc, 'bundle', side_effect=AssertionError), \
                patch.object(snapshots, 'read_layers', side_effect=AssertionError), \
                patch.object(environment_edits.native, 'read_layers', side_effect=AssertionError):
            self.assertEqual(environment_edits.environment_view(self.cc, self.cwd, layers=layers),
                             layers.public())
            for mapping, state in ((bundles, 'active'), ({}, 'stale')):
                view = snapshots.snapshot_view(self.cc, self.cwd, 'user', layers=layers, bundles=mapping)
                self.assertEqual(view['state'], state)
            self.assertEqual(snapshots.snapshot_view(self.cc, self.cwd, 'local', layers=layers,
                                                     bundles=bundles)['state'], 'none')
        self.target.write_bytes(b'{"model":"manual"}')
        self.assertEqual(snapshots.snapshot_view(self.cc, self.cwd, 'user', layers=layers,
                                                 bundles=bundles)['state'], 'conflict')

    def test_stale(self):
        self.change('apply', self.names[0])
        revision = self.cc.catalog()['connections'][0]['revision']
        self.cc.connection_save('default', 'https://other.invalid', 'test-credential-new', revision)
        self.assertEqual(self.view()['state'], 'stale')
        self.change('undo')
        self.assertEqual(json.loads(self.target.read_bytes()), {})

    def test_local_and_permissions(self):
        self.change('apply', self.names[0], 'local')
        self.assertFalse(self.target.exists())
        self.assertFalse((self.cwd / '.claude/settings.json').exists())
        self.assertEqual(self.view('local')['state'], 'active')
        self.assertEqual(self.view()['state'], 'none')
        if os.name != 'nt':
            record = next((self.cc.config_dir / 'snapshots').glob('*.json'))
            record.chmod(0o644)
            self.assertEqual(self.view('local')['state'], 'conflict')
            with self.assertRaises(SwitchError):
                self.change('forget', scope='local')
