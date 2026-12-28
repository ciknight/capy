"""Capy profile 启动辅助：临时 settings 文件与配置解析。

profile patch 只留在服务端内存和权限受限的临时文件里，对外只暴露 profile 名、
模型名与 effort 档位；临时文件在进程结束或服务退出时清理。
"""
import atexit
import copy
import hashlib
import json
import os
import re
import stat
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Optional

from .native_settings import parse_object, read_layers, check_native_path, semantic_digest
from .model_catalog import MODEL_FIELDS, model_env_key
from .secret_display import mask_text
from .cc_switch import SwitchError, check_git_target, git_stage_path, _read_snapshot
from .session_preferences import UNSET, validate_effort, validate_model
from . import config, storage, util

READ_SETTINGS_ERROR = "无法读取 --claude-args 的 --settings 配置"

_LIVE_SETTINGS = set()
_LIVE_LOCK = threading.Lock()


@dataclass(repr=False)
class LaunchPlan:
    """仅供启动方使用，禁止将参数、环境、临时配置及指纹投影到浏览器。"""
    profile: Optional[str]
    model: Optional[str]
    effort: Optional[str]
    args: list
    settings: Optional[dict]
    env: dict
    fingerprint: str
    host_fingerprint: str
    warnings: list = field(default_factory=list)
    default_effort: Optional[str] = None
    bundle_fingerprint: Optional[str] = None

    def public(self):
        return {"profile": mask_text(self.profile) if self.profile else None,
                "model": mask_text(self.model) if self.model else None, "effort": self.effort,
                "warnings": list(self.warnings)}


def _take_flags(args, names):
    cleaned, values = [], {}
    it = iter(args)
    for arg in it:
        if arg == '--':
            cleaned.extend([arg, *it])
            break
        name, sep, value = arg.partition('=')
        if name not in names:
            cleaned.append(arg)
            continue
        if not sep:
            value = next(it, '')
        if not value.strip() or value.startswith('-'):
            raise SwitchError(400, f'{name} 缺少有效参数')
        values.setdefault(name, []).append(value)
    return cleaned, values


def strip_settings_args(args):
    """仅处理参数区；保留 -- 后的提示词。"""
    cleaned, flags = _take_flags(args, {'--settings'})
    return cleaned, flags.get('--settings', [])


def _check_keys(data):
    if isinstance(data, dict):
        for key, value in data.items():
            if key in ('__proto__', 'constructor', 'prototype'):
                raise ValueError()
            _check_keys(value)
    elif isinstance(data, list):
        for value in data:
            _check_keys(value)


def _read_extra(value):
    if value is None:
        return {}, None
    try:
        if value.lstrip().startswith('{'):
            raw, version = value.encode('utf-8'), None
        else:
            # 服务静态参数和终端参数都相对于各自调用进程，而非子进程 cwd。
            path = Path(value).expanduser()
            if not path.is_absolute():
                path = Path.cwd() / path
            check_native_path(path)
            raw, identity = _read_snapshot(path)
            version = (str(path), identity)
        data = parse_object(raw)
        _check_keys(data)
        if not isinstance(data.get('env', {}), dict):
            raise ValueError()
        return data, version
    except Exception:
        raise SwitchError(400, READ_SETTINGS_ERROR) from None


# 同名且精确大小写的键才可被覆盖；竞争认证、辅助命令和路由开关不可混用。
_TOP_FIELDS = MODEL_FIELDS + ('CLAUDE_CONFIG_DIR', 'env')


def _source_keys(scope, data):
    """预先筛出需检查的字段，并保留原始拼写用于精确覆盖判断。"""
    for key in data:
        field = next((k for k in _TOP_FIELDS if k.casefold() == key.casefold()), None)
        if field == 'env' and key == 'env':
            continue
        if field or model_env_key(key.upper()):
            yield scope, field or key.upper(), key
    env = data.get('env', {})
    if not isinstance(env, dict):
        yield scope, 'env', None
        return
    for key in env:
        upper = key.upper()
        if upper == 'CLAUDE_CONFIG_DIR' or model_env_key(upper):
            yield scope, 'env.' + upper, key


def _source_checks(extra):
    """原生设置层按常规优先级叠加，只检查显式 --settings 是否另带模型字段。"""
    if extra is not None:
        yield from _source_keys('--settings', extra)


def _check_sources(checks, issues):
    if issues:
        raise SwitchError(409, '无法核验原生设置，请检查用户、项目和本地设置文件')
    conflicts = [f'{scope}: {field}' for scope, field, key in checks]
    if conflicts:
        detail = mask_text('；'.join(conflicts))
        raise SwitchError(409, '模型配置冲突，请检查或撤销对应设置：' + detail)


