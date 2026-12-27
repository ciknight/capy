"""验证统一入口，避免错派服务参数或吞掉传给 Claude 的选项。"""
import io
import unittest
from contextlib import redirect_stdout
from importlib.util import find_spec
from unittest.mock import patch


class CapyCliTests(unittest.TestCase):
    def test_help_and_version(self):
        self.assertIsNotNone(find_spec('capy'))
        from capy.cli import main
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main([]), 0)
            self.assertEqual(main(['--version']), 0)
        for word in ('serve', 'use', '0.2.0'):
            self.assertIn(word, out.getvalue())

    def test_redirected_help_uses_utf8_on_legacy_codepage(self):
        import sys
        import subprocess
        result = subprocess.run([sys.executable, '-I', '-c',
            "import sys; sys.stdout.reconfigure(encoding='cp1252'); "
            "from capy.cli import main; raise SystemExit(main(['--help']))"], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('看板', result.stdout.decode('utf8'))

    def test_retired_default_never_falls_back_to_offline_write(self):
        import tempfile
        from contextlib import redirect_stderr
        from pathlib import Path
        from capy import cc_switch_cli
        with tempfile.TemporaryDirectory() as d, patch('http.client.HTTPConnection') as client:
            cc = cc_switch_cli.CCSwitch(Path(d))
            client.return_value.connect.side_effect = ConnectionRefusedError()
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                code = cc_switch_cli.main(['default', ':native'], cc=cc, notify_url='http://127.0.0.1:8765')
            self.assertNotEqual(code, 0)
            self.assertIn('capy env', err.getvalue())
            client.assert_not_called()
            self.assertFalse((cc.config_dir / 'data' / 'model-choices-v2.json').exists())

    def test_env_args_not_consumed(self):
        from capy.cli import main
        argv = ['env', 'demo', '--model', 'x', '--help']
        with patch('capy.cc_switch_cli.main', return_value=17) as profile_main:
            self.assertEqual(main(argv), 17)
            profile_main.assert_called_once_with(argv)

    def test_serve_pins_config_root_before_a_child_changes_directory(self):
        import json
        import os
        from pathlib import Path
        import subprocess
        import sys
        import tempfile

        script = '''
import json, os, subprocess, sys
from pathlib import Path
from unittest.mock import patch
from capy.cli import main

def run(options, *, stop):
    from capy import config, util
    child = Path.cwd() / 'project'
    read_root = [sys.executable, '-I', '-c', 'import os; print(os.environ["CLAUDE_CONFIG_DIR"])']
    envs = [None, util.child_env(cwd=child)]
    roots = [subprocess.check_output(read_root, cwd=child, env=env, encoding='utf-8').strip()
             for env in envs]
    print(json.dumps([str(config.CLAUDE_DIR), options.port, *roots]))
    return 0

with patch('capy.server.run', run):
    raise SystemExit(main(['serve']))
'''
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            (home / 'project').mkdir()
            root = home / 'selected'
            from capy import storage
            storage.write_private(root / '.capy' / 'config.toml', b'[server]\nport=9217')
            for configured in ('./selected', '~/selected'):
                with self.subTest(configured=configured):
                    env = dict(os.environ, HOME=d, USERPROFILE=d, PYTHONIOENCODING='utf-8',
                               CLAUDE_CONFIG_DIR=configured)
                    result = subprocess.run([sys.executable, '-I', '-c', script],
                                            cwd=home, env=env, capture_output=True, encoding='utf-8', timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), [str(root), 9217, str(root), str(root)])

    def test_background_uses_registered_root_instead_of_inherited_root(self):
        import json
        import os
        from pathlib import Path
        import subprocess
        import sys
        import tempfile

        script = '''
import json, sys
from pathlib import Path
from unittest.mock import patch
from capy.cli import main

def serve(root, options, logger):
    from capy import config, util
    observed = [str(config.CLAUDE_DIR), options.port, util.child_env()['CLAUDE_CONFIG_DIR']]
    Path(sys.argv[2]).write_text(json.dumps(observed), encoding='utf-8')
    return 0

with patch('capy.service.runner._serve', serve):
    raise SystemExit(main(['_service', '--root', sys.argv[1]]))
'''
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve() / 'registered'
            from capy import storage
            storage.write_private(root / '.capy' / 'config.toml', b'[server]\nport=9218')
            env = dict(os.environ, HOME=d, USERPROFILE=d, PYTHONIOENCODING='utf-8',
                       CLAUDE_CONFIG_DIR='inherited')
            observed = Path(d) / 'observed.json'
            result = subprocess.run([sys.executable, '-I', '-c', script, str(root), str(observed)],
                                    cwd=d, env=env, capture_output=True, encoding='utf-8', timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(observed.read_text(encoding='utf-8')), [str(root), 9218, str(root)])

    def test_env_child_uses_the_explicit_profile_store_root(self):
        import os
        from pathlib import Path
        import tempfile
        from contextlib import redirect_stderr
        from capy import cc_switch_cli, config
        from capy.cc_switch import CCSwitch

        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            cc = CCSwitch(home / 'profile-root', home=home)
            cc.init('dummy-test-token', 'https://example.invalid')
            with patch.object(config, 'CLAUDE_DIR', home / 'other-root'), \
                    patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': './inherited-root'}), \
                    patch.object(cc_switch_cli, '_run_claude', return_value=0) as launch, \
                    redirect_stderr(io.StringIO()):
                self.assertEqual(cc_switch_cli.main(['env', 'glm'], cc=cc, cwd=home, notify_url=''), 0)
            cmd, env = launch.call_args.args
            self.assertEqual(env['CLAUDE_CONFIG_DIR'], str(home / 'profile-root'))
            settings_index = cmd.index('--settings')
            settings_path = Path(cmd[settings_index + 1])
            self.assertEqual(settings_path.parents[3], home / 'profile-root')
            self.assertFalse(settings_path.exists())

    def test_env_rejects_nul_before_launching_claude(self):
        from contextlib import redirect_stderr
        from pathlib import Path
        import tempfile
        from capy import cc_switch_cli
        from capy.cc_switch import CCSwitch

        with tempfile.TemporaryDirectory() as d, redirect_stderr(io.StringIO()) as stderr:
            home = Path(d)
            cc = CCSwitch(home / 'profile-root', home=home)
            cc.init('dummy-test-token', 'https://example.invalid')
            with patch.object(cc_switch_cli, '_run_claude', return_value=0):
                self.assertEqual(cc_switch_cli.main(['env', 'glm', 'sentinel\0text'], cc=cc, cwd=home, notify_url=''), 1)
        self.assertIn('NUL', stderr.getvalue())
        self.assertNotIn('sentinel', stderr.getvalue())
