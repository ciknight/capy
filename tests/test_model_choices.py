import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from capy.cc_switch import CCSwitch, SwitchError
from capy.model_choices import ChoiceStore, resolve_choice


class ChoiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = str(Path(tmp.name).resolve())
        self.cc = CCSwitch(Path(self.root))
        self.store = ChoiceStore(self.cc)
        self.set = lambda scope, key, **choice: self.store.set(scope, key, choice, revision=None, root=self.root)
        self.resolve = lambda: resolve_choice(self.store.snapshot(), self.root, 'sid')

    def init(self):
        self.cc.init('fake-token', 'https://example.invalid')

    def test_deleted_reference_rejected_under_lock(self):
        self.init()
        saved = self.set('global', '', mode='profile', profile='glm')
        cleared = self.set('global', '', mode='inherit')
        entry = self.cc.profile_edit('glm')
        self.cc.delete('profile', 'glm', entry['revision'])
        for choice, bind in [(dict(mode='profile', profile='glm'), False),
                             (saved['global'], True),
                             (dict(mode='inherit', profile=None, model='custom', bound_profile='glm'), True)]:
            with self.assertRaises(SwitchError):
                self.store.set('session', 'sid', choice, revision=None, bind=bind)
            self.assertEqual(self.store.snapshot(), cleared)

    def test_verify_can_veto_write(self):
        def veto():
            raise SwitchError(409, '拒绝写入')
        with self.assertRaisesRegex(SwitchError, '拒绝写入'):
            self.store.set('global', '', {'mode': 'native'}, revision=None, verify=veto)
        self.assertFalse(self.store.path.exists())

    def test_wrong_binding(self):
        self.init()
        self.set('project', self.root, mode='profile', profile='glm', model='custom')
        self.set('session', 'sid', mode='profile', profile='gpt')
        self.assertIsNone(self.resolve()['model'])
        self.set('session', 'sid', mode='profile', profile='glm')
        self.assertEqual(self.resolve()['model'], 'custom')
        self.set('session', 'sid', mode='inherit', model='special')
        self.set('project', self.root, mode='profile', profile='gpt')
        self.assertTrue(self.resolve()['ignored_model'])
        self.assertIsNone(self.resolve()['model'])
        self.assertNotIn('custom', self.store.path.read_text())

    def test_valid_session_model_not_invalidated_by_lower_profile(self):
        self.init()
        self.set('project', self.root, mode='profile', profile='glm', model='project-model')
        self.set('session', 'sid', mode='profile', profile='gpt', model='session-model')
        result = self.resolve()
        self.assertEqual(result['model'], 'session-model')
        self.assertFalse(result['ignored_model'])

    def test_native_stops(self):
        self.init()
        self.set('global', '', mode='profile', profile='glm')
        self.set('session', 'sid', mode='native')
        self.assertIsNone(self.resolve()['profile'])
        self.set('session', 'sid', mode='inherit')
        self.assertEqual(self.resolve()['profile'], 'glm')

    def test_bind_after_clear(self):
        self.init()
        saved = self.set('session', 'old', mode='profile', profile='glm', model='custom')
        self.set('session', 'sid', mode='inherit')
        self.store.set('session', 'sid', saved['sessions']['old'], revision=None, bind=True)
        self.assertIsNone(self.resolve()['profile'])

    def test_other_process_revision_conflict(self):
        revision = self.store.snapshot()['revision']
        subprocess.run([sys.executable, '-c',
                        'import sys; from capy.cc_switch import CCSwitch; from capy.model_choices import ChoiceStore; '
                        'ChoiceStore(CCSwitch(sys.argv[1])).set("global", "", {"mode":"native"}, revision=sys.argv[2])',
                        self.root, revision], check=True, timeout=10)
        with self.assertRaises(SwitchError) as error:
            self.store.set('global', '', {'mode': 'inherit'}, revision=revision)
        self.assertEqual(error.exception.code, 409)

    def test_unsafe_or_malformed_write(self):
        for choice in ({'mode': 'native', 'bound_profile': None}, {'mode': 'native', 'env': {}},
                       {'mode': 'profile', 'profile': '../bad'}, {'mode': 'inherit', 'model': '--bad'}):
            with self.assertRaises(SwitchError):
                self.store.set('session', 'sid', choice, revision=None)
        saved = self.set('session', 'sid', mode='native')
        with patch('capy.model_choices._write_json', side_effect=SwitchError(500, '写入失败')):
            with self.assertRaises(SwitchError):
                self.set('session', 'sid', mode='inherit')
        self.assertEqual(saved, self.store.snapshot())

    def test_revision_and_corruption(self):
        self.init()
        other = ChoiceStore(self.cc)
        rev = other.snapshot()['revision']
        saved = self.set('global', '', mode='profile', profile='glm')
        raw = self.store.path.read_bytes()
        for field in (b'env', b'url', b'token'):
            self.assertNotIn(field, raw)
        for revision in (rev, saved['revision']):
            if revision != rev:
                self.store.path.write_bytes(raw + b' ')
            with self.assertRaises(SwitchError) as error:
                other.set('global', '', {'mode': 'native'}, revision=revision)
            self.assertEqual(error.exception.code, 409)
        self.store.path.write_bytes(b'{"version":2,"version":2}')
        with self.assertRaises(SwitchError):
            self.set('global', '', mode='native')
        self.assertEqual(self.store.path.read_bytes(), b'{"version":2,"version":2}')

    def test_stored_key_and_precomputed_resolution_without_disk(self):
        saved = self.set('project', self.root, mode='native')
        key = next(iter(saved['projects']))
        with patch('capy.model_choices.default_project_key', side_effect=AssertionError('不应解析项目路径')):
            snapshot = self.store.snapshot()
            self.assertEqual(resolve_choice(snapshot, self.root, 'sid', project_key=key)['source'], 'project')
            self.assertEqual(resolve_choice(snapshot, self.root, 'sid', project_key=None)['source'], 'native')
        raw = self.store.path.read_text()
        self.store.path.write_text(raw.replace('"projects": {', '"projects": {"relative": {"mode":"inherit",'
                                        '"profile":null,"model":null,"bound_profile":null},'))
        self.assertRaises(SwitchError, self.store.snapshot)

    @unittest.skipUnless(os.name == 'nt', 'Windows 路径')
    def test_case(self):
        self.set('project', self.root.upper(), mode='native')
        self.assertEqual(self.resolve()['source'], 'project')