def _append_hook(settings, hook, layers):
    """仅在临时配置中替换可确认归属的问答命令，不启用已禁用的 Hooks。"""
    if hook is None:
        return []
    warning = ['无法合并或已禁用 Hooks，跳过 AskUserQuestion 注册']
    if any(data.get('disableAllHooks') or data.get('allowManagedHooksOnly')
           for data in [settings, *(layer.data for layer in layers)]):
        return warning
    hooks = settings.get('hooks', {})
    if not isinstance(hooks, dict):
        return warning
    pre = hooks.get('PreToolUse', [])
    if not isinstance(pre, list):
        return warning
    kept = []
    for rule in pre:
        if (isinstance(rule, dict) and rule.get('matcher') == 'AskUserQuestion'
                and isinstance(rule.get('hooks'), list) and rule['hooks']):
            rule['hooks'] = [item for item in rule['hooks'] if not util._is_own_hook(item)]
            if not rule['hooks']:
                continue
        kept.append(rule)
    pre = kept
    for rule in hook['hooks']['PreToolUse']:
        if rule not in pre:
            pre.append(copy.deepcopy(rule))
    hooks['PreToolUse'] = pre
    settings['hooks'] = hooks
    return []


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _insert(args, *flags):
    index = args.index('--') if '--' in args else len(args)
    return args[:index] + list(flags) + args[index:]


@dataclass(frozen=True, repr=False)
class _LaunchContext:
    """单次请求内部的只读快照；不向调用方暴露或持久化来源内容。"""
    _key: tuple
    _cleaned: tuple
    _unsupported: bool
    _defaults: tuple
    _has_settings: bool
    _extra: dict
    _active: tuple
    _issues: tuple
    _checks: tuple
    _env: Mapping
    _profile_env: Mapping
    _profile_env_digest: str
    _base: str
    _source_fingerprint: str


def _parse_args(args):
    flags = {'--settings', '--model', '--effort', '--setting-sources'}
    cleaned, values = _take_flags(args, flags)
    if any(len(v) != 1 for v in values.values()):
        raise SwitchError(400, '启动配置参数不能重复')
    values = {k: v[0] for k, v in values.items()}
    sources = values.get('--setting-sources', 'user,project,local').split(',')
    if (len(set(sources)) != len(sources) or not set(sources) <= {'user', 'project', 'local'}):
        raise SwitchError(400, '无法确认 --setting-sources 指定的来源')
    end = cleaned.index('--') if '--' in cleaned else len(cleaned)
    unsupported = any(arg.partition('=')[0].lower() in {
            '--settings', '--setting-sources', '--settings-sources', '--config-dir',
            '--managed-settings', '--model', '--effort', '--fallback-model', '--agents',
            '--agent', '--plugin-dir', '--plugin-url', '--bare', '--no-settings',
            '--no-setting-sources'} for arg in cleaned[:end])
    if '--setting-sources' in values:
        cleaned = _insert(cleaned, '--setting-sources=' + values['--setting-sources'])
    try:
        model = validate_model(values.get('--model'))
        effort = validate_effort(values['--effort']) if '--effort' in values else None
    except ValueError:
        raise SwitchError(400, '模型或思考档位无效') from None
    return cleaned, unsupported, sources, values.get('--settings'), (model, effort)


def launch_defaults(args):
    """只解析静态参数，不读取 settings 或模型库。"""
    return _parse_args(args)[-1]


def _effective_plugins(layers):
    """按层顺序合并 enabledPlugins；被高层覆盖的插件开关变化不影响生效配置。"""
    plugins = {}
    for layer in layers:
        if not layer.content_ok or not isinstance(layer.data, dict):
            continue
        values = layer.data.get('enabledPlugins')
        if isinstance(values, dict):
            plugins.update(values)
    return plugins


def _layer_digest(layer, *, bundle=None, default_effort=None):
    """计算单个原生层对启动指纹的贡献：插件按合并后生效值单列，profile 覆盖字段剔除。"""
    if not layer.content_ok:
        return layer.digest
    data = layer.data
    if not isinstance(data, dict) or not data:
        return layer.digest
    filtered = dict(data)
    filtered.pop('enabledPlugins', None)
    env = filtered.get('env')
    if isinstance(env, dict):
        if bundle is not None:
            overridden = set(bundle.env) | {'ANTHROPIC_MODEL'}
            if default_effort is not None:
                overridden.add('CLAUDE_CODE_EFFORT_LEVEL')
            if os.name == 'nt':
                overridden = {str(k).upper() for k in overridden}
                kept = {k: v for k, v in env.items()
                        if not (isinstance(k, str) and k.upper() in overridden)}
            else:
                kept = {k: v for k, v in env.items() if k not in overridden}
        else:
            kept = env
        if kept:
            filtered['env'] = kept
        else:
            filtered.pop('env', None)
    if bundle is not None:
        filtered.pop('model', None)
        if default_effort is not None:
            filtered.pop('effortLevel', None)
    return semantic_digest(filtered)


