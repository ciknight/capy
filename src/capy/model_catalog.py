"""模型目录的封闭字段表；识别竞争配置不等于允许写入。"""
import re
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .session_preferences import EFFORT_LEVELS, validate_model, validate_profile_name, validate_public_text

TOKEN_KEY = 'ANTHROPIC_AUTH_TOKEN'
URL_KEY = 'ANTHROPIC_BASE_URL'
FAMILIES = ('opus', 'sonnet', 'haiku', 'fable')
OPTIONS = {
    'CLAUDE_CODE_AUTO_COMPACT_WINDOW': 'integer',
    'CLAUDE_CODE_MODEL_CAPABILITIES': 'mapping',
    'CLAUDE_CODE_SKIP_FAST_MODE_NETWORK_ERRORS': 'boolean',
}
# 旧版模板或快照可能出现的键：只用于识别父环境清理、旧快照撤销和诊断，不参与 profile 注入。
LEGACY_ENV = frozenset({'API_TIMEOUT_MS', 'ANTHROPIC_SMALL_FAST_MODEL'})
_COMPETING = frozenset({
    TOKEN_KEY, URL_KEY, 'ANTHROPIC_MODEL', 'CLAUDE_CODE_SUBAGENT_MODEL',
    'CLAUDE_CODE_EFFORT_LEVEL', 'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX',
    'CLAUDE_CODE_USE_FOUNDRY', 'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR',
    'CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR', 'CLAUDE_CODE_SKIP_BEDROCK_AUTH',
    'CLAUDE_CODE_SKIP_VERTEX_AUTH', 'CLAUDE_CODE_SKIP_FOUNDRY_AUTH',
    'CLAUDE_CODE_DISABLE_FAST_MODE', 'CLAUDE_CODE_DISABLE_1M_CONTEXT',
    'CLAUDE_CODE_MAX_OUTPUT_TOKENS', 'MAX_THINKING_TOKENS', 'CLAUDE_AUTOCOMPACT_PCT_OVERRIDE',
    'CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST', 'CLAUDE_CODE_CUSTOM_MODEL_OPTION',
    'CLAUDE_CODE_CUSTOM_MODEL_OPTION_NAME', 'CLAUDE_CODE_CUSTOM_MODEL_OPTION_DESCRIPTION',
    'CLAUDE_CODE_CUSTOM_MODEL_OPTION_SUPPORTED_CAPABILITIES', 'CLAUDE_CODE_MODEL',
    'CLAUDE_CODE_MODEL_NAME', 'CLAUDE_CODE_MODEL_DESCRIPTION', 'CLAUDE_CODE_MODEL_SUPPORTED_CAPABILITIES',
    'CLAUDE_CODE_BEDROCK_REGION', 'CLAUDE_CODE_VERTEX_REGION', 'CLAUDE_CODE_FOUNDRY_RESOURCE',
    'AWS_BEARER_TOKEN_BEDROCK',
    'ANTHROPIC_API_KEY', 'ANTHROPIC_CUSTOM_HEADERS', 'ANTHROPIC_BEDROCK_BASE_URL',
    'ANTHROPIC_VERTEX_BASE_URL', 'ANTHROPIC_FOUNDRY_BASE_URL', 'ANTHROPIC_FOUNDRY_API_KEY',
    'ANTHROPIC_FOUNDRY_RESOURCE', 'ANTHROPIC_SMALL_FAST_MODEL_AWS_REGION',
    'CLAUDE_CODE_API_KEY', 'CLAUDE_CODE_AUTH_TOKEN', 'CLAUDE_CODE_BASE_URL',
    'CLAUDE_CODE_SKIP_AUTH_LOGIN', 'CLAUDE_CODE_ENABLE_FAST_MODE', 'CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING',
    'CLAUDE_CODE_DISABLE_OPUS_1M', 'CLAUDE_CODE_DISABLE_SONNET_1M',
    'CLAUDE_CODE_DEFAULT_MODEL', 'CLAUDE_CODE_TASK_MODEL', 'CLAUDE_CODE_AUTO_COMPACT_PCT_OVERRIDE',
    'ANTHROPIC_VERTEX_PROJECT_ID', 'ANTHROPIC_VERTEX_REGION', 'ANTHROPIC_OAUTH_TOKEN',
    'ANTHROPIC_BEDROCK_API_KEY', 'ANTHROPIC_FOUNDRY_API_VERSION', 'ANTHROPIC_MODEL_NAME',
    'ANTHROPIC_MODEL_DESCRIPTION', 'ANTHROPIC_MODEL_SUPPORTED_CAPABILITIES', 'ANTHROPIC_DEFAULT_MODEL',
    'ANTHROPIC_API_URL', 'ANTHROPIC_ENDPOINT', 'ANTHROPIC_API_BASE', 'ANTHROPIC_API_BASE_URL',
    'ANTHROPIC_API_TOKEN', 'ANTHROPIC_TOKEN', 'ANTHROPIC_API_VERSION', 'ANTHROPIC_BETA',
    'ANTHROPIC_BEDROCK_REGION', 'ANTHROPIC_FOUNDRY_ENDPOINT', 'ANTHROPIC_VERTEX_ENDPOINT',
    'CLAUDE_CODE_USE_CUSTOM_PROVIDER', 'CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS',
})

