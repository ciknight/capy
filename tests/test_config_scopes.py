"""配置端到端：跨进程命令行选择、真实 HTTP 操作与原生文件互不串层。"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from capy import config, storage
from capy.core import Monitor
from capy.http_api import make_handler
from capy.session import Session


class ConfigScopeIntegrationTests(unittest.TestCase):
    secret = 'scope-test-only-token'
    plugin = 'sample@test-market'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        self.cfg = home / 'config'
        self.project = home / '一个项目'
        self.other = home / 'second'
        self.tree = self.project / '.claude' / 'worktrees' / 'branch'
        self.env = {k: v for k, v in os.environ.items()
                    if not k.upper().startswith(('CLAUDE', 'ANTHROPIC', 'CAPY', 'CC_SWITCH'))}
        self.env.update(HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(self.cfg),
                        NO_PROXY='127.0.0.1', no_proxy='127.0.0.1')
        for guard in (patch.dict(os.environ, self.env, clear=True),
                      patch.object(config, 'CLAUDE_DIR', self.cfg)):
            guard.start()
            self.addCleanup(guard.stop)
        self.cfg.mkdir()
        self.user = self.cfg / 'settings.json'
        self.user.write_text(json.dumps({'enabledPlugins': {self.plugin: True}}), encoding='utf-8')
        monitor = self.monitor = Monitor(600)
        monitor.claude_bin = str(home / 'no-real-claude')
        for sid, path in [('one', self.project), ('two', self.other), ('branch', self.tree)]:
            (path / '.claude').mkdir(parents=True)
            sess = Session(sid, self.cfg / 'projects' / sid / (sid + '.jsonl'))
            sess.cwd = str(path)
            sess.path.parent.mkdir(parents=True)
            sess.path.touch()
            monitor.sessions[str(sess.path)] = sess
        self.local = self.project / '.claude' / 'settings.local.json'
        # 后续会落盘虚构凭据，原文件也须为私有权限（Windows 包括 DACL）。
        storage.write_settings(self.local, json.dumps({
            'permissions': {'allow': ['Read(./docs/**)']},
            'env': {'PROJECT_COLOR': 'blue'}, 'language': 'Chinese',
            'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'never-run-this'}]}]},
            'custom': {'x': [False, 42]},
        }).encode())
        server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(monitor, 3))
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = 'http://127.0.0.1:%d' % server.server_port
        self.opener = build_opener(ProxyHandler({}))

    def request(self, route, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = Request(self.url + '/config/' + route, data=data,
                      headers={'Content-Type': 'application/json', 'Origin': self.url})
        with self.opener.open(req, timeout=8) as response:
            text = response.read().decode()
        self.assertNotIn(self.secret, text)
        self.assertNotIn('never-run-this', text)
        return json.loads(text)

    def state(self, path):
        return self.request('state?' + urlencode({'cwd': str(path)}))

    def change(self, route, **operation):
        payload = {'cwd': str(self.project), 'operation': operation}
        before = self.local.read_bytes()
        preview = self.request(route, payload)
        self.assertEqual(self.local.read_bytes(), before)
        return self.request(route, dict(payload, ticket=preview['ticket']))

    def cli(self, *args):
        p = subprocess.run([sys.executable, '-I', '-m', 'capy', '--url', self.url, *args],
                           cwd=self.project, env=self.env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        self.assertNotIn(self.secret.encode(), p.stdout + p.stderr)
        self.assertEqual(p.returncode, 0, p.stderr.decode('utf-8', 'replace'))
        return p.stdout.decode('utf-8')

    def test_default_environment_and_terminal_snapshot_are_independent(self):
        user_before = self.user.read_bytes()
        original = json.loads(self.local.read_bytes())
        self.change('environment', scope='local', action='plugin', id=self.plugin, value=False)
        expected = dict(original, enabledPlugins={self.plugin: False})
        self.assertEqual(json.loads(self.local.read_bytes()), expected)
        baseline = self.local.read_bytes()
        self.request('init', {'url': 'https://example.invalid', 'token': self.secret})
        for profile in ('kimi', 'glm', 'gpt'):
            with self.subTest(profile=profile):
                self.cli('default', '--project', profile)
                state = self.state(self.project)
                self.assertEqual(state['resolved']['profile'], profile)
                self.assertEqual(self.state(self.tree)['resolved']['profile'], profile)
                self.assertIsNone(self.state(self.other)['resolved']['profile'])
                plugins = {row['id']: row for row in state['environment']['plugins']}
                self.assertIs(plugins[self.plugin]['enabled'], False)
                preview = self.cli('env', '--print', profile)
                self.assertNotIn('enabledPlugins', preview)
                self.assertEqual(self.local.read_bytes(), baseline)
        self.change('snapshot', scope='local', action='apply', profile='glm')
        local = json.loads(self.local.read_bytes())
        self.assertIn('ANTHROPIC_AUTH_TOKEN', local['env'])
        self.assertEqual(local['env']['PROJECT_COLOR'], 'blue')
        for key in ('permissions', 'language', 'custom', 'hooks', 'enabledPlugins'):
            self.assertEqual(local[key], expected[key])
        self.assertEqual(self.state(self.project)['resolved']['profile'], 'gpt')
        self.change('snapshot', scope='local', action='undo')
        self.assertEqual(json.loads(self.local.read_bytes()), expected)
        self.change('environment', scope='local', action='plugin', id=self.plugin, value=None)
        self.assertNotIn(self.plugin, json.loads(self.local.read_bytes()).get('enabledPlugins', {}))
        self.assertEqual(self.user.read_bytes(), user_before)
        for path in (self.tree, self.other):
            self.assertFalse((path / '.claude' / 'settings.local.json').exists())

    def test_stale_composer_cannot_rebind_model_or_change_destination(self):
        self.request('init', {'url': 'https://example.invalid', 'token': self.secret})
        stale = self.state(self.project)['revision']
        self.cli('default', '--project', 'glm')
        current = self.state(self.project)['revision']
        for route, body in [('/sessions/one/model', {'model': 'old'}),
                            ('/sessions/one/message', {'text': 'test', 'model': 'old'}),
                            ('/new', {'cwd': str(self.project), 'text': 'test'}),
                            ('/hosted', {'resume_id': 'one', 'text': 'test', 'choice': {'mode': 'native'}})]:
            with self.subTest(route=route):
                req = Request(self.url + route, data=json.dumps(dict(body, revision=stale)).encode(),
                              headers={'Content-Type': 'application/json'})
                with self.assertRaises(HTTPError) as error:
                    self.opener.open(req, timeout=5)
                self.assertEqual(error.exception.code, 409)
                self.assertEqual(self.state(self.project)['revision'], current)

    def test_launch_requires_seen_target_and_rejects_rotated_connection(self):
        self.request('init', {'url': 'https://example.invalid', 'token': self.secret})
        self.cli('default', '--project', 'glm')
        state = self.state(self.project)
        with self.opener.open(self.url + '/sessions/one') as reply:
            detail = json.load(reply)
        self.request('connection', dict(name='default', url='https://changed.invalid', token='fake-new',
                                        revision=state['catalog']['connections'][0]['revision']))
        for path in ('/sessions/one/message', '/hosted', '/sessions/one/model', '/new'):
            new = path == '/new'
            body = {'model': 'custom'}
            if not path.endswith('model'):
                body.update(text='test', force=True)
            if path == '/hosted':
                body.update(resume_id='one')
            if new:
                body.update(cwd=str(self.project))
            token = state['launch_options']['inherit']['launch_revision'] if new else detail['launch_revision']
            for versions in ({}, dict(revision=state['revision'], launch_revision=token)):
                with self.subTest(path=path, version=bool(versions)):
                    req = Request(self.url + path, data=json.dumps(dict(body, **versions)).encode(),
                                  headers={'Content-Type': 'application/json'})
                    with self.assertRaises(HTTPError) as error:
                        self.opener.open(req, timeout=5)
                    self.assertEqual(error.exception.code, 409)
                    self.assertEqual(self.state(self.project)['revision'], state['revision'])

    def test_project_default_does_not_expand_scope_after_regrouping(self):
        state = self.state(self.project)
        parent = Session('parent', self.cfg / 'p.jsonl')
        parent.cwd = str(self.project.parent)
        self.monitor.sessions[str(parent.path)] = parent
        with self.assertRaises(HTTPError) as error:
            self.request('choice', dict(scope='project', cwd=state['root'], config_root=state['config_root'],
                                        revision=state['revision'], choice={'mode': 'native'}))
        self.assertEqual(error.exception.code, 409)
        self.assertEqual(self.monitor.choices.snapshot()['projects'], {})

    def test_online_cli_respects_busy_host(self):
        from capy.hosted import Hosted
        self.request('init', {'url': 'https://example.invalid', 'token': self.secret})
        self.cli('default', '--project', 'glm')
        host = Hosted(self.monitor, str(self.project), 'one')
        host.status, host.current = 'running', {'id': 'busy'}
        self.monitor.hosted[host.hid] = host
        before = self.state(self.project)['revision']
        p = subprocess.run([sys.executable, '-I', '-m', 'capy', '--url', self.url, 'default', '--project', ':native'],
                           cwd=self.project, env=self.env, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.state(self.project)['revision'], before)
        self.assertFalse(host.needs_rehost)

    def test_preview_cannot_cross_project_or_overwrite_later_edit(self):
        op = {'scope': 'local', 'action': 'plugin', 'id': self.plugin, 'value': False}
        payload = {'cwd': str(self.project), 'operation': op}
        ticket = self.request('environment', payload)['ticket']
        edited = b'{"language":"Japanese"}'
        self.local.write_bytes(edited)
        for target in (self.other, self.tree, self.project):
            with self.subTest(target=target), self.assertRaises(HTTPError) as error:
                self.request('environment', dict(payload, cwd=str(target), ticket=ticket))
            self.assertEqual(error.exception.code, 409)
        self.assertEqual(self.local.read_bytes(), edited)
        self.assertFalse((self.other / '.claude' / 'settings.local.json').exists())
