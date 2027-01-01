"""防火墙诊断：只测规则匹配与提示输出，不查询也不修改真实系统规则。"""
import ipaddress
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from capy import firewall


PROGRAMS = {
    'console': [r'C:\Py\python.exe', r'C:\Base\python.exe'],
    'service': [r'C:\Py\pythonw.exe', r'C:\Base\pythonw.exe'],
}
SUBNETS = [ipaddress.IPv4Network('192.168.5.0/24')]


class FirewallDiagnosticTests(unittest.TestCase):
    def test_python_programs_include_venv_and_base_interpreters(self):
        with tempfile.TemporaryDirectory() as d:
            venv = os.path.join(d, 'venv')
            base = os.path.join(d, 'base')
            with patch('capy.util.console_python', return_value=os.path.join(venv, 'python.exe')), \
                    patch.object(sys, '_base_executable', os.path.join(base, 'python.exe')):
                programs = firewall.python_programs()
            self.assertEqual(programs['console'], [
                os.path.join(venv, 'python.exe'), os.path.join(base, 'python.exe')])
            self.assertEqual(programs['service'], [
                os.path.join(venv, 'pythonw.exe'), os.path.join(base, 'pythonw.exe')])

    def test_applicable_rules_distinguish_any_program_and_interpreters(self):
        rules = [
            {'name': 'Port 8765', 'app': '', 'remote': '192.168.5.0/255.255.255.0', 'action': 'allow'},
            {'name': 'W', 'app': r'C:\Py\pythonw.exe', 'remote': '*', 'action': 'allow'},
            {'name': 'BaseW', 'app': r'C:\Base\pythonw.exe', 'remote': '*', 'action': 'block'},
            {'name': 'C', 'app': r'C:\Py\python.exe', 'remote': 'Any', 'action': 'allow'},
            {'name': 'Other', 'app': r'D:\Other\app.exe', 'remote': '*', 'action': 'allow'},
            {'name': 'Weird', 'app': '', 'remote': '', 'action': 'drop'},
            {'name': '  ', 'app': '', 'remote': '', 'action': 'allow'},
            {'name': 'BadRemote', 'app': '', 'remote': None, 'action': 'allow'},
            'not-a-dict',
        ]
        matches = firewall.applicable_rules(rules, PROGRAMS)
        self.assertEqual([(m['name'], m['kind'], m['action'], m['remote']) for m in matches], [
            ('Port 8765', 'any', 'allow', '192.168.5.0/255.255.255.0'),
            ('W', 'service', 'allow', '*'),
            ('BaseW', 'service', 'block', '*'),
            ('C', 'console', 'allow', 'Any'),
            ('BadRemote', 'any', 'allow', ''),
        ])

    def test_applicable_rules_accept_plain_program_strings(self):
        matches = firewall.applicable_rules(
            [{'name': 'W', 'app': r'C:\Py\pythonw.exe', 'remote': '', 'action': 'allow'}],
            {'console': r'C:\Py\python.exe', 'service': r'C:\Py\pythonw.exe'})
        self.assertEqual([(m['name'], m['kind']) for m in matches], [('W', 'service')])

    @unittest.skipUnless(os.name == 'nt', 'Windows 路径大小写规则')
    def test_program_paths_match_case_insensitively_on_windows(self):
        rules = [{'name': 'W', 'app': r'c:\base\PYTHONW.EXE', 'remote': '', 'action': 'allow'}]
        matches = firewall.applicable_rules(rules, PROGRAMS)
        self.assertEqual([(m['name'], m['kind']) for m in matches], [('W', 'service')])

    def test_remote_covers_local_subnets(self):
        for remote, expected in (
                ('', True), ('*', True), ('Any', True), ('LocalSubnet', True),
                ('192.168.5.0/255.255.255.0', True), ('192.168.5.0/24', True),
                ('192.168.5.42', True), ('192.168.5.10-192.168.5.20', True),
                ('10.0.0.0/8,192.168.5.0/255.255.255.0', True),
                ('10.0.0.0/8', False), ('10.0.0.1-10.0.0.5', False),
                ('DNS', False), ('fe80::/10', False)):
            with self.subTest(remote=remote):
                self.assertIs(firewall._remote_covers(remote, SUBNETS), expected)
        self.assertTrue(firewall._remote_covers('10.0.0.0/8', []))

    def test_manual_command_is_scoped_and_uses_configured_port(self):
        command = firewall.manual_command(9000)
        self.assertTrue(command.startswith('New-NetFirewallRule '))
        for part in ("-Direction Inbound", "-Action Allow", "-Protocol TCP", "-LocalPort 9000",
                     "-RemoteAddress LocalSubnet", "-Profile Private", "'Capy 看板 (TCP 9000)'"):
            self.assertIn(part, command)

    def test_describe_reports_matching_service_rule(self):
        lines = firewall.describe(8765, [
            {'name': 'Capy 看板 (TCP 8765)', 'app': '',
             'remote': '192.168.5.0/255.255.255.0', 'action': 'allow'},
            {'name': 'Python', 'app': r'C:\Py\python.exe', 'remote': '*', 'action': 'allow'},
        ], programs=PROGRAMS, subnets=SUBNETS)
        self.assertEqual(lines, ['防火墙：已有允许 TCP 8765 的入站规则'
                                 '（Capy 看板 (TCP 8765)，远程 192.168.5.0/255.255.255.0）'])
        self.assertNotIn('New-NetFirewallRule', '\n'.join(lines))

    def test_describe_reports_explicit_block_rule(self):
        lines = firewall.describe(8765, [
            {'name': 'Capy 看板 (TCP 8765)', 'app': '', 'remote': '*', 'action': 'allow'},
            {'name': 'Block 8765', 'app': '', 'remote': 'LocalSubnet', 'action': 'block'},
        ], programs=PROGRAMS, subnets=SUBNETS)
        text = '\n'.join(lines)
        self.assertIn('存在阻止 TCP 8765 的入站规则（Block 8765，远程 LocalSubnet）', text)
        self.assertNotIn('已有允许', text)
        self.assertNotIn('New-NetFirewallRule', text)

    def test_describe_ignores_block_rule_outside_local_subnets(self):
        lines = firewall.describe(8765, [
            {'name': 'Block 10', 'app': '', 'remote': '10.0.0.0/8', 'action': 'block'},
            {'name': 'Allow', 'app': '', 'remote': '*', 'action': 'allow'},
        ], programs=PROGRAMS, subnets=SUBNETS)
        self.assertEqual(lines, ['防火墙：已有允许 TCP 8765 的入站规则（Allow）'])

    def test_describe_warns_allow_rule_outside_local_subnets(self):
        lines = firewall.describe(8765, [
            {'name': 'Old LAN', 'app': '', 'remote': '10.0.0.0/8', 'action': 'allow'},
        ], programs=PROGRAMS, subnets=SUBNETS)
        text = '\n'.join(lines)
        self.assertIn('远程地址未覆盖当前网段（192.168.5.0/24）', text)
        self.assertIn(firewall.manual_command(8765), text)

    def test_describe_reports_python_exe_only_rule_as_blocked_for_service(self):
        lines = firewall.describe(8765, [
            {'name': 'Python', 'app': r'C:\Py\python.exe', 'remote': '*', 'action': 'allow'},
        ], programs=PROGRAMS, subnets=SUBNETS)
        text = '\n'.join(lines)
        self.assertIn('python.exe', text)
        self.assertIn('pythonw.exe', text)
        self.assertIn('New-NetFirewallRule', text)
        self.assertIn('-LocalPort 8765', text)

    def test_describe_reports_missing_rule_with_manual_command(self):
        lines = firewall.describe(8765, [], programs=PROGRAMS, subnets=SUBNETS)
        text = '\n'.join(lines)
        self.assertIn('未发现允许 TCP 8765 的入站规则', text)
        self.assertIn('管理员 PowerShell', text)
        self.assertIn(firewall.manual_command(8765), text)

    def test_describe_handles_unreadable_rules(self):
        lines = firewall.describe(8765, None, programs=PROGRAMS)
        text = '\n'.join(lines)
        self.assertIn('无法检查', text)
        self.assertIn(firewall.manual_command(8765), text)

    def test_describe_truncates_long_rule_and_remote_names(self):
        lines = firewall.describe(8765, [
            {'name': 'N' * 200, 'app': '', 'remote': 'R' * 200, 'action': 'allow'},
        ], programs=PROGRAMS, subnets=[])
        text = lines[0]
        self.assertIn('…', text)
        self.assertLess(len(text), 200)

    def test_diagnostic_lines_skip_loopback_and_non_windows(self):
        calls = []
        for host, platform_name in (('127.0.0.1', 'nt'), ('0.0.0.0', 'posix')):
            with self.subTest(host=host, platform_name=platform_name):
                lines = firewall.diagnostic_lines(
                    8765, host, platform_name=platform_name, check=lambda port: calls.append(port))
                self.assertEqual(lines, [])
        self.assertEqual(calls, [])

    def test_diagnostic_lines_check_non_loopback_on_windows(self):
        calls = []

        def check(port):
            calls.append(port)
            return {'enabled': True, 'rules': [
                {'name': 'Capy', 'app': '', 'remote': '*', 'action': 'allow'}]}

        lines = firewall.diagnostic_lines(8765, '0.0.0.0', platform_name='nt', check=check)
        self.assertEqual(calls, [8765])
        self.assertEqual(lines, ['防火墙：已有允许 TCP 8765 的入站规则（Capy）'])

    def test_diagnostic_lines_report_firewall_disabled_for_active_profiles(self):
        lines = firewall.diagnostic_lines(
            8765, '0.0.0.0', platform_name='nt', check=lambda port: {'enabled': False, 'rules': []})
        self.assertEqual(lines, ['防火墙：当前生效的网络配置文件已关闭 Windows 防火墙'])

    def test_diagnostic_lines_handle_malformed_snapshot(self):
        for snapshot in (None, 'bad', {'enabled': True, 'rules': 'bad'}):
            with self.subTest(snapshot=snapshot):
                lines = firewall.diagnostic_lines(
                    8765, '0.0.0.0', platform_name='nt', check=lambda port, s=snapshot: s)
                self.assertIn('无法检查', '\n'.join(lines))


