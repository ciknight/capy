"""按启动目录核对原生来源；不将文件合并或推断托管进程的实际设置。"""
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from . import cc_switch, storage
from .cc_switch import SwitchError
from .secret_display import mask_text
from .settings_write import sign_version


KINDS = ('allow', 'ask', 'deny')
_PLUGIN = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*@[A-Za-z0-9][A-Za-z0-9_.-]*')
_LANGUAGE = re.compile(r'[\w -]{1,64}')
_EVENT = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,63}')
_TOOLS = frozenset('Bash PowerShell Read Edit Write Glob Grep WebFetch WebSearch Agent Task NotebookEdit Skill'.split())


def plugin_id(value):
    return isinstance(value, str) and len(value) <= 200 and bool(_PLUGIN.fullmatch(value)) and mask_text(value) == value


def language(value):
    return (isinstance(value, str) and bool(_LANGUAGE.fullmatch(value)) and value == value.strip()
            and mask_text(value) == value)


def rule_summary(rule):
    name = rule.partition('(')[0]
    return name if name in _TOOLS else '其他规则'


def parse_object(raw):
    try:
        obj = cc_switch._parse_json_raw(raw)
        if not isinstance(obj, dict):
            raise ValueError()
        # 拒绝非有限数字与无法往返编码的代理项。
        json.dumps(obj, allow_nan=False, ensure_ascii=False).encode()
        return obj
    except (ValueError, RecursionError):
        raise SwitchError(400, '配置不是有效的 JSON 对象') from None


def check_native_path(path):
    """逐级拒绝链接、重解析点和非目录祖先；末级文件还由 _read_snapshot 核验。"""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise SwitchError(400, '原生配置路径不明确')
    try:
        for parent in reversed(path.parents):
            info = parent.lstat()
            if storage.is_redirect(info) or not stat.S_ISDIR(info.st_mode):
                raise SwitchError(400, '原生配置目录不安全')
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        raise SwitchError(400, '原生配置目录不可访问') from None


def _owned(path):
    info = path.lstat()
    if storage.is_redirect(info) or info.st_uid != os.getuid():
        raise SwitchError(400, '项目来源不明确')
    return info


def _git_link(path):
    info = _owned(path)
    if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
        raise SwitchError(400, '项目来源不明确')
    raw, _ = cc_switch._read_snapshot(path)
    return raw.decode().rstrip('\r\n')


def _main_checkout(marker):
    text = _git_link(marker)
    if not text.startswith('gitdir: '):
        raise SwitchError(400, '工作树来源不明确')
    gitdir = Path(os.path.abspath(marker.parent / text[8:]))
    check_native_path(gitdir / 'gitdir')
    common = gitdir.parent.parent
    if (common.name != '.git' or gitdir.parent.name != 'worktrees'
            or Path(os.path.abspath(gitdir / _git_link(gitdir / 'commondir'))) != common
            or Path(os.path.abspath(gitdir / _git_link(gitdir / 'gitdir'))) != marker):
        raise SwitchError(400, '工作树来源不明确')
    for directory in (gitdir, gitdir.parent, common):
        _owned(directory)
    return common.parent


def project_dir(cwd):
    """local 写入目录：Windows 仅实际 cwd；其他平台核实 Git 根及工作树归属。"""
    path = Path(cwd)
    check_native_path(path / '.claude')
    try:
        if not path.is_dir():
            raise SwitchError(400, '项目目录不可用')
        if os.name == 'nt':
            return path
        for root in (path, *path.parents):
            marker = root / '.git'
            try:
                info = _owned(marker)
            except FileNotFoundError:
                continue
            _owned(root)
            if not stat.S_ISDIR(info.st_mode):
                root = _main_checkout(marker)
            _owned(root)
            if root == Path.home().resolve() or root == root.parent:
                raise SwitchError(400, '项目根不明确')
            return root
        return path
    except (OSError, ValueError, AttributeError):
        raise SwitchError(400, '项目来源不可核验') from None


def _validate(data):
    plugins = data.get('enabledPlugins', {})
    if not isinstance(plugins, dict) or any(not plugin_id(k) or type(v) is not bool for k, v in plugins.items()):
        return '插件来源不明确'
    if 'language' in data and not language(data['language']):
        return '语言设置无效'
    perms = data.get('permissions', {})
    if not isinstance(perms, dict) or any(not isinstance(perms.get(k, []), list) or
                                          not all(isinstance(r, str) for r in perms.get(k, [])) for k in KINDS):
        return '权限设置无效'
    hooks = data.get('hooks', {})
    if not isinstance(hooks, dict) or any(not _EVENT.fullmatch(k) or mask_text(k) != k or
                                          not isinstance(v, list) for k, v in hooks.items()):
        return 'Hook 设置无效'
    if not isinstance(data.get('env', {}), dict):
        return '环境变量设置无效'
    return None


def semantic_digest(value):
    """解析后配置内容的规范化摘要：忽略空白排版、文件时间戳与同内容重写。"""
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'),
                     allow_nan=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


