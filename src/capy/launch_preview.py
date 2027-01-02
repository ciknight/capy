"""从已读取的启动快照生成不含原始配置的只读摘要。"""
import ipaddress
import re
from urllib.parse import urlsplit

from .secret_display import mask_text
from .session_preferences import validate_effort, validate_model


def safe_model(value):
    """只投影安全的模型标识；不返回 URL、显式路径或疑似密钥。"""
    try:
        value = validate_model(value)
        if not value or not re.fullmatch(
                r'[A-Za-z0-9][A-Za-z0-9._:-]*(?:/[A-Za-z0-9][A-Za-z0-9._:-]*)?(?:\[1m\])?', value):
            return None
        if re.match(r'^[A-Za-z]:', value) or '..' in value:
            return None
        base = value[:-4] if value.endswith('[1m]') else value
        if re.search(r'\.(?:json|jsonl|txt|md|pem|key|env|yaml|yml|toml|ini|conf)$', base, re.I):
            return None
        return value
    except (TypeError, ValueError):
        return None


def _effort(value):
    try:
        return validate_effort(value)
    except (TypeError, ValueError):
        return None


def _host(value):
    if not isinstance(value, str) or not value or any(ord(c) < 33 or ord(c) > 126 for c in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme.lower() not in ('http', 'https') or not url.netloc or url.username is not None or url.password is not None:
            return None
        host = url.hostname
        _ = url.port  # 同时验证端口
        if not host or mask_text(host) != host or '%' in host or '\\' in url.netloc:
            return None
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if len(host) > 253 or not all(re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?', label)
                                          for label in host.split('.')):
                return None
        return host
    except (ValueError, TypeError):
        return None


_MISSING = object()


def _merged_settings(sources, env_key, top_key):
    """按设置层顺序合并：后出现（优先级更高）的层覆盖前面的层。"""
    env_value = top_value = _MISSING
    for scope, data in sources:
        if not isinstance(data, dict):
            continue
        nested = data.get('env')
        if isinstance(nested, dict) and env_key in nested:
            env_value = (nested[env_key], scope)
        if top_key is not None and top_key in data:
            top_value = (data[top_key], scope)
    return env_value, top_value


def _field(env_value, top_value, process_env, env_key, explicit, validate, *, uncertain):
    """按 Claude Code 实际优先级解析一项：显式参数 > 设置层 env > 父环境 > 设置顶层字段。"""
    if explicit is not None:
        value = validate(explicit)
        return dict(value=value, source='args' if value is not None else 'unknown',
                    state='estimated' if value is not None else 'unknown')
    if uncertain:
        return dict(value=None, source='unknown', state='unknown')
    raw = source = None
    if env_value is not _MISSING:
        if env_value[0]:
            raw, source = env_value
        elif top_value is not _MISSING:
            raw, source = top_value
    elif process_env.get(env_key):
        raw, source = process_env[env_key], 'env'
    elif top_value is not _MISSING:
        raw, source = top_value
    if raw is None:
        return dict(value=None, source='claude' if source is None else 'unknown', state='unknown')
    try:
        value = validate(raw)
    except (TypeError, ValueError):
        value = None
    return dict(value=value, source=source if value is not None else 'unknown',
                state='estimated' if value is not None else 'unknown')


def summarize(layers, extra, env, defaults, *, uncertain):
    """按 Claude Code 实际优先级合并启动预检快照；无法读取来源时保守标为未知。"""
    sources = [(layer.scope, layer.data) for layer in layers]
    if extra:
        sources.append(('settings', extra))
    model_env, model_top = _merged_settings(sources, 'ANTHROPIC_MODEL', 'model')
    host_env, _ = _merged_settings(sources, 'ANTHROPIC_BASE_URL', None)
    effort_env, effort_top = _merged_settings(sources, 'CLAUDE_CODE_EFFORT_LEVEL', 'effortLevel')
    result = {
        'model': _field(model_env, model_top, env, 'ANTHROPIC_MODEL', defaults[0], safe_model,
                        uncertain=uncertain),
        'host': _field(host_env, _MISSING, env, 'ANTHROPIC_BASE_URL', None, _host,
                       uncertain=uncertain),
        'effort': _field(effort_env, effort_top, env, 'CLAUDE_CODE_EFFORT_LEVEL', defaults[1], _effort,
                         uncertain=uncertain),
    }
    field_sources = {entry['source'] for entry in result.values() if entry['source'] != 'claude'}
    result['source'] = ('unknown' if 'unknown' in field_sources else
                        'mixed' if len(field_sources) > 1 else next(iter(field_sources), 'claude'))
    return result
