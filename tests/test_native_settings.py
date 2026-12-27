import json
import tempfile
import unittest
from pathlib import Path

from capy.native_settings import read_layers


class NativeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.user = self.root / 'user'
        self.user.mkdir()
        self.project = self.root / 'project'
        (self.project / '.claude').mkdir(parents=True)

    def test_projection(self):
        secret = 'hidden-value'
        data = {'env': {'X': secret}, 'enabledPlugins': {'demo@a': True},
                'permissions': {'allow': [f'Bash({secret})']},
                'hooks': {'PreToolUse': [{'hooks': [{'command': secret}]}]}}
        (self.user / 'settings.json').write_text(json.dumps(data))
        (self.project / '.claude' / 'settings.json').write_text('{"enabledPlugins":{"demo@a":false}}')
        layers = read_layers(self.user, self.project)
        self.assertFalse(layers.issues)
        self.assertIs(layers.plugin_enabled('demo@a'), False)
        self.assertIsNone(layers.plugin_enabled('demo@b'))
        self.assertNotIn(secret, json.dumps(layers.public()))
        self.assertEqual(layers.public()['plugins'][0]['source'], 'project')
        self.assertEqual(layers.layers[-1].data, {})

    def test_double_local_plugin_sources(self):
        from unittest.mock import patch
        cwd = self.project / 'sub'
        (cwd / '.claude').mkdir(parents=True)
        legacy = cwd / '.claude' / 'settings.local.json'
        target = self.project / '.claude' / 'settings.local.json'
        legacy.write_text('{"enabledPlugins":{"old@a":true,"both@b":true}}')
        target.write_text('{"enabledPlugins":{"both@b":false}}')
        with patch('capy.native_settings.project_dir', return_value=self.project):
            layers = read_layers(self.user, cwd)
        public = layers.public()
        self.assertEqual([x['writable'] for x in public['layers']], [True, True, False, True])
        self.assertEqual(public['layers'][2]['plugins'], {'old@a': True, 'both@b': True})
        self.assertEqual(public['layers'][3]['plugins'], {'both@b': False})
        values = {x['id']: x for x in public['plugins']}
        old, both = values['old@a'], values['both@b']
        self.assertIsNone(old['local'])
        self.assertIs(old['enabled'], True)
        self.assertEqual((old['source_path'], old['source_writable']), (str(legacy), False))
        self.assertIs(both['local'], False)
        self.assertIs(both['enabled'], False)
        self.assertEqual((both['source_path'], both['source_writable']), (str(target), True))
        self.assertIs(layers.plugin_enabled('both@b'), False)

    def test_safe_model_diagnostics(self):
        secret = 'hidden-value'
        data = {'_ccSwitchManaged': [secret], 'apiKeyHelper': secret, 'model': secret,
                'env': {'ANTHROPIC_API_KEY': secret, 'ANTHROPIC_DEFAULT_' + secret: secret,
                        'CLAUDE_CODE_USE_VERTEX': '1', 'UNKNOWN': secret}}
        (self.user / 'settings.json').write_text(json.dumps(data))
        (self.project / '.claude' / 'settings.json').write_text('{"effortLevel":"low"}')
        public = read_layers(self.user, self.project).public()
        self.assertFalse(public['issues'])
        self.assertNotIn(secret.upper(), json.dumps(public).upper())
        self.assertNotIn('UNKNOWN', json.dumps(public))
        fields = {(x['scope'], x['field']) for x in public['diagnostics']}
        for field in ('_ccSwitchManaged', 'apiKeyHelper', 'model', 'env.ANTHROPIC_API_KEY',
                      'env.CLAUDE_CODE_USE_VERTEX'):
            self.assertIn(('user', field), fields)
        self.assertIn(('project', 'effortLevel'), fields)
        self.assertTrue(all(set(x) == {'scope', 'path', 'field'} for x in public['diagnostics']))

    def test_bad_json(self):
        for text in ('', '[]', '{"x":1,"x":2}', '{"a":NaN}', '{"enabledPlugins":{"a@b":1}}'):
            (self.user / 'settings.json').write_text(text)
            self.assertTrue(read_layers(self.user, self.project).issues)

    def test_worktree(self):
        (self.project / '.git').mkdir()
        worktree = self.project / '.claude' / 'worktrees' / 'task'
        sub = worktree / 'sub'
        sub.mkdir(parents=True)
        import os
        metadata = self.project / '.git' / 'worktrees' / 'task'
        metadata.mkdir(parents=True)
        (metadata / 'commondir').write_text('../..')
        (metadata / 'gitdir').write_text(str(worktree / '.git'))
        (worktree / '.git').write_text('gitdir: ' + str(metadata))
        layers = read_layers(self.user, sub)
        target = sub if os.name == 'nt' else self.project
        self.assertEqual(layers.layers[1].path, sub / '.claude' / 'settings.json')
        self.assertEqual(layers.layers[-1].path, target / '.claude' / 'settings.local.json')
        self.assertFalse(layers.issues)
        self.assertEqual(len(read_layers(self.user, None).layers), 1)