class FirewallAdapterTests(unittest.TestCase):
    PROGRAMS = {'console': [r'C:\Py 中文\python.exe'],
                'service': [r'C:\Py 中文\pythonw.exe', r'C:\Base\pythonw.exe']}

    def test_fixed_script_is_json_piped_and_never_embeds_port(self):
        import base64
        script = base64.b64decode(firewall._COMMAND).decode('utf-16-le')
        self.assertIn("HNetCfg.FwPolicy2", script)
        self.assertIn("ConvertFrom-Json", script)
        self.assertIn("FirewallEnabled", script)
        self.assertIn("action", script)
        self.assertNotIn("New-NetFirewallRule", script)
        self.assertNotIn("Remove-NetFirewallRule", script)

    @unittest.skipUnless(os.name == 'nt', '仅 Windows 调用 PowerShell')
    def test_query_sends_port_and_programs_as_utf8_safe_json(self):
        import json
        from pathlib import Path
        response = subprocess.CompletedProcess(
            [], 0, b'{"enabled":true,"rules":[{"name":"r","app":"","remote":"*","action":"allow"}]}', b'')
        with patch.object(firewall, 'python_programs', return_value=self.PROGRAMS), \
                patch('capy.service.windows._powershell_path', return_value=Path('system/powershell.exe')), \
                patch.object(firewall.subprocess, 'run', return_value=response) as run:
            self.assertEqual(firewall.check_inbound(8765), {
                'enabled': True, 'rules': [{'name': 'r', 'app': '', 'remote': '*', 'action': 'allow'}]})
        args, = run.call_args.args
        self.assertEqual(args[0], str(Path('system/powershell.exe')))
        self.assertEqual(args[1:-1], ['-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand'])
        payload = json.loads(run.call_args.kwargs['input'])
        self.assertEqual(payload, {
            'port': 8765,
            'programs': [r'C:\Py 中文\python.exe', r'C:\Py 中文\pythonw.exe', r'C:\Base\pythonw.exe']})

    @unittest.skipUnless(os.name == 'nt', '仅 Windows 调用 PowerShell')
    def test_query_failures_return_none_without_echoing_output(self):
        import subprocess as sp
        from pathlib import Path
        for response in (
            sp.CompletedProcess([], 0, b'private-invalid-json', b''),
            sp.CompletedProcess([], 0, b'{"enabled":"yes","rules":[]}', b''),
            sp.CompletedProcess([], 0, b'{"enabled":true,"rules":"not-a-list"}', b''),
            sp.CompletedProcess([], 0, b'[]', b''),
        ):
            with self.subTest(response=response), \
                    patch.object(firewall, 'python_programs', return_value=self.PROGRAMS), \
                    patch('capy.service.windows._powershell_path', return_value=Path('x/powershell.exe')), \
                    patch.object(firewall.subprocess, 'run', return_value=response):
                self.assertIsNone(firewall.check_inbound(8765))
        for error in (OSError('missing'), sp.TimeoutExpired('powershell', 15),
                      sp.CalledProcessError(1, 'powershell')):
            with self.subTest(error=error), \
                    patch.object(firewall, 'python_programs', return_value=self.PROGRAMS), \
                    patch('capy.service.windows._powershell_path', return_value=Path('x/powershell.exe')), \
                    patch.object(firewall.subprocess, 'run', side_effect=error):
                self.assertIsNone(firewall.check_inbound(8765))


if __name__ == '__main__':
    unittest.main()
