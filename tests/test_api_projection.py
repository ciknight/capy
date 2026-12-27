import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from capy import config, http_api, storage, util
from capy.core import Monitor
from capy.session import Session
from capy.turn_ledger import TurnLedger


def make_hosted(alive=True, process_model="proc-model", retry=None):
    return SimpleNamespace(
        alive=lambda: alive,
        process_model=process_model,
        last_api_retry=retry,
    )


class ApiProjectionTests(unittest.TestCase):
    def test_merge_hosted_retry_adds_normalized_error(self):
        retry = {"attempt": 2, "max_retries": 10, "error_status": 503,
                 "error": {"message": "upstream busy"}, "ts": 1000}
        mon = SimpleNamespace(hosted_by_sid={"s": make_hosted(retry=retry)})
        detail = {"last_turn_end_at": None, "last_api_error": None}
        with patch.object(util, "now_ts", return_value=1001):
            http_api.merge_hosted_retry(mon, "s", detail)
        err = detail["last_api_error"]
        self.assertEqual(err["ts"], 1000)
        self.assertEqual(err["retry_attempt"], 2)
        self.assertEqual(err["kind"], "server")
        self.assertIn("upstream busy", err["text"])

    def test_newer_transcript_error_wins(self):
        retry = {"attempt": 1, "error_status": 503,
                 "error": {"message": "busy"}, "ts": 1000}
        mon = SimpleNamespace(hosted_by_sid={"s": make_hosted(retry=retry)})
        detail = {"last_turn_end_at": None,
                  "last_api_error": {"ts": 1002, "text": "transcript"}}
        with patch.object(util, "now_ts", return_value=1003):
            http_api.merge_hosted_retry(mon, "s", detail)
        self.assertEqual(detail["last_api_error"]["text"], "transcript")
        self.assertEqual(detail["last_api_error"]["ts"], 1002)

    def test_retry_after_turn_end_is_not_shown(self):
        retry = {"attempt": 1, "error_status": 503,
                 "error": {"message": "busy"}, "ts": 1000}
        mon = SimpleNamespace(hosted_by_sid={"s": make_hosted(retry=retry)})
        detail = {"last_turn_end_at": 1001, "last_api_error": None}
        with patch.object(util, "now_ts", return_value=1002):
            http_api.merge_hosted_retry(mon, "s", detail)
        self.assertIsNone(detail["last_api_error"])

    def test_stale_retry_and_exited_process_are_ignored(self):
        retry = {"attempt": 1, "error_status": 503,
                 "error": {"message": "busy"}, "ts": 1000}
        mon = SimpleNamespace(hosted_by_sid={"s": make_hosted(retry=retry)})
        detail = {"last_turn_end_at": None, "last_api_error": None}
        with patch.object(util, "now_ts", return_value=1400):
            http_api.merge_hosted_retry(mon, "s", detail)
        self.assertIsNone(detail["last_api_error"])

        mon.hosted_by_sid = {"s": make_hosted(alive=False, retry=retry)}
        with patch.object(util, "now_ts", return_value=1001):
            http_api.merge_hosted_retry(mon, "s", detail)
        self.assertIsNone(detail["last_api_error"])


class HandlerProjectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config_dir = root / ".claude"
        patcher = patch.object(config, "CLAUDE_DIR", config_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mon = Monitor(600)
        self.switch = self.mon.cc_switch
        self.mon.claude_args = ["--model", "cli-model", "--effort", "low"]
        self.sessions = {}
        self.switch.init("fake-token", "https://example.invalid")
        self.switch.profile_save("shared", {"version": 2, "connection": "default",
                                            "model": "profile-model", "effort": "high"}, create=True)
        self.switch.profile_save('missing', dict(version=2, connection='default', model='gone'), create=True)
        for sid, name in (("a", "shared"), ("b", "shared"), ("c", "missing"), ("d", "missing")):
            self.mon.choices.set("session", sid, {"mode": "profile", "profile": name}, revision=None)
            path = config_dir / "projects" / "p" / f"{sid}.jsonl"
            sess = Session(sid, path)
            sess.cwd = str(root)
            sess.model = "recent-model"
            self.mon.sessions[str(path)] = self.sessions[sid] = sess
        (self.switch.profile_dir / 'missing.json').unlink()
        handler = http_api.make_handler(self.mon, 3)
        self.snapshot = object.__new__(handler)._snapshot
        self.server = HTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, content_type="application/json"):
        conn = HTTPConnection(*self.server.server_address, timeout=3)
        try:
            body = "{}" if method == "POST" else None
            conn.request(method, path, body, {"Content-Type": content_type})
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def get(self, path):
        status, body = self.request("GET", path)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_session_lists_share_present_and_missing_profile_lookups(self):
        for source in (lambda: self.get("/sessions"), lambda: self.get("/sessions?full=1"),
                       lambda: self.snapshot(None)["data"]["sessions"]):
            with patch.object(self.switch, "catalog", wraps=self.switch.catalog) as catalog,                     patch.object(self.mon.choices, "snapshot", wraps=self.mon.choices.snapshot) as snapshot:
                items = {item["id"]: item for item in source()}
            self.assertEqual(set(items), {"a", "b", "c", "d"})
            self.assertEqual(items["a"]["active_model"], "profile-model")
            self.assertIsNone(items["c"]["active_model"])
            self.assertFalse(items["b"]["effective_profile_missing"])
            self.assertTrue(items["d"]["effective_profile_missing"])
            self.assertIsNone(items["a"]["selected_model"])
            catalog.assert_called_once()
            snapshot.assert_called_once()

    def test_session_detail_reuses_profile_for_active_and_default_fields(self):
        for sid, profile, model, effort in (("a", "shared", "profile-model", "high"), ("c", "missing", None, None)):
            for source in (lambda: self.get(f"/sessions/{sid}"), lambda: self.snapshot(sid)["data"]["session"]):
                with patch.object(self.switch, "catalog", wraps=self.switch.catalog) as catalog:
                    detail = source()
                self.assertEqual(detail["default_model"], model)
                self.assertEqual(detail["default_effort"], effort)
                self.assertEqual(detail["default_effort_known"], sid == "a")
                self.assertEqual(detail["effective_profile_missing"], sid == "c")
                self.assertEqual(detail["resolved"]["profile"], profile)
                self.assertEqual(detail["choice"]["mode"], "profile")
                self.assertIsNone(detail["running_profile"])
                self.assertFalse(detail["needs_rehost"])
                catalog.assert_called_once()

    def test_unreadable_choice_is_not_a_native_fallback(self):
        from capy.cc_switch import SwitchError

        with patch.object(self.mon.choices, "snapshot", side_effect=SwitchError(500, "读取失败")):
            for item in (self.get("/sessions")[0], self.snapshot("a")["data"]["session"]):
                self.assertIsNone(item["revision"])
                self.assertIsNone(item["resolved"]["mode"])
                self.assertIsNone(item["active_model"])
                self.assertTrue(item["resolved"]["issues"])

    def test_running_profile_is_distinct_from_next_launch_and_known_null_effort(self):
        from capy.hosted import Hosted

        host = Hosted(self.mon, self.sessions["a"].cwd, "a")
        host.proc = object()
        host.status = "running"
        host.process_model = "proc-model"
        host.profile = "old-profile"
        host.needs_rehost = True
        host.applied_effort = None
        host.applied_effort_known = True
        self.mon.hosted_by_sid["a"] = host
        detail = self.snapshot("a")["data"]["session"]
        self.assertEqual((detail["running_profile"], detail["active_model"]), ("old-profile", "proc-model"))
        self.assertEqual((detail["effective_profile"], detail["default_model"]), ("shared", "profile-model"))
        self.assertTrue(detail["needs_rehost"])
        self.mon.choices.set("session", "a", {"mode": "native"}, revision=None)
        self.mon.claude_args = []
        detail = self.snapshot("a")["data"]["session"]
        self.assertIsNone(detail["effective_profile"])
        self.assertIsNone(detail["default_effort"])
        self.assertFalse(detail["default_effort_known"])
        self.assertEqual(detail['running_preview']['effort']['state'], 'confirmed')
        self.assertIsNone(detail['running_preview']['effort']['value'])

    def test_unsafe_cli_model_hidden_in_lists_and_failed_preflight(self):
        self.mon.choices.set('session', 'a', {'mode':'native'}, revision=None)
        self.mon.claude_args = ['--model=https://example.invalid/private?token=hidden', '--settings={bad']
        for response in (self.get('/sessions'), self.snapshot(None)['data']['sessions'],
                         self.get('/sessions/a'), self.snapshot('a')['data']['session'], self.get('/config/state')):
            self.assertNotIn('private?token', str(response))
        self.assertIsNone(self.get('/sessions/a')['launch_revision'])

    def test_native_preview_and_sse_never_return_settings_or_secrets(self):
        project = Path(self.sessions['a'].cwd) / 'project'
        project.mkdir()
        self.sessions['a'].cwd = str(project)
        self.mon.choices.set('session', 'a', {'mode':'native'}, revision=None)
        self.mon.claude_args = ['--settings', json.dumps({'model':'preview[1m]', 'env': {
            'ANTHROPIC_BASE_URL':'https://endpoint.invalid/private?token=hidden',
            'ANTHROPIC_AUTH_TOKEN':'not-for-browser'}})]
        with patch.dict(os.environ, {}, clear=True):
            for d in (self.get('/sessions/a'), self.snapshot('a')['data']['session']):
                preview = d['resolved']['preview']
                self.assertEqual(preview['host']['value'], 'endpoint.invalid')
                self.assertEqual(preview['model']['value'], 'preview[1m]')
                self.assertNotIn('private?token', str(d))
                self.assertNotIn('not-for-browser', str(d))

    def test_session_list_and_global_snapshot_flush_expired_turns_once(self):
        ledger = self.mon.turn_ledger
        for label, source in (("HTTP", lambda: self.get("/sessions")),
                              ("SSE", lambda: self.snapshot(None)["data"]["sessions"])):
            with self.subTest(source=label):
                for sid in ("a", "b", "c"):
                    ledger.begin(sid, {"cwd": self.sessions[sid].cwd, "started_at": 10,
                                       "approval": "full", "prompt": "待续跑"})
                self.sessions["a"].last_end_turn_ts = self.sessions["b"].last_end_turn_ts = 20
                lock_states = []
                write_json = storage.write_json

                def write(*args, **kwargs):
                    lock_states.append(self.mon.lock.locked())
                    return write_json(*args, **kwargs)

                with patch.object(storage, "write_json", side_effect=write):
                    items = {item["id"]: item for item in source()}
                self.assertIsNone(items["a"]["interrupted"])
                self.assertIsNone(items["b"]["interrupted"])
                self.assertEqual(items["c"]["interrupted"]["started_at"], 10)
                self.assertEqual(list(TurnLedger(ledger.path).all()), ["c"])
                self.assertEqual(lock_states, [False])

    def test_write_request_logs_never_include_path_arguments_or_query(self):
        for method, path, content_type, code, category in (
            ("POST", "/sessions/private-id/message?key=private-query", "text/plain", 415, "sessions"),
            ("DELETE", "/hosted/private-id?key=private-query", "application/json", 404, "hosted"),
            ("POST", "/private-route?key=private-query", "application/json", 404, "other"),
        ):
            with self.subTest(method=method, category=category):
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                    status, _ = self.request(method, path, content_type)
                self.assertEqual(status, code)
                self.assertNotIn("private-", out.getvalue() + err.getvalue())
                self.assertIn(f"[http] {method} /{category} -> {code}", out.getvalue())

    def test_error_logs_classify_decoded_routes_and_missing_route_categories(self):
        for method, path, code, category in (
            ("GET", "/%73essions/private-id?key=private-query", 404, "sessions"),
            ("GET", "/commands?cwd=private-project", 400, "commands"),
            ("HEAD", "/healthz?key=private-query", 501, "healthz"),
            ("HEAD", "/p/private-project/s/private-id", 501, "p"),
        ):
            with self.subTest(path=path), redirect_stdout(io.StringIO()) as out:
                status, _ = self.request(method, path)
                self.assertEqual(status, code)
                self.assertNotIn("private-", out.getvalue())
                self.assertIn(f"[http] {method} /{category} -> {code}", out.getvalue())


if __name__ == "__main__":
    unittest.main()