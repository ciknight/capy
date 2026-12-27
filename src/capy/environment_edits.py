"""工作环境只改选定叶子；模板另存，不参与启动。"""
import copy
import re

from . import cc_switch, commands, native_settings as native
from .cc_switch import SwitchError
from .secret_display import mask_text
from .settings_write import preview_ticket, verify_ticket, write_native
from .terminal_snapshot import settle_pending, snapshot_version


_FIELDS = {'plugin': {'id', 'value'}, 'language': {'value'},
           'permission_add': {'kind', 'rule'}, 'permission_remove': {'kind', 'index', 'revision'},
           'hook_remove': {'event', 'index', 'revision'}, 'template_apply': {'items', 'overwrite'}}


def _require(valid):
    if not valid:
        raise SwitchError(400, '环境操作或模板字段无效')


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
    return layers.public()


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
    if action in ('plugin', 'language'):
        value = op['value']
        if action == 'plugin':
            key = op['id']
            _require(native.plugin_id(key) and (value is None or type(value) is bool))
            fields = data.get('enabledPlugins', {}) if value is None else data.setdefault('enabledPlugins', {})
            label = '插件 ' + key
        else:
            _require(value is None or native.language(value))
            key, fields, label = 'language', data, '语言'
        if value is None:
            fields.pop(key, None)
            return [label + '：继承']
        fields[key] = value
        if action == 'plugin':
            return [label + ('：启用' if value else '：禁用')]
        return [label + '：' + value]
    if action == 'hook_remove':
        key = op['event']
        _require(isinstance(key, str) and key in data.get('hooks', {}))
        entries = data['hooks'][key]
    else:
        key = op['kind']
        _require(key in native.KINDS)
        if action == 'permission_add':
            _append(data, key, _rule(op['rule']))
            return [f'添加 {key} 权限规则']
        entries = data.get('permissions', {}).get(key, [])
    index = op['index']
    _require(type(index) is int and 0 <= index < len(entries))
    del entries[index]
    return [f'移除 {key} 第 {index + 1} 项']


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
    if operation['action'] in ('permission_remove', 'hook_remove') and operation['revision'] != layer.revision:
        raise SwitchError(409, '该层设置已变化，请刷新后重新选择条目')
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
