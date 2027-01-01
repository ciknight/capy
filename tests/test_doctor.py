"""诊断不初始化数据、执行模型或显示配置值。"""
from contextlib import redirect_stdout
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from capy import config


class DoctorTests(unittest.TestCase):
    def test_read_only_without_claude(self):
        from capy import doctor
        from capy.service.common import ServiceError
        with tempfile.TemporaryDirectory() as d, patch.object(config, 'CLAUDE_DIR', Path(d)), \
                patch('capy.service.commands.backend_for_system', side_effect=ServiceError('无管理器')), \
                patch('capy.util.resolve_claude_bin', return_value='not-installed-anywhere'), \
                patch('subprocess.Popen', side_effect=AssertionError('不可执行 CLI')), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(doctor.run(), 0)
            self.assertFalse(config.capy_root().exists())
            self.assertIn('仅看板', out.getvalue())
            self.assertIn('未初始化', out.getvalue())
            from capy import storage
            private = config.capy_root() / 'private.json'
            storage.write_private(private, b'{"ANTHROPIC_AUTH_TOKEN":"fake-private-token"}')
            self.assertEqual(doctor.run(), 1)
            self.assertIn('旧版配置', out.getvalue())
            self.assertNotIn('fake-private-token', out.getvalue())
            private.unlink()
            storage.write_private(config.capy_root() / 'config.toml', b'[server]\nport="private-test-value"')
            self.assertNotEqual(doctor.run(), 0)
            self.assertNotIn('private-test-value', out.getvalue())

    def test_doctor_rejects_unusable_polling_interval_without_launching_claude(self):
        from capy import doctor, storage
        from capy.service.common import ServiceError
        with tempfile.TemporaryDirectory() as d, patch.object(config, 'CLAUDE_DIR', Path(d)), \
                patch('capy.service.commands.backend_for_system', side_effect=ServiceError('无管理器')), \
                patch('subprocess.Popen', side_effect=AssertionError('不可执行 CLI')), \
                redirect_stdout(io.StringIO()) as out:
            path = Path(d) / '.capy' / 'config.toml'
            invalid = '[monitor]\ninterval=0.00000001\n'
            storage.write_private(path, invalid.encode('utf-8'))
            self.assertEqual(doctor.run(), 1)
            self.assertIn('monitor.interval', out.getvalue())
            self.assertNotIn('0.00000001', out.getvalue())
            self.assertEqual(path.read_text(encoding='utf-8'), invalid)

    def test_doctor_prints_firewall_hint_for_configured_non_loopback_host(self):
        from capy import doctor, storage
        from capy.service.common import ServiceError
        with tempfile.TemporaryDirectory() as d, patch.object(config, 'CLAUDE_DIR', Path(d)), \
                patch('capy.service.commands.backend_for_system', side_effect=ServiceError('无管理器')), \
                patch('capy.util.resolve_claude_bin', return_value='not-installed-anywhere'), \
                patch('capy.firewall.diagnostic_lines',
                      return_value=['防火墙：未发现允许 TCP 8765 的入站规则']) as lines, \
                patch('subprocess.Popen', side_effect=AssertionError('不可执行 CLI')), \
                redirect_stdout(io.StringIO()) as out:
            storage.write_private(Path(d) / '.capy' / 'config.toml',
                                  b'[server]\nhost="0.0.0.0"\nport=8765\n')
            self.assertEqual(doctor.run(), 0)
            self.assertIn('防火墙：未发现允许 TCP 8765 的入站规则', out.getvalue())
            lines.assert_called_once_with(8765, '0.0.0.0')
