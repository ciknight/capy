"""工作环境只改选定叶子；模板另存，不参与启动。"""
import copy
import re

from . import cc_switch, commands, native_settings as native, storage
from .cc_switch import SwitchError
from .secret_display import mask_text
from .settings_write import preview_ticket, verify_ticket, write_native
from .terminal_snapshot import settle_pending, snapshot_version


_FIELDS = {'plugin': {'id', 'value'}, 'language': {'value'},
           'template_apply': {'items', 'overwrite'}}


def _require(valid, message='环境操作或模板字段无效'):
    if not valid:
        raise SwitchError(400, message)


def _rule(value):
    _require(isinstance(value, str) and 0 < len(value) <= 4096 and value.isprintable()
             and value == value.strip() and mask_text(value) == value
             and not re.search(r'(?i)(token|password|secret|api[_-]?key|authorization)\s*[:=]', value))
    return value


def _template(cc):
    path = cc.config_dir / 'base.json'
    raw, expected = cc_switch._read_snapshot(path)
    data = native.parse_object(raw) if raw is not None else {'version': 2}
    _require(type(data.get('version')) is int and data['version'] == 2 and
             set(data) <= {'version', 'enabledPlugins', 'language', 'permissions'})
    _require(native._validate(data) is None and set(data.get('permissions', {})) <= set(native.KINDS))
    revision = preview_ticket(cc, path, expected, 'template')
    rules = {}
    content = {'version': 2, 'enabledPlugins': data.get('enabledPlugins', {}), 'permissions': {}}
    if 'language' in data:
        content['language'] = data['language']
    for kind in native.KINDS:
        entries = content['permissions'][kind] = []
        for index, rule in enumerate(data.get('permissions', {}).get(kind, [])):
            key = preview_ticket(cc, path, revision, [kind, index])
            rules[kind, key] = rule
            entries.append({'id': key, 'summary': native.rule_summary(rule)})
    return {'content': content, 'revision': revision}, rules, expected


def template_get(cc):
    return _template(cc)[0]


def template_save(cc, content, revision):
    _require(isinstance(content, dict) and set(content) <= {'version', 'enabledPlugins', 'language', 'permissions'}
             and type(content.get('version')) is int and content['version'] == 2)
    perms = content.get('permissions', {})
    _require(isinstance(perms, dict) and set(perms) <= set(native.KINDS))
    with cc._with_lock():
        old, rules, expected = _template(cc)
        if revision != old['revision']:
            raise SwitchError(409, '模板已变化，请刷新后重试')
        data = dict(content, permissions={})
        if data.get('language') is None:
            data.pop('language', None)
        for kind, entries in perms.items():
            _require(isinstance(entries, list))
            values = data['permissions'][kind] = []
            for entry in entries:
                if isinstance(entry, dict):
                    _require(set(entry) == {'id'} and isinstance(entry['id'], str) and
                             (kind, entry['id']) in rules)
                    values.append(rules.pop((kind, entry['id'])))
                else:
                    values.append(_rule(entry))
        _require(native._validate(data) is None)
        path = cc.config_dir / 'base.json'
        cc_switch.check_git_target(path)
        if expected is not None:
            raw, current = cc_switch._read_snapshot(path)
            if current != expected:
                raise SwitchError(409, '模板已变化，请刷新后重试')
            cc_switch._backup(cc.config_dir, path, raw)
        cc_switch._write_json(path, data, expected=expected, verify=lambda: cc_switch.check_git_target(path))
        return template_get(cc)


def environment_view(cc, cwd, *, layers=None):
    if layers is None:
        layers = native.read_layers(cc.claude_dir, cwd)
    return layers.public(commands.installed_plugin_ids(cc.claude_dir))


def _user_settings_path(cc):
    return cc.claude_dir / 'settings.json'


def _user_settings_parts(cc, expected):
    return str(cc.claude_dir), expected


def user_settings_get(cc):
    """只读用户全局 settings.json 原文，供纯文本编辑。"""
    path = _user_settings_path(cc)
    native.check_native_path(path)
    raw, expected = cc_switch._read_snapshot(path)
    try:
        text = '' if raw is None else raw.decode('utf-8')
    except UnicodeDecodeError:
        raise SwitchError(409, '设置文件不是 UTF-8 文本') from None
    revision = preview_ticket(cc, str(path), _user_settings_parts(cc, expected), 'user-settings')
    return dict(path=str(path), text=text, exists=raw is not None, revision=revision)


def user_settings_save(cc, text, revision):
    """校验为 JSON 对象后按原文原子写回用户全局 settings.json。"""
    _require(isinstance(text, str) and '\0' not in text, '设置内容无效')
    raw = text.encode('utf-8')
    _require(len(raw) <= 1024 * 1024, '设置内容过大')
    try:
        native.parse_object(raw)
    except SwitchError:
        raise SwitchError(400, '设置内容不是有效的 JSON 对象') from None
    path = _user_settings_path(cc)
    with cc._with_lock():
        native.check_native_path(path)
        current, expected = cc_switch._read_snapshot(path)
        verify_ticket(cc, revision, str(path), _user_settings_parts(cc, expected), 'user-settings')
        if current == raw:
            return dict(changed=False, target=str(path))

        def verify_sources():
            native.check_native_path(path)
            cc_switch.check_git_target(path)
            cc_switch._verify_snapshot(path, expected, '设置文件已变化，请刷新后重试')

        if current is not None:
            cc_switch._backup(cc.config_dir, path, current)
        try:
            storage.write_settings(path, raw, before_replace=verify_sources, stage_path=cc_switch.git_stage_path)
        except storage.UnsafePath:
            raise SwitchError(400, '设置文件路径或权限不安全') from None
        except OSError:
            raise SwitchError(500, '设置文件保存失败，请检查目录权限或磁盘空间') from None
    return dict(changed=True, target=str(path))


