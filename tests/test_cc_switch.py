import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from capy import cc_switch, storage
from capy.cc_switch import CCSwitch, SwitchError


def write_json(path, data, bom=False):
    path = Path(path)
    if storage.capy_ancestor(path) is not None:
        storage.private_dir(path.parent)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False)
    raw = (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")
    if storage.capy_ancestor(path) is not None:
        storage.write_private(path, raw)
    else:
        path.write_bytes(raw)
    return path


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cc = CCSwitch(Path(tmp.name))
        self.private = self.cc.config_dir / 'private.json'
        self.valid = dict(version=2, connection='default', model='main')

    def init(self):
        self.cc.init('fake-secret-token', 'https://example.invalid/private-path')

    def test_model_options_follow_family_mappings(self):
        from capy import model_catalog
        self.assertTrue(hasattr(model_catalog, 'model_options'))
        profile = dict(self.valid, families={'haiku': 'small', 'opus': 'main', 'sonnet': 'middle', 'fable': 'small'})
        self.assertEqual(model_catalog.model_options(profile), [
            dict(name='Opus: main', model='main'),
            dict(name='Sonnet: middle', model='middle'),
            dict(name='Haiku: small', model='small'),
            dict(name='Fable: small', model='small'),
        ])
        self.assertEqual(model_catalog.model_options(self.valid), [])
        self.init()
        for bad in ('a b', '-flag', 7, None):
            with self.subTest(bad=bad), self.assertRaises(SwitchError):
                self.cc.profile_save('invalid', dict(self.valid, families={'opus': bad}), create=True)
        self.assertRaises(SwitchError, self.cc.profile_save, 'invalid',
                          dict(self.valid, models=['main']), create=True)
        self.assertEqual({p['name']: len(p['model_options']) for p in self.cc.catalog()['profiles']},
                         {'gpt': 4, 'glm': 4, 'kimi': 4})
        write_json(self.cc.profile_dir / 'old-models.json', dict(self.valid, models=['legacy']))
        item = next(p for p in self.cc.catalog()['profiles'] if p['name'] == 'old-models')
        self.assertEqual(item['model_options'], [])
        self.assertEqual(self.cc.profile_edit('old-models')['content'], self.valid)

    def test_stored_profile_reads_whitelist_only(self):
        self.init()
        path = self.cc.profile_dir / 'custom.json'
        old = dict(self.valid, subagentModel='old-model', extraTop={'x': 1},
                   options={'API_TIMEOUT_MS': '3000', 'ANTHROPIC_SMALL_FAST_MODEL': 'old-small',
                            'CLAUDE_CODE_AUTO_COMPACT_WINDOW': '1000000'})
        write_json(path, old)
        raw = path.read_bytes()
        item = next(p for p in self.cc.catalog()['profiles'] if p['name'] == 'custom')
        self.assertNotIn('ignored_fields', item)
        env = self.cc.bundle('custom').env
        self.assertNotIn('CLAUDE_CODE_SUBAGENT_MODEL', env)
        self.assertNotIn('API_TIMEOUT_MS', env)
        self.assertNotIn('ANTHROPIC_SMALL_FAST_MODEL', env)
        self.assertEqual(env['CLAUDE_CODE_AUTO_COMPACT_WINDOW'], '1000000')
        edit = self.cc.profile_edit('custom')
        self.assertEqual(edit['content']['options'], {'CLAUDE_CODE_AUTO_COMPACT_WINDOW': '1000000'})
        self.assertNotIn('subagentModel', edit['content'])
        self.assertNotIn('extraTop', edit['content'])
        self.assertEqual(path.read_bytes(), raw)
        for legacy in (dict(subagentModel='old-model'), dict(extraTop={'x': 1}),
                       dict(options={'API_TIMEOUT_MS': '3000'}),
                       dict(options={'ANTHROPIC_SMALL_FAST_MODEL': 'old-small'})):
            with self.subTest(legacy=legacy), self.assertRaises(SwitchError):
                self.cc.profile_save('old', dict(self.valid, **legacy), create=True)
        self.cc.profile_save(**edit)
        saved = json.loads(path.read_bytes())
        self.assertNotIn('subagentModel', saved)
        self.assertNotIn('extraTop', saved)
        self.assertEqual(saved.get('options'), {'CLAUDE_CODE_AUTO_COMPACT_WINDOW': '1000000'})

    def test_model_key_recognizes_aliases_without_consuming_proxy(self):
        from capy.model_catalog import model_key
        for key in ('anthropic_api_key', 'apiKeyHelper', 'CLAUDE_CODE_USE_BEDROCK',
                    'CLAUDE_CODE_MODEL_CAPABILITIES', 'OPUS_MODEL', 'ANTHROPIC_DEFAULT_SONNET_MODEL_NAME'):
            self.assertTrue(model_key(key), key)
        for key in ('PATH', 'HTTPS_PROXY', 'CLAUDE_CODE_GIT_BASH_PATH', 'enabledPlugins'):
            self.assertFalse(model_key(key), key)

    def test_v2_strict_catalog(self):
        cc = self.cc
        self.init()
        for fields in [dict(enabledPlugins={}), dict(options={'API_KEY': 'fake-secret-token'}),
                       dict(options={'API_TIMEOUT_MS': '0'}), dict(connection='missing'),
                       dict(families={'other': 'test'}), dict(model=None), dict(version=2.0)]:
            with self.subTest(fields=fields), self.assertRaises(SwitchError) as error:
                cc.profile_save('x', dict(self.valid, **fields), True)
            self.assertNotIn('fake-secret-token', str(error.exception))
        for url, token in [('https://example.invalid', ''), ('https://user@host', 'token'),
                           ('http://host', 'bad\ntoken')]:
            self.assertRaises(SwitchError, cc.connection_save, 'other', url, token)
        storage.write_private(cc.profile_dir / 'dupe.json',
                              b'{"version":2,"connection":"default","model":"m","model":"n"}')
        self.assertEqual(cc.catalog()['state'], 'invalid')
        self.assertRaises(SwitchError, cc.sync)

    def test_public_fields_reject_tokens_on_write_and_read(self):
        token = 'sk-ant-' + 'a' * 32
        cc = self.cc
        cc.init(token, 'https://example.invalid')
        self.assertEqual(cc.bundle('gpt').env['ANTHROPIC_AUTH_TOKEN'], token)
        self.assertRaises(SwitchError, cc.profile_save, token, self.valid, True)
        self.assertRaises(SwitchError, cc.connection_save, token, 'https://example.invalid', 'fake')
        self.assertRaises(SwitchError, cc.connection_save, 'x', f'https://{token}.invalid', 'fake')
        for fields in (dict(model=token), dict(families={'opus': token}),
                       dict(options={'CLAUDE_CODE_MODEL_CAPABILITIES': token + '=fast_mode'})):
            data = dict(self.valid, **fields)
            self.assertRaises(SwitchError, cc.profile_save, 'x', data, True)
            write_json(cc.profile_dir / 'x.json', data)
            self.assertRaises(SwitchError, cc.profile_edit, 'x')
            self.assertEqual(cc.catalog()['state'], 'invalid')
            self.assertNotIn(token, repr(cc.catalog()))
            (cc.profile_dir / 'x.json').unlink()
        for fields in (dict(subagentModel=token), dict(options={'API_TIMEOUT_MS': token}),
                       dict(options={'ANTHROPIC_SMALL_FAST_MODEL': token})):
            data = dict(self.valid, **fields)
            self.assertRaises(SwitchError, cc.profile_save, 'x', data, True)
            write_json(cc.profile_dir / 'x.json', data)
            self.assertNotIn(token, repr(cc.catalog()))
            (cc.profile_dir / 'x.json').unlink()

    def test_catalog_cache_public_only_and_bundle_revisions(self):
        from capy.settings_write import sign_version
        self.init()
        cc = self.cc
        initial = cc.catalog()
        with patch.object(cc_switch, '_read_snapshot', side_effect=AssertionError('重复读取')):
            cc.catalog()['profiles'][0]['model_options'].clear()
            self.assertEqual(cc.catalog(), initial)
        bundles = {}
        self.assertEqual(cc.catalog(bundles=bundles), initial)
        for item in initial['profiles']:
            name = item['name']
            self.assertEqual(bundles[name], cc.bundle(name))
            self.assertEqual(item['bundle_revision'], sign_version('bundle', bundles[name].fingerprint))
        self.assertNotIn('fake-secret-token', repr(vars(cc)))
        link = self.private.with_suffix('.bak')
        os.link(self.private, link)
        self.assertEqual(cc.catalog()['state'], 'invalid')
        link.unlink()
        write_json(cc.profile_dir / 'gpt.json', self.valid)
        self.assertNotEqual(cc.catalog(), initial)
        (cc.profile_dir / 'gpt.json').unlink()
        self.assertNotIn('gpt', [p['name'] for p in cc.catalog()['profiles']])

    def test_bundle_skips_unrelated_broken_profile(self):
        self.init()
        cc = self.cc
        original = cc.bundle('glm')
        write_json(cc.profile_dir / 'gpt.json', {})
        self.assertEqual(cc.catalog()['state'], 'invalid')
        self.assertEqual(cc.bundle('glm'), original)
        self.assertRaises(SwitchError, cc.bundle, 'gpt')
        self.assertRaises(SwitchError, cc.sync)

    def test_builtin_env(self):
        self.init()
        for name, models, extra in [
            ('gpt', ['gpt-6.2-sol[1m]', 'gpt-6.2-sol[1m]', 'gpt-6.1-terra', 'gpt-6-luna', 'gpt-6.3-astra[1m]'],
             dict(CLAUDE_CODE_MODEL_CAPABILITIES='gpt-6.2-sol=fast_mode;gpt-6.1-sol=fast_mode;gpt-6.3-astra=fast_mode',
                  CLAUDE_CODE_SKIP_FAST_MODE_NETWORK_ERRORS='true')),
            ('glm', ['glm-5.4[1m]', 'glm-5.4[1m]', 'glm-5.3', 'glm-5.3-flash', 'glm-5.4[1m]'],
             dict()),
            ('kimi', ['kimi-k3.1-pro[1m]', 'kimi-k3.1-pro[1m]', 'kimi-k3', 'kimi-k2.7-code', 'kimi-k3.1-pro[1m]'],
             dict()),
        ]:
            bundle = self.cc.bundle(name)
            expected = dict(ANTHROPIC_AUTH_TOKEN='fake-secret-token', ANTHROPIC_MODEL=models[0],
                            ANTHROPIC_BASE_URL='https://example.invalid/private-path',
                            CLAUDE_CODE_AUTO_COMPACT_WINDOW='1000000', **extra)
            for family, model in zip(('OPUS', 'SONNET', 'HAIKU', 'FABLE'), models[1:]):
                expected[f'ANTHROPIC_DEFAULT_{family}_MODEL'] = model
            self.assertEqual(bundle.env, expected)
            self.assertNotIn('enabledPlugins', bundle.env)
            self.assertEqual(bundle.effort, None if name == 'kimi' else 'high')
            self.assertNotIn('fake-secret-token', repr(bundle))
        self.assertNotIn('fake-secret-token', repr(self.cc.catalog()))
        self.assertNotIn('private-path', repr(self.cc.catalog()))

    def test_legacy_and_invalid_never_overwritten(self):
        for raw, state in [(b'{"ANTHROPIC_AUTH_TOKEN":"fake-secret-token"}', 'legacy'),
                           (b'{"version":2,"connections":{}}', 'invalid'), (b'broken', 'invalid')]:
            storage.write_private(self.private, raw)
            self.assertEqual(self.cc.catalog()['state'], state)
            self.assertRaises(SwitchError, self.init)
            self.assertRaises(SwitchError, self.cc.sync)
            self.assertEqual(self.private.read_bytes(), raw)
        self.private.unlink()
        base = write_json(self.cc.config_dir / 'base.json', {'env': {}})
        self.init()
        self.assertEqual(json.loads(base.read_bytes()), {'env': {}})
        old = write_json(self.cc.profile_dir / 'old.json', {'env': {}})
        self.assertEqual(self.cc.catalog()['state'], 'legacy')
        self.assertRaises(SwitchError, self.cc.sync)
        self.assertEqual(json.loads(old.read_bytes()), {'env': {}})

    def test_preserve_modified_and_check_revisions(self):
        self.init()
        cc = self.cc
        rev = cc.profile_edit('gpt')['revision']
        cc.profile_save('gpt', self.valid, revision=rev)
        self.assertRaises(SwitchError, cc.profile_save, 'gpt', self.valid, revision=rev)
        self.assertIn('gpt', cc.sync()['preserved'])
        self.assertEqual(cc.bundle('gpt').model, 'main')
        rev = cc.catalog()['connections'][0]['revision']
        cc.connection_save('default', 'https://test.invalid', 'new-token', revision=rev)
        self.assertRaises(SwitchError, cc.connection_save, 'default', 'https://other.invalid', 'token', rev)
        self.assertRaises(SwitchError, cc.delete, 'connection', 'default', cc.catalog()['connections'][0]['revision'])

    def test_concurrent_sync_does_not_replace_new_profile_or_manifest(self):
        self.init()
        cc = self.cc
        path = cc.profile_dir / 'gpt.json'
        path.unlink()
        original = cc_switch._write_json

        def race(target, data, **kwargs):
            if target == path:
                write_json(path, self.valid)
            original(target, data, **kwargs)

        with patch.object(cc_switch, '_write_json', side_effect=race):
            self.assertRaises(SwitchError, cc.sync)
        self.assertEqual(json.loads(path.read_bytes()), self.valid)
        path.unlink()

        def change_manifest(target, data, **kwargs):
            if target == path:
                write_json(cc.manifest_path, {'version': 2, 'profiles': {}})
            original(target, data, **kwargs)

        with patch.object(cc_switch, '_write_json', side_effect=change_manifest):
            self.assertRaises(SwitchError, cc.sync)
        self.assertEqual(json.loads(cc.manifest_path.read_bytes())['profiles'], {})

    def test_delete_refs_and_isolated_fingerprint(self):
        from capy.model_choices import ChoiceStore
        self.init()
        cc = self.cc
        before = cc.bundle('gpt').fingerprint
        cc.connection_save('other', 'https://example.invalid', 'other-token')
        self.assertEqual(before, cc.bundle('gpt').fingerprint)
        cc.profile_save('x', self.valid, create=True)
        rev = cc.profile_edit('x')['revision']
        store = ChoiceStore(cc)
        store.set('session', 'test-session', {'mode': 'profile', 'profile': 'x'}, revision=store.snapshot()['revision'])
        with self.assertRaises(SwitchError) as error:
            cc.delete('profile', 'x', rev)
        self.assertEqual(error.exception.code, 409)
        self.assertIn('会话 test-session', str(error.exception))
        store.set('session', 'test-session', {'mode': 'native'}, revision=store.snapshot()['revision'])
        with patch('capy.terminal_snapshot.snapshot_references', return_value=['待恢复快照']):
            self.assertRaises(SwitchError, cc.delete, 'profile', 'x', rev)
        cc.delete('profile', 'x', rev)
        self.assertRaises(SwitchError, cc.bundle, 'x')

    def test_write_lock_process_exit_and_contention(self):
        command = [sys.executable, '-c', '''
import os, sys
from capy.cc_switch import CCSwitch, SwitchError
try:
    with CCSwitch(sys.argv[1])._with_lock():
        os._exit(0)
except SwitchError as error:
    sys.exit(error.code != 503 or 3)
''', str(self.cc.claude_dir)]
        with self.cc._with_lock():
            self.assertEqual(subprocess.run(command, timeout=10).returncode, 3)
        subprocess.run(command, timeout=10, check=True)
        self.init()

    def test_write_lock_rejects_hardlink(self):
        self.init()
        lock = self.cc.config_dir / '.write-lock'
        lock.unlink(missing_ok=True)
        os.link(self.private, lock)
        with self.assertRaises(SwitchError) as error:
            with self.cc._with_lock():
                self.fail('链接不应获得写锁')
        self.assertEqual(error.exception.code, 400)

    def test_lock_and_link(self):
        with self.cc._with_lock():
            with self.assertRaises(SwitchError) as error:
                self.init()
            self.assertEqual(error.exception.code, 503)
        self.init()
        path = self.cc.profile_dir / 'gpt.json'
        os.link(path, path.with_suffix('.bak'))
        self.assertRaises(SwitchError, self.cc.sync)
        self.assertRaises(SwitchError, self.cc.bundle, 'gpt')
