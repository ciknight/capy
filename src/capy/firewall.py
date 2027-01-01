"""只读检查 Windows 防火墙是否已放行 Capy 的入站端口；不修改系统设置。"""
import base64
import ipaddress
import json
import os
import socket
import subprocess
import sys

from .service.common import ServiceError

_TIMEOUT = 15

# Windows PowerShell 5.1：脚本固定；只经 stdin 接收 JSON，stdout 返回 UTF-8 JSON。
# 用 HNetCfg.FwPolicy2 枚举规则（CIM 逐条查询过滤器在规则多时很慢），只读。
_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
try {
    $request = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $port = [int] $request.port
    $programs = @($request.programs | ForEach-Object { [string] $_ })
    $policy = New-Object -ComObject HNetCfg.FwPolicy2
    $active = [int] $policy.CurrentProfileTypes
    $enabled = 0
    foreach ($profile in 1, 2, 4) {
        if ($active -ne 0 -and (($active -band $profile) -eq 0)) { continue }
        if ($policy.FirewallEnabled($profile)) { $enabled = $enabled -bor $profile }
    }
    $rules = @()
    if ($enabled -ne 0) {
        foreach ($rule in $policy.Rules) {
            if (-not $rule.Enabled) { continue }
            if ([int] $rule.Direction -ne 1) { continue }  # 入站
            # AppContainer 包规则带 LocalUserOwner，只作用于该应用包，普通程序不受其影响；
            # 代价是同样排除人工按用户限定的普通规则（少见，诊断只作提示）。
            if ([string] $rule.LocalUserOwner -ne '') { continue }
            $protocol = [int] $rule.Protocol
            if ($protocol -ne 6 -and $protocol -ne 256) { continue }  # TCP 或任意协议
            if (([int] $rule.Profiles -band $enabled) -eq 0) { continue }
            $local = ([string] $rule.LocalPorts).Trim()
            $hit = ($local -eq '' -or $local -eq '*' -or $local -eq 'Any')
            if (-not $hit) {
                foreach ($part in ($local -split ',')) {
                    $piece = $part.Trim()
                    if ($piece -eq [string] $port) { $hit = $true }
                    elseif ($piece -match '^([0-9]+)-([0-9]+)$' -and
                            [int] $Matches[1] -le $port -and $port -le [int] $Matches[2]) { $hit = $true }
                }
            }
            if (-not $hit) { continue }
            $app = [string] $rule.ApplicationName
            if ($app -ne '' -and ($programs -notcontains $app)) { continue }
            $action = 'block'
            if ([int] $rule.Action -eq 1) { $action = 'allow' }
            $rules += @{name = [string] $rule.Name; app = $app;
                        remote = [string] $rule.RemoteAddresses; action = $action}
        }
    }
    [Console]::WriteLine((ConvertTo-Json -InputObject @{enabled = ($enabled -ne 0); rules = @($rules)} -Compress -Depth 4))
} catch {
    exit 1
}
'''
_COMMAND = base64.b64encode(_SCRIPT.encode('utf-16-le')).decode('ascii')


def python_programs():
    """返回 capy serve（python.exe）与后台服务（pythonw.exe）可能使用的解释器路径。

    Windows venv / uv 环境由重定向器启动基础解释器，防火墙按实际进程镜像匹配，
    因此同时收集当前环境与 sys._base_executable 的 python.exe / pythonw.exe。
    """
    from . import util
    console = os.path.abspath(util.console_python())
    result = {'console': [console],
              'service': [os.path.join(os.path.dirname(console), 'pythonw.exe')]}
    base = getattr(sys, '_base_executable', None)
    if base:
        base = os.path.abspath(base)
        if os.path.basename(base).lower() == 'pythonw.exe':
            base_console = os.path.join(os.path.dirname(base), 'python.exe')
            base_service = base
        else:
            base_console = base
            base_service = os.path.join(os.path.dirname(base), 'pythonw.exe')
        for kind, path in (('console', base_console), ('service', base_service)):
            if path not in result[kind]:
                result[kind].append(path)
    return result


def _normalize_program(value):
    if not isinstance(value, str):
        return ''
    value = value.strip().strip('"')
    if not value or value in ('*', 'Any'):
        return ''
    return os.path.normcase(os.path.normpath(value))


def _program_paths(value):
    if isinstance(value, str):
        values = [value]
    else:
        try:
            values = list(value)
        except TypeError:
            return set()
    paths = set()
    for item in values:
        normalized = _normalize_program(item)
        if normalized:
            paths.add(normalized)
    return paths


def applicable_rules(rules, programs):
    """筛出适用于 Capy 解释器（或任意程序）的规则，标出作用范围与动作。"""
    console = _program_paths(programs.get('console'))
    service = _program_paths(programs.get('service'))
    matches = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        action = rule.get('action', 'allow')
        if action not in ('allow', 'block'):
            continue
        name = rule.get('name')
        if not isinstance(name, str) or not name.strip():
            continue
        app = _normalize_program(rule.get('app'))
        if app == '':
            kind = 'any'
        elif app in service:
            kind = 'service'
        elif app in console:
            kind = 'console'
        else:
            continue
        raw_remote = rule.get('remote')
        remote = raw_remote.strip() if isinstance(raw_remote, str) else ''
        matches.append({'name': name.strip(), 'kind': kind, 'remote': remote, 'action': action})
    return matches


def manual_command(port):
    """给管理员 PowerShell 手动放行端口的最小命令；doctor 只打印，不执行。"""
    port = int(port)
    return (f"New-NetFirewallRule -DisplayName 'Capy 看板 (TCP {port})' -Direction Inbound "
            f"-Action Allow -Protocol TCP -LocalPort {port} -RemoteAddress LocalSubnet -Profile Private")


def _rule_names(items):
    parts = []
    for item in items[:3]:
        label = ' '.join(item['name'].split())
        if len(label) > 80:
            label = label[:79] + '…'
        remote = ' '.join(item['remote'].split()) if item['remote'] else ''
        if remote and remote not in ('*', 'Any'):
            if len(remote) > 60:
                remote = remote[:59] + '…'
            label += f'，远程 {remote}'
        parts.append(label)
    text = '、'.join(parts)
    if len(items) > 3:
        text += f' 等 {len(items)} 条'
    return text


def local_subnets():
    """非回环 IPv4 本地网段，用于核对规则远程地址是否覆盖当前网络。"""
    try:
        import psutil
    except ImportError:
        return []
    try:
        interfaces = psutil.net_if_addrs()
    except (OSError, psutil.Error):
        return []
    subnets = []
    for entries in interfaces.values():
        for item in entries:
            if getattr(item, 'family', None) != socket.AF_INET:
                continue
            address = getattr(item, 'address', '') or ''
            mask = getattr(item, 'netmask', '') or ''
            if not mask or address.startswith('127.'):
                continue
            try:
                network = ipaddress.IPv4Network(f'{address}/{mask}', strict=False)
            except ValueError:
                continue
            if not network.is_loopback and network not in subnets:
                subnets.append(network)
    return subnets


def _remote_covers(remote, subnets):
    """规则的远程地址范围是否覆盖本机某个网段；无法判断时不误报未覆盖。"""
    entries = [part.strip() for part in (remote or '').replace(';', ',').split(',') if part.strip()]
    if not entries or not subnets:
        return True
    for entry in entries:
        if entry.casefold() in ('*', 'any', 'localsubnet', 'localsubnet4'):
            return True
        if '-' in entry and '/' not in entry:
            start_text, _, end_text = entry.partition('-')
            try:
                start = int(ipaddress.IPv4Address(start_text.strip()))
                end = int(ipaddress.IPv4Address(end_text.strip()))
            except ValueError:
                continue
            for subnet in subnets:
                if int(subnet.network_address) <= end and start <= int(subnet.broadcast_address):
                    return True
            continue
        try:
            target = ipaddress.IPv4Network(entry, strict=False)
        except ValueError:
            continue
        if any(target.overlaps(subnet) for subnet in subnets):
            return True
    return False


def describe(port, rules, *, programs=None, subnets=None):
    """按查询结果生成 doctor 输出行；rules=None 表示无法读取本机规则。"""
    port = int(port)
    command = manual_command(port)
    if rules is None:
        return ['防火墙：无法检查本机入站规则；若局域网无法访问，可在管理员 PowerShell 执行：',
                '  ' + command]
    if programs is None:
        programs = python_programs()
    matches = applicable_rules(rules, programs)
    if matches and subnets is None:
        subnets = local_subnets()
    blocks = [m for m in matches if m['action'] == 'block' and _remote_covers(m['remote'], subnets)]
    if blocks:
        return [f'防火墙：存在阻止 TCP {port} 的入站规则（{_rule_names(blocks)}）；'
                '显式阻止规则优先，局域网可能无法访问',
                '防火墙：请以管理员 PowerShell 检查或删除对应阻止规则']
    allow = [m for m in matches if m['action'] == 'allow']
    service = [m for m in allow if m['kind'] != 'console']
    if service:
        covered = [m for m in service if _remote_covers(m['remote'], subnets)]
        if covered:
            return [f'防火墙：已有允许 TCP {port} 的入站规则（{_rule_names(covered)}）']
        current = '、'.join(str(net) for net in subnets) if subnets else '未知'
        return [f'防火墙：已有允许 TCP {port} 的入站规则（{_rule_names(service)}），'
                f'但远程地址未覆盖当前网段（{current}）',
                '防火墙：可手动以管理员 PowerShell 放行：',
                '  ' + command]
    console = [m for m in allow if m['kind'] == 'console']
    if console:
        return [f'防火墙：只找到适用于 python.exe 的入站放行规则（{_rule_names(console)}）；'
                '后台服务使用 pythonw.exe，可能仍被拦截',
                '防火墙：可手动以管理员 PowerShell 放行：',
                '  ' + command]
    return [f'防火墙：未发现允许 TCP {port} 的入站规则（局域网可能无法访问）',
            '防火墙：可手动以管理员 PowerShell 放行：',
            '  ' + command]


def diagnostic_lines(port, host, *, platform_name=None, check=None):
    """host 为回环地址或非 Windows 时不查询也不输出。"""
    if platform_name is None:
        platform_name = os.name
    if platform_name != 'nt' or host == '127.0.0.1':
        return []
    snapshot = (check_inbound if check is None else check)(port)
    if snapshot is None or not isinstance(snapshot, dict):
        return describe(port, None)
    if snapshot.get('enabled') is False:
        return ['防火墙：当前生效的网络配置文件已关闭 Windows 防火墙']
    rules = snapshot.get('rules')
    return describe(port, rules if isinstance(rules, list) else None)


def check_inbound(port):
    """只读查询匹配端口的启用入站规则；查询失败或环境不支持时返回 None。"""
    if os.name != 'nt':
        return None
    try:
        from .service.windows import _powershell_path
        programs = python_programs()
        names = list(dict.fromkeys(programs['console'] + programs['service']))
        proc = subprocess.run(
            [str(_powershell_path()), '-NoLogo', '-NoProfile', '-NonInteractive',
             '-EncodedCommand', _COMMAND],
            input=json.dumps({'port': int(port), 'programs': names}).encode('ascii'),
            capture_output=True, check=True, timeout=_TIMEOUT,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        reply = json.loads(proc.stdout.decode('utf-8'))
        if not isinstance(reply, dict):
            return None
        enabled = reply.get('enabled')
        rules = reply.get('rules')
        if not isinstance(enabled, bool) or not isinstance(rules, list):
            return None
        return {'enabled': enabled, 'rules': rules}
    except (OSError, subprocess.SubprocessError, ValueError, ServiceError):
        return None
