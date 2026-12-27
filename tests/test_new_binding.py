import json
import queue
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from capy import config
from capy.cc_switch import SwitchError
from capy.core import Monitor, UNSET, _JobCancelled
from capy.session import Session


class NewBindingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = tmp.name
        config_patch = patch.object(config, 'CLAUDE_DIR', Path(self.cwd) / 'config')
        config_patch.start()
        self.addCleanup(config_patch.stop)
        self.mon = Monitor(600)
        self.sid = str(uuid4())
        self.job = self.mon._new_job(None, '新会话')
        self.job.update(status='running', _reserved_sid=self.sid)
        self.mon.starting_sids.add(self.sid)
        self.mon.new_cwd_busy.add(self.cwd)
        self.mon.first_scan_done = True
        self.events = queue.Queue()
        self.mon.subscribers.append(self.events)
        sess = Session(self.sid, Path(self.cwd) / (self.sid + '.jsonl'))
        sess.cwd = self.cwd
        self.mon.sessions[str(sess.path)] = sess
        self.observed = []

    def run_job(self, stdout=None, text='新会话', exception=None):
        binding = self.mon._selection(self.cwd, None, {'mode': 'native'}, UNSET).binding
        plan = SimpleNamespace(args=[], env={}, settings=None, fingerprint='测试配置')
        if stdout is None:
            stdout = json.dumps({'session_id': self.sid, 'result': '已完成'})
        completed = subprocess.CompletedProcess([], 0, stdout, '')
        notify = self.mon.queue_changed

        def observe(sid):
            job = self.mon.job_snapshot(self.job['id'])
            choice = self.mon.choices.snapshot()['sessions'].get(sid)
            self.observed.append((job['status'], choice and choice['mode']))
            notify(sid)

        with patch.object(self.mon, '_launch', return_value=plan), \
                patch.object(self.mon, '_run_oneshot', return_value=completed, side_effect=exception) as cli, \
                patch.object(self.mon, 'queue_changed', observe):
            self.mon._run_new_job(self.cwd, self.job, text, self.cwd, binding, plan.fingerprint)
        self.cmd = cli.call_args.args[0]
        return self.mon.job_snapshot(self.job['id'])

    def test_done_visible_only_after_binding(self):
        self.run_job()
        self.assertEqual(self.observed, [('done', 'native')])
        self.assertIn('--session-id=' + self.sid, self.cmd)
        self.assertNotIn(self.sid, self.mon.starting_sids)

    def test_binding_failure_publishes_only_failure_with_result_sid(self):
        def fail(sid, binding):
            raise SwitchError(409, '无法保存')

        self.mon._bind_choice = fail
        job = self.run_job()
        self.assertEqual(self.observed, [('failed', None)])
        self.assertEqual(job['result_session_id'], self.sid)
        self.assertEqual(job['result'], '已完成')
        self.assertIn('已执行', job['error'])
        self.assertIn('不要重发', job['error'])
        events = list(self.events.queue)
        failures = [e for e in events if e['type'] == 'remote_message_done']
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]['session'], self.sid)
        self.assertEqual(failures[0]['data']['status'], 'failed')
        self.assertEqual(failures[0]['data']['error'], job['error'])
        self.assertNotIn(self.sid, self.mon.starting_sids)
        from capy.config_api import Projection
        detail = Projection(self.mon).session(self.sid, self.cwd, detail=True, cwd=self.cwd)
        self.assertIsNone(detail['launch_revision'])
        self.assertIn('重新选择', ' '.join(detail['resolved']['issues']))
        with patch.object(self.mon, '_start_oneshot_locked') as start:
            self.assertEqual(self.mon.send_message(self.sid, '追发', force=True)[0], 409)
            self.assertEqual(self.mon.host_session(None, self.sid, '恢复', force=True)[0], 409)
            start.assert_not_called()
        self.assertEqual(self.mon.set_choice('session', self.sid, dict(mode='native'), None)[0], 200)
        self.assertNotIn(self.sid, self.mon.unbound_sids)

    def test_different_result_sid_binds_actual_session(self):
        actual = str(uuid4())
        job = self.run_job(json.dumps({'session_id': actual, 'result': '已完成'}))
        self.assertEqual(job['result_session_id'], actual)
        self.assertEqual(self.observed, [('done', 'native')])
        self.assertNotIn(actual, self.mon.starting_sids)
        self.assertNotIn(self.sid, self.mon.starting_sids)

    def test_timeout_after_transcript_appears_never_falls_back(self):
        self.run_job(exception=subprocess.TimeoutExpired('test', 1))
        with patch.object(self.mon, '_start_oneshot_locked') as run:
            self.assertEqual(self.mon.send_message(self.sid, '追发', force=True)[0], 409)
            run.assert_not_called()

    def test_hosted_bind_failure_blocks_implicit_rehost(self):
        from capy.hosted import Hosted
        host = Hosted(self.mon, self.cwd)
        host.binding = self.mon._selection(self.cwd, None, {'mode': 'native'}, UNSET).binding
        self.mon.starting_sids.clear()
        with patch.object(self.mon, '_bind_choice', side_effect=SwitchError(503, '配置繁忙')):
            host._bind_choice(self.sid)
        self.assertTrue(host.needs_rehost)
        with patch.object(Hosted, 'start', return_value=(202, {})) as start:
            self.assertEqual(self.mon.host_session(None, self.sid, '恢复', force=True)[0], 409)
            start.assert_not_called()

    def test_cancelled_releases_reservation_without_binding(self):
        job = self.run_job(exception=_JobCancelled)
        self.assertEqual(job['status'], 'cancelled')
        self.assertFalse(self.mon.choices.snapshot()['sessions'])
        self.assertNotIn(self.sid, self.mon.starting_sids)

    def test_cli_exception_releases_reservation_without_binding(self):
        job = self.run_job(exception=OSError)
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(job['error'], '一次性任务执行失败')
        self.assertFalse(self.mon.choices.snapshot()['sessions'])
        self.assertNotIn(self.sid, self.mon.starting_sids)

    def test_json_without_sid_keeps_result_and_releases_reservation(self):
        job = self.run_job('{"result":"已完成"}')
        self.assertEqual(job['status'], 'done')
        self.assertEqual(job['result'], '已完成')
        self.assertIsNone(job['result_session_id'])
        self.assertFalse(self.mon.choices.snapshot()['sessions'])
        self.assertNotIn(self.sid, self.mon.starting_sids)

    def test_missing_result_releases_reservation_without_binding(self):
        job = self.run_job('{"type":"system"}', text=[])
        self.assertEqual(job['status'], 'failed')
        self.assertIn('result', job['error'])
        self.assertIsNone(job['result_session_id'])
        self.assertFalse(self.mon.choices.snapshot()['sessions'])
        self.assertNotIn(self.sid, self.mon.starting_sids)
