"""托管队列的交错顺序：手动送入命令行帧、触发定时器，不依赖延时碰运气。"""
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from capy import config, hosted, util
from capy.core import Monitor


class HostedRaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.patch(config, 'CLAUDE_DIR', self.root)
        self.mon = Monitor(600)
        self.host = hosted.Hosted(self.mon, str(self.root), 'sid')
        self.host.status, self.host.proc = 'running', Mock()
        self.host._control = Mock(return_value={})
        self.events = []
        self.host._emit_session_event = lambda kind, data, **kw: self.events.append((kind, data))
        self.timers = []
        self.patch(hosted.threading, 'Timer', lambda _, callback: Mock(start=lambda: self.timers.append(callback)))

    def patch(self, obj, name, value):
        context = patch.object(obj, name, value)
        context.start()
        self.addCleanup(context.stop)

    def send(self, text):
        code, response = self.host.send(text)
        self.assertEqual(code, 202)
        return self.mon.jobs[response['job_id']]

    def lifecycle(self, job, state):
        self.host._on_lifecycle({'command_uuid': job['command_uuid'], 'state': state})

    def start_sender(self):
        sender = threading.Thread(target=self.host._send_loop, daemon=True)
        sender.start()

        def stop():
            with self.host.ready:
                self.host.stopping = True
                self.host.ready.notify_all()
            sender.join(2)
            self.assertFalse(sender.is_alive())
        self.addCleanup(stop)
        return sender

    def test_pending_binding_does_not_wait_under_choice_lock(self):
        host = self.host
        host.proc.poll.return_value = None
        self.mon.hosted_by_sid['sid'] = host
        host._binding_pending = True
        self.addCleanup(self._release_binding)
        done = threading.Event()

        def check():
            with self.mon.choice_lock:
                self.assertFalse(self.mon._host_current(host, 'sid'))
            done.set()

        threading.Thread(target=check, daemon=True).start()
        self.assertTrue(done.wait(1))

    def _release_binding(self):
        with self.host.ready:
            self.host._binding_pending = False
            self.host.ready.notify_all()

    def test_clear_conflicting_sid_blocks_delivery(self):
        host = self.host
        host._write = Mock()
        host.binding = self.mon.choices.set('session', 'sid', dict(mode='native', model='first'),
                                            revision=None)['sessions']['sid']
        before = self.mon.choices.set('session', 'target', dict(mode='native', model='other'), revision=None)
        job = self.send('不能投递')
        host._on_conversation_reset({})
        host._maybe_switch_after_reset({'session_id': 'target'})
        self.assertTrue(host.needs_rehost)
        self.assertEqual(self.mon.choices.snapshot(), before)
        self.start_sender()
        with host.ready:
            self.assertTrue(host.ready.wait_for(lambda: job.get('finished_at') is not None, 2))
            self.assertEqual(job['status'], 'failed')
        host._write.assert_not_called()

    def test_model_switch_invalidates_old_confirmation_even_without_report(self):
        host = self.host
        host.applied_model = host.init_model = host.process_model = 'first'
        host.applied_effort, host.applied_effort_known = 'high', True
        host._write = Mock()
        host._control.side_effect = lambda subtype, **kwargs: {} if subtype != 'get_settings' else {'applied': {}}
        host._enqueue('切换', 'second')
        job = host.pending[0][1]
        self.start_sender()
        with host.ready:
            self.assertTrue(host.ready.wait_for(lambda: job.get('_written'), 2))
            self.assertIsNone(host.applied_model)
            self.assertIsNone(host.init_model)
            self.assertTrue(host.applied_effort_known)
            self.assertEqual(host.applied_effort, 'high')

    def test_clear_write_failure_blocks_inflight_model_switch(self):
        host = self.host
        host.process_model = 'first'
        host._write = Mock()
        host._enqueue('切换中', 'second')
        job = host.pending[0][1]

        def control(subtype, **kwargs):
            if subtype == 'set_model':
                with patch.object(self.mon.choices, 'set', side_effect=OSError('写入失败')):
                    host._on_conversation_reset({})
                    host._maybe_switch_after_reset({'session_id': 'target'})
            return {}

        host._control.side_effect = control
        self.start_sender()
        with host.ready:
            self.assertTrue(host.ready.wait_for(lambda: job.get('finished_at') is not None, 2))
            self.assertTrue(host.needs_rehost)
            self.assertEqual(job['status'], 'failed')
        self.assertIn('target', self.mon.unbound_sids)
        host._write.assert_not_called()

    def test_send_rechecks_host_identity_after_preflight(self):
        host = self.host
        host.proc.poll.return_value = None
        host.host_fingerprint = self.mon._launch(host.cwd, self.mon.resolve_choice(host.cwd, 'sid')).host_fingerprint
        self.mon.hosted_by_sid['sid'] = host
        original = self.mon._launch

        def replace_owner(*args, **kw):
            self.assertTrue(self.mon.lock.acquire(timeout=1), '预检不能占用 Monitor 锁')
            try:
                self.mon.hosted_by_sid.pop('sid', None)
            finally:
                self.mon.lock.release()
            return original(*args, **kw)

        with patch.object(self.mon, '_launch', side_effect=replace_owner):
            code, _ = self.mon.send_message('sid', '消息', expected_hosted_id=host.hid)
        self.assertEqual(code, 409)
        self.assertFalse(host.pending)

    def test_followup_rechecks_sources_without_touching_delivered_job(self):
        host = self.host
        host.process_model = 'first'
        host.host_fingerprint = self.mon._launch(host.cwd, self.mon.resolve_choice(host.cwd, 'sid')).host_fingerprint
        host._write = Mock()
        first = self.send('已写入')
        host._enqueue('追发', 'second')
        second = host.pending[-1][1]
        self.start_sender()
        with host.ready:
            self.assertTrue(host.ready.wait_for(lambda: first.get('_written'), 2))
            self.assertFalse(second.get('_claimed'))
            (self.root / 'settings.json').write_text('{"env":{"SOURCE_CHANGE":"1"}}', encoding='utf-8')
        self.lifecycle(first, 'completed')
        with host.ready:
            self.assertTrue(host.ready.wait_for(lambda: second.get('finished_at') is not None, 2))
            self.assertIn('重新发送', second['error'])
            self.assertTrue(host.needs_rehost)
            self.assertTrue(first.get('_written'))
            self.assertNotEqual(first['status'], 'failed')
            host._write.assert_called_once()

    def test_global_invalidation_ignores_formatting_and_reuses_context(self):
        from capy import cc_launch
        path = self.root / 'settings.json'
        path.write_text('{"env":{"CUSTOM":"value"}}', encoding='utf-8')
        hosts = []
        for sid in ('sid', 'other'):
            host = hosted.Hosted(self.mon, str(self.root), sid)
            host.status, host.proc = 'running', Mock()
            host.host_fingerprint = self.mon._launch(
                host.cwd, self.mon.resolve_choice(host.cwd, sid)).host_fingerprint
            self.mon.hosted[host.hid] = host
            hosts.append(host)
        path.write_text(json.dumps({'env': {'CUSTOM': 'value'}}, indent=2), encoding='utf-8')
        with patch.object(cc_launch, 'launch_context', wraps=cc_launch.launch_context) as context:
            self.assertEqual(self.mon.mark_affected_hosted(all_hosted=True), 0)
        self.assertEqual(context.call_count, 1)
        self.assertEqual([h.needs_rehost for h in hosts], [False, False])
        path.write_text('{"env":{"CUSTOM":"changed"}}', encoding='utf-8')
        self.assertEqual(self.mon.mark_affected_hosted(all_hosted=True), 2)
        self.assertEqual([h.needs_rehost for h in hosts], [True, True])

    def test_rehost_during_model_switch_rejects_only_unwritten_jobs(self):
        host = self.host
        host._write = Mock()
        host.process_model = 'first'
        host._enqueue('切换', 'second')
        jobs = [host.pending[0][1], self.send('后续')]

        def control(subtype, **kw):
            if subtype == 'set_model':
                host.needs_rehost = True
            return {}

        host._control.side_effect = control
        self.start_sender()
        with host.ready:
            self.assertTrue(host.ready.wait_for(lambda: not host.pending, 2))
            for job in jobs:
                self.assertEqual(job['status'], 'failed')
                self.assertIn('重新发送', job['error'])
            self.assertIsNone(host.current)
            host._write.assert_not_called()

    def test_followup_before_init_uses_unbound_profile_and_model(self):
        host = self.host = hosted.Hosted(self.mon, str(self.root))
        host.session_id, host.status, host.proc = 'provisional', 'running', Mock()
        host.proc.poll.return_value = None
        self.mon.hosted_by_sid[host.session_id] = host
        self.mon.cc_switch.init('test-credential-not-real', 'https://example.invalid')
        selection = self.mon._selection(host.cwd, None, dict(mode='profile', profile='glm'), 'custom')
        choice, host.binding = selection.resolved, selection.binding
        host.host_fingerprint = self.mon._launch(host.cwd, choice).host_fingerprint
        from capy import config_api
        revision = self.mon.choices.snapshot()['revision']
        self.assertEqual(config_api.set_model(self.mon, host.session_id, 'new-model', revision)[0], 409)
        self.assertEqual(self.mon.choices.snapshot()['revision'], revision)
        code, result = self.mon.send_message(host.session_id, '追发', expected_hosted_id=host.hid)
        self.assertEqual(code, 202, result)
        self.assertFalse(host.needs_rehost)
        self.assertEqual(host.pending[-1][2], 'custom')
        host._on_init('real')
        sessions = self.mon.choices.snapshot()['sessions']
        self.assertNotIn('provisional', sessions)
        self.assertEqual((sessions['real']['profile'], sessions['real']['model']), ('glm', 'custom'))

    def test_first_send_before_binding_and_unrelated_profile_change(self):
        host = self.host = hosted.Hosted(self.mon, str(self.root), None)
        host.session_id = 'sid'
        host.status, host.proc, host._control = 'running', Mock(), Mock(return_value={})
        cc = self.mon.cc_switch
        cc.init('test-credential-not-real', 'https://example.invalid')
        name = cc.catalog()['profiles'][0]['name']
        selection = self.mon._selection(host.cwd, None, dict(mode='profile', profile=name), None)
        choice, host.binding = selection.resolved, selection.binding
        plan = self.mon._launch(host.cwd, choice)
        host.host_fingerprint, host.process_model = plan.host_fingerprint, plan.model
        other = cc.profile_edit(cc.catalog()['profiles'][1]['name'])
        other['content']['model'] = 'another-model'
        cc.profile_save(**other)
        host._write = Mock()
        host._enqueue('首条', plan.model)
        job = host.pending[0][1]
        self.start_sender()
        with host.ready:
            self.assertTrue(host.ready.wait_for(lambda: job.get('_written'), 2))
            self.assertFalse(host.needs_rehost)
        host._on_init('sid')
        revision = cc.catalog()['connections'][0]['revision']
        cc.connection_save('default', 'https://other.invalid', 'test-new-credential', revision)
        next_job = self.send('连接已变更')
        with host.ready:
            self.assertTrue(host.ready.wait_for(lambda: next_job.get('finished_at') is not None, 2))
            self.assertIn('重新发送', next_job['error'])
            self.assertTrue(host.needs_rehost)
            self.assertIs(host.current, job)
            self.assertEqual(job['status'], 'running')
            host._write.assert_called_once()

    def test_cancel_removes_unsent_before_first_unlock(self):
        host = self.host
        job = self.send('撤回')
        seen = []

        class ObserveRelease(threading.Condition):
            def __exit__(condition, *args):
                result = super().__exit__(*args)
                if not seen:
                    # 在取消线程首次解锁时模拟发送者抢到锁领取消息。
                    with host.lock:
                        seen.append((host._next_unsent_locked(), job['status']))
                return result

        host.ready = ObserveRelease(host.lock)
        self.assertEqual(host.cancel_queued(job)[0], 200)
        self.assertEqual(seen, [(None, 'cancelled')])
        host._control.assert_not_called()
        self.assertFalse(self.events)

    def test_cancel_retries_only_succeed_for_cancelled_jobs(self):
        job = self.send('撤回')
        for _ in range(2):
            code, result = self.host.cancel_queued(job)
            self.assertEqual((code, result['status'], result['error']), (200, 'cancelled', None))
        done = self.send('已经执行')
        self.host._finish_job(done, 'completed')
        self.assertEqual(self.host.cancel_queued(done)[0], 409)

    def test_interrupt_cannot_overtake_user_after_last_check(self):
        host = self.host
        entered, release, competing = threading.Event(), threading.Event(), threading.Event()
        frames = []
        lock = threading.Lock()

        class ObserveWriteLock:
            def __enter__(self):
                if entered.is_set():
                    competing.set()
                lock.acquire()

            def __exit__(self, *args):
                lock.release()

        def write(frame):
            if frame['type'] == 'user':
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('等待测试放行')
            frames.append(frame['type'])

        host._write = write
        host.write_lock = ObserveWriteLock()
        self.send('正在写入')
        self.start_sender()
        self.assertTrue(entered.wait(2))
        result = []
        worker = threading.Thread(target=lambda: result.append(host.interrupt()[0]), daemon=True)
        worker.start()
        try:
            self.assertTrue(competing.wait(2))
            self.assertTrue(host.lock.acquire(timeout=1), '管道阻塞时应能读取状态')
            host.lock.release()
        finally:
            release.set()
            worker.join(2)
        self.assertEqual(result, [200])
        self.assertEqual(frames, ['user', 'control_request'])

    def test_interrupt_before_write_prevents_delivery(self):
        host = self.host
        host._write = Mock()
        entered, release = threading.Event(), threading.Event()

        def control(subtype, **kw):
            if subtype == 'set_model':
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('等待测试放行')

        host._control = control
        _, response = host.send('切模型', 'sonnet')
        job = self.mon.jobs[response['job_id']]
        self.start_sender()
        self.assertTrue(entered.wait(2))
        try:
            self.assertEqual(host.interrupt()[0], 200)
        finally:
            release.set()
        with host.ready:
            self.assertTrue(host.ready.wait_for(lambda: job['status'] == 'cancelled', timeout=2))
        self.assertEqual([call.args[0]['type'] for call in host._write.call_args_list], ['control_request'])

    def handoff(self):
        a, b = self.send('A'), self.send('B')
        self.lifecycle(a, 'started')
        self.lifecycle(a, 'completed')
        self.assertIsNone(self.host.current)
        self.assertIsNone(self.mon.turn_ledger.get('sid'))
        self.lifecycle(b, 'started')
        self.host._on_stream_event({'event': {'type': 'content_block_delta',
                                    'delta': {'type': 'text_delta', 'text': 'B 输出'}}})
        return a, b

    def assert_running(self, job):
        self.assertIs(self.host.current, job)
        self.assertIs(self.host.stream_job, job)
        self.assertEqual(self.host.stream_text, 'B 输出')
        self.assertEqual(self.mon.turn_ledger.get('sid')['prompt'], 'B')
        self.assertEqual(self.host.queued_count(), 0)
        self.assertIsNone(job['result'])
        self.assertEqual(job['status'], 'running')

    def test_late_result_and_timer_leave_new_turn_alone(self):
        a, b = self.handoff()
        self.host._on_result({'user_message_uuid': a['command_uuid'], 'result': 'A 回复'})
        self.assertEqual(a['result'], 'A 回复')
        self.assertEqual(a['status'], 'done')
        self.timers[0]()
        self.assert_running(b)
        self.assertEqual(self.host.turns, 1)
        self.assertEqual([d['job'] for k, d in self.events if k == 'hosted_turn_done'], [a['id']])

    def test_old_host_terminal_does_not_remove_replacement_turn(self):
        job = self.send('原进程')
        self.lifecycle(job, 'started')
        replacement = self.mon.turn_ledger.begin('sid', {
            'cwd': str(self.root), 'prompt': '接替进程', 'started_at': 123,
            'approval': 'ask', 'hosted_id': 'replacement'})
        self.lifecycle(job, 'completed')
        self.assertEqual(self.mon.turn_ledger.get('sid'), replacement)

    def test_timer_first_and_unknown_uuid_never_settle_current(self):
        a, b = self.handoff()
        self.timers[0]()
        for old in ({'user_message_uuid': a['command_uuid']}, {'user_message_uuid': '未知'},
                    {'user_message_uuids': ['未知']}, {'user_message_uuids': []}):
            self.host._on_result(dict(old, result='旧回复'))
        self.host._on_turn_preempted({'preempted_message_uuids': [a['command_uuid']]})
        self.assertFalse(b.get('_preempted'))
        self.assertEqual(len(self.timers), 1)
        self.assert_running(b)

    def test_interrupt_after_handoff_leaves_completed_job_alone(self):
        a, b = self.handoff()
        self.assertEqual(self.host.interrupt()[0], 200)
        self.assertIs(self.host.interrupt_target, b)
        self.host._on_result({'result': '无 UUID 的旧版回复'})
        self.assertEqual((a['status'], a['result']), ('done', '无 UUID 的旧版回复'))
        self.lifecycle(b, 'cancelled')
        self.assertEqual(b['status'], 'cancelled')
        self.assertEqual(self.host.turns, 2)

    def test_legacy_absorbed_uuid_finishes_only_its_own_turn(self):
        a, follow, b = self.send('A'), self.send('追发'), self.send('B')
        for job in (a, follow):
            self.lifecycle(job, 'started')
        for job in (a, follow):
            self.lifecycle(job, 'completed')
        self.lifecycle(b, 'running')
        self.host._on_result({'user_message_uuid': follow['command_uuid'], 'result': '合并回复'})
        for timer in self.timers:
            timer()
        self.assertEqual((a['result'], follow['result']), ('合并回复', '合并回复'))
        self.assertEqual(self.host.turns, 1)
        self.assertIs(self.host.current, b)
        self.assertIsNone(b['result'])

    def test_successful_fast_on_invalidates_previous_model_report(self):
        h = self.host
        h.applied_model = h.init_model = 'before-fast'
        h.applied_effort, h.applied_effort_known = 'high', True
        with patch.object(h, '_start_settings_refresh_thread') as query:
            for outcome in ('refused', 'completed'):
                _, result = h.set_fast(True)
                h._finish_job(self.mon.jobs[result['job_id']], outcome)
                if outcome == 'refused':
                    self.assertEqual(h.applied_model, 'before-fast')
                    query.assert_not_called()
            self.assertIsNone(h.applied_model)
            self.assertIsNone(h.init_model)
            self.assertEqual(h.applied_effort, 'high')
            query.assert_called_once()

    def test_fast_rollback_is_order_independent(self):
        h = self.host
        for on in (True, False, True):
            self.assertEqual(h.set_fast(on)[0], 202)
        self.assertEqual(h.interrupt()[0], 200)
        self.assertIsNone(h.fast_mode)
        _, first = h.set_fast(True)
        _, second = h.set_fast(False)
        h._finish_job(self.mon.jobs[second['job_id']], 'completed')
        h._finish_job(self.mon.jobs[first['job_id']], 'completed')
        self.assertIs(h.fast_mode, False)
        _, first = h.set_fast(False)
        _, second = h.set_fast(True)
        self.assertEqual(h.cancel_queued(self.mon.jobs[first['job_id']])[0], 200)
        self.assertIs(h.fast_mode, True)
        self.assertEqual(h.cancel_queued(self.mon.jobs[second['job_id']])[0], 200)
        self.assertIs(h.fast_mode, False)

    def test_fast_settled_before_enqueue_returns(self):
        def finish(sid):
            if self.host.pending:
                self.host._finish_job(self.host.pending[0][1], 'refused')
        with patch.object(self.mon, 'queue_changed', finish):
            self.assertEqual(self.host.set_fast(True)[0], 202)
        self.assertIsNone(self.host.fast_mode)

    def test_surrogate_rejected_before_job_creation(self):
        self.mon.hosted_by_sid['sid'] = self.host
        with patch.object(hosted.subprocess, 'Popen') as spawn:
            self.assertEqual(self.mon.send_message('sid', '\ud800')[0], 400)
            self.assertEqual(self.mon.new_session(str(self.root), '\udfff')[0], 400)
            self.assertEqual(self.mon.host_session(str(self.root), None, '\ud800')[0], 400)
            spawn.assert_not_called()
        self.assertEqual(self.mon.jobs, {})

    def test_unexpected_sender_exit_rejects_followups(self):
        first, second = self.send('第一条'), self.send('第二条')
        self.host._write = Mock(side_effect=ValueError('编码失败'))
        self.host._send_loop()
        self.assertFalse(self.host.alive())
        self.assertEqual(self.host.send('不再接单')[0], 409)
        self.assertEqual((first['status'], second['status']), ('failed', 'failed'))

    def test_log_falls_back_on_gbk_and_closed_stdout(self):
        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding='gbk') as stream:
            with patch.object(util.sys, 'stdout', stream):
                util.safe_log('项目\U00020000')
                self.assertEqual(raw.getvalue().decode('gbk').strip(), '项目\\U00020000')
                stream.close()
                util.safe_log('已关闭')