def _append(data, kind, rule):
    rules = data.setdefault('permissions', {}).setdefault(kind, [])
    if rule not in rules:
        rules.append(rule)
        return True
    return False


def _apply(data, operation, template, rules):
    items, overwrite = operation['items'], operation['overwrite']
    _require(operation['scope'] == 'user' and type(overwrite) is bool and isinstance(items, list)
             and all(isinstance(i, str) for i in items) and len(set(items)) == len(items))
    changes = []
    seen = {}
    for item in items:
        if item == 'language' and item in template:
            if (overwrite or item not in data) and data.get(item) != template[item]:
                data[item] = template[item]
                changes.append('设置语言')
        elif item.startswith('plugin:') and item[7:] in template['enabledPlugins']:
            pid = item[7:]
            plugins = data.setdefault('enabledPlugins', {})
            value = template['enabledPlugins'][pid]
            if (overwrite or pid not in plugins) and plugins.get(pid) != value:
                plugins[pid] = value
                changes.append(f'插件 {pid}：' + ('启用' if value else '禁用'))
        elif item.startswith('permission:'):
            parts = item.split(':')
            _require(len(parts) == 3 and tuple(parts[1:]) in rules)
            _, kind, key = parts
            entries = data.setdefault('permissions', {}).setdefault(kind, [])
            if kind not in seen:
                seen[kind] = set(entries)
            rule = rules[kind, key]
            if rule not in seen[kind]:
                seen[kind].add(rule)
                entries.append(rule)
                changes.append(f'追加 {kind} 权限规则')
        else:
            raise SwitchError(400, '模板选项无效或已变化')
    return changes


def _edit(data, op):
    action = op['action']
    value = op['value']
    if action == 'plugin':
        key = op['id']
        _require(native.plugin_id(key) and (value is None or type(value) is bool))
        fields = data.get('enabledPlugins', {}) if value is None else data.setdefault('enabledPlugins', {})
        label = '插件 ' + key
        if value is None:
            fields.pop(key, None)
            return [label + '：继承']
        fields[key] = value
        return [label + ('：启用' if value else '：禁用')]
    _require(action == 'language' and (value is None or native.language(value)))
    if value is None:
        data.pop('language', None)
        return ['语言：继承']
    data['language'] = value
    return ['语言：' + value]


def environment_change(cc, cwd, operation, *, ticket=None):
    _require(isinstance(operation, dict) and isinstance(operation.get('action'), str))
    action, scope = operation['action'], operation.get('scope')
    _require(action in _FIELDS and scope in ('user', 'project', 'local') and
             set(operation) == {'scope', 'action'} | _FIELDS[action])
    if ticket is None:
        return _change(cc, cwd, operation, None)
    with cc._with_lock():
        return _change(cc, cwd, operation, ticket)


def _change(cc, cwd, operation, ticket):
    layers = native.read_layers(cc.claude_dir, cwd)
    layer = next((x for x in reversed(layers.layers) if x.scope == operation['scope']), None)
    if layers.issues or layer is None:
        raise SwitchError(409, '原生配置来源不可核验，请先检查设置文件')
    versions = [str(cwd or ''), layers.fingerprint]
    if operation['action'] == 'template_apply':
        template, rules, _ = _template(cc)
        versions.append(template['revision'])
    target = str(layer.path)
    tracked = layer.scope in ('user', 'local')
    if tracked:
        record_version = snapshot_version(cc, layer.path)
        versions.append(record_version)
    if ticket is not None:
        verify_ticket(cc, ticket, target, versions, operation)
    data = copy.deepcopy(layer.data)
    if operation['action'] == 'template_apply':
        changes = _apply(data, operation, template['content'], rules)
    else:
        changes = _edit(data, operation)
    changed = data != layer.data
    if ticket is None:
        warnings = ['共享文件可能影响团队，请确认不含敏感内容'] if layer.scope == 'project' else []
        return dict(target=target, changes=changes if changed else [], warnings=warnings,
                    ticket=preview_ticket(cc, target, versions, operation))
    if tracked:
        record_version = settle_pending(cc, layer.path, layer.expected, record_version)
    if changed:
        def verify_sources():
            if tracked and snapshot_version(cc, layer.path) != record_version:
                raise SwitchError(409, '终端快照已变化，请重新预览')
            if native.read_layers(cc.claude_dir, cwd).fingerprint != layers.fingerprint:
                raise SwitchError(409, '原生配置已变化，请重新预览')
            if operation['action'] == 'template_apply' and template_get(cc)['revision'] != template['revision']:
                raise SwitchError(409, '模板已变化，请重新预览')

        write_native(cc, layer.path, data, layer.expected, sensitive=False, verify_sources=verify_sources)
        commands.invalidate_commands(cc.claude_dir)
    return dict(changed=changed, target=target)
