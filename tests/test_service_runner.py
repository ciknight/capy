"""隔离启动后台进程，不安装用户服务、不执行真实 Claude。"""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from capy.service import common, commands
from capy.storage import private_dir, write_private


class ServiceRunnerTests(unittest.TestCase):
    def test_background_log_omits_all_untrusted_output_and_exception_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = dict(os.environ, HOME=str(root), USERPROFILE=str(root), CLAUDE_CONFIG_DIR=str(root))
            result = subprocess.run([sys.executable, '-I', '-c', '''
import os, sys, threading
from pathlib import Path
from capy.service import runner
from capy.service.common import ServiceError
from capy.util import safe_log

def fail(*args):
    print('standalone_unknown_payload_mz91')
    print('[http] POST /nonstandard_raw_path_kw57', file=sys.stderr)
    safe_log('[hosted] innocent\\nline_without_prefix_rp83')
    safe_log('[http] GET /sessions -> 200')
    safe_log('[http] POST /other -> 404')
    safe_log('[http] DELETE /rawroute_zz52 -> 403')
    safe_log('[msg] job private_session_ak35 failed')
    safe_log('[hosted] private_host_pa64 第 2 轮 cancelled job=private_job_wr18')
    safe_log('[scan] 错误: private_monitor_dx23')
    safe_log('[http] GET /sessions -> 200\\nprivate_suffix_wk71')
    os.write(2, b'native_stderr_kp91\\n')
    sys.__stdout__.write('buffered_standard_fd_ky12')
    def thread_failure():
        raise ValueError('thread_payload_st63')
    worker = threading.Thread(target=thread_failure)
    worker.start()
    worker.join()
    raise ServiceError('arbitrary_error_qx61\\nerror_continuation_gh29')

runner._serve = fail
sys.exit(runner.run(Path(sys.argv[1])))
''', str(root)], env=env, cwd=root, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 1)
            log = result.stderr.decode('utf8') + result.stdout.decode('utf8')
            if os.name == 'nt':
                log += (root / '.capy/logs/capy.log').read_text(encoding='utf8')
            for value in ('standalone_unknown_payload_mz91', 'nonstandard_raw_path_kw57',
                          'line_without_prefix_rp83', 'native_stderr_kp91', 'buffered_standard_fd_ky12',
                          'thread_payload_st63', 'rawroute_zz52', 'private_session_ak35',
                          'private_host_pa64', 'private_job_wr18', 'private_monitor_dx23',
                          'private_suffix_wk71', 'arbitrary_error_qx61', 'error_continuation_gh29'):
                self.assertNotIn(value, log)
            self.assertIn('GET /sessions -> 200', log)
            self.assertIn('POST /other -> 404', log)
            self.assertIn('failed', log)
            self.assertIn('cancelled', log)
            self.assertIn('扫描异常', log)
            self.assertIn('后台线程意外退出', log)
            self.assertIn('capy doctor', log)

    def test_real_owner_and_graceful_exit(self):
        with tempfile.TemporaryDirectory(prefix='capy 测试 $ ') as tmp:
            root = Path(tmp).resolve()
            spec = common.ServiceSpec(root, Path(sys.executable), root, 'test')
            base = private_dir(root / '.capy')
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
            write_private(base / 'config.toml', f'[server]\nport={port}\n'.encode())
            env = dict(os.environ, HOME=str(root), USERPROFILE=str(root), CLAUDE_CONFIG_DIR=str(root / 'wrong'))
            with subprocess.Popen(spec.argv(windowless=os.name == 'nt'), env=env, cwd=root,
                                  stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL) as proc:
                try:
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline and proc.poll() is None:
                        instance = common.read_instance(spec)
                        if instance and commands._reachable(instance):
                            break
                        time.sleep(0.1)
                    else:
                        self.fail(f'未识别后台进程或监听者，退出码 {proc.poll()}')
                    self.assertEqual(instance.port, port)
                    self.assertFalse((root / 'wrong').exists())
                    if os.name == 'nt':
                        common.stop_path(spec, instance).touch()
                    else:
                        proc.terminate()  # 向本测试启动的 Linux 进程发 SIGTERM
                    self.assertEqual(proc.wait(timeout=12), 0)
                    self.assertFalse((spec.runtime / 'service.json').exists())
                    if os.name == 'nt':
                        log = (base / 'logs/capy.log').read_text(encoding='utf8')
                        self.assertIn('服务已就绪', log)
                        self.assertIn(str(port), log)
                        self.assertIn('服务已停止', log)
                finally:
                    if proc.poll() is None:
                        # Windows venv 的外层进程不一定是监听者，优先让测试实例自己退出。
                        if os.name == 'nt' and (spec.runtime / 'service.json').exists():
                            import json
                            entry = common.Instance(**json.loads((spec.runtime / 'service.json').read_bytes()))
                            common.stop_path(spec, entry).touch()
                            proc.wait(timeout=10)
                        else:
                            proc.kill()