@dataclass
class NativeLayer:
    scope: str
    path: Path
    data: dict = field(repr=False)
    version: str
    expected: object = field(default=None, repr=False)
    writable: bool = True
    digest: str = ''
    content_ok: bool = True

    @property
    def revision(self):
        return sign_version('native', self.scope, str(self.path), self.version)

    def public(self):
        data = self.data
        perms = data.get('permissions', {})
        return {'scope': self.scope, 'path': str(self.path), 'revision': self.revision,
                'writable': self.writable, 'plugins': dict(data.get('enabledPlugins', {})),
                'language': data.get('language'),
                'permissions': {k: [{'index': i, 'summary': rule_summary(r)}
                                    for i, r in enumerate(perms.get(k, []))] for k in KINDS}}


def _diagnostics(layers):
    """复用启动预检的识别范围；前缀匹配的任意后缀可能含秘密，不回显。"""
    from . import model_catalog as catalog
    from .cc_launch import _source_keys

    safe = (set(catalog.MODEL_FIELDS) | set(catalog.OPTIONS) | catalog._COMPETING |
            catalog.LEGACY_ENV | {'CLAUDE_CONFIG_DIR', 'env'} |
            {f'ANTHROPIC_DEFAULT_{family.upper()}_MODEL' for family in catalog.FAMILIES})
    for layer in layers:
        fields = {'_ccSwitchManaged'} if '_ccSwitchManaged' in layer.data else set()
        for _, field, _ in _source_keys(layer.scope, layer.data):
            prefix = 'env.' if field.startswith('env.') else ''
            fields.add(field if field[len(prefix):] in safe else prefix + '其他模型字段')
        for field in sorted(fields):
            yield dict(scope=layer.scope, path=str(layer.path), field=field)


@dataclass
class NativeLayers:
    layers: list
    issues: list
    fingerprint: str

    def plugin_enabled(self, full_id):
        if not self.issues:
            for layer in reversed(self.layers):
                plugins = layer.data.get('enabledPlugins', {})
                if full_id in plugins:
                    return plugins[full_id]
        return None

    def public(self, installed=()):
        values = {}
        for layer in self.layers:
            for pid, value in layer.data.get('enabledPlugins', {}).items():
                entry = values.setdefault(pid, dict(id=pid, user=None, project=None, local=None))
                if layer.writable:
                    entry[layer.scope] = value
                entry.update(enabled=value, source=layer.scope, source_path=str(layer.path),
                             source_writable=layer.writable)
        for pid in installed:
            if plugin_id(pid):
                values.setdefault(pid, dict(id=pid, user=None, project=None, local=None,
                                            enabled=None, source=None, source_path=None,
                                            source_writable=None))
        if self.issues:
            for entry in values.values():
                entry.update(enabled=None, source=None, source_path=None, source_writable=None)
        return {'layers': [layer.public() for layer in self.layers],
                'plugins': [values[k] for k in sorted(values)], 'issues': list(self.issues),
                'diagnostics': list(_diagnostics(self.layers))}


def read_layers(claude_dir, cwd):
    candidates = [('user', Path(claude_dir) / 'settings.json')]
    layers, issues = [], []
    if cwd:
        try:
            root = project_dir(cwd)
            actual = Path(cwd) / '.claude'
            candidates.append(('project', actual / 'settings.json'))
            if root != Path(cwd):
                candidates.append(('local', actual / 'settings.local.json'))
            candidates.append(('local', root / '.claude' / 'settings.local.json'))
        except SwitchError:
            issues.append('项目目录或来源不明确')
    # 从用户主目录等位置执行时，项目层的 settings.json 就是用户设置本身，只按用户层计一次。
    paths, seen = [], set()
    for scope, path in candidates:
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            paths.append((scope, path))
    for scope, path in paths:
        data, expected, version = {}, None, 'invalid'
        digest, content_ok = 'unreadable', False
        try:
            check_native_path(path)
            raw, expected = cc_switch._read_snapshot(path)
            version = json.dumps(expected)
            if raw is None:
                digest, content_ok = semantic_digest(data), True
            else:
                try:
                    data = parse_object(raw)
                except SwitchError:
                    issues.append(f'{scope}：配置路径不安全、不可读或内容无效')
                    data = {}
                    digest = 'invalid:' + expected[1]
                else:
                    problem = _validate(data)
                    if problem:
                        issues.append(f'{scope}：{problem}')
                        data = {}
                        digest = 'invalid:' + expected[1]
                    else:
                        digest, content_ok = semantic_digest(data), True
        except SwitchError:
            issues.append(f'{scope}：配置路径不安全、不可读或内容无效')
            data = {}
        writable = scope != 'local' or path == paths[-1][1]
        layers.append(NativeLayer(scope, path, data, version, expected, writable=writable,
                                  digest=digest, content_ok=content_ok))
    versions = [(x.scope, str(x.path), x.version) for x in layers]
    fingerprint = hashlib.sha256(json.dumps([versions, issues]).encode()).hexdigest()
    return NativeLayers(layers, issues, fingerprint)
