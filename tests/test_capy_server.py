"""服务启动失败不遗留写入者，受管退出走正常收尾。"""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from unittest.mock import patch

from capy import config


class CapyServerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / 'projects').mkdir()
        root = patch.object(config, 'CLAUDE_DIR', self.root)
        root.start()
        self.addCleanup(root.stop)

    def test_same_root_two_ports(self):
        from capy.instance import exclusive
        env = dict(os.environ, CLAUDE_CONFIG_DIR=str(self.root))
        cmd = [sys.executable, '-I', '-m', 'capy', 'serve', '--port', '32918']
        with exclusive(config.capy_root()):
            second = subprocess.run(cmd, env=env, capture_output=True, timeout=10)
            self.assertNotEqual(second.returncode, 0)
            self.assertIn(b'capy service status', second.stderr)
            with exclusive(self.root / 'other' / '.capy'):
                pass
        with exclusive(config.capy_root()):
            pass

    def test_second_bind_failure_rolls_back(self):
        from capy import server
        from capy.service.common import ServiceError
        from capy.settings import ServeOptions
        first = []
        def bind(address, handler):
            if first:
                raise OSError('occupied')
            listener = server.HTTPServer(('127.0.0.1', 0), handler)
            first.append(listener)
            return listener
        with patch.object(server, '_listen', side_effect=bind), patch.object(server, 'Monitor') as mon:
            with self.assertRaises(ServiceError):
                server.run(ServeOptions(host='192.0.2.1'), stop=threading.Event())
            mon.assert_not_called()
        self.assertEqual(first[0].fileno(), -1)

    def monitor(self):
        from capy import core
        mon = core.Monitor(300)
        mon.claude_bin = str(self.root / 'no-real-claude')
        s = core.Session('s', self.root / 'projects' / 's.jsonl')
        s.cwd = str(self.root)
        s.state = 'idle'
        mon.sessions[str(s.path)] = s
        return mon

    def stop_async(self, mon):
        from concurrent.futures import ThreadPoolExecutor
        from capy import server
        scanner = threading.Thread(target=mon.shutdown_event.wait, daemon=True)
        scanner.start()
        pool = ThreadPoolExecutor(1)
        self.addCleanup(pool.shutdown)
        result = pool.submit(server._shutdown, mon, scanner, [])
        self.assertTrue(mon.shutdown_event.wait(2))
        return result

    def test_shutdown_drains_inflight_host_before_releasing_instance(self):
        from capy import core
        mon = self.monitor()
        entered, release, stopped = (threading.Event() for _ in range(3))
        answers = []

        def start(host, text, plan):
            entered.set()
            release.wait(5)
            return 202, {}

        with patch.object(core.Hosted, 'start', start), \
                patch.object(core.Hosted, 'stop', lambda host: stopped.set()):
            starter = threading.Thread(target=lambda: answers.append(
                mon.host_session(str(self.root), None, 'work')))
            starter.start()
            try:
                self.assertTrue(entered.wait(2))
                done = self.stop_async(mon)
            finally:
                release.set()
                starter.join(3)
            done.result(4)
        self.assertTrue(stopped.is_set())
        self.assertEqual(answers[0][0], 503)
        self.assertFalse(mon.hosted_by_sid)

    def test_stopped_monitor_rejects_all_execution_without_consuming_resume(self):
        mon = self.monitor()
        rec = mon.turn_ledger.begin('s', dict(cwd=str(self.root), started_at=1,
                                             approval='ask', prompt='work'))
        self.stop_async(mon).result(3)
        self.assertEqual(mon.send_message('s', 'work')[0], 503)
        self.assertEqual(mon.new_session(str(self.root), 'work')[0], 503)
        self.assertEqual(mon.host_session(str(self.root), None, 'work')[0], 503)
        self.assertEqual(mon.resume_interrupted('s')[0], 503)
        self.assertEqual(mon.turn_ledger.get('s'), rec)
        self.assertFalse(mon.jobs or mon.resume_attempts)

    def test_shutdown_cancels_queue_and_waits_for_running_worker(self):
        mon = self.monitor()
        entered, release = threading.Event(), threading.Event()
        calls = []

        def execute(job, cmd, cwd, text, *, settings_path, env):
            calls.append(text)
            entered.set()
            release.wait(5)
            with mon.lock:
                mon._terminal_job_locked(job, 'done')

        with patch.object(mon, '_exec', execute):
            _, first = mon.send_message('s', 'first')
            try:
                self.assertTrue(entered.wait(2))
                _, second = mon.send_message('s', 'queued')
                done = self.stop_async(mon)
                self.assertEqual(mon.job_snapshot(second['job_id'])['status'], 'cancelled')
                self.assertFalse(done.done())
            finally:
                release.set()
            done.result(4)
        self.assertEqual(calls, ['first'])
        self.assertEqual(mon.job_snapshot(first['job_id'])['status'], 'done')
        self.assertFalse(mon.remote_queues or mon.busy)

    def test_shutdown_reaps_real_oneshot_and_waits_for_temp_cleanup(self):
        from capy import core
        mon = self.monitor()
        mon.cc_switch.init('fake-for-test', 'https://example.invalid')
        opened = threading.Event()
        processes = []
        launch = subprocess.Popen

        def start(cmd, **kwargs):
            proc = launch([sys.executable, '-I', '-c', 'import time; time.sleep(60)'], **kwargs)
            processes.append(proc)
            opened.set()
            return proc

        with patch.object(core.subprocess, 'Popen', side_effect=start):
            try:
                code, response = mon.new_session(str(self.root), 'work',
                                                 choice={'mode': 'profile', 'profile': 'kimi'})
                self.assertEqual(code, 202)
                self.assertTrue(opened.wait(3))
                self.stop_async(mon).result(8)
                self.assertIsNotNone(processes[0].poll())
                self.assertFalse(mon.new_cwd_busy)
                self.assertEqual(mon.job_snapshot(response['job_id'])['status'], 'cancelled')
                self.assertFalse(list((config.capy_root() / 'runtime' / 'settings').glob('env-*.json')))
            finally:
                for proc in processes:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=3)

    def test_oneshot_real_pipes_preserve_utf8_and_timeout(self):
        mon = self.monitor()
        cmd = [sys.executable, '-I', '-X', 'utf8', '-c']
        job = mon._new_job('s', '消息')
        mon._exec(job, cmd + ['import sys,json; print(json.dumps({"result":sys.stdin.read()}))'],
                  str(self.root), '消息')
        self.assertEqual((job['status'], job['result']), ('done', '消息'))
        mon.msg_timeout = 0.1
        job = mon._new_job('s', '超时')
        mon._exec(job, cmd + ['import time; time.sleep(30)'], str(self.root), '超时')
        self.assertEqual(job['status'], 'failed')
        self.assertIn('超时', job['error'])
        self.assertFalse(mon.oneshot_processes)

    def test_hosted_spawn_crossing_shutdown_sends_no_frames_and_restores_resume(self):
        from capy import core
        mon = self.monitor()
        rec = mon.turn_ledger.begin('s', dict(cwd=str(self.root), started_at=1,
                                             approval='ask', prompt='work'))
        captured = self.root / 'stdin.bin'
        entered, release = threading.Event(), threading.Event()
        launch = subprocess.Popen
        results = []

        def start(cmd, **kwargs):
            child = launch([sys.executable, '-I', '-c',
                            'import sys,pathlib; pathlib.Path("stdin.bin").write_bytes(sys.stdin.buffer.read())'],
                           **kwargs)
            entered.set()
            release.wait(5)
            return child

        with patch.object(core.subprocess, 'Popen', side_effect=start):
            starter = threading.Thread(target=lambda: results.append(mon.resume_interrupted('s')))
            starter.start()
            try:
                self.assertTrue(entered.wait(3))
                done = self.stop_async(mon)
            finally:
                release.set()
                starter.join(4)
            done.result(6)
        self.assertEqual(results[0][0], 503)
        self.assertEqual(captured.read_bytes(), b'')
        self.assertEqual(mon.turn_ledger.get('s'), rec)
        self.assertFalse(mon.starting_sids or mon.hosted_by_sid)

    def test_backfill_worker_cannot_sweep_settings_from_long_running_tasks(self):
        from capy import backfill, cc_launch, server
        from capy.settings import ServeOptions
        path = cc_launch.write_temp_settings({'model': 'example'})
        self.addCleanup(cc_launch.remove_temp_settings, path)
        os.utime(path, (0, 0))
        with patch.object(backfill, '_monitor', None):
            backfill._worker_monitor()
        self.assertTrue(path.exists())
        stop = threading.Event()
        server.run(ServeOptions(port=0), stop=stop, ready=lambda port: stop.set())
        self.assertFalse(path.exists())

    def test_shutdown_verifies_process_exit_not_host_status(self):
        from unittest.mock import Mock
        from capy import server
        from capy.service.common import ServiceError
        host = Mock()
        host.alive.return_value = False  # stopping 置位，子进程尚未退出
        host.proc.poll.return_value = None
        host.proc.wait.side_effect = subprocess.TimeoutExpired('fake', 1)
        monitor = self.monitor()
        monitor.hosted['one'] = host
        scanner = Mock()
        scanner.is_alive.return_value = False
        with self.assertRaises(ServiceError):
            server._shutdown(monitor, scanner, [])
        host.stop.assert_called_once()

    def test_prune_batches_expired_ledger_and_preserves_online_sid(self):
        from capy import storage
        mon = self.monitor()
        for sid in ('s', 'orphan1', 'orphan2', 'orphan3'):
            mon.turn_ledger.begin(sid, dict(cwd=str(self.root), started_at=1,
                                            approval='ask', prompt='work'))
        with patch.object(storage, 'write_json', wraps=storage.write_json) as writes:
            mon._prune_turn_ledger()
        self.assertEqual(list(mon.turn_ledger.all()), ['s'])
        self.assertEqual(writes.call_count, 1)

    def test_failure_log_never_interpolates_cli_results_or_webhook_errors(self):
        import io
        from contextlib import redirect_stdout
        from capy import core
        mon = self.monitor()
        host = core.Hosted(mon, str(self.root), 's')
        job = mon._new_job('s', 'work', owner=host)
        job.update(result_is_error=True, error='provider token=opaque-marker')
        mon.webhook = 'http://example.invalid/'
        with redirect_stdout(io.StringIO()) as out, \
                patch.object(core.urllib.request, 'urlopen', side_effect=ValueError('opaque-marker')):
            host._finish_job(job, 'completed')
            mon._post({})
        self.assertEqual(mon.job_snapshot(job['id'])['status'], 'failed')
        self.assertIn(job['id'], out.getvalue())
        self.assertNotIn('opaque-marker', out.getvalue())

    def test_http_log_does_not_keep_query_or_raw_request(self):
        from capy.http_api import make_handler
        import io
        from contextlib import redirect_stdout
        handler = make_handler(None, 3)
        request = object.__new__(handler)
        request.command = 'GET'
        request.path = '/file?path=secret-query'
        with redirect_stdout(io.StringIO()) as out:
            request.log_request(404)
            del request.path
            request.command = None
            request.requestline = 'secret-payload'
            request.log_request(400)
        self.assertNotIn('secret-', out.getvalue())
        self.assertIn('404', out.getvalue())

    def test_signal_closes_hosts(self):
        from capy import server
        from capy.settings import ServeOptions
        stop = threading.Event()
        ports = []
        def ready(port):
            ports.append(port)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open('http://127.0.0.1:%d/' % port, timeout=5) as response:
                self.assertEqual(response.status, 200)
            stop.set()
        self.assertEqual(server.run(ServeOptions(port=0), stop=stop, ready=ready), 0)
        with socket.socket() as probe:
            probe.settimeout(2)
            self.assertNotEqual(probe.connect_ex(('127.0.0.1', ports[0])), 0)
