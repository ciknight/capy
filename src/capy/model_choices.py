"""选择、模型和绑定一起提交。会话的空继承记录保留为水位，阻止迟到的 SID 回填。"""
import hashlib
import json

from .cc_switch import SwitchError, _read_snapshot, _write_json
from .session_preferences import UNSET, default_project_key, validate_model, validate_profile_name, validate_project_key


_EMPTY = {'mode': 'inherit', 'profile': None, 'model': None, 'bound_profile': None}
_CONFLICT = '模型选择已变化，请刷新后重试'


def _record(value, *, stored=False):
    if not isinstance(value, dict) or set(value) - _EMPTY.keys() or 'mode' not in value:
        raise ValueError('模型选择无效')
    if (stored and set(value) != _EMPTY.keys()) or (not stored and 'bound_profile' in value):
        raise ValueError('模型绑定由服务端生成')
    item = {**_EMPTY, **value}
    if item['mode'] not in ('inherit', 'native', 'profile'):
        raise ValueError('模型选择模式无效')
    if item['mode'] == 'profile':
        validate_profile_name(item['profile'])
    elif item['profile'] is not None:
        raise ValueError('仅 profile 模式可指定配置名称')
    validate_model(item['model'])
    if item['bound_profile'] is not None:
        validate_profile_name(item['bound_profile'])
        if item['model'] is None or item['mode'] == 'native':
            raise ValueError('模型绑定无效')
    if stored and item['mode'] == 'profile' and item['model'] and item['bound_profile'] != item['profile']:
        raise ValueError('模型绑定无效')
    return item


def _key(scope, key):
    if scope == 'global' and key == '':
        return key
    if scope == 'project':
        return default_project_key(key)
    if scope == 'session' and isinstance(key, str) and key.strip() and key.isprintable():
        return key
    raise ValueError('选择范围或标识无效')


def resolve_choice(snapshot, root, sid, override=UNSET, *, project_key=UNSET):
    if project_key is UNSET:
        project_key = default_project_key(root) if root else None
    project = snapshot['projects'].get(project_key) if project_key else None
    levels = [('session', snapshot['sessions'].get(sid)), ('project', project),
              ('global', snapshot['global'])]
    if override is not UNSET:
        levels.insert(0, ('request', _record(override)))
    source, profile = 'native', None
    for label, item in levels:
        if item and item['mode'] != 'inherit':
            source, profile = label, item['profile']
            break
    model = model_source = None
    ignored = False
    for label, item in levels:
        if not item or not item['model']:
            continue
        if label != 'request' and item['bound_profile'] != profile:
            ignored = True
        else:
            # 命中后低层已无决定权，不能因其绑定不同把有效的会话模型标成失配。
            model, model_source = item['model'], label
            break
    return dict(mode='profile' if profile else 'native', profile=profile, source=source,
                model=model, model_source=model_source, ignored_model=ignored)


def references(snapshot, name):
    result = []
    for scope, items in [('全局', {'': snapshot['global']}), ('项目', snapshot['projects']),
                         ('会话', snapshot['sessions'])]:
        for key, item in items.items():
            if item and name in (item['profile'], item['bound_profile']):
                result.append(f'{scope} {key}'.strip())
    return result


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError('重复键')
    return data


def apply_choice(data, scope, key, item, *, root=None, bind=False):
    """仅修改调用方的快照，供写入和影响范围预判复用。"""
    if scope == 'global':
        data['global'] = None if item == _EMPTY else item
    elif scope == 'project' and item == _EMPTY:
        data['projects'].pop(key, None)
    else:
        data[scope + 's'][key] = item
    if item['model'] and not bind:
        target = key if scope == 'project' else root
        sid = key if scope == 'session' else None
        item['bound_profile'] = resolve_choice(data, target, sid)['profile']


class ChoiceStore:
    def __init__(self, cc):
        self.cc = cc
        self.path = cc.config_dir / 'data' / 'model-choices-v2.json'

    def _read(self):
        raw, expected = _read_snapshot(self.path)
        data = {'version': 2, 'global': None, 'projects': {}, 'sessions': {}}
        if raw is not None:
            try:
                loaded = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique)
                if set(loaded) != data.keys() or type(loaded['version']) is not int or loaded['version'] != 2:
                    raise ValueError()
                if loaded['global'] is not None:
                    data['global'] = _record(loaded['global'], stored=True)
                for scope in ('project', 'session'):
                    for key, item in loaded[scope + 's'].items():
                        if scope == 'project':
                            validate_project_key(key)
                        else:
                            _key(scope, key)
                        data[scope + 's'][key] = _record(item, stored=True)
            except (ValueError, TypeError, AttributeError, OSError, RuntimeError):
                raise SwitchError(500, '模型选择文件损坏，拒绝读写') from None
        # 身份和内容一起参与版本，避免恢复成原字节后旧表单重新有效。
        data['revision'] = hashlib.sha256(repr(expected).encode('utf8')).hexdigest()
        return data, expected

    def snapshot(self):
        return self._read()[0]

    def set(self, scope, key, choice, *, revision, bind=False, root=None, verify=None):
        try:
            key = _key(scope, key)
            item = _record(choice, stored=bind)
            if bind and scope != 'session':
                raise ValueError('仅允许回填会话')
        except (ValueError, OSError, RuntimeError) as exc:
            raise SwitchError(400, str(exc)) from None
        with self.cc._with_lock():
            data, expected = self._read()
            if revision is not None and revision != data['revision']:
                raise SwitchError(409, _CONFLICT)
            if bind and key in data['sessions']:
                return data
            previous = data['global'] if scope == 'global' else data[scope + 's'].get(key)
            apply_choice(data, scope, key, item, root=root, bind=bind)
            current = data['global'] if scope == 'global' else data[scope + 's'].get(key)
            if previous == current:
                return data
            # 与删除共用写锁；回填也可能带着已失效的模型绑定。
            refs = {item['profile'], item['bound_profile']} - {None}
            if refs:
                _, _, profiles, _ = self.cc._ready()
                if not refs.issubset(profiles):
                    raise SwitchError(409, '模型配置已不存在，请刷新后重试')
            del data['revision']
            _write_json(self.path, data, expected=expected, conflict=_CONFLICT, verify=verify)
            return self.snapshot()
