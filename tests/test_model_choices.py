import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from capy.cc_switch import CCSwitch, SwitchError, _write_json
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
        _write_json(self.cc.private_path, dict(version=2, connections={'default': dict(
            url='https://example.invalid', token='fake-token')}))
        _write_json(self.cc.profile_dir / 'glm.json', dict(version=2, connection='default', model='model-a'))

    def test_deleted_reference_rejected_under_lock(self):
        self.init()
        saved = self.set('session', 'old', mode='profile', profile='glm')
        cleared = self.set('session', 'old', mode='native')
        entry = self.cc.profile_edit('glm')
        self.cc.delete('profile', 'glm', entry['revision'])
        for choice, bind in [(dict(mode='profile', profile='glm'), False),
                             (saved['sessions']['old'], True),
                             (dict(mode='inherit', profile=None, model='custom', bound_profile='glm'), True)]:
            with self.assertRaises(SwitchError):
                self.store.set('session', 'sid', choice, revision=None, bind=bind)
            self.assertEqual(self.store.snapshot(), cleared)

    def test_verify_can_veto_write(self):
        def veto():
            raise SwitchError(409, '拒绝写入')
        with self.assertRaisesRegex(SwitchError, '拒绝写入'):
            self.store.set('session', 'sid', {'mode': 'native'}, revision=None, verify=veto)
        self.assertFalse(self.store.path.exists())

    def legacy(self, *, global_choice=None, project=None, session=None):
        from capy.session_preferences import default_project_key
        data = {'version': 2, 'global': global_choice, 'projects': {}, 'sessions': {}}
        if project:
            data['projects'][default_project_key(self.root)] = project
        if session:
            data['sessions']['sid'] = session
        _write_json(self.store.path, data)
        return self.store.snapshot()

    def test_old_defaults_only_for_warning(self):
        s = self.legacy(global_choice=dict(mode='profile', profile='glm', model=None, bound_profile=None))
        self.assertIsNone(resolve_choice(s, self.root, 'old')['profile'])
        from capy.model_choices import legacy_change
        for ts in (None, 9, 10):
            self.assertEqual(legacy_change(s, self.root, 'old', first_ts=ts, cutoff=10)['profile'], 'glm')
        self.assertIsNone(legacy_change(s, self.root, 'new', first_ts=11, cutoff=10))
        self.assertEqual(legacy_change(s, self.root, None)['profile'], 'glm')

    def test_no_legacy_defaults_do_not_create_lock(self):
        self.assertIsNone(self.store.upgrade_cutoff())
        self.assertFalse(self.cc.config_dir.exists())

    def test_cutoff_survives_restart(self):
        self.legacy(global_choice=dict(mode='profile', profile='glm', model=None, bound_profile=None))
        raw = self.store.path.read_bytes()
        with patch('capy.util.now_ts', return_value=10):
            self.assertEqual(self.store.upgrade_cutoff(), 10)
        self.assertEqual(ChoiceStore(self.cc).upgrade_cutoff(), 10)
        self.assertEqual(self.store.path.read_bytes(), raw)
        cutoff = self.store.path.with_name('session-choice-cutoff.json')
        cutoff.write_text('broken')
        self.assertIsNone(ChoiceStore(self.cc).upgrade_cutoff())
        self.assertEqual(cutoff.read_text(), 'broken')

    def test_old_binding_does_not_revive(self):
        s = self.legacy(session=dict(mode='inherit', profile=None, model='custom', bound_profile='glm'))
        self.assertIsNone(self.resolve()['model'])
        from capy.model_choices import legacy_change, session_choice
        self.assertIsNone(session_choice(s, 'sid')['model'])
        self.assertEqual(legacy_change(s, self.root, 'sid'), dict(profile=None, model=None, ignored_model=True))

    def test_fixed_profile_does_not_reuse_project_model(self):
        s = self.legacy(project=dict(mode='profile', profile='glm', model='custom', bound_profile='glm'),
                        session=dict(mode='profile', profile='glm', model=None, bound_profile=None))
        self.assertIsNone(self.resolve()['model'])
        from capy.model_choices import legacy_change, references
        self.assertEqual(legacy_change(s, self.root, 'sid')['model'], 'custom')
        self.assertEqual(references(self.legacy(project=next(iter(s['projects'].values()))), 'glm'), [])

    def test_confirm_native_keeps_watermark(self):
        s = self.set('session', 'sid', mode='native')
        self.assertTrue(s['sessions']['sid']['confirmed'])
        default = dict(mode='native', profile=None, model=None, bound_profile=None)
        self.store.set('session', 'sid', {**default, 'model': 'custom'}, revision=None, bind=True)
        self.assertEqual(ChoiceStore(self.cc).snapshot(), s)

    def test_valid_session_model_not_invalidated_by_lower_profile(self):
        self.legacy(project=dict(mode='profile', profile='glm', model='project-model', bound_profile='glm'),
                    session=dict(mode='profile', profile='gpt', model='session-model', bound_profile='gpt'))
        result = self.resolve()
        self.assertEqual(result['model'], 'session-model')
        self.assertFalse(result['ignored_model'])

    def test_native_stops(self):
        self.legacy(global_choice=dict(mode='profile', profile='glm', model=None, bound_profile=None),
                    session=dict(mode='native', profile=None, model=None, bound_profile=None))
        from capy.model_choices import legacy_change
        self.assertIsNone(legacy_change(self.store.snapshot(), self.root, 'sid'))
        for scope, key in [('global', ''), ('project', self.root)]:
            with self.assertRaises(SwitchError):
                self.set(scope, key, mode='native')

    def test_bind_after_clear(self):
        self.init()
        saved = self.set('session', 'old', mode='profile', profile='glm', model='custom')
        self.set('session', 'sid', mode='native')
        self.store.set('session', 'sid', saved['sessions']['old'], revision=None, bind=True)
        self.assertIsNone(self.resolve()['profile'])

    def test_other_process_revision_conflict(self):
        revision = self.store.snapshot()['revision']
        subprocess.run([sys.executable, '-c',
                        'import sys; from capy.cc_switch import CCSwitch; from capy.model_choices import ChoiceStore; '
                        'ChoiceStore(CCSwitch(sys.argv[1])).set("session", "other", {"mode":"native"}, revision=sys.argv[2])',
                        self.root, revision], check=True, timeout=10)
        with self.assertRaises(SwitchError) as error:
            self.store.set('session', 'sid', {'mode': 'native'}, revision=revision)
        self.assertEqual(error.exception.code, 409)

    def test_unsafe_or_malformed_write(self):
        for choice in ({'mode': 'native', 'bound_profile': None}, {'mode': 'native', 'env': {}},
                       {'mode': 'native', 'confirmed': True}, {'mode': 'inherit'},
                       {'mode': 'profile', 'profile': '../bad'}, {'mode': 'inherit', 'model': '--bad'}):
            with self.assertRaises(SwitchError):
                self.store.set('session', 'sid', choice, revision=None)
        saved = self.set('session', 'sid', mode='native')
        with patch('capy.model_choices._write_json', side_effect=SwitchError(500, '写入失败')):
            with self.assertRaises(SwitchError):
                self.set('session', 'sid', mode='native', model='custom')
        self.assertEqual(saved, self.store.snapshot())

    def test_revision_and_corruption(self):
        self.init()
        other = ChoiceStore(self.cc)
        rev = other.snapshot()['revision']
        saved = self.set('session', 'old', mode='profile', profile='glm')
        raw = self.store.path.read_bytes()
        for field in (b'env', b'url', b'token'):
            self.assertNotIn(field, raw)
        for revision in (rev, saved['revision']):
            if revision != rev:
                self.store.path.write_bytes(raw + b' ')
            with self.assertRaises(SwitchError) as error:
                other.set('session', 'sid', {'mode': 'native'}, revision=revision)
            self.assertEqual(error.exception.code, 409)
        self.store.path.write_bytes(b'{"version":2,"version":2}')
        with self.assertRaises(SwitchError):
            self.set('session', 'sid', mode='native')
        self.assertEqual(self.store.path.read_bytes(), b'{"version":2,"version":2}')

    def test_stored_key_and_precomputed_resolution_without_disk(self):
        saved = self.legacy(project=dict(mode='native', profile=None, model=None, bound_profile=None))
        key = next(iter(saved['projects']))
        with patch('capy.model_choices.default_project_key', side_effect=AssertionError('不应解析项目路径')):
            snapshot = self.store.snapshot()
            self.assertEqual(resolve_choice(snapshot, self.root, 'sid', project_key=key)['source'], 'native')
            self.assertEqual(resolve_choice(snapshot, self.root, 'sid', project_key=None)['source'], 'native')
        raw = json.dumps(json.loads(self.store.path.read_text()))
        self.store.path.write_text(raw.replace('"projects": {', '"projects": {"relative": {"mode":"inherit",'
                                        '"profile":null,"model":null,"bound_profile":null},'))
        self.assertRaises(SwitchError, self.store.snapshot)

    @unittest.skipUnless(os.name == 'nt', 'Windows 路径')
    def test_case(self):
        s = self.legacy(project=dict(mode='profile', profile='glm', model=None, bound_profile=None))
        from capy.model_choices import legacy_change
        self.assertEqual(legacy_change(s, self.root.upper(), 'sid')['profile'], 'glm')
