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


def summarize(layers, extra, env, defaults, *, uncertain):
    """只合并可确定的同名字段；竞争来源不推测优先级。"""
    fields = {'model': ('model', 'ANTHROPIC_MODEL', safe_model),
              'host': (None, 'ANTHROPIC_BASE_URL', _host),
              'effort': ('effortLevel', 'CLAUDE_CODE_EFFORT_LEVEL', _effort)}
    merged = {}
    sources = [(layer.scope, layer.data) for layer in layers]
    sources.append(('settings', extra))
    for scope, data in sources:
        for key in ('model', 'effortLevel'):
            if key in data:
                merged[key] = (data[key], scope)
        nested = data.get('env', {})
        if isinstance(nested, dict):
            for key in ('ANTHROPIC_MODEL', 'ANTHROPIC_BASE_URL', 'CLAUDE_CODE_EFFORT_LEVEL'):
                if key in nested:
                    merged[key] = (nested[key], scope)

    result = {}
    for name, (top, envkey, validate) in fields.items():
        explicit = defaults[0 if name == 'model' else 1] if name != 'host' else None
        candidates = [merged[k] for k in (top, envkey) if k is not None and k in merged]
        if envkey in env:
            candidates.append((env[envkey], 'env'))
        if explicit is not None:
            candidates = [(explicit, 'args')]
        elif uncertain or any(raw != candidates[0][0] for raw, _ in candidates[1:]):
            result[name] = dict(value=None, source='unknown', state='unknown')
            continue
        if not candidates:
            result[name] = dict(value=None, source='claude', state='unknown')
            continue
        # 终端快照同时写 model 与 env.ANTHROPIC_MODEL；同值并不构成冲突。
        raw, source = candidates[0]
        if any(origin != source for _, origin in candidates[1:]):
            source = 'mixed'
        value = validate(raw)
        result[name] = dict(value=value, source=source if value is not None else 'unknown',
                            state='estimated' if value is not None else 'unknown')
    sources = {entry['source'] for entry in result.values() if entry['source'] != 'claude'}
    result['source'] = ('unknown' if 'unknown' in sources else
                        'mixed' if len(sources) > 1 else next(iter(sources), 'claude'))
    return result
