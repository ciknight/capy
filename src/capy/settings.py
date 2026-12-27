"""Capy 配置读取与校验；不写入配置文件。"""
import ipaddress
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Tuple

try:
    import tomllib
except ImportError:
    import tomli as tomllib


class ConfigError(ValueError):
    """安全的配置错误，不包含配置值。"""


@dataclass(frozen=True)
class ServeOptions:
    host: str = '127.0.0.1'
    port: int = 8765
    interval: float = 1.0
    refresh: float = 3.0
    stale: int = 300
    scan_subagents: bool = False
    claude_bin: str = 'claude'
    claude_args: Tuple[str, ...] = ()
    message_timeout: int = 600
    permission_timeout: int = 1800
    max_size_mb: int = 10
    backup_count: int = 5
    webhook: Optional[str] = None


_KEYS = {
    'server': {'host': 'host', 'port': 'port'},
    'monitor': {'interval': 'interval', 'refresh': 'refresh', 'stale': 'stale',
                'scan_subagents': 'scan_subagents'},
    'claude': {'bin': 'claude_bin', 'args': 'claude_args',
               'message_timeout': 'message_timeout', 'permission_timeout': 'permission_timeout'},
    'logging': {'max_size_mb': 'max_size_mb', 'backup_count': 'backup_count'},
}
_NAMES = {field: section + '.' + key for section, keys in _KEYS.items()
          for key, field in keys.items()}
_NAMES['webhook'] = 'webhook'

# 避免紧循环轮询、系统定时器溢出以及过大的日志轮转成本。
_RANGES = {
    'port': (1, 65535),
    'interval': (0.1, 3600),
    'refresh': (1, 3600),
    'stale': (1, 7 * 86400),
    'message_timeout': (1, 86400),
    'permission_timeout': (0, 86400),
    'max_size_mb': (1, 100),
    'backup_count': (1, 20),
}


def load_options(path: Path, overrides: Mapping[str, object]) -> ServeOptions:
    from . import storage
    try:
        document = tomllib.loads(storage.read_text(path))
    except FileNotFoundError:
        document = {}
    except (OSError, ValueError):
        raise ConfigError('配置文件无法读取或 TOML 格式无效') from None
    values = {}
    for section, entries in document.items():
        if section not in _KEYS:
            raise ConfigError('配置包含未知分组')
        if not isinstance(entries, dict):
            raise ConfigError('配置项无效: ' + section)
        for key, value in entries.items():
            if key not in _KEYS[section]:
                raise ConfigError('配置包含未知项: ' + section)
            values[_KEYS[section][key]] = value
    for key, value in overrides.items():
        if key not in _NAMES:
            raise ConfigError('配置包含未知覆盖项')
        values[key] = value
    for key, value in list(values.items()):
        valid = True
        if key == 'host':
            if value == 'localhost':
                value = '127.0.0.1'
                values[key] = value
            try:
                valid = isinstance(value, str) and ipaddress.ip_address(value).version == 4
            except ValueError:
                valid = False
        elif key in _RANGES:
            low, high = _RANGES[key]
            types = (int, float) if key in ('interval', 'refresh') else (int,)
            valid = type(value) in types and low <= value <= high
        elif key == 'scan_subagents':
            valid = type(value) is bool
        elif key == 'claude_bin':
            valid = isinstance(value, str) and bool(value) and '\0' not in value
        elif key == 'claude_args':
            valid = isinstance(value, (list, tuple)) and all(isinstance(v, str) and '\0' not in v for v in value)
            if valid:
                values[key] = tuple(value)
        elif key == 'webhook':
            valid = value is None or isinstance(value, str)
        if not valid:
            raise ConfigError('配置项无效: ' + _NAMES[key])
    return ServeOptions(**values)


def callback_url(port: int) -> str:
    return 'http://127.0.0.1:{}'.format(port)