# 原生 settings 的顶层字段不是环境变量。比如项目可能用 MODEL 表示业务对象，
# 也可能使用云厂商的命令行；关闭 Claude 的供应商开关不应清掉项目工具的配置。
MODEL_FIELDS = ('model', 'effortLevel', 'effort', 'apiKeyHelper', 'awsAuthRefresh',
                'awsCredentialExport', 'gcpAuthRefresh', 'forceLoginMethod', 'forceLoginOrgUUID',
                'modelOverrides', 'availableModels', 'modelSettings', 'modelPicker', 'fallbackModel',
                'fastMode', 'alwaysThinkingEnabled')


def model_key(key: str) -> bool:
    return isinstance(key, str) and (key.casefold() in _MODEL_FIELDS or model_env_key(key))


_MODEL_FIELDS = frozenset(k.casefold() for k in MODEL_FIELDS)


def model_env_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    key = key.upper()
    return (key in LEGACY_ENV or key in OPTIONS or key in _COMPETING or
            key.startswith(('ANTHROPIC_DEFAULT_', 'CLAUDE_CODE_OAUTH_',
                            'CLAUDE_CODE_MODEL_', 'VERTEX_REGION_CLAUDE_', 'CLAUDE_CODE_FOUNDRY_'))
            or re.fullmatch(r'(?:OPUS|SONNET|HAIKU|FABLE|SUBAGENT)_MODEL(?:_NAME|_DESCRIPTION|_SUPPORTED_CAPABILITIES)?', key) is not None)


@dataclass(frozen=True)
class ModelBundle:
    name: str
    connection: str
    model: str
    effort: str
    env: dict = field(repr=False)
    fingerprint: str = field(repr=False)


def _text(value):
    return (type(value) is str and bool(value.strip()) and
            not any(unicodedata.category(c).startswith('C') for c in value))


def _model(value):
    if validate_model(value) is None:
        raise ValueError('模型不能为空')
    return value


def _fields(data, required, optional=()):
    if type(data) is not dict or not required <= data.keys() or data.keys() - required - set(optional):
        raise ValueError('配置字段不符合 v2 格式')
    if 'version' in required and (type(data['version']) is not int or data['version'] != 2):
        raise ValueError('配置版本无效')


def validate_connection(data):
    _fields(data, {'url', 'token'})
    url, token = data['url'], data['token']
    if not _text(token) or any(c.isspace() for c in token):
        raise ValueError('必须提供完整令牌')
    if not _text(url) or re.search(r'[\s\\#@?]', url):
        raise ValueError('连接地址无效')
    try:
        parts = urlsplit(validate_public_text(url))
        if (parts.scheme not in ('https', 'http') or not parts.hostname or parts.port == 0
                or parts.netloc.endswith(':') or '%' in parts.netloc):
            raise ValueError()
    except ValueError:
        raise ValueError('连接地址无效') from None
    return data


def safe_url(value):
    parts = urlsplit(value)
    return f'{parts.scheme}://{parts.netloc}' + ('/…' if parts.path not in ('', '/') else '')


def validate_private(data):
    _fields(data, {'version', 'connections'})
    connections = data['connections']
    if type(connections) is not dict or not connections:
        raise ValueError('连接目录为空')
    for name, record in connections.items():
        validate_profile_name(name)
        validate_connection(record)
    return data


def validate_profile(data, *, stored=False):
    if type(data) is not dict:
        raise ValueError('配置字段不符合 v2 格式')
    if stored:
        # 已存文件按白名单读取：未知顶层字段和不在 OPTIONS 里的运行参数直接不读。
        keys = ('version', 'connection', 'model', 'families', 'models', 'effort', 'options')
        data = {key: data[key] for key in keys if key in data}
        if type(data.get('options')) is dict:
            data['options'] = {key: value for key, value in data['options'].items() if key in OPTIONS}
    _fields(data, {'version', 'connection', 'model'}, ('families', 'models', 'effort', 'options'))
    validate_profile_name(data['connection'])
    _model(data['model'])
    if 'effort' in data and data['effort'] not in EFFORT_LEVELS:
        raise ValueError('思考档位无效')
    families = data.get('families', {})
    options = data.get('options', {})
    _fields(families, set(), FAMILIES)
    _fields(options, set(), tuple(OPTIONS))
    models = data.get('models', [])
    if type(models) is not list:
        raise ValueError('模型列表必须为数组')
    for model in (*families.values(), *models):
        _model(model)
    for key, value in options.items():
        kind = OPTIONS[key]
        if (not _text(value) or (kind == 'integer' and not re.fullmatch(r'[0-9]*[1-9][0-9]*', value))
                or (kind == 'boolean' and value not in ('true', 'false'))):
            raise ValueError('模型参数无效')
        if kind == 'model':
            _model(value)
        elif kind == 'mapping':
            validate_public_text(value)
    return data


def model_options(profile):
    models = profile.get('models') or [profile.get('families', {}).get(f) for f in FAMILIES]
    seen = set()
    result = []
    for model in [profile['model'], *models]:
        if model and model not in seen:
            seen.add(model)
            result.append(dict(name=model, model=model))
    return result


def compile_env(profile, record):
    env = {TOKEN_KEY: record['token'], URL_KEY: record['url'], 'ANTHROPIC_MODEL': profile['model']}
    for family, model in profile.get('families', {}).items():
        env[f'ANTHROPIC_DEFAULT_{family.upper()}_MODEL'] = model
    env.update({key: value for key, value in profile.get('options', {}).items() if key in OPTIONS})
    return env
