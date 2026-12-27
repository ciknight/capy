import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from capy.core import Monitor
from capy.hosted import Hosted
from capy.session import Session
from capy.util import now_ts
from capy.cc_switch import SwitchError, _write_json
from capy import cc_launch, config, hosted


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config_patch = patch.object(config, "CLAUDE_DIR", self.root / "config")
        self.config_patch.start()
        self.mon = Monitor(600)
        self.sess = Session("existing", self.root / "existing.jsonl")
        self.sess.cwd = str(self.root)
        self.sess.state = "idle"
        self.mon.sessions[str(self.sess.path)] = self.sess
        self.hosts = []

    def tearDown(self):
        try:
            self.mon.begin_shutdown()
            for host in self.hosts:
                host.stop(kill=True)
                if host.proc:
                    host.proc.wait(timeout=5)
                    self.assertTrue(host.wait_closed(time.monotonic() + 5))
            self.assertTrue(self.mon.drain_oneshots(time.monotonic() + 5))
        finally:
            self.config_patch.stop()
            self.tmp.cleanup()

    def wait_done(self, job_id):
        for _ in range(300):
            job = self.mon.job_snapshot(job_id)
            if job["status"] in ("done", "failed"):
                return job
            time.sleep(0.01)
        self.fail("任务未在测试期限内结束")

    def wait_until(self, cond, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def _use_temp_cc_switch(self):
        cc = self.mon.cc_switch
        cc.init('dummy-token', 'https://one.invalid')
        for name in ('alpha', 'beta'):
            cc.profile_save(name, dict(version=2, connection='default', model=name, effort='high'), create=True)
        self.mon.choices.set('session', 'existing', {'mode': 'profile', 'profile': 'alpha'}, revision=None)
        return cc

    def start_host(self, model="opus", text="first", **kwargs):
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))
        def popen(cmd, **kwargs):
            return original([sys.executable, fake] + cmd[1:], **kwargs)
        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, response = self.mon.host_session(str(self.root), None, text, model=model, **kwargs)
        self.assertEqual(code, 202)
        host = self.mon.hosted[response["hosted_id"]]
        self.hosts.append(host)
        return host, response["job_id"]

    def test_naked_new_session_binds_default(self):
        from capy.session_preferences import UNSET
        s = self.mon._selection(str(self.root), None, UNSET, UNSET)
        self.assertEqual(s.binding['mode'], 'native')
        self.mon._finish_new_binding('future', s.binding)
        self.assertTrue(self.mon.choices.snapshot()['sessions']['future']['confirmed'])

    def legacy_default(self):
        _write_json(self.mon.choices.path, {'version': 2, 'projects': {}, 'sessions': {},
                    'global': dict(mode='profile', profile='missing', model=None, bound_profile=None)})
        self.mon = Monitor(600)
        self.mon.sessions[str(self.sess.path)] = self.sess
        return self.mon.choices.snapshot()

    def test_same_sid_init_preserves_unchanged_legacy_inherit(self):
        sid = 'existing'
        _write_json(self.mon.choices.path, {'version': 2, 'projects': {}, 'global': None,
                    'sessions': {sid: dict(mode='inherit', profile=None, model='custom', bound_profile=None)}})
        before = self.mon.choices.snapshot()
        from capy.session_preferences import UNSET
        host = Hosted(self.mon, str(self.root), sid)
        host.binding = self.mon._selection(str(self.root), sid, UNSET, UNSET).binding
        host._on_init(sid)
        self.assertFalse(host.needs_rehost)
        self.assertEqual(host.binding['model'], 'custom')
        self.assertEqual(self.mon.choices.snapshot(), before)

    def test_confirmation_before_side_effects(self):
        before = self.legacy_default()
        sid = 'existing'
        self.mon.turn_ledger.begin(sid, dict(cwd=str(self.root), started_at=now_ts() - 60,
                                             prompt='old', approval='full', hosted_id='old'))
        rec = self.mon.turn_ledger.get(sid)
        with patch.object(self.mon, '_start_oneshot_locked') as start, patch.object(Hosted, 'start') as host:
            self.assertEqual(self.mon.send_message(sid, 'hi')[0], 409)
            self.assertEqual(self.mon.host_session(None, sid, 'hi', choice=dict(mode='native'))[0], 409)
            self.assertEqual(self.mon.resume_interrupted(sid)[0], 409)
            self.assertEqual(self.mon.set_choice('session', sid, dict(mode='native', model='custom'),
                                                 before['revision'])[0], 409)
            start.assert_not_called()
            host.assert_not_called()
        self.assertEqual(self.mon.turn_ledger.get(sid), rec)
        self.assertNotIn(sid, self.mon.resume_attempts)
        self.assertEqual(self.mon.choices.snapshot(), before)
        self.assertFalse(self.mon.jobs)

    def test_confirmation_checks_candidate_and_survives_restart(self):
        before = self.legacy_default()
        sid, root = 'existing', str(self.root)
        choice = dict(mode='native', model='custom')
        plan = self.mon._launch(root, dict(choice, profile=None))
        token = self.mon.launch_revision(root, sid, before['revision'], plan)
        for version in (None, 'stale'):
            self.assertEqual(self.mon.set_choice('session', sid, choice, before['revision'],
                                                 launch_revision=version, confirm=True)[0], 409)
        self.assertEqual(self.mon.set_choice('session', sid, choice, before['revision'],
                                             launch_revision=token, confirm=True)[0], 200)
        other = Monitor(600)
        self.assertIsNone(other.choice_change(other.choices.snapshot(), root, sid))

    def test_external_session_cutoff_needs_unambiguous_complete_transcript(self):
        from datetime import datetime, timezone
        before = self.legacy_default()
        root = str(self.root)
        stamp = datetime.fromtimestamp(now_ts() + 1, timezone.utc).isoformat()
        for sid, first, owner, trusted in [('existing', stamp, 'existing', True),
                                            ('broken', 'bad', 'broken', False),
                                            ('other', stamp, 'different', False)]:
            path = self.root / (sid + '.jsonl')
            rows = [dict(type='user', sessionId=owner, timestamp=first, cwd=root),
                    dict(type='user', sessionId=sid, timestamp=stamp, cwd=root)]
            path.write_text(''.join(json.dumps(row) + chr(10) for row in rows), encoding='utf-8')
            self.mon.sessions.pop(str(path), None)
            self.mon._scan_path(path, sid, None, False)
            sess = self.mon.sessions[str(path)]
            self.assertGreater(sess.first_ts, self.mon.choice_cutoff)
            self.assertEqual(self.mon.choice_change(before, root, sid) is None, trusted)
            restored = Session(sid, path)
            restored.restore_cache(sess.cache_state())
            self.mon.sessions[str(path)] = restored
            self.assertEqual(self.mon.choice_change(before, root, sid) is None, trusted)
        sess = self.mon.by_sid('existing')
        sess.backfilling = True
        self.assertIsNotNone(self.mon.choice_change(before, root, 'existing'))
        sess.backfilling = False
        self.mon.sessions['duplicate'] = Session('existing', self.root / 'dup.jsonl')
        self.assertIsNotNone(self.mon.choice_change(before, root, 'existing'))
        self.mon.sessions.pop('duplicate')
        sess.restore_cache({'first_ts': sess.first_ts})
        self.assertIsNotNone(self.mon.choice_change(before, root, 'existing'))

    def test_stale_launch_destination_and_regrouping(self):
        from capy import config_api
        cc = self._use_temp_cc_switch()
        cwd = str(self.root)
        cc.connection_save('other', 'https://second.invalid', 'not-real')
        state = config_api.get(self.mon, 'state', {'cwd': cwd})
        self.assertIn('launch_options', state)
        token = state['launch_options']['profile:alpha']['launch_revision']
        self.assertTrue(token)
        self.assertNotIn('not-real', json.dumps(state))
        before = self.mon.choices.snapshot()
        profile = cc.profile_edit('alpha')
        profile['content']['connection'] = 'other'
        cc.profile_save(**profile)
        with patch.object(self.mon, '_start_oneshot_locked') as start, patch.object(Hosted, 'start') as host:
            for submit in (self.mon.new_session, lambda c, t, **kw: self.mon.host_session(c, None, t, **kw)):
                code, _ = submit(cwd, 'hi', choice={'mode': 'profile', 'profile': 'alpha'},
                                 revision=state['revision'], launch_revision=token)
                self.assertEqual(code, 409)
            child = self.root / 'child'
            child.mkdir()
            self.sess.cwd = str(child)
            detail = config_api.Projection(self.mon).session('existing', str(child), detail=True, cwd=str(child))
            parent = Session('parent', self.root / 'p.jsonl')
            parent.cwd = cwd
            self.mon.sessions[str(parent.path)] = parent
            code, _ = self.mon.send_message('existing', 'hi', model='custom', revision=detail['revision'],
                                            launch_revision=detail['launch_revision'])
            self.assertEqual(code, 409)
            self.assertEqual(self.mon.choices.snapshot(), before)
            start.assert_not_called()
            host.assert_not_called()

    def test_rejected_requests_do_not_commit_preferences(self):
        self._use_temp_cc_switch()
        before = self.mon.choices.snapshot()
        with patch.object(Hosted, 'start') as start:
            self.assertEqual(self.mon.host_session(None, 'existing', 'hi', revision='old', effort='low')[0], 409)
            self.assertIsNone(self.mon.efforts.get('existing'))
            self.mon.claude_args = ['--settings={"env":{"ANTHROPIC_BASE_URL":"https://other.invalid"}}']
            code, _ = self.mon.host_session(None, 'existing', 'hi', choice={'mode': 'profile', 'profile': 'beta'})
            self.assertEqual(code, 409)
            self.assertEqual(self.mon.choices.snapshot(), before)
            self.mon.claude_args = []
            self.sess.state = 'working'
            self.assertEqual(self.mon.send_message('existing', 'hi', model='changed')[0], 409)
            self.assertEqual(self.mon.choices.snapshot(), before)
            self.mon.busy.add('existing')
            with patch.object(config, 'REMOTE_QUEUE_LIMIT', 0):
                self.assertEqual(self.mon.send_message('existing', 'hi', model='changed')[0], 429)
            self.assertEqual(self.mon.choices.snapshot(), before)
            start.assert_not_called()

    def test_confirmed_launch_accepts_unrelated_change_and_rejects_other_candidate(self):
        from capy import config_api
        cc = self._use_temp_cc_switch()
        cwd = str(self.root)
        state = config_api.get(self.mon, 'state', {'cwd': cwd})
        candidate = state['launch_options']['profile:beta']
        versions = dict(launch_revision=candidate['launch_revision'], revision=state['revision'])
        cc.connection_save('other', 'https://second.invalid', 'not-real')
        with patch.object(self.mon, '_run_oneshot', return_value=subprocess.CompletedProcess(
                [], 0, '{"session_id":"created","result":"ok"}', '')) as run:
            self.assertEqual(self.mon.new_session(cwd, 'no', **versions)[0], 409)
            code, result = self.mon.new_session(cwd, 'ok', choice=dict(mode='profile', profile='beta'),
                                                model='custom', **versions)
            self.assertEqual(code, 202, result)
            self.assertEqual(self.wait_done(result['job_id'])['status'], 'done')
            self.assertEqual(run.call_count, 1)
            self.assertIn('--model=custom', run.call_args.args[0])
        detail = config_api.Projection(self.mon).session('existing', cwd, detail=True, cwd=cwd)
        versions = {k: detail[k] for k in ('revision', 'launch_revision')}
        code, job, _, host = self._start_host_with_capture(resume_id='existing', **versions)
        self.assertEqual(code, 202, job)
        self.assertEqual(self.wait_done(job['job_id'])['status'], 'done')
        detail = config_api.Projection(self.mon).session(host.session_id, cwd, detail=True, cwd=cwd)
        versions = {k: detail[k] for k in ('revision', 'launch_revision')}
        code, job = self.mon.send_message(host.session_id, 'follow', expected_hosted_id=host.hid, **versions)
        self.assertEqual(code, 202, job)
        self.assertEqual(self.wait_done(job['job_id'])['status'], 'done')

    def test_hosted_launch_token_uses_process_cwd_after_transcript_moves(self):
        from capy import http_api
        host = Hosted(self.mon, str(self.root), 'existing')
        host.status, host.proc = 'running', object()
        self.mon.hosted_by_sid['existing'] = host
        tree = self.root / '.claude' / 'worktrees' / 'branch'
        tree.mkdir(parents=True)
        self.sess.cwd = str(tree)
        detail = {'id': 'existing'}
        http_api._project_session_detail(self.mon, 'existing', detail, self.sess.cwd, self.mon.project_roots())
        code, result = self.mon.send_message('existing', '追发', revision=detail['revision'],
                                             launch_revision=detail['launch_revision'])
        self.assertEqual(code, 202, result)

    def test_failed_oneshot_worker_start_preserves_choice(self):
        before = self.mon.choices.snapshot()
        with patch.object(self.mon, '_start_oneshot_locked', return_value=False):
            code, _ = self.mon.send_message('existing', 'hi', model='new')
        self.assertEqual(code, 503)
        self.assertEqual(self.mon.choices.snapshot(), before)
        self.assertFalse(self.mon.starting_sids or self.mon.busy)

    def test_new_options_ignore_project_model_and_worktree_root(self):
        from capy import config_api
        self._use_temp_cc_switch()
        from capy.session_preferences import default_project_key
        _write_json(self.mon.choices.path, dict(version=2, projects={default_project_key(str(self.root)): dict(
            mode='profile', profile='alpha', model='project-A', bound_profile='alpha')}, sessions={}, **{'global': None}))
        tree = self.root / '.claude' / 'worktrees' / 'branch'
        tree.mkdir(parents=True)
        self.sess.cwd = str(tree)
        state = config_api.get(self.mon, 'state', {'cwd': str(self.root)})
        self.assertEqual(state['launch_options']['profile:alpha']['default_model'], 'alpha')
        self.assertTrue(state['launch_options']['native']['launch_revision'])
        with self.assertRaises(SwitchError):
            config_api.post(self.mon, 'environment', {'cwd': str(self.root), 'operation': dict(
                scope='local', action='language', value='Japanese')})

    def test_launch_diagnostics_and_batch_path_cost(self):
        from capy import config_api
        self.mon.claude_args = ['--model=one', '--model=two']
        view = config_api.Projection(self.mon)
        with patch('capy.model_choices.default_project_key', side_effect=AssertionError('不应解析项目路径')):
            for i in range(100):
                info = view.session(str(i), str(self.root))
        self.assertIn('启动配置参数不能重复', info['resolved']['issues'])

    def test_known_cwd_no_disk_under_monitor_lock(self):
        resolve = Path.resolve
        def checked(path, *args, **kwargs):
            self.assertFalse(self.mon.lock.locked())
            return resolve(path, *args, **kwargs)
        with patch.object(Path, 'resolve', checked):
            self.assertTrue(self.mon.known_project_cwd(str(self.root)))

    def test_clear_uses_latest_binding(self):
        h = Hosted(self.mon, str(self.root), 'existing')
        h.status, h.proc = 'running', object()
        self.mon.hosted[h.hid] = self.mon.hosted_by_sid[h.session_id] = h
        h = self.mon.hosted_by_sid['existing']
        self.assertEqual(self.mon.set_choice('session', 'existing', dict(mode='native', model='new'), None)[0], 200)
        h.pending_conversation_reset = True
        h._maybe_switch_after_reset(dict(session_id='after'))
        self.assertEqual(self.mon.resolve_choice(h.cwd, 'after')['model'], 'new')

    def test_fast_rpc_can_finish_init_and_rechecks_host(self):
        h = Hosted(self.mon, str(self.root), 'existing')
        self.mon.hosted_by_sid['existing'] = h
        h.status, h.proc = 'running', object()
        h.binding = dict(mode='native', model=None, profile=None, bound_profile=None)
        def control(*a, **kw):
            worker = threading.Thread(target=h._bind_choice, args=('existing',))
            worker.start()
            self.addCleanup(worker.join, 3)
            worker.join(1)
            self.assertFalse(worker.is_alive(), 'fast 控制仍占用选择锁')
            self.mon.hosted_by_sid.clear()
        with patch.object(h, '_control', side_effect=control):
            self.assertEqual(self.mon.set_fast('existing', True)[0], 409)
        self.assertFalse(h.pending)

    def test_oneshot_model_overrides_service_args(self):
        self.mon.claude_args = ["--model=haiku", "--verbose"]
        completed = subprocess.CompletedProcess([], 0, json.dumps({"result": "ok"}), "")
        with patch.object(self.mon, "_run_oneshot", return_value=completed) as run:
            code, response = self.mon.send_message("existing", "hello", model="vendor-model-7")
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
        self.assertEqual(job["requested_model"], "vendor-model-7")
        cmd = run.call_args.args[0]
        self.assertIn("--resume=existing", cmd)
        self.assertEqual(cmd[-1], "--model=vendor-model-7")
        self.assertNotIn("--model=haiku", cmd)
        self.assertEqual(self.mon.resolve_choice(str(self.root), "existing")["model"], "vendor-model-7")

    def test_oneshot_child_env_strips_parent_session(self):
        completed = subprocess.CompletedProcess([], 0, json.dumps({"result": "ok"}), "")
        with patch.dict(os.environ, {"CLAUDECODE": "1",
                                     "CLAUDE_CODE_SESSION_ID": "parent",
                                     "ANTHROPIC_API_KEY": "k"}), \
                patch.object(self.mon, "_run_oneshot", return_value=completed) as run:
            code, response = self.mon.send_message("existing", "hello")
            self.assertEqual(code, 202)
            self.wait_done(response["job_id"])
        env = run.call_args.kwargs["env"]
        self.assertNotIn("CLAUDECODE", env)
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", env)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "k")
        self.assertEqual(env["PWD"], str(self.root))

    def test_oneshot_error_uses_structured_result_fields(self):
        payload = {"is_error": True, "subtype": "success",
                   "result": "API Error: 529 overloaded",
                   "errors": ["overloaded"], "api_error_status": 529,
                   "terminal_reason": "api_error"}
        completed = subprocess.CompletedProcess([], 0, json.dumps(payload), "")
        with patch.object(self.mon, "_run_oneshot", return_value=completed):
            code, response = self.mon.send_message("existing", "hello")
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("HTTP 529", job["error"])
        self.assertIn("overloaded", job["error"])

    def test_hosted_child_env_strips_parent_session(self):
        captured = {}
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))

        def popen(cmd, **kwargs):
            captured.update(kwargs)
            return original([sys.executable, fake] + cmd[1:], **kwargs)

        with patch.dict(os.environ, {"CLAUDECODE": "1",
                                     "CLAUDE_CODE_SESSION_ID": "parent",
                                     "ANTHROPIC_API_KEY": "k"}), \
                patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, response = self.mon.host_session(str(self.root), None, "hi")
        self.assertEqual(code, 202)
        host = self.mon.hosted[response["hosted_id"]]
        self.hosts.append(host)
        env = captured["env"]
        self.assertNotIn("CLAUDECODE", env)
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", env)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "k")
        self.assertEqual(env["PWD"], str(self.root))
        self.wait_done(response["job_id"])

    def test_oneshot_messages_queue_while_running(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def fake_exec(self, job, cmd, cwd, text, settings_path=None, env=None):
            calls.append(text)
            if text == "first":
                started.set()
                release.wait(5)
            with self.lock:
                job["result"] = text
                job["status"] = "done"
                job["finished_at"] = now_ts()

        with patch.object(Monitor, "_exec", fake_exec):
            code, first = self.mon.send_message("existing", "first")
            self.assertEqual(code, 202)
            self.assertTrue(started.wait(2))
            code, second = self.mon.send_message("existing", "second")
            self.assertEqual(code, 202)
            self.assertEqual(second["status"], "queued")
            release.set()
            self.assertEqual(self.wait_done(first["job_id"])["status"], "done")
            self.assertEqual(self.wait_done(second["job_id"])["status"], "done")
        self.assertEqual(calls, ["first", "second"])
        with self.mon.lock:
            self.assertNotIn("existing", self.mon.busy)
            self.assertNotIn("existing", self.mon.remote_queues)

    def test_working_session_requires_force_for_oneshot(self):
        self.sess.state = "working"
        code, _ = self.mon.send_message("existing", "hello")
        self.assertEqual(code, 409)
        completed = subprocess.CompletedProcess([], 0, json.dumps({"result": "ok"}), "")
        with patch.object(self.mon, "_run_oneshot", return_value=completed):
            code, response = self.mon.send_message("existing", "hello", force=True)
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "done")

    def test_hosted_queue_keeps_model_snapshot(self):
        host, first = self.start_host(text="slow")
        _, second = host.send("second", "sonnet")
        _, third = host.send("third", "haiku")
        self.assertEqual(self.wait_done(first)["result"], "opus:slow")
        self.assertEqual(self.wait_done(second["job_id"])["result"], "sonnet:second")
        self.assertEqual(self.wait_done(third["job_id"])["result"], "haiku:third")
        self.assertEqual(host.turns, 3)
        self.assertEqual(self.mon.resolve_choice(str(self.root), "fake-session")["model"], "opus")

    def test_control_error_does_not_send_text_to_previous_model(self):
        host, first = self.start_host()
        self.wait_done(first)
        _, rejected = host.send("must-not-send", "reject")
        self.assertEqual(self.wait_done(rejected["job_id"])["status"], "failed")
        code, rejected = host.send("after", "sonnet")
        self.assertEqual(code, 409)
        self.assertIn("rehost", rejected["error"])
        self.assertEqual(host.turns, 1)

    def test_control_timeout_fails_queue(self):
        host, first = self.start_host()
        self.wait_done(first)
        host.control_timeout = 0.1
        _, stalled = host.send("must-not-send", "timeout")
        _, pending = host.send("queued", "haiku")
        self.assertEqual(self.wait_done(stalled["job_id"])["status"], "failed")
        self.assertEqual(self.wait_done(pending["job_id"])["status"], "failed")
        self.assertEqual(host.turns, 1)
        self.assertFalse(host.alive())

    def test_clear_hosted_override_restores_service_model(self):
        self.mon.claude_args = ["--model=haiku"]
        host, first = self.start_host()
        self.wait_done(first)
        # 首轮显式模型已绑定成会话偏好：清掉它之后“默认”才回落到服务参数
        self.mon.choices.set("session", "fake-session", {"mode": "native"}, revision=None)
        _, response = host.send("default", None)
        self.assertEqual(self.wait_done(response["job_id"])["result"], "haiku:default")

    def test_queue_cancel_is_atomic_and_preserves_fifo_models(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        calls = []
        def run(cmd, **kwargs):
            calls.append((kwargs['input'], cmd[-1]))
            if kwargs['input'] == 'first':
                entered.set()
                self.assertTrue(release.wait(5))
            if kwargs['input'] == 'third':
                finished.set()
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'result': 'ok'}), '')
        with patch.object(self.mon, '_run_oneshot', side_effect=run):
            _, first = self.mon.send_message('existing', 'first', model='opus')
            self.assertTrue(entered.wait(2))
            _, middle = self.mon.send_message('existing', 'middle', model='sonnet')
            _, third = self.mon.send_message('existing', 'third', model='haiku')
            code, snapshot = self.mon.session_jobs('existing')
            self.assertEqual(code, 200)
            self.assertEqual([j['position'] for j in snapshot['queued']], [1, 2])
            self.assertEqual(self.mon.cancel_job('other', middle['job_id'])[0], 404)
            self.assertEqual(self.mon.cancel_job('existing', first['job_id'])[0], 409)
            self.assertEqual(self.mon.cancel_job('existing', middle['job_id'])[0], 200)
            self.assertEqual(self.mon.cancel_job('existing', middle['job_id'])[0], 200)
            self.assertEqual(self.mon.session_jobs('existing')[1]['queued'][0]['position'], 1)
            release.set()
            self.assertTrue(finished.wait(2))
            self.wait_done(third['job_id'])
        self.assertEqual(calls, [('first', '--model=opus'), ('third', '--model=haiku')])

    def test_registered_job_is_visible_but_not_cancellable_and_history_is_bounded(self):
        active = self.mon._new_job('existing', 'unpublished')
        self.assertEqual(self.mon.cancel_job('existing', active['id'])[0], 409)
        item = self.mon.session_jobs('existing')[1]['queued'][0]
        self.assertFalse(item['cancellable'])
        self.assertIsNone(item['position'])
        for i in range(105):
            job = self.mon._new_job('existing', str(i))
            with self.mon.lock:
                self.mon._terminal_job_locked(job, 'done')
                self.mon._terminal_job_locked(job, 'failed')
        self.assertIn(active['id'], self.mon.jobs)
        self.assertEqual(len(self.mon.jobs), 101)
        self.assertEqual(len(self.mon.session_jobs('existing')[1]['recent']), 20)
        copy = self.mon.job_snapshot(active['id'])
        copy['status'] = 'corrupted'
        self.assertEqual(active['status'], 'queued')
        self.assertNotIn('_owner', copy)

    def _host_with_fake_stdin(self, host):
        """启动发送线程但不接真实进程；返回 (sender, written, stop)。"""
        written = []
        def write(obj):
            written.append(obj)

        patchers = [patch.object(host, "_control", return_value={}),
                    patch.object(host, "_write", side_effect=write)]
        for p in patchers:
            p.start()
        sender = threading.Thread(target=host._send_loop, daemon=True)
        sender.start()

        def stop():
            with host.ready:
                host.stopping = True
                host.ready.notify_all()
            sender.join(2)
            for p in patchers:
                p.stop()
        return sender, written, stop

    def test_host_delivers_followup_without_waiting_for_turn_end(self):
        host = Hosted(self.mon, str(self.root), 'existing')
        host.status = 'running'
        events = []
        host._emit_session_event = lambda kind, data, transient=False: events.append((kind, data))
        sender, written, stop = self._host_with_fake_stdin(host)
        try:
            _, first = host.send('first', None)
            _, second = host.send('second', None)
            with host.ready:
                self.assertTrue(host.ready.wait_for(
                    lambda: self.mon.jobs[second['job_id']].get('_written'), timeout=2))
            self.assertEqual(
                sum(1 for w in written if w.get('type') == 'user'), 2,
                '两条消息都应立即写入 stdin，而不是等上一条结束')
            self.assertEqual(self.mon.jobs[second['job_id']]['status'], 'queued')
            cu1 = self.mon.jobs[first['job_id']]['command_uuid']
            cu2 = self.mon.jobs[second['job_id']]['command_uuid']
            host._on_lifecycle({'command_uuid': cu1, 'state': 'started'})
            host._on_lifecycle({'command_uuid': cu2, 'state': 'started'})   # 工具轮之间被吸收
            host._on_result({'result': 'answer', 'session_id': 'fake-session',
                             'user_message_uuids': [cu1, cu2]})
            host._on_lifecycle({'command_uuid': cu1, 'state': 'completed'})
            host._on_lifecycle({'command_uuid': cu2, 'state': 'completed'})
        finally:
            stop()
        self.assertEqual(self.mon.jobs[first['job_id']]['status'], 'done')
        self.assertEqual(self.mon.jobs[second['job_id']]['status'], 'done')
        self.assertEqual([e for e in events if e[0] == 'hosted_turn_done'].__len__(), 1,
                         '同一回合吸收多条消息只应通知一次')
        self.assertEqual(host.turns, 1)

    def test_result_without_uuid_finishes_queued_jobs_in_order(self):
        host = Hosted(self.mon, str(self.root), 'existing')
        host.status = 'running'
        host._emit_session_event = lambda kind, data, transient=False: None
        _, first = host.send('one', None)
        _, second = host.send('two', None)
        first_job = self.mon.jobs[first['job_id']]
        second_job = self.mon.jobs[second['job_id']]
        with host.ready:
            for _, job, _ in host.pending:
                job['_claimed'] = True
                job['_written'] = True
            host.current = first_job
            first_job['status'] = 'running'
        # 极旧 CLI：result 不带 uuid；两轮结果应按提交顺序分别落位
        host._on_result({'result': 'r1'})
        self.assertTrue(first_job['_result_seen'])
        self.assertFalse(second_job.get('_result_seen'))
        host._finish_job(first_job, 'completed', notify=True)
        host._on_result({'result': 'r2'})
        self.assertTrue(second_job['_result_seen'])
        self.assertEqual(second_job['result'], 'r2')

    def test_host_cancel_delivered_queued_job_uses_control_request(self):
        host = Hosted(self.mon, str(self.root), 'existing')
        host.status = 'running'
        sender, written, stop = self._host_with_fake_stdin(host)
        try:
            _, first = host.send('first', None)
            _, second = host.send('second', None)
            with host.ready:
                self.assertTrue(host.ready.wait_for(
                    lambda: self.mon.jobs[second['job_id']].get('_written'), timeout=2))
                self.assertEqual(sum(1 for w in written if w.get('type') == 'user'), 2)
                cu2 = self.mon.jobs[second['job_id']]['command_uuid']
            with patch.object(host, '_control', return_value={'cancelled': False}):
                self.assertEqual(self.mon.cancel_job('existing', second['job_id'])[0], 409)
            with patch.object(host, '_control', return_value={'cancelled': True}) as control:
                code, summary = self.mon.cancel_job('existing', second['job_id'])
            self.assertEqual(code, 200)
            self.assertEqual(summary['status'], 'cancelled')
            control.assert_called_once_with('cancel_async_message', timeout=10, message_uuid=cu2)
            self.assertIs(host.current, self.mon.jobs[first['job_id']])
            events = []
            host._emit_session_event = lambda kind, data, transient=False: events.append((kind, data))
            host._on_lifecycle({'command_uuid': cu2, 'state': 'cancelled'})
            self.assertFalse([e for e in events if e[0] == 'hosted_foreign_turn'],
                             '本地取消的消息不应再被当成外部回合')
        finally:
            stop()

    def test_turn_preempted_is_reported_as_superseded_not_failed(self):
        host = Hosted(self.mon, str(self.root), 'existing')
        host.status = 'running'
        events = []
        host._emit_session_event = lambda kind, data, transient=False: events.append((kind, data))
        _, first = host.send('first', None)
        job = self.mon.jobs[first['job_id']]
        with host.ready:
            host.current = job
            job['status'] = 'running'
        host._on_turn_preempted({'preempted_message_uuids': [job['command_uuid']],
                                 'preempted_by_uuid': 'follow-up'})
        host._on_lifecycle({'command_uuid': job['command_uuid'], 'state': 'cancelled'})
        self.assertEqual(job['status'], 'done')
        self.assertEqual(job['result'], '已被后续消息接管')
        done = [e for e in events if e[0] == 'hosted_turn_done']
        self.assertEqual(done[0][1]['status'], 'done')

    def test_host_cancel_does_not_finish_current_turn_or_clear_stream(self):
        host = Hosted(self.mon, str(self.root), 'existing')
        host.status = 'running'
        _, first = host.send('first', 'opus')
        _, middle = host.send('middle', 'sonnet')
        _, third = host.send('third', 'haiku')
        with host.ready:
            _, current, _ = host.pending.popleft()
            host.current = current
            current['status'] = 'running'
            host.stream_job, host.stream_text = current, 'partial'
        with patch.object(host, '_write') as write:
            self.assertEqual(self.mon.cancel_job('existing', middle['job_id'])[0], 200)
            write.assert_not_called()
        self.assertIs(host.current, current)
        self.assertEqual(host.stream_text, 'partial')
        self.assertEqual(host.turns, 0)
        self.assertEqual([j['id'] for j in self.mon.session_jobs('existing')[1]['queued']], [third['job_id']])
        host._on_init('corrected')
        self.assertEqual(self.mon.session_jobs('corrected')[0], 200)
        self.assertEqual(self.mon.jobs[middle['job_id']]['session'], 'corrected')

    def test_host_claim_wins_during_model_switch_and_cancel_wins_before_claim(self):
        host = Hosted(self.mon, str(self.root), 'existing', selected_model='opus')
        host.status = 'running'
        entered, release, written = threading.Event(), threading.Event(), threading.Event()
        def control(subtype, **kwargs):
            if subtype == 'set_model':
                entered.set()
                self.assertTrue(release.wait(5))
        def write(obj):
            written.set()
            with host.ready:
                host.stopping = True
                host.ready.notify_all()
        _, cancelled = host.send('cancel before claim', 'haiku')
        self.assertEqual(self.mon.cancel_job('existing', cancelled['job_id'])[0], 200)
        _, claimed = host.send('claimed', 'sonnet')
        with patch.object(host, '_control', side_effect=control), patch.object(host, '_write', side_effect=write):
            sender = threading.Thread(target=host._send_loop)
            sender.start()
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.mon.cancel_job('existing', claimed['job_id'])[0], 409)
            snapshot = self.mon.session_jobs('existing')[1]
            self.assertEqual(snapshot['running'][0]['id'], claimed['job_id'])
            release.set()
            self.assertTrue(written.wait(2))
            sender.join(2)
            self.assertFalse(sender.is_alive())
        self.assertEqual(self.mon.jobs[cancelled['job_id']]['status'], 'cancelled')
        host._finish_job(self.mon.jobs[claimed['job_id']], 'completed')

    def test_oneshot_claim_wins_and_cancel_releases_queue_capacity(self):
        first_entered, release_first, second_entered, release_second = (threading.Event() for _ in range(4))
        def run(cmd, **kwargs):
            if kwargs['input'] == 'first':
                first_entered.set()
                self.assertTrue(release_first.wait(5))
            elif kwargs['input'] == 'second':
                second_entered.set()
                self.assertTrue(release_second.wait(5))
            return subprocess.CompletedProcess(cmd, 0, '{"result":"ok"}', '')
        with patch.object(self.mon, '_run_oneshot', side_effect=run), patch.object(config, 'REMOTE_QUEUE_LIMIT', 1):
            self.mon.send_message('existing', 'first')
            self.assertTrue(first_entered.wait(2))
            _, cancelled = self.mon.send_message('existing', 'cancel')
            self.assertEqual(self.mon.send_message('existing', 'overflow')[0], 429)
            self.assertEqual(self.mon.cancel_job('existing', cancelled['job_id'])[0], 200)
            _, second = self.mon.send_message('existing', 'second')
            release_first.set()
            self.assertTrue(second_entered.wait(2))
            self.assertEqual(self.mon.cancel_job('existing', second['job_id'])[0], 409)
            release_second.set()
            self.wait_done(second['job_id'])

    def test_host_stop_keeps_cancelled_and_old_host_owner_history(self):
        from unittest.mock import Mock
        old = Hosted(self.mon, str(self.root), 'existing')
        old.status = 'running'
        old.proc = Mock()
        _, cancelled = old.send('cancel', 'opus')
        self.assertEqual(self.mon.cancel_job('existing', cancelled['job_id'])[0], 200)
        _, queued = old.send('stop', 'haiku')
        old.stop(kill=True)
        self.assertEqual(self.mon.jobs[cancelled['job_id']]['status'], 'cancelled')
        self.assertEqual(self.mon.jobs[queued['job_id']]['status'], 'failed')
        replacement = Hosted(self.mon, str(self.root), 'existing')
        replacement.status = 'running'
        self.mon.hosted_by_sid['existing'] = replacement
        _, response = replacement.send('new owner', 'sonnet')
        self.assertEqual(self.mon.cancel_job('existing', response['job_id'])[0], 200)
        history = self.mon.session_jobs('existing')[1]['recent']
        self.assertEqual({j['id'] for j in history}, {cancelled['job_id'], queued['job_id'], response['job_id']})
        self.assertEqual(len(self.mon.terminal_jobs), 3)

    def test_new_oneshot_result_binds_session_atomically(self):
        completed = subprocess.CompletedProcess([], 0, '{"session_id":"new-id","result":"ok"}', '')
        with patch.object(self.mon, '_run_oneshot', return_value=completed):
            _, response = self.mon.new_session(str(self.root), 'new')
            self.wait_done(response['job_id'])
        snapshot = self.mon.session_jobs('new-id')[1]
        self.assertEqual(snapshot['recent'][0]['id'], response['job_id'])
        self.assertEqual(self.mon.job_snapshot(response['job_id'])['session'], 'new-id')

    def test_oneshot_image_uses_stream_json_without_base64_in_job(self):
        stdout = '\n'.join([
            '{"type":"system","subtype":"init","session_id":"new-id"}',
            '{"type":"assistant","message":{"content":[]}}',
            '{"type":"result","session_id":"new-id","result":"ok"}',
        ])
        completed = subprocess.CompletedProcess([], 0, stdout, '')
        self.mon.claude_args = ['--output-format=json', '--input-format', 'text']
        with patch.object(self.mon, '_run_oneshot', return_value=completed) as run:
            code, response = self.mon.new_session(str(self.root), '看图', images=[{
                'media_type': 'image/png', 'data': 'aW1hZ2U='}])
            self.assertEqual(code, 202)
            job = self.wait_done(response['job_id'])
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index('--input-format') + 1], 'stream-json')
        self.assertEqual(cmd[cmd.index('--output-format') + 1], 'stream-json')
        self.assertIn('--verbose', cmd)
        self.assertEqual(cmd.count('--input-format'), 1)
        self.assertEqual(cmd.count('--output-format'), 1)
        self.assertNotIn('json', cmd)
        payload = json.loads(run.call_args.kwargs['input'])
        self.assertEqual(payload['message']['content'][0], {'type': 'text', 'text': '看图'})
        self.assertEqual(payload['message']['content'][1]['source']['data'], 'aW1hZ2U=')
        self.assertEqual(job['status'], 'done')
        self.assertEqual(job['result'], 'ok')
        self.assertEqual(job['result_session_id'], 'new-id')
        self.assertNotIn('aW1hZ2U=', job['text'])
        self.assertIn('[图片 1 张]', job['text'])

    def test_oneshot_stream_json_requires_result_event(self):
        completed = subprocess.CompletedProcess([], 0, '{"type":"system","subtype":"init"}', '')
        with patch.object(self.mon, '_run_oneshot', return_value=completed):
            _, response = self.mon.new_session(str(self.root), '', images=[{
                'media_type': 'image/png', 'data': 'aW1hZ2U='}])
            job = self.wait_done(response['job_id'])
        self.assertEqual(job['status'], 'failed')
        self.assertIn('result', job['error'])

    def test_hosted_image_message_queues_content_blocks(self):
        from unittest.mock import Mock
        host = Hosted(self.mon, str(self.root), 'existing')
        host.status, host.proc = 'running', Mock()
        self.mon.hosted_by_sid['existing'] = host
        code, _ = self.mon.send_message('existing', '', images=[{
            'media_type': 'image/png', 'data': 'aW1hZ2U='}])
        self.assertEqual(code, 202)
        content = host.pending[0][0]
        self.assertEqual(len(content), 1)
        self.assertEqual(content[0]['type'], 'image')
        self.assertEqual(content[0]['source']['media_type'], 'image/png')
        self.assertNotIn('aW1hZ2U=', host.pending[0][1]['text'])
        host.status = 'exited'

    def test_accepted_response_carries_masked_text_for_echo(self):
        # 回包带服务端打码后的正文：网页在转录落盘前据此回显，本机草稿不参与展示
        token = "ghp_" + "T" * 36
        completed = subprocess.CompletedProcess([], 0, json.dumps({"result": "ok"}), "")
        with patch.object(self.mon, "_run_oneshot", return_value=completed):
            code, response = self.mon.send_message('existing', 'hello ' + token)
            self.assertEqual(code, 202)
            self.assertEqual(response['text'], 'hello <redacted-token>')
            self.wait_done(response['job_id'])
            code, response = self.mon.new_session(str(self.root), '看图 ' + token, images=[{
                'media_type': 'image/png', 'data': 'aW1hZ2U='}])
            self.assertEqual(code, 202)
            self.assertEqual(response['text'], '看图 <redacted-token>')
            self.wait_done(response['job_id'])
        host, _ = self.start_host(text='first')
        code, response = host.send('second ' + token)
        self.assertEqual(code, 202)
        self.assertEqual(response['text'], 'second <redacted-token>')
        self.assertNotIn('aW1hZ2U=', json.dumps(response))
        self.assertNotIn(token, json.dumps(response))

    def test_invalid_image_does_not_create_job(self):
        for image in ({'media_type': 'image/png', 'data': 'not base64!'},
                      {'media_type': [], 'data': 'aW1hZ2U='}):
            with self.subTest(image=image):
                code, response = self.mon.send_message('existing', 'hi', images=[image])
                self.assertEqual(code, 400)
                self.assertEqual(self.mon.jobs, {})

    def test_invalid_model_does_not_create_job(self):
        code, _ = self.mon.send_message("existing", "hi", model=[])
        self.assertEqual(code, 400)
        self.assertEqual(self.mon.jobs, {})

    def start_host_capturing(self, **kwargs):
        captured = []
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))
        def popen(cmd, **popen_kwargs):
            captured.append(cmd)
            return original([sys.executable, fake] + cmd[1:], **popen_kwargs)
        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, response = self.mon.host_session(str(self.root), kwargs.pop("resume_id", None),
                                                   "hi", **kwargs)
        self.assertEqual(code, 202)
        host = self.mon.hosted[response["hosted_id"]]
        self.hosts.append(host)
        return host, response["job_id"], captured

    def test_hosted_tracks_rate_limit_and_conversation_reset(self):
        host = hosted.Hosted(self.mon, str(self.root))
        host._on_rate_limit({"rate_limit_info": {
            "status": "rejected", "resets_at": 4102444800,
            "rate_limit_type": "five_hour", "utilization": 1.0}})
        self.assertEqual(host.last_rate_limit["status"], "rejected")
        self.assertEqual(host.info()["last_rate_limit"]["resets_at"], 4102444800)
        host.last_rate_limit["resets_at"] = 1
        self.assertIsNone(host.info()["last_rate_limit"])
        host._on_conversation_reset({"new_conversation_id": "new-conv"})
        self.assertEqual(host.last_conversation_reset["new_conversation_id"], "new-conv")
        self.assertEqual(host.info()["last_conversation_reset"]["new_conversation_id"],
                         "new-conv")

    def test_conversation_reset_switches_session_and_mappings(self):
        host = hosted.Hosted(self.mon, str(self.root), resume_id="original")
        host.session_id = "old"
        host.resume_id = "original"
        self.mon.hosted_by_sid["old"] = host
        self.mon.hosted_by_sid["original"] = host
        host._on_conversation_reset({"new_conversation_id": "fresh"})
        self.assertEqual(host.pending_conversation_reset["from"], "old")
        self.assertEqual(host.pending_conversation_reset["resume_from"], "original")
        # 同 session id / 子代理帧不能触发迁移
        host._maybe_switch_after_reset({"session_id": "old"})
        host._maybe_switch_after_reset({"session_id": "new",
                                        "parent_tool_use_id": "tool-1"})
        self.assertEqual(host.session_id, "old")
        self.assertIsNotNone(host.pending_conversation_reset)
        host._maybe_switch_after_reset({"type": "result", "session_id": "new"})
        self.assertEqual(host.session_id, "new")
        self.assertEqual(host.resume_id, "new")
        self.assertIs(self.mon.hosted_by_sid.get("new"), host)
        self.assertIsNone(self.mon.hosted_by_sid.get("old"))
        self.assertIsNone(self.mon.hosted_by_sid.get("original"))
        self.assertIsNone(host.pending_conversation_reset)
        self.assertEqual(host.last_conversation_reset["session_id"], "new")

    def test_terminate_process_closes_and_kills(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            hosted._terminate_process(proc, grace=0.2)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_hosted_effort_spawn_argument(self):
        host, job_id, captured = self.start_host_capturing(resume_id="existing", effort="high")
        self.assertIn("--resume=existing", captured[0])
        self.assertIn("--effort=high", captured[0])
        self.assertEqual(self.mon.efforts.get("existing"), "high")
        self.assertEqual(host.effort, "high")
        self.wait_done(job_id)

    def test_hosted_effort_default_uses_service_args(self):
        _, job_id, captured = self.start_host_capturing(resume_id="existing")
        self.assertFalse(any(a.startswith("--effort") for a in captured[0]))
        self.wait_done(job_id)

    def test_hosted_effort_invalid_rejected(self):
        code, response = self.mon.host_session(str(self.root), "existing", "hi",
                                               effort="ultra")
        self.assertEqual(code, 400)
        self.assertIn("effort", response["error"])
        self.assertIsNone(self.mon.efforts.get("existing"))

    def test_hosted_effort_binds_new_session(self):
        _, job_id, _ = self.start_host_capturing(effort="low")
        self.wait_done(job_id)
        # fake_claude 的 init 携带 fake-session；首轮选择应绑定到该 sid
        self.assertEqual(self.mon.efforts.get("fake-session"), "low")

    def test_set_effort_switches_live_host_and_persists(self):
        host, _, _ = self.start_host_capturing(resume_id="existing")
        code, resp = self.mon.set_effort("existing", "high")
        self.assertEqual(code, 200)
        self.assertEqual(resp, {"effort": "high"})
        self.assertEqual(host.process_effort, "high")
        self.assertEqual(self.mon.efforts.get("existing"), "high")
        # default 清除偏好并回落模型默认
        code, resp = self.mon.set_effort("existing", "default")
        self.assertEqual(code, 200)
        self.assertEqual(resp, {"effort": "default"})
        self.assertIsNone(host.process_effort)
        self.assertIsNone(self.mon.efforts.get("existing"))

    def test_set_effort_invalid_value(self):
        code, resp = self.mon.set_effort("existing", "ultra")
        self.assertEqual(code, 400)
        self.assertIn("effort", resp["error"])

    def test_set_effort_without_host_only_persists(self):
        code, resp = self.mon.set_effort("existing", "medium")
        self.assertEqual(code, 200)
        self.assertEqual(self.mon.efforts.get("existing"), "medium")

    def test_set_effort_control_failure_keeps_preference(self):
        host, first, _ = self.start_host_capturing(resume_id="existing")
        # 等待握手和首轮结束，避免用失败替身截获 initialize，或在启动中直接结束子进程。
        self.assertEqual(self.wait_done(first)['status'], 'done')
        with patch.object(host, "_control",
                          side_effect=RuntimeError("控制请求失败: apply_flag_settings")):
            code, resp = self.mon.set_effort("existing", "low")
        self.assertEqual(code, 200)
        self.assertTrue(resp["warning"])
        self.assertEqual(self.mon.efforts.get("existing"), "low")

    def test_hosted_captures_applied_settings_and_init_model(self):
        host, job_id, _ = self.start_host_capturing(resume_id="existing")
        self.wait_done(job_id)
        deadline = time.time() + 3
        while (host.applied_model != "fake-default-model"
               or not host.applied_effort_known
               or host.applied_effort != "medium"
               or host.init_model != "fake-default-model") and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(host.applied_model, "fake-default-model")
        self.assertTrue(host.applied_effort_known)
        self.assertEqual(host.applied_effort, "medium")
        self.assertEqual(host.init_model, "fake-default-model")
        code, _ = self.mon.set_effort("existing", "high")
        self.assertEqual(code, 200)
        deadline = time.time() + 3
        while host.applied_effort != "high" and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(host.applied_effort, "high")

    def test_control_without_process_releases_waiter(self):
        host = hosted.Hosted(self.mon, str(self.root))
        with self.assertRaises(RuntimeError):
            host.refresh_applied_settings()
        self.assertFalse(host.control_waiters)

    def test_effort_switch_invalidates_old_confirmation_and_late_response(self):
        host = Hosted(self.mon, str(self.root), 'existing')
        host.status, host.proc = 'running', object()
        host.applied_model = 'model-a'
        host.applied_effort, host.applied_effort_known = 'low', True
        with patch.object(host, '_start_settings_refresh_thread'):
            def control(subtype, **kwargs):
                if subtype == 'get_settings':
                    host.set_effort('high')
                    return {'applied': {'effort': 'low', 'model': 'old'}}
                return {}
            with patch.object(host, '_control', side_effect=control):
                host.refresh_applied_settings()
            self.assertFalse(host.applied_effort_known)
            self.assertIsNone(host.applied_effort)
            self.assertEqual(host.applied_model, 'model-a')
            for applied in ({}, {'effort': 'invalid'}):
                with patch.object(host, '_control', return_value={'applied': applied}):
                    host.refresh_applied_settings()
                self.assertFalse(host.applied_effort_known)
            with patch.object(host, '_control', return_value={'applied': {'effort': None}}):
                host.refresh_applied_settings()
            self.assertTrue(host.applied_effort_known)
            self.assertIsNone(host.applied_effort)

    def test_refresh_applied_settings_keeps_only_applied_and_rejects_stale(self):
        host = hosted.Hosted(self.mon, str(self.root))
        with patch.object(host, "_control", return_value={
                "applied": {"model": "m1", "effort": "high"},
                "sources": [{"settings": {"token": "secret-value"}}]}):
            host.refresh_applied_settings()
        self.assertEqual(host.applied_model, "m1")
        self.assertEqual(host.applied_effort, "high")
        self.assertTrue(host.applied_effort_known)
        self.assertNotIn("secret-value", repr(vars(host)))
        host._settings_seq = 2
        with patch.object(host, "_control", return_value={
                "applied": {"model": "stale", "effort": "low"}}):
            host.refresh_applied_settings(_seq=1)
        self.assertEqual(host.applied_model, "m1")
        self.assertEqual(host.applied_effort, "high")
        output = io.StringIO()
        with patch("sys.stdout", output), patch.object(host, "_control", return_value={
                "sources": [{"settings": {"token": "secret-value"}}]}):
            host.refresh_applied_settings()
        self.assertNotIn("secret-value", output.getvalue())
        self.assertEqual(host.applied_model, "m1")
        self.assertEqual(host.applied_effort, "high")
        with patch.object(host, "_control", return_value=["not-a-dict"]):
            host.refresh_applied_settings()
        self.assertEqual(host.applied_model, "m1")
        self.assertEqual(host.applied_effort, "high")

    def test_settings_refresh_failure_is_swallowed(self):
        host = hosted.Hosted(self.mon, str(self.root))
        with patch.object(host, "_control", side_effect=TimeoutError("timeout")):
            host._schedule_settings_refresh()
            time.sleep(0.05)
        self.assertIsNone(host.applied_model)
        self.assertFalse(host.applied_effort_known)

    def test_settings_refresh_is_async_and_old_cli_does_not_delay_first_turn(self):
        host = hosted.Hosted(self.mon, str(self.root))
        entered, release = threading.Event(), threading.Event()
        def slow_control(subtype, timeout=None, **params):
            entered.set()
            release.wait(2)
            return {"applied": {"model": "m2", "effort": "low"}}
        with patch.object(host, "_control", side_effect=slow_control):
            started = time.time()
            host._schedule_settings_refresh()
            self.assertLess(time.time() - started, 0.5)
            self.assertTrue(entered.wait(0.5))
            release.set()
            deadline = time.time() + 2
            while host.applied_model != "m2" and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(host.applied_model, "m2")
            self.assertEqual(host.applied_effort, "low")
        for mode in ("ignore", "error"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"FAKE_GET_SETTINGS": mode}):
                started = time.time()
                host, job_id, _ = self.start_host_capturing(resume_id="existing")
                job = self.wait_done(job_id)
                self.assertEqual(job["status"], "done")
                self.assertLess(time.time() - started, 3)
                self.assertIsNone(host.applied_model)
                host.stop(kill=True)
                if host.proc:
                    host.proc.wait(timeout=5)

    def test_settings_refresh_coalesces_inflight_requests(self):
        host = hosted.Hosted(self.mon, str(self.root))
        entered, release = threading.Event(), threading.Event()
        calls = []
        def control(subtype, timeout=None, **params):
            calls.append(subtype)
            if len(calls) == 1:
                entered.set()
                release.wait(2)
                return {"applied": {"model": "m1", "effort": "low"}}
            return {"applied": {"model": "m2", "effort": "high"}}
        with patch.object(host, "_control", side_effect=control):
            host._schedule_settings_refresh()
            self.assertTrue(entered.wait(0.5))
            host._schedule_settings_refresh()
            host._schedule_settings_refresh()
            time.sleep(0.05)
            self.assertEqual(len(calls), 1)
            release.set()
            deadline = time.time() + 2
            while host.applied_model != "m2" and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(calls), 2)
            self.assertEqual(host.applied_model, "m2")
            self.assertEqual(host.applied_effort, "high")

    def test_hosted_commands_from_init(self):
        host, job_id = self.start_host()
        self.wait_done(job_id)
        deadline = time.time() + 2
        while not host.commands and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(host.commands, ["compact", "fast", "model", "review"])

    def test_set_fast_requires_live_host(self):
        code, resp = self.mon.set_fast("existing", True)
        self.assertEqual(code, 409)
        self.assertIn("托管", resp["error"])

    def test_set_fast_roundtrip_tracks_state(self):
        host, job_id, _ = self.start_host_capturing(resume_id="existing")
        self.wait_done(job_id)
        # 首轮 init 未 opt-in：CLI 上报 off + sdk_opt_in_required
        deadline = time.time() + 2
        while host.fast_mode_reason is None and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(host.fast_mode_state, "off")
        self.assertEqual(host.fast_mode_reason, "sdk_opt_in_required")
        # 开启：先 opt-in 再发 /fast on，fake 的 result 带 fast_mode_state=on
        code, resp = self.mon.set_fast("existing", True)
        self.assertEqual(code, 202)
        self.assertTrue(host.fast_mode)
        job = self.wait_done(resp["job_id"])
        self.assertIn("Fast mode ON", job["result"])
        self.assertEqual(host.fast_mode_state, "on")
        self.assertIsNone(host.fast_mode_reason)
        # 关闭：/fast off 清 opt-in，fake 下一回合 init 回到 sdk_opt_in_required
        code, resp = self.mon.set_fast("existing", False)
        self.assertEqual(code, 202)
        self.assertFalse(host.fast_mode)
        job = self.wait_done(resp["job_id"])
        self.assertIn("Fast mode OFF", job["result"])

    def test_set_fast_control_failure_returns_409(self):
        host, _, _ = self.start_host_capturing(resume_id="existing")
        with patch.object(host, "_control",
                          side_effect=RuntimeError("控制请求失败: apply_flag_settings")):
            code, resp = self.mon.set_fast("existing", True)
        self.assertEqual(code, 409)
        self.assertIn("opt-in", resp["error"])
        self.assertIsNone(host.fast_mode)

    def test_set_fast_interrupted_before_execution_rolls_back(self):
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))
        def popen(cmd, **kw):
            return original([sys.executable, fake] + cmd[1:], **kw)
        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, response = self.mon.host_session(str(self.root), None, "interrupt-me")
        self.assertEqual(code, 202)
        host = self.mon.hosted[response["hosted_id"]]
        self.hosts.append(host)
        # 用控制响应作屏障：先确认首条已写入，再等命令行处理完它的 init / started。
        with host.ready:
            self.assertTrue(host.ready.wait_for(
                lambda: self.mon.jobs[response['job_id']].get('_written'), timeout=2))
        host._control('apply_flag_settings', settings={})
        code, resp = self.mon.set_fast("fake-session", True)
        self.assertEqual(code, 202)
        self.assertTrue(host.fast_mode)
        # 首轮还在执行，此时中断会清掉排队的 /fast on
        code, _ = host.interrupt()
        self.assertEqual(code, 200)
        self.assertIsNone(host.fast_mode, "命令未执行应回滚到切换前的值")

    def test_finish_job_settles_fast_intent_by_outcome(self):
        host = hosted.Hosted(self.mon, str(self.root), 'existing')
        host.status, host.proc = 'running', object()
        refresh = patch.object(host, '_start_settings_refresh_thread')
        refresh.start()
        self.addCleanup(refresh.stop)

        def run(on, result, state='completed', **extra):
            with patch.object(host, '_control', return_value={}):
                code, resp = host.set_fast(on) if on is not None else host.send('hello')
            self.assertEqual(code, 202)
            with host.ready:
                job = self.mon.jobs[resp['job_id']]
                job.update(result=result, **extra)
            host._finish_job(job, state)

        run(True, 'Fast mode ON · model set to Opus')
        self.assertIs(host.fast_mode, True)
        run(False, 'Fast mode unavailable: ...')
        self.assertIs(host.fast_mode, True)
        run(None, 'hello', 'cancelled')
        self.assertIs(host.fast_mode, True)
        run(False, 'Fast mode OFF')
        self.assertIs(host.fast_mode, False)
        run(True, None, _preempted=True)
        self.assertIs(host.fast_mode, False)
        run(True, None, 'cancelled')
        self.assertIs(host.fast_mode, False)

    def test_update_fast_mode_ignores_and_validates(self):
        host = hosted.Hosted(self.mon, str(self.root))
        events = []
        host._emit_session_event = lambda kind, data: events.append(kind)
        # 不带字段的帧（assistant 等）不产生状态
        host._update_fast_mode({"type": "assistant"})
        self.assertIsNone(host.fast_mode_state)
        # 未知 state 归 None，reason 原样保留（开放集合）；每次变化各发一次事件
        host._update_fast_mode({"fast_mode_state": "warp", "fast_mode_disabled_reason": "brand_new"})
        self.assertIsNone(host.fast_mode_state)
        self.assertEqual(host.fast_mode_reason, "brand_new")
        host._update_fast_mode({"fast_mode_state": "off"})
        self.assertEqual(events, ["hosted_fast_mode", "hosted_fast_mode"])
        # 收敛到稳定值后，重复帧不重发事件
        host._update_fast_mode({"fast_mode_state": "off"})
        self.assertEqual(len(events), 2)
        # info() 投影
        info = host.info()
        self.assertEqual(info["fast_mode_state"], "off")
        self.assertIsNone(info["fast_mode_reason"])
        self.assertIsNone(info["fast_mode"])

    def test_hosted_stream_parts_reach_sse(self):
        # 托管进程的 thinking / tool_use 预览通过 transient SSE 进入网页
        sess = Session("fake-session", self.root / "fake.jsonl")
        sess.cwd = str(self.root)
        self.mon.sessions[str(sess.path)] = sess
        self.mon.first_scan_done = True
        q = queue.Queue()
        self.mon.subscribers.append(q)
        host, job_id = self.start_host(text="stream-parts")
        self.wait_done(job_id)
        events, deadline = [], time.time() + 3
        while time.time() < deadline:
            while True:
                try:
                    events.append(q.get_nowait())
                except queue.Empty:
                    break
            if any(e["type"] == "hosted_turn_done" for e in events):
                break
            time.sleep(0.02)
        self.mon.subscribers.remove(q)

        parts = [e["data"] for e in events if e["type"] == "stream_part"]
        thinking_done = [p for p in parts
                         if p["kind"] == "thinking" and p["phase"] == "done"]
        tool_done = [p for p in parts
                     if p["kind"] == "tool" and p["phase"] == "done"]
        self.assertTrue(thinking_done, "缺少 thinking 完成事件")
        self.assertEqual(thinking_done[0]["text"], "想一想")
        self.assertTrue(tool_done, "缺少 tool 完成事件")
        self.assertEqual(tool_done[0]["input"], {"command": "echo hi"})
        self.assertTrue(any(e["type"] == "hosted_turn_done" for e in events))
        self.assertEqual(host.stream_blocks, {}, "回合结束后预览块应清空")

    # ---------- Task 5：一次性与新会话按 profile 启动 ----------

    def test_all_launch_paths(self):
        self._use_temp_cc_switch()
        cwd = str(self.root)
        resolved = self.mon.resolve_choice(cwd, 'existing')
        plan = cc_launch.resolve_launch(self.mon.cc_switch, cwd=cwd, choice=resolved, args=[])
        paths = []

        def run(cmd, **kwargs):
            path = Path(cmd[cmd.index('--settings') + 1])
            paths.append(path)
            self.assertEqual(json.loads(path.read_text(encoding='utf8')), plan.settings)
            self.assertEqual(kwargs['env'], plan.env)
            self.assertIn('--model=alpha', cmd)
            self.assertIn('--effort=high', cmd)
            return subprocess.CompletedProcess([], 0, json.dumps({'session_id': 'new', 'result': 'ok'}), '')

        with patch.object(self.mon, '_run_oneshot', side_effect=run):
            for launch in (self.mon.send_message, self.mon.new_session):
                options = {} if launch == self.mon.send_message else {'choice': dict(mode='profile', profile='alpha')}
                code, response = launch('existing' if launch == self.mon.send_message else cwd, 'hi', **options)
                self.assertEqual(code, 202)
                self.assertEqual(self.wait_done(response['job_id'])['status'], 'done')
        self.assertEqual(len(paths), 2)
        self.assertFalse(any(path.exists() for path in paths))
        self.assertEqual(self.mon.choices.snapshot()['sessions']['new']['profile'], 'alpha')
        self.mon.http_port, self.mon.hook_token = 8000, 'fake-hook'
        code, response, captured, host = self._start_host_with_capture(resume_id='existing')
        self.assertEqual(code, 202)
        self.assertEqual(host.profile, 'alpha')
        self.assertEqual(host.process_effort, 'high')
        self.assertEqual(captured[0]['settings']['env'], plan.settings['env'])
        self.assertEqual(captured[0]['env'], plan.env)
        self.assertIn('PreToolUse', captured[0]['settings']['hooks'])
        self.wait_done(response['job_id'])
        host.stop(kill=True)
        self.assertTrue(host.wait_closed(time.monotonic() + 5))
        self.assertFalse(Path(captured[0]['settings_path']).exists())
        self.mon.turn_ledger.begin('existing', {'cwd': cwd, 'started_at': now_ts() - 60,
                                              'prompt': 'old', 'approval': 'full', 'hosted_id': 'old'})
        code, response, captured, host = self._start_host_with_capture(interrupted=True)
        self.assertEqual(code, 202)
        self.assertEqual(captured[0]['settings']['env'], plan.settings['env'])
        self.assertEqual(captured[0]['env'], plan.env)
        self.assertIn('--model=alpha', captured[0]['cmd'])
        self.assertIn('--effort=high', captured[0]['cmd'])
        self.wait_done(response['job_id'])

    def test_queue_changed_connection(self):
        cc = self._use_temp_cc_switch()
        started, release = threading.Event(), threading.Event()
        calls = []
        def run(cmd, **kwargs):
            calls.append(kwargs['input'])
            if len(calls) == 1:
                started.set()
                release.wait(5)
            return subprocess.CompletedProcess([], 0, '{"result":"ok"}', '')

        def change_connection(url, token):
            revision = next(c['revision'] for c in cc.catalog()['connections'] if c['name'] == 'default')
            cc.connection_save('default', url, token, revision=revision)

        with patch.object(self.mon, '_run_oneshot', side_effect=run):
            try:
                self.mon.send_message('existing', 'first')
                self.assertTrue(started.wait(2))
                queued = []
                for url, token in [('https://two.invalid', 'dummy-token'), ('https://two.invalid', 'other-token')]:
                    queued.append(self.mon.send_message('existing', 'stale')[1]['job_id'])
                    change_connection(url, token)
                queued.append(self.mon.send_message('existing', 'stale')[1]['job_id'])
                self.mon.choices.set('session', 'existing', {'mode': 'native'}, revision=None)
                last = self.mon.send_message('existing', 'valid')[1]['job_id']
                cc.profile_save('unrelated', dict(version=2, connection='default', model='other'), create=True)
            finally:
                release.set()
            for jid in queued:
                job = self.wait_done(jid)
                self.assertEqual(job['status'], 'failed')
                self.assertEqual(job['error'], '配置已变更，请确认后重新发送')
            self.assertEqual(self.wait_done(last)['status'], 'done')
        self.assertEqual(calls, ['first', 'valid'])

    def test_profile_temp_removed_after_failure(self):
        self._use_temp_cc_switch()
        paths = []

        def run(cmd, **kwargs):
            paths.append(Path(cmd[cmd.index('--settings') + 1]))
            raise subprocess.TimeoutExpired(cmd, 1)

        with patch.object(self.mon, '_run_oneshot', side_effect=run):
            code, response = self.mon.send_message('existing', 'hi')
            self.assertEqual(code, 202)
            self.assertEqual(self.wait_done(response['job_id'])['status'], 'failed')
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())
        with patch.object(hosted.subprocess, 'Popen', side_effect=OSError('dummy-token')):
            code, response = self.mon.host_session(str(self.root), None, 'hi', choice=dict(mode='profile', profile='alpha'))
            self.assertEqual(code, 500)
            self.assertNotIn('dummy-token', str(response))
        self.assertFalse(any(paths[0].parent.glob('*.json')))

    def test_missing_profile_rejects_without_spawning(self):
        cc = self._use_temp_cc_switch()
        self.mon.choices.set('session', 'existing', {'mode': 'profile', 'profile': 'alpha'}, revision=None)
        (cc.profile_dir / 'alpha.json').unlink()
        with patch.object(self.mon, '_run_oneshot') as run:
            code, _ = self.mon.send_message('existing', 'hi')
            self.assertNotEqual(code, 202)
            run.assert_not_called()

    def test_new_session_explicit_choice_binds_after_sid(self):
        self._use_temp_cc_switch()
        completed = subprocess.CompletedProcess([], 0, '{"session_id":"new","result":"ok"}', '')
        with patch.object(self.mon, '_run_oneshot', return_value=completed):
            code, response = self.mon.new_session(str(self.root), 'hi', choice={'mode': 'profile', 'profile': 'beta'}, model='extra')
            self.assertEqual(code, 202)
            self.wait_done(response['job_id'])
            self.assertTrue(self.wait_until(lambda: 'new' in self.mon.choices.snapshot()['sessions']))
        choice = self.mon.choices.snapshot()['sessions']['new']
        self.assertEqual((choice['profile'], choice['model'], choice['bound_profile']), ('beta', 'extra', 'beta'))

    def _start_host_with_capture(self, **kwargs):
        captured = []
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))

        def popen(cmd, **popen_kwargs):
            entry = {"cmd": list(cmd), "env": popen_kwargs["env"]}
            if "--settings" in cmd:
                idx = cmd.index("--settings")
                if idx + 1 < len(cmd):
                    path = cmd[idx + 1]
                    entry["settings_path"] = path
                    try:
                        entry["settings"] = json.loads(
                            Path(path).read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        entry["settings"] = None
            captured.append(entry)
            return original([sys.executable, fake] + cmd[1:], **popen_kwargs)

        resume_id = kwargs.pop("resume_id", None)
        text = kwargs.pop("text", "hi")
        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            if kwargs.pop('interrupted', False):
                code, response = self.mon.resume_interrupted('existing')
            else:
                code, response = self.mon.host_session(
                    str(self.root), resume_id, text, **kwargs)
        host = self.mon.hosted.get(response.get("hosted_id")) if code == 202 else None
        if host is not None:
            self.hosts.append(host)
        return code, response, captured, host

    def test_hosted_config_change_requires_rehost(self):
        cc = self._use_temp_cc_switch()
        host, first = self.start_host(choice=dict(mode='profile', profile='alpha'))
        self.wait_done(first)
        saved = cc.profile_edit('alpha')
        cc.profile_save('alpha', dict(saved['content'], model='changed'), revision=saved['revision'])
        code, _ = self.mon.send_message(host.session_id, 'stale')
        self.assertEqual(code, 409)
        self.assertTrue(host.needs_rehost)
        self.assertTrue(host.alive())

    def test_session_model_change_keeps_host_and_uses_new_model_on_send(self):
        from capy import config_api
        self._use_temp_cc_switch()
        host, first = self.start_host(choice=dict(mode='profile', profile='alpha'))
        self.assertEqual(self.wait_done(first)['result'], 'opus:first')
        sid = host.session_id
        for model, expected in [('other', 'other'), (None, 'alpha')]:
            code, saved = config_api.set_model(self.mon, sid, model, self.mon.choices.snapshot()['revision'])
            self.assertEqual(code, 200, saved)
            self.assertFalse(host.needs_rehost)
            code, sent = self.mon.send_message(sid, 'next', expected_hosted_id=host.hid,
                                               revision=saved['revision'])
            self.assertEqual(code, 202, sent)
            self.assertEqual(self.wait_done(sent['job_id'])['result'], expected + ':next')

    def test_hosted_choice_busy_and_idle(self):
        self._use_temp_cc_switch()
        host, first = self.start_host(text='slow', choice=dict(mode='profile', profile='alpha'))
        revision = self.mon.choices.snapshot()['revision']
        self.assertEqual(self.mon.set_choice('session', host.session_id, {'mode': 'native'}, revision)[0], 409)
        self.wait_done(first)
        self.assertEqual(self.mon.set_choice('session', host.session_id, {'mode': 'native'},
                                             self.mon.choices.snapshot()['revision'])[0], 409)
        self.assertFalse(host.needs_rehost)

    def test_unrelated_invalidation_preserves_pinned_host(self):
        cc = self._use_temp_cc_switch()
        h, first, _ = self.start_host_capturing(choice={'mode': 'profile', 'profile': 'beta'})
        self.assertEqual(self.wait_done(first)['status'], 'done')
        self.mon.choices.set('session', 'other', dict(mode='native'), revision=None)
        self.assertEqual(self.mon.mark_affected_hosted(all_hosted=True), 0)
        self.assertFalse(h.needs_rehost)
        cc.connection_save('default', 'https://second.invalid', 'fake-rotated',
                           revision=cc.catalog()['connections'][0]['revision'])
        self.assertEqual(self.mon.mark_affected_hosted({'beta'}), 1)
        self.assertTrue(h.needs_rehost)

    def test_mark_affected_hosted_rules(self):
        a = SimpleNamespace(profile=None, status="running", needs_rehost=False)
        b = SimpleNamespace(profile="glm", status="running", needs_rehost=False)
        c = SimpleNamespace(profile="other", status="running", needs_rehost=False)
        d = SimpleNamespace(profile="glm", status="exited", needs_rehost=False)
        self.mon.hosted.update({"a": a, "b": b, "c": c, "d": d})
        self.assertEqual(self.mon.mark_affected_hosted(), 2)
        self.assertFalse(a.needs_rehost)
        self.assertTrue(b.needs_rehost)
        self.assertTrue(c.needs_rehost)
        self.assertFalse(d.needs_rehost)
        for h in (a, b, c):
            h.needs_rehost = False
        self.assertEqual(self.mon.mark_affected_hosted(all_hosted=True), 3)
        self.assertTrue(a.needs_rehost and b.needs_rehost and c.needs_rehost)
        self.assertFalse(d.needs_rehost)
        for h in (a, b, c):
            h.needs_rehost = False
        self.assertEqual(self.mon.mark_affected_hosted({"glm"}), 1)
        self.assertTrue(b.needs_rehost)
        self.assertFalse(a.needs_rehost or c.needs_rehost)

    def test_hosted_new_session_explicit_choice_binds_after_init(self):
        self._use_temp_cc_switch()
        host, first, _ = self.start_host_capturing(choice={'mode': 'profile', 'profile': 'beta'}, model='extra')
        self.wait_done(first)
        choice = self.mon.choices.snapshot()['sessions'][host.session_id]
        self.assertEqual((choice['profile'], choice['model'], choice['bound_profile']), ('beta', 'extra', 'beta'))
