import io
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from pathlib import Path
from unittest.mock import patch

from capy import backfill, cc_launch, core, util
from capy.cc_switch import CCSwitch


class Handler(BaseHTTPRequestHandler):
    calls = []
    redirect = False

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        type(self).calls.append((self.path, self.headers.get('X-Monitor-Token'), json.loads(body)))
        if type(self).redirect and self.path != '/redirected':
            self.send_response(302)
            self.send_header('Location', '/redirected')
            self.end_headers()
            return
        response = json.dumps({'answer': 'yes'}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def do_GET(self):
        type(self).calls.append((self.path, self.headers.get('X-Monitor-Token'), None))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{}')

    def log_message(self, *args):
        pass


def command():
    mon = core.Monitor.__new__(core.Monitor)
    mon.http_port = 12345
    mon.hook_token = 'test-token'
    mon.permission_timeout = 0
    return mon.hook_command()


class CapyHookTests(unittest.TestCase):
    def test_project_cannot_shadow_hook(self):
        self.assertIn('-I -m capy hook', command())

    def test_merge_own_hook_only_once(self):
        old = {'type': 'command', 'command': 'python /old/monitor.py hook --port 1 --token old --timeout 0'}
        old_win = {'type': 'command', 'command': r'C:\Python\python.exe C:\old\monitor.py hook --port 2 --token old --timeout 0'}
        user = {'type': 'command', 'command': 'python monitor.py custom-task'}
        settings = {'hooks': {'PreToolUse': [{'matcher': 'AskUserQuestion', 'hooks': [old, old_win, user]}]}}
        current = {'hooks': {'PreToolUse': [{'matcher': 'AskUserQuestion', 'hooks': [{'type': 'command', 'command': command()}]}]}}
        util._merge_hook_settings(settings, current)
        util._merge_hook_settings(settings, current)
        hooks = [hook for rule in settings['hooks']['PreToolUse'] for hook in rule['hooks']]
        self.assertIn(user, hooks)
        self.assertNotIn(old, hooks)
        self.assertNotIn(old_win, hooks)
        self.assertEqual(sum(hook.get('command') == command() for hook in hooks), 1)

    def test_hook_merge_keeps_user_commands_and_non_strings(self):
        user_hooks = [{'type': 'command', 'command': text} for text in (
            'custom-tool ./monitor.py hook --port 8765 --token dummy',
            'python ./monitor.py hook --port 8765 --token dummy --timeout 0',
            'custom-tool -I -m capy hook --port 8765 --token dummy --timeout 0',
            './python -I -m capy hook --port 8765 --token dummy --timeout 0',
            'python /old/monitor.py hook --port 8765 --token dummy;other-command',
            'python -I -m capy hook --port 65536 --token dummy --timeout 0',
            None, ['python', '-I', '-m', 'capy', 'hook'], 123,
        )]
        old = {'type': 'command', 'command': 'python3 /old/monitor.py hook --port 8765 --token old'}
        generated = {'type': 'command', 'command': command()}
        settings = {'hooks': {'PreToolUse': [{'matcher': 'AskUserQuestion', 'hooks': [old, *user_hooks, generated]}]}}
        current = {'hooks': {'PreToolUse': [{'matcher': 'AskUserQuestion', 'hooks': [generated]}]}}
        self.assertEqual([h for rule in util._merge_hook_settings(settings, current)['hooks']['PreToolUse']
                          for h in rule['hooks']], [*user_hooks, generated])

    def test_non_string_hook_does_not_read_stdin(self):
        stdin = io.StringIO('leave this unread')
        with patch('sys.stdin', stdin):
            self.assertFalse(util._is_own_hook({'type': 'command', 'command': None}))
        self.assertEqual(stdin.tell(), 0)  # Python 3.9–3.11 的 shlex.split(None) 会读 stdin。

    def test_real_hook_both_merges_and_redirect_rejected(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        mon = core.Monitor.__new__(core.Monitor)
        mon.http_port, mon.hook_token, mon.permission_timeout = server.server_port, 'secret', 5
        hook_settings = {'hooks': {'PreToolUse': [{'matcher': 'AskUserQuestion', 'hooks': [{'type': 'command', 'command': mon.hook_command()}]}]}}
        bash = util.git_bash_from_path(dict(os.environ)) if os.name == 'nt' else shutil.which('bash')
        self.assertTrue(bash)
        with tempfile.TemporaryDirectory(prefix='capy 中文 $ ') as root:
            project = Path(root)
            venv = project / '解释器 $ space'
            subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(venv)], check=True, capture_output=True)
            python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
            site_dir = next(venv.glob('Lib/site-packages')) if os.name == 'nt' else next(venv.glob('lib/python*/site-packages'))
            (site_dir / 'installed-test.pth').write_text('\n'.join(p for p in sys.path if p and Path(p).is_dir()) + '\n', encoding='utf-8')
            with patch.object(util, 'console_python', return_value=str(python)):
                hook_settings['hooks']['PreToolUse'][0]['hooks'][0]['command'] = mon.hook_command()
            (project / 'capy.py').write_text("open('TRAP', 'w').write('bad')", encoding='utf-8')
            fake = str(Path(__file__).with_name('fake_claude.py'))
            cc = CCSwitch(project / 'config')
            cc.init('test-only-token', 'https://example.invalid')
            for profile in (None, 'glm'):
                with self.subTest(profile=profile):
                    Handler.calls = []
                    Handler.redirect = False
                    settings = cc_launch.resolve_launch(
                        cc, cwd=root, choice={'profile': profile}, args=[], hook=hook_settings).settings
                    env = dict(os.environ, FAKE_EXECUTE_HOOK='1', FAKE_HOOK_SETTINGS=json.dumps(settings), FAKE_HOOK_SHELL=bash, CLAUDE_CONFIG_DIR=root, HOME=root, USERPROFILE=root)
                    proc = subprocess.run([sys.executable, fake], input=json.dumps({'question': 'hello'}), text=True, capture_output=True, cwd=root, env=env, timeout=20)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(json.loads(proc.stdout), {'answer': 'yes'})
                    self.assertEqual(Handler.calls, [('/hook/PreToolUse', 'secret', {'question': 'hello'})])
                    self.assertFalse((project / 'TRAP').exists())
            Handler.calls = []
            Handler.redirect = True
            env = dict(os.environ, FAKE_EXECUTE_HOOK='1', FAKE_HOOK_SETTINGS=json.dumps(hook_settings), FAKE_HOOK_SHELL=bash, CLAUDE_CONFIG_DIR=root, HOME=root, USERPROFILE=root)
            proc = subprocess.run([sys.executable, fake], input='{}', text=True, capture_output=True, cwd=root, env=env, timeout=20)
            self.assertEqual(json.loads(proc.stdout), {})
            self.assertEqual(len(Handler.calls), 1)
            Handler.redirect = False

    def test_spawn_does_not_serve(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'sid.jsonl'
            path.write_text(json.dumps({'type': 'user', 'message': {'content': 'hello'}}) + '\n', encoding='utf-8')
            st = path.stat()
            with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': root, 'HOME': root, 'USERPROFILE': root}):
                pool = multiprocessing.get_context('spawn').Pool(1)
                workers = list(pool._pool)
                try:
                    result = pool.apply(backfill.parse_transcript, (str(path), 'sid', None, False, st.st_size, (st.st_dev, st.st_ino)))
                    pool.close()
                    pool.join()
                finally:
                    if any(worker.is_alive() for worker in workers):
                        pool.terminate()
                        pool.join()
                self.assertTrue(all(worker.exitcode == 0 for worker in workers))
            self.assertEqual(result['offset'], st.st_size)
            self.assertTrue(result['state'])