def launch_context(cc, *, cwd, args, layers=None):
    """同一配置根、工作目录和参数下，各候选共用一次来源读取。"""
    key = (str(cc.claude_dir), str(cwd), tuple(args))
    cleaned, unsupported, sources, settings, defaults = _parse_args(key[2])
    extra, _ = _read_extra(settings)
    if layers is None:
        layers = read_layers(cc.claude_dir, cwd)
    active = [layer for layer in layers.layers if layer.scope in sources]
    issues = [issue for issue in layers.issues
              if issue.partition('：')[0] not in {'user', 'project', 'local'} - set(sources)]
    env = util.child_env(cwd, claude_dir=cc.claude_dir)
    profile_env = {k: v for k, v in env.items() if not model_env_key(k.upper())}
    profile_env_digest = _digest(profile_env)
    base = _digest([str(cwd), cleaned, extra, issues, _effective_plugins(active)])
    source_fingerprint = _digest([base,
                                  [(layer.scope, str(layer.path), _layer_digest(layer))
                                   for layer in active],
                                  _digest(env)])
    return _LaunchContext(key, tuple(cleaned), unsupported, defaults, settings is not None, extra,
                          tuple(active), tuple(issues), tuple(_source_checks(extra)),
                          MappingProxyType(env), MappingProxyType(profile_env), profile_env_digest,
                          base, source_fingerprint)


def native_preview(context):
    """仅使用预检已读取的来源快照，不更改实际启动。"""
    from . import launch_preview
    return launch_preview.summarize(context._active, context._extra, context._env,
                                    context._defaults,
                                    uncertain=bool(context._issues or context._unsupported))


def resolve_launch(cc, *, cwd, choice, args, effort=None, terminal=False, hook=None,
                   context=None, bundle=UNSET):
    """无写入预检；只对选中的连接与实际加载的来源取指纹。"""
    profile = choice['profile']
    if bundle is UNSET:
        bundle = cc.bundle(profile) if profile is not None else None
    if (profile is None) != (bundle is None) or (bundle is not None and bundle.name != profile):
        raise SwitchError(400, '模型配置与选择不一致')
    if context is None:
        context = launch_context(cc, cwd=cwd, args=args)
    elif context._key != (str(cc.claude_dir), str(cwd), tuple(args)):
        raise SwitchError(400, '启动上下文与当前请求不一致')
    cleaned = list(context._cleaned)
    if bundle:
        if context._unsupported:
            raise SwitchError(400, '含未支持的模型或设置来源参数')
        _check_sources(context._checks, context._issues)
    env = dict(context._profile_env if bundle else context._env)
    try:
        static_model, static_effort = context._defaults
        selected = validate_model(choice.get('model'))
        default_model = (bundle.model if bundle else None) or static_model
        default_effort = (bundle.effort if bundle else None) or static_effort
        model = (static_model if terminal else None) or selected or default_model
        level = (static_effort if terminal else None) or (
            validate_effort(effort) if effort is not None else default_effort)
    except ValueError:
        raise SwitchError(400, '模型或思考档位无效') from None
    source = context._source_fingerprint
    if bundle:
        layers_sig = [(layer.scope, str(layer.path),
                       _layer_digest(layer, bundle=bundle, default_effort=default_effort))
                      for layer in context._active]
        source = _digest([context._base, layers_sig, context._profile_env_digest])
    base = [source, profile, bundle.fingerprint if bundle else None, default_model, default_effort]
    host_fingerprint = _digest(base)
    fingerprint = _digest([host_fingerprint, choice, model, level])
    settings = copy.deepcopy(context._extra)
    if bundle:
        settings.setdefault('env', {}).update(bundle.env)
        settings['env']['ANTHROPIC_MODEL'] = model
    warnings = _append_hook(settings, hook, context._active)
    if model:
        cleaned = _insert(cleaned, '--model=' + model)
    if level:
        cleaned = _insert(cleaned, '--effort=' + level)
    if not settings and not context._has_settings:
        settings = None
    return LaunchPlan(profile, model, level, cleaned, settings, env,
                      fingerprint, host_fingerprint, warnings, default_effort=default_effort,
                      bundle_fingerprint=bundle.fingerprint if bundle else None)


