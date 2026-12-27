"""选择、模型和绑定一起提交。会话的明确默认记录保留为水位，阻止迟到的 SID 回填。"""
import hashlib
import json
import math

from . import util
from .cc_switch import SwitchError, _read_snapshot, _write_json
from .session_preferences import UNSET, default_project_key, validate_model, validate_profile_name, validate_project_key


_EMPTY = {'mode': 'inherit', 'profile': None, 'model': None, 'bound_profile': None}
_CONFLICT = '模型选择已变化，请刷新后重试'


def _record(value, *, stored=False, session=False):
    confirmed = stored and session and isinstance(value, dict) and value.get("confirmed") is True
    if confirmed:
        value = {k: v for k, v in value.items() if k != "confirmed"}
    if not isinstance(value, dict) or set(value) - _EMPTY.keys() or 'mode' not in value:
        raise ValueError('模型选择无效')
    if (stored and set(value) != _EMPTY.keys()) or (not stored and 'bound_profile' in value):
        raise ValueError('模型绑定由服务端生成')
    item = {**_EMPTY, **value}
    if item['mode'] not in ('inherit', 'native', 'profile'):
        raise ValueError('模型选择模式无效')
    if item['mode'] == 'inherit' and (not stored or confirmed):
        raise ValueError('不再支持继承，请升级客户端并选择默认或指定配置')
    if confirmed:
        item['confirmed'] = True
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
    item = session_choice(snapshot, sid) if override is UNSET else _record(override)
    source = 'request' if override is not UNSET else 'session' if sid in snapshot['sessions'] else 'native'
    return dict(mode=item['mode'], profile=item['profile'], source=source, model=item['model'],
                model_source=source if item['model'] else None, ignored_model=False)


def public_choice(record):
    return {k: record[k] for k in ('mode', 'profile', 'model')}


def session_choice(snapshot, sid):
    item = snapshot['sessions'].get(sid) or _EMPTY
    result = {k: item[k] for k in _EMPTY}
    if result['mode'] == 'inherit':
        result['mode'] = 'native'
        if result['bound_profile'] is not None:
            result.update(model=None, bound_profile=None)
    return result


def legacy_change(snapshot, root, sid, *, first_ts=None, cutoff=None):
    """旧规则只用于提示，绝不参与启动。"""
    session = snapshot['sessions'].get(sid)
    if session and session.get('confirmed'):
        return None
    if (sid is not None and session is None and first_ts is not None and cutoff is not None
            and first_ts > cutoff):
        return None
    project = snapshot['projects'].get(default_project_key(root)) if root and snapshot['projects'] else None
    old = _legacy_target(session, project, snapshot['global'])
    current = session_choice(snapshot, sid)
    if (old['profile'], old['model']) == (current['profile'], current['model']):
        if not (old['ignored_model'] and session and session['model']):
            return None
    return old


def _legacy_target(session, project, global_choice):
    levels = [session, project, global_choice]
    profile = next((item['profile'] for item in levels if item and item['mode'] != 'inherit'), None)
    model = None
    ignored = False
    for item in levels:
        if item and item['model']:
            if item['bound_profile'] == profile:
                model = item['model']
                break
            ignored = True
    return dict(profile=profile, model=model, ignored_model=ignored)


def references(snapshot, name):
    return [f'会话 {sid}' for sid, item in snapshot['sessions'].items() if item['profile'] == name]


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError('重复键')
    return data


def apply_choice(data, scope, key, item, *, root=None, bind=False):
    """仅修改调用方的快照，供写入和影响范围预判复用。"""
    if scope != 'session':
        raise ValueError('仅支持会话选择，请升级客户端')
    if not bind:
        item['bound_profile'] = item['profile'] if item['model'] else None
    item['confirmed'] = True
    data['sessions'][key] = item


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
                        data[scope + 's'][key] = _record(item, stored=True, session=scope == 'session')
            except (ValueError, TypeError, AttributeError, OSError, RuntimeError):
                raise SwitchError(500, '模型选择文件损坏，拒绝读写') from None
        # 身份和内容一起参与版本，避免恢复成原字节后旧表单重新有效。
        data['revision'] = hashlib.sha256(repr(expected).encode('utf8')).hexdigest()
        return data, expected

    def snapshot(self):
        return self._read()[0]

    def upgrade_cutoff(self):
        path = self.path.with_name('session-choice-cutoff.json')
        try:
            data = self.snapshot()
            if not data['global'] and not data['projects']:
                return None
            with self.cc._with_lock():
                data = self.snapshot()
                if not data['global'] and not data['projects']:
                    return None
                raw, expected = _read_snapshot(path)
                if raw is None:
                    ts = util.now_ts()
                    _write_json(path, dict(version=1, ts=ts), expected=expected)
                    return ts
                saved = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique)
                if (set(saved) == {'version', 'ts'} and type(saved['version']) is int and saved['version'] == 1
                        and type(saved['ts']) in (float, int) and math.isfinite(saved['ts']) and saved['ts'] > 0):
                    return float(saved['ts'])
        except (SwitchError, OSError, ValueError, TypeError, OverflowError, RuntimeError):
            pass
        return None

    def set(self, scope, key, choice, *, revision, bind=False, root=None, verify=None):
        try:
            key = _key(scope, key)
            if scope != 'session':
                raise ValueError('仅支持会话选择，请升级客户端')
            item = _record(choice, stored=bind, session=bind)
            if item['mode'] == 'inherit':
                raise ValueError('不再支持继承')
        except (ValueError, OSError, RuntimeError) as exc:
            raise SwitchError(400, str(exc)) from None
        with self.cc._with_lock():
            data, expected = self._read()
            if revision is not None and revision != data['revision']:
                raise SwitchError(409, _CONFLICT)
            if bind and key in data['sessions']:
                return data
            previous = data['sessions'].get(key)
            apply_choice(data, scope, key, item, root=root, bind=bind)
            current = data['sessions'].get(key)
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
