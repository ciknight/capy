import json
import tempfile
import unittest
from pathlib import Path

from capy.cc_switch import CCSwitch, SwitchError
from capy.environment_edits import environment_change, environment_view, template_get, template_save


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name) / 'p'
        self.cwd.mkdir()
        self.cc = CCSwitch(Path(tmp.name) / 'user')
        self.cc.claude_dir.mkdir(exist_ok=True)
        self.user = self.cc.claude_dir / 'settings.json'
        self.local = self.cwd / '.claude' / 'settings.local.json'

    def change(self, op, ticket=None):
        return environment_change(self.cc, self.cwd, op, ticket=ticket)

    def commit(self, op):
        self.change(op, self.change(op)['ticket'])

    def test_false_and_inherit(self):
        pid = 'demo@market'
        op = dict(scope='local', action='plugin', id=pid, value=False)
        self.commit(op)
        self.assertIs(json.loads(self.local.read_bytes())['enabledPlugins'][pid], False)
        self.commit(dict(op, value=None))
        self.assertNotIn(pid, json.loads(self.local.read_bytes())['enabledPlugins'])

    def test_environment_view_includes_installed_plugins(self):
        plugins_file = self.cc.claude_dir / 'plugins' / 'installed_plugins.json'
        plugins_file.parent.mkdir(parents=True, exist_ok=True)
        plugins_file.write_text(json.dumps({
            'version': 2,
            'plugins': {'installed@market': [{'scope': 'user'}], 'not a plugin id': []},
        }), encoding='utf-8')
        view = environment_view(self.cc, self.cwd)
        rows = {item['id']: item for item in view['plugins']}
        self.assertIn('installed@market', rows)
        self.assertIsNone(rows['installed@market']['user'])
        self.assertIsNone(rows['installed@market']['local'])
        self.assertNotIn('not a plugin id', rows)

    def test_template_permissions_order_and_linear_membership(self):
        from capy.environment_edits import _apply

        class Rules(list):
            def __contains__(self, item):
                raise AssertionError('不能逐条扫描权限列表')

        data = {'permissions': {'allow': Rules(['Read', 'Read'])}}
        rules = {('allow', 'a'): 'Edit', ('allow', 'b'): 'Read', ('allow', 'c'): 'Edit',
                 ('deny', 'd'): 'Edit', ('allow', 'e'): 'Write'}
        op = dict(scope='user', overwrite=False,
                  items=['permission:' + kind + ':' + key for kind, key in rules])
        changes = _apply(data, op, {}, rules)
        self.assertEqual(data['permissions'], {'allow': ['Read', 'Read', 'Edit', 'Write'], 'deny': ['Edit']})
        self.assertEqual(len(changes), 3)

    def test_template_user_only(self):
        raw = {'enabledPlugins': {'demo@market': False}, 'permissions': {'allow': ['Read']}}
        self.user.write_text(json.dumps(raw))
        template_save(self.cc, {'version': 2, 'enabledPlugins': {'demo@market': True},
                                'permissions': {'allow': ['Read', 'Edit']}}, template_get(self.cc)['revision'])
        rules = template_get(self.cc)['content']['permissions']['allow']
        op = dict(scope='user', action='template_apply', overwrite=False,
                  items=['plugin:demo@market'] + ['permission:allow:' + r['id'] for r in rules])
        self.commit(op)
        self.assertFalse(self.local.exists())
        self.assertEqual(json.loads(self.user.read_bytes())['enabledPlugins'], raw['enabledPlugins'])
        self.assertEqual(json.loads(self.user.read_bytes())['permissions']['allow'], ['Read', 'Edit'])
        with self.assertRaises(SwitchError):
            self.change(dict(op, scope='local'))

    def test_private_rule_ids_and_unsupported_hooks(self):
        secret = 'private-content'
        template_save(self.cc, {'version': 2, 'language': None, 'permissions': {'allow': ['Bash(' + secret + ')']}},
                      template_get(self.cc)['revision'])
        view = template_get(self.cc)
        self.assertNotIn(secret, json.dumps(view))
        entry = view['content']['permissions']['allow'][0]
        content = {'version': 2, 'permissions': {'allow': [{'id': entry['id']}]}}
        template_save(self.cc, content, view['revision'])
        with self.assertRaises(SwitchError):
            template_save(self.cc, content, template_get(self.cc)['revision'])
        self.assertEqual(json.loads((self.cc.config_dir / 'base.json').read_bytes())['permissions']['allow'],
                         ['Bash(' + secret + ')'])
        data = {'hooks': {'PreToolUse': [{'command': secret}]},
                'env': {'ANTHROPIC_AUTH_TOKEN': secret}, 'unknown': [False, None]}
        self.user.write_text(json.dumps(data))
        view = environment_view(self.cc, self.cwd)
        self.assertNotIn(secret, json.dumps(view))
        self.assertNotIn('hooks', view['layers'][0])
        with self.assertRaises(SwitchError):
            self.change(dict(scope='user', action='hook_remove', event='PreToolUse', index=0,
                             revision=view['layers'][0]['revision']))
        self.commit(dict(scope='user', action='language', value='中文'))
        self.assertEqual(json.loads(self.user.read_bytes())['hooks'], data['hooks'])

    def test_shared_credentials_rejected(self):
        self.local.parent.mkdir()
        target = self.local.with_name('settings.json')
        original = '{"env":{"ANTHROPIC_AUTH_TOKEN":"private-content"}}'
        target.write_text(original)
        op = dict(scope='project', action='language', value='中文')
        with self.assertRaises(SwitchError):
            self.commit(op)
        self.assertEqual(target.read_text(), original)

    def test_unsupported_actions_and_stale_ticket(self):
        self.user.write_text('{"language":"Chinese"}')
        op = dict(scope='user', action='language', value='中文')
        ticket = self.change(op)['ticket']
        for bad in (dict(op, path='bad'), dict(op, value=123),
                    dict(scope='user', action='permission_remove', kind='deny', index=0, revision='x'),
                    dict(scope='user', action='hook_remove', event='PreToolUse', index=0, revision='x')):
            with self.assertRaises(SwitchError):
                self.change(bad, ticket)
        self.user.write_text('{"language":"English"}')
        with self.assertRaises(SwitchError) as stale:
            self.change(op, ticket)
        self.assertEqual(stale.exception.code, 409)
        self.local.parent.mkdir()
        import os
        os.link(self.user, self.local)
        with self.assertRaises(SwitchError):
            self.change(op)
