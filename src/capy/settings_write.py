"""原生设置与终端快照共用。调用者持有 CCSwitch 写锁，不在这里重复加锁。"""
import hashlib
import hmac
import json
import re
import secrets
from pathlib import Path

from . import cc_switch
from .cc_switch import SwitchError


_KEY = secrets.token_bytes(32)
_CONFLICT = '配置已变化，请重新预览确认'


def sign_version(*parts):
    try:
        payload = json.dumps(parts,
                             sort_keys=True, allow_nan=False, separators=(',', ':'))
        return hmac.new(_KEY, payload.encode(), hashlib.sha256).hexdigest()
    except (ValueError, TypeError, RecursionError):
        raise SwitchError(400, '预览参数无效') from None


def preview_ticket(cc, target, versions, operation):
    return sign_version(str(cc.claude_dir), str(target), versions, operation)


def verify_ticket(cc, ticket, target, versions, operation):
    expected = preview_ticket(cc, target, versions, operation)
    if not isinstance(ticket, str) or not ticket.isascii() or not hmac.compare_digest(ticket, expected):
        raise SwitchError(409, _CONFLICT)


def _check_shared(data):
    """共享文件可跟踪，不能借环境操作把已知凭据重新写进仓库。"""
    from .secret_display import mask_text

    def unsafe(value):
        if isinstance(value, dict):
            return any(re.search(r'(?i)(?:token$|secret|password|credential|api[_-]?key|authorization)', k)
                       or unsafe(v) for k, v in value.items())
        if isinstance(value, list):
            return any(unsafe(v) for v in value)
        return isinstance(value, str) and mask_text(value) != value

    if unsafe(data):
        raise SwitchError(400, '共享配置可能含敏感内容，请在本机检查')


def write_native(cc, target, data, expected, *, sensitive, verify_sources=None):
    """目标由服务端从原生层计算；共享文件允许跟踪，暂存和备份仍受保护。"""
    from .native_settings import check_native_path, parse_object

    target = Path(target)
    user = target == cc.claude_dir / 'settings.json'
    shared = not user and target.name == 'settings.json'
    if (not isinstance(data, dict) or not target.is_absolute() or '..' in target.parts
            or (not user and (target.parent.name != '.claude'
                              or target.name not in ('settings.json', 'settings.local.json')))
            or (shared and sensitive)):
        raise SwitchError(400, '原生配置目标或内容不允许写入')

    def verify():
        if verify_sources is not None:
            verify_sources()
        check_native_path(target)
        if not shared:
            cc_switch.check_git_target(target)
        cc_switch._verify_snapshot(target, expected, _CONFLICT)

    verify()
    if shared:
        _check_shared(data)
    raw, actual = cc_switch._read_snapshot(target)
    if actual != expected:
        raise SwitchError(409, _CONFLICT)
    if raw is not None:
        parse_object(raw)
        cc_switch._backup(cc.config_dir, target, raw)
    try:
        json.dumps(data, allow_nan=False, ensure_ascii=False).encode()
    except (ValueError, TypeError, RecursionError):
        raise SwitchError(400, '原生配置无法编码') from None
    cc_switch._write_json(target, data, expected=expected, conflict=_CONFLICT, verify=verify)
