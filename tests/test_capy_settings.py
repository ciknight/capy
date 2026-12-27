import dataclasses
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

from capy import settings, app, cc_switch_cli


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'config.toml'

    def test_precedence(self):
        self.path.write_text('[server]\nport=9000\n', encoding='utf-8')
        self.assertEqual(settings.load_options(self.path, {}).port, 9000)
        self.assertEqual(settings.load_options(self.path, {'port': 9010}).port, 9010)
        self.assertTrue(dataclasses.is_dataclass(settings.load_options(self.path, {})))

    def test_invalid_values_are_safe(self):
        for text in ('[server]\nport=true', '[monitor]\ninterval=nan',
                     '[monitor]\nrefresh=inf', '[server]\nsecret="sensitive-sentinel"',
                     '[server\nsensitive-sentinel'):
            with self.subTest(text=text):
                self.path.write_text(text, encoding='utf-8')
                with self.assertRaises(settings.ConfigError) as caught:
                    settings.load_options(self.path, {})
                self.assertNotIn('sensitive-sentinel', str(caught.exception))

    def test_unsafe_settings_hardlink_is_rejected(self):
        import os
        from capy import storage
        parent = storage.private_dir(self.path.parent / '.capy')
        self.path.write_text('[server]\nhost="0.0.0.0"', encoding='utf8')
        try:
            os.link(self.path, parent / 'config.toml')
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaises(settings.ConfigError):
            settings.load_options(parent / 'config.toml', {})

    def test_toml_args_are_not_shell_split(self):
        self.path.write_text('[claude]\nargs=["two words", "--flag"]', encoding='utf-8')
        self.assertEqual(settings.load_options(self.path, {}).claude_args, ('two words', '--flag'))

    def test_validation_and_immutable_defaults(self):
        opts = settings.load_options(self.path, {})
        self.assertEqual((opts.port, opts.interval, opts.refresh, opts.stale), (8765, 1.0, 3.0, 300))
        self.assertEqual((opts.message_timeout, opts.permission_timeout, opts.max_size_mb, opts.backup_count), (600, 1800, 10, 5))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            opts.port = 3
        for key, value in [('port', 0), ('port', 65536), ('host', '::1'),
                           ('scan_subagents', 1), ('claude_args', ['ok', 7]),
                           ('permission_timeout', -1), ('backup_count', True),
                           ('message_timeout', 0)]:
            with self.subTest(key=key, value=value), self.assertRaises(settings.ConfigError):
                settings.load_options(self.path, {key: value})
        self.assertEqual(settings.load_options(self.path, {'host': 'localhost'}).host, '127.0.0.1')
        self.assertEqual(settings.load_options(self.path, {'permission_timeout': 0}).permission_timeout, 0)

    def test_numeric_limits_accept_endpoints_and_reject_outside(self):
        for field, low, high, too_low, too_high in (
            ('interval', 0.1, 3600, 0.099, 3600.01),
            ('refresh', 1, 3600, 0.999, 3600.01),
            ('stale', 1, 604800, 0, 604801),
            ('message_timeout', 1, 86400, 0, 86401),
            ('permission_timeout', 0, 86400, -1, 86401),
            ('max_size_mb', 1, 100, 0, 101),
            ('backup_count', 1, 20, 0, 21),
        ):
            for value in (low, high):
                with self.subTest(field=field, value=value):
                    self.assertEqual(getattr(settings.load_options(self.path, {field: value}), field), value)
            for value in (too_low, too_high):
                with self.subTest(field=field, value=value), self.assertRaises(settings.ConfigError):
                    settings.load_options(self.path, {field: value})

    def test_toml_rejects_nul_in_executable_and_argument(self):
        for assignment, name in ((r'bin="hidden\u0000value"', 'claude.bin'),
                                 (r'args=["", "hidden\u0000value"]', 'claude.args')):
            with self.subTest(name=name):
                self.path.write_text('[claude]\n' + assignment, encoding='utf-8')
                with self.assertRaises(settings.ConfigError) as error:
                    settings.load_options(self.path, {})
                self.assertIn(name, str(error.exception))
                self.assertNotIn('hidden', str(error.exception))
        self.path.write_text('[claude]\nargs=[""]', encoding='utf-8')
        self.assertEqual(settings.load_options(self.path, {}).claude_args, ('',))

    def test_serve_rejects_bad_overrides_without_echoing_values(self):
        import io
        from contextlib import redirect_stderr
        with patch.object(app.config, 'capy_root', return_value=self.path.parent):
            for argv, name in ((['--interval', '0.01'], 'monitor.interval'),
                               (['--claude-args', 'sentinel\0text'], 'claude.args')):
                with self.subTest(argv=argv), redirect_stderr(io.StringIO()) as stderr:
                    with self.assertRaises(SystemExit) as error:
                        app.parse_options(argv)
                    self.assertEqual(error.exception.code, 2)
                    self.assertIn(name, stderr.getvalue())
                    self.assertNotIn('sentinel', stderr.getvalue())
            self.assertEqual(app.parse_options(['--permission-timeout', '0']).permission_timeout, 0)

    def test_url_precedence_and_invalid_configuration(self):
        self.path.write_text('[server]\nport=9123')
        with patch.object(app.config, 'capy_root', return_value=self.path.parent), patch.dict('os.environ', {'CLAUDE_SESSIONS_URL': 'http://127.0.0.1:9111'}):
            args = SimpleNamespace(url='http://127.0.0.1:9222')
            self.assertEqual(cc_switch_cli._server_url(args, 'http://127.0.0.1:9333'), 'http://127.0.0.1:9333')
            self.assertEqual(cc_switch_cli._server_url(args, None), args.url)
            args.url = None
            self.assertEqual(cc_switch_cli._server_url(args, None), 'http://127.0.0.1:9111')
        self.path.write_text('[invalid')
        with patch.object(app.config, 'capy_root', return_value=self.path.parent), patch.dict('os.environ', {'CLAUDE_SESSIONS_URL': ''}):
            self.assertIsNone(cc_switch_cli._server_url(SimpleNamespace(url=None), None))
        self.assertIsNone(cc_switch_cli._notify_server('http://example.com', {}))

    def test_oversized_numeric_override_is_rejected(self):
        for key in ('interval', 'refresh'):
            with self.subTest(key=key), self.assertRaises(settings.ConfigError):
                settings.load_options(self.path, {key: 10 ** 1000})

    def test_notification_uses_config_port_and_blocks_redirect(self):
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append(self.path)
                self.send_response(302)
                self.send_header('Location', '/redirected')
                self.end_headers()
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.path.write_text('[server]\nhost="0.0.0.0"\nport={}\n'.format(server.server_port))
        with patch.object(app.config, 'capy_root', return_value=self.path.parent), patch.dict('os.environ', {'CLAUDE_SESSIONS_URL': ''}):
            url = cc_switch_cli._server_url(SimpleNamespace(url=None), None)
            self.assertEqual(url, settings.callback_url(server.server_port))
            cc_switch_cli._notify_server(url, {'scope': 'global'})
        self.assertEqual(seen, ['/cc-switch/invalidate'])

    def test_defaults_and_cli(self):
        with patch.object(app.config, 'capy_root', return_value=self.path.parent):
            opts = app.parse_options(['--claude-args', '--model test', '--msg-timeout', '42'])
        self.assertEqual(opts.host, '127.0.0.1')
        self.assertEqual(opts.message_timeout, 42)
        self.assertEqual(list(opts.claude_args), ['--model', 'test'])
        self.assertEqual(settings.callback_url(9000), 'http://127.0.0.1:9000')
