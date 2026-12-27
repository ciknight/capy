"""在仓库外验证已安装的 Capy；不连接真实 CLI 或用户数据。"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import zipfile


TIMEOUT = 45


def run(args, cwd, env, input_data=None):
    result = subprocess.run([str(a) for a in args], cwd=str(cwd), env=env,
                            input=input_data, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=TIMEOUT)
    if result.returncode:
        raise RuntimeError('命令失败 %r (%s)\n%s' %
                           (args, result.returncode, result.stderr.decode('utf-8', 'replace')))
    return result.stdout.decode('utf-8', 'replace')


def check_archives(sdist, wheel):
    for path in (sdist, wheel):
        if not path:
            continue
        path = Path(path)
        if path.suffix == '.whl':
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
                entries = [n for n in names if n.endswith('.dist-info/entry_points.txt')]
                assert len(entries) == 1
                text = archive.read(entries[0]).decode('utf-8')
                assert 'capy = ' in text and 'cc-switch =' not in text
        else:
            with tarfile.open(path, 'r:gz') as archive:
                names = archive.getnames()
        banned = ('.git', '.venv', '__pycache__', '.claude', '.capy',
                  'node_modules', 'tests', '.env')
        for name in names:
            parts = name.replace('\\', '/').split('/')
            assert not any(p in banned or p.endswith('.pyc') for p in parts), name


class Handler(BaseHTTPRequestHandler):
    events = []

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get('Content-Length', '0')))
        self.events.append((self.path, self.headers.get('X-Monitor-Token'), data))
        response = (b'{"hookSpecificOutput":{"permissionDecision":"allow"}}'
                    if self.path.startswith('/hook/') else b'{"affected_hosted":1}')
        self.send_response(200)
        self.send_header('Content-Length', str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--python', required=True, type=Path)
    parser.add_argument('--sdist', type=Path)
    parser.add_argument('--wheel', type=Path)
    args = parser.parse_args()
    # POSIX venv 的 python 通常是符号链接，不能 resolve 到外层解释器。
    python = args.python.absolute()
    scripts = python.parent
    executable = scripts / ('capy.exe' if os.name == 'nt' else 'capy')
    if not executable.is_file():
        raise RuntimeError('已指定的环境缺少 capy 入口: %s' % executable)
    check_archives(args.sdist, args.wheel)
    with tempfile.TemporaryDirectory(prefix='capy smoke 中文 $ ') as tmp:
        root = Path(tmp)
        home, claude, project = (root / n for n in ('home', 'claude', 'project'))
        for directory in (home, claude, project):
            directory.mkdir()
        # 恶意同名模块不得拦截已安装 hook。
        (project / 'capy.py').write_text('raise RuntimeError("wrong capy")\n', encoding='utf-8')
        env = os.environ.copy()
        for key in list(env):
            if key.startswith(('PYTHON', 'CLAUDE', 'ANTHROPIC', 'CAPY', 'CC_SWITCH')):
                env.pop(key)
        env.update(HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(claude),
                   PATH=str(scripts) + os.pathsep + env.get('PATH', ''),
                   NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
        env['HOMEDRIVE'], env['HOMEPATH'] = os.path.splitdrive(str(home))
        assert 'capy 0.2.0' in run([executable, '--version'], project, env)
        assert 'Capy' in run([python, '-I', '-m', 'capy', '--help'], project, env)
        run([executable, 'list'], project, env)
        run([executable, 'doctor'], project, env)
        code = r'''
import importlib.metadata as m, importlib.resources as r, pathlib, sys
import capy
assert pathlib.Path(sys.prefix).resolve() != pathlib.Path(sys.base_prefix).resolve()
d = m.distribution('capy')
prefix = pathlib.Path(sys.prefix).resolve()
assert pathlib.Path(d._path).resolve().is_relative_to(prefix)
module = pathlib.Path(capy.__file__).resolve()
if not module.is_relative_to(prefix):
    import json, urllib.parse, urllib.request
    direct = json.loads(d.read_text('direct_url.json') or '{}')
    assert direct.get('dir_info', {}).get('editable') is True
    url = urllib.parse.urlsplit(direct['url'])
    source = pathlib.Path(urllib.request.url2pathname(url.path)).resolve()
    assert module.is_relative_to(source), (module, source)
root = r.files('capy')
for name in ('templates/index.html', 'templates/preview.html', 'static/local-path.js', 'static/marked.min.js', 'static/purify.min.js', 'static/capy.svg', 'resources/cc_switch_templates/base.json', 'resources/cc_switch_templates/profiles/glm.json', 'resources/cc_switch_templates/profiles/gpt.json', 'resources/cc_switch_templates/profiles/kimi.json'):
    item = root
    for part in name.split('/'):
        item = item.joinpath(part)
    assert item.read_bytes(), name
'''
        run([python, '-I', '-c', code], project, env)
        dashboard = r'''
import json, subprocess, threading, urllib.request, urllib.parse, sys
from capy import config
from capy.cc_switch import CCSwitch
from capy.server import run
from capy.settings import ServeOptions
stop = threading.Event()
def ready(port):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for path, expected in [('/', b'Capy'), ('/profiles', b'Capy'), ('/p/demo', b'Capy'),
                           ('/config/state', b'"catalog"'),
                           ('/view?path=' + urllib.parse.quote(sys.argv[1]), b'<html'),
                           ('/static/capy.svg', b'<svg'), ('/static/local-path.js', b'function')]:
        with opener.open('http://127.0.0.1:%s%s' % (port, path), timeout=5) as response:
            assert expected in response.read(), path
    # 已退役的默认命令不能因看板在线而继续修改配置。
    from pathlib import Path
    assert config.CLAUDE_DIR.resolve() == Path(sys.argv[3]).resolve()
    cc = CCSwitch(config.CLAUDE_DIR)
    assert cc.settings_path == config.CLAUDE_DIR / 'settings.json'
    cc.init('smoke-only-not-a-key', 'https://example.invalid')
    url = 'http://127.0.0.1:%s' % port
    result = subprocess.run([sys.argv[2], '--url', url, 'default', 'glm'], capture_output=True, timeout=15)
    assert result.returncode != 0 and b'capy env' in result.stderr
    assert b'smoke-only-not-a-key' not in result.stdout + result.stderr
    with opener.open(url + '/config/state', timeout=5) as response:
        assert json.load(response)['resolved']['profile'] is None
    stop.set()
assert run(ServeOptions(port=0), stop=stop, ready=ready) == 0
'''
        run([python, '-I', '-c', dashboard, str(project / 'capy.py'), executable, claude], project, env)
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            # 显式指定本测试的通知端口，避免预览查询真实看板。
            env['CLAUDE_SESSIONS_URL'] = f'http://127.0.0.1:{port}'
            assert not (claude / 'settings.json').exists() and not (home / '.claude/settings.json').exists()
            for name in ('glm', 'gpt', 'kimi'):
                preview = run([executable, 'env', '--print', name], project, env)
                assert 'smoke-only-not-a-key' not in preview
                assert 'enabledPlugins' not in preview
            hook = r'''
import shutil, subprocess, sys
from capy.core import Monitor
m = Monitor(600)
m.http_port = int(sys.argv[1]); m.hook_token = 'smoke-token'
command = m.hook_command()
# 模拟 CLI 在 shell 中执行 settings 指定的 hook。
bash = shutil.which('bash')
assert bash, '需要 bash 模拟 CLI 执行 hook'
p = subprocess.run([bash, '-c', command], input=b'{}', stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
assert p.returncode == 0, p.stderr
assert b'permissionDecision' in p.stdout, p.stdout
'''
            run([python, '-I', '-c', hook, str(port)], project, env)
            assert not any(p == '/config/invalidate' for p, _, _ in Handler.events)
            assert any(p == '/hook/PreToolUse' and t == 'smoke-token' for p, t, _ in Handler.events)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        transcript = project / 'test.jsonl'
        transcript.write_text('{}\n', encoding='utf-8')
        backfill = r'''
import pathlib, sys, threading
from capy.backfill import BackfillPool, parse_transcript
p = pathlib.Path(sys.argv[1]); st = p.stat(); result = []; done = threading.Event()
def completed(value):
    result.append(value); done.set()
pool = BackfillPool(workers=1)
try:
    assert pool.submit(parse_transcript, (str(p), 'smoke', None, False, st.st_size, (st.st_dev, st.st_ino)), completed)
    assert done.wait(25), '回填超时'
    assert isinstance(result[0], dict), repr(result[0])
    assert result[0]['offset'] == st.st_size
finally:
    pool.close()
'''
        run([python, '-I', '-c', backfill, str(transcript)], project, env)
    print('安装隔离冒烟通过')


if __name__ == '__main__':
    main()