def materialize(plan, claude_dir):
    """不再读配置；只把核验过的计划写成一份私有文件。"""
    temp = None
    try:
        args, env = list(plan.args), dict(plan.env)
        if plan.settings is not None:
            temp = write_temp_settings(plan.settings, claude_dir=claude_dir)
            args = _insert(args, '--settings', str(temp))
        return args, env, temp
    except Exception:
        remove_temp_settings(temp)
        raise SwitchError(500, '无法创建私有临时设置文件') from None


def _settings_dir(claude_dir=None):
    return config.capy_root(claude_dir) / "runtime" / "settings"


def write_temp_settings(settings, *, claude_dir=None):
    """把合并后的 settings 写入私有临时文件并登记；进程退出时兜底清理。"""
    temp = _settings_dir(claude_dir) / f"env-{os.getpid()}-{uuid.uuid4().hex}.json"
    storage.check_private_dir(temp.parent)
    check_git_target(temp)
    storage.write_private(temp, json.dumps(settings, ensure_ascii=False).encode("utf-8"),
                          stage_path=git_stage_path)
    with _LIVE_LOCK:
        _LIVE_SETTINGS.add(temp)
    return temp


def remove_temp_settings(path):
    """best-effort 删除临时文件并从存活集合移除；不抛异常。"""
    if path is None:
        return
    target = Path(path)
    with _LIVE_LOCK:
        _LIVE_SETTINGS.discard(target)
    try:
        if storage.check_private_dir(target.parent) is not None:
            target.unlink()
    except OSError:
        pass


def _cleanup_live_settings():
    with _LIVE_LOCK:
        paths = list(_LIVE_SETTINGS)
        _LIVE_SETTINGS.clear()
    for path in paths:
        remove_temp_settings(path)


atexit.register(_cleanup_live_settings)


def sweep_stale_settings(max_age_seconds=86400):
    """删除临时目录里 mtime 超过阈值的普通文件；返回删除数量，异常吞掉。"""
    deleted = 0
    try:
        folder = storage.check_private_dir(_settings_dir())
        if folder is None:
            return 0
        cutoff = time.time() - max_age_seconds
        for entry in folder.iterdir():
            if not re.fullmatch(r"env-[0-9]+-[0-9a-f]{32}\.json", entry.name):
                continue
            try:
                st = entry.lstat()
                if storage.is_redirect(st) or not stat.S_ISREG(st.st_mode) or st.st_mtime >= cutoff:
                    continue
                entry.unlink()
                deleted += 1
            except OSError:
                continue
    except (OSError, RuntimeError):
        return deleted
    return deleted


# ---------- 配置解析辅助 ----------

def _norm(path):
    try:
        return os.path.normcase(os.path.normpath(str(path)))
    except (TypeError, ValueError):
        return str(path)


def normalized_project_map(pmap):
    """把 Monitor.project_map() 的结果归一化为 {归一化 cwd: 项目根}，供单次请求复用。"""
    if not isinstance(pmap, dict) or not pmap:
        return {}
    roots = {}
    for key, value in pmap.items():
        if not isinstance(key, str) or not isinstance(value, str) or not value:
            continue
        normalized = _norm(key)
        if normalized:
            roots[normalized] = value
    return roots


def project_root_from_roots(roots, cwd):
    """用已归一化的项目根映射解析 cwd；沿父目录向上找最深的匹配（与原最长匹配一致）。"""
    if not cwd or not isinstance(cwd, str):
        return ""
    root = util.project_root(cwd)
    if not isinstance(roots, dict) or not roots:
        return root
    target = _norm(root)
    prefix = target
    while prefix:
        value = roots.get(prefix)
        if value:
            return value
        parent = os.path.dirname(prefix)
        if parent == prefix or not parent:
            break
        prefix = parent
    return root


def project_root_cwd(mon, cwd, roots=None):
    """把会话 cwd 归并到项目根（worktree / 子目录 / 已有项目映射），空 cwd 返回空串。

    roots 是 normalized_project_map(mon.project_map()) 的结果；请求循环里预先算一次传入，
    避免每个会话都重算整张项目映射。未传入时优先走 Monitor.project_root_for（锁内快照），
    兼容只提供 project_map 的测试替身。
    """
    if not cwd or not isinstance(cwd, str):
        return ""
    if roots is None:
        resolver = getattr(mon, "project_root_for", None)
        if callable(resolver):
            try:
                resolved = resolver(cwd)
            except Exception:
                resolved = None
            if isinstance(resolved, str) and resolved:
                return resolved
            return util.project_root(cwd)
        project_map = getattr(mon, "project_map", None)
        try:
            pmap = project_map() if callable(project_map) else {}
        except Exception:
            pmap = {}
        roots = normalized_project_map(pmap)
    return project_root_from_roots(roots, cwd)
