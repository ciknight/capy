"""终端模型快照：以字段为单位撤销，写前记录只用于判定落盘结果，不重放。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from . import storage
from .native_settings import check_native_path, project_dir, read_layers
from .settings_write import preview_ticket, verify_ticket, write_native
from .cc_switch import (SwitchError, _read_snapshot, _verify_snapshot, _write_json,
                        check_git_target)


_CONFLICT = '终端快照或配置已变化，请重新预览并核对目标文件'
_INVALID = '无法安全核验终端快照记录'
_TOP = {'model', 'effortLevel'}


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _digest(value):
    return _hash(json.dumps(value, sort_keys=True, separators=(',', ':'),
                            allow_nan=False).encode('ascii'))


def _target(cc, cwd, scope):
    if scope == 'user':
        return cc.claude_dir / 'settings.json'
    if scope != 'local' or not isinstance(cwd, (str, Path)) or not Path(cwd).is_absolute():
        raise SwitchError(400, '仅支持用户或项目本地终端快照')
    return project_dir(cwd) / '.claude' / 'settings.local.json'


def _identity(target):
    return _hash(os.fsencode(os.path.normcase(str(target))))


def _file(cc, target):
    check_native_path(target)
    return cc.config_dir / 'snapshots' / (_identity(target) + '.json')


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError()
    return result


def _validate(record):
    if record is None:
        return
    from .model_catalog import model_env_key

    if (not isinstance(record, dict) or set(record) != {'profile', 'fingerprint', 'top',
            'keys', 'original', 'had_env', 'digest'} or not isinstance(record['profile'], str)
            or not isinstance(record['fingerprint'], str) or not isinstance(record['digest'], str)
            or type(record['had_env']) is not bool or not isinstance(record['top'], list)
            or not isinstance(record['keys'], list) or not set(record['top']) <= _TOP
            or not record['keys'] or not all(isinstance(k, str) and model_env_key(k) for k in record['keys'])):
        raise ValueError()
    original = record['original']
    if (not isinstance(original, dict) or not original.keys() <= set(record['top']) | {'env'}
            or not isinstance(original.get('env'), dict) or not original['env'].keys() <= set(record['keys'])
            or (original['env'] and not record['had_env'])):
        raise ValueError()


def _load(file):
    raw, version = _read_snapshot(file)
    if raw is None:
        return None, version
    try:
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        if (data['version'] != 2 or data['target'] + '.json' != file.name
                or data.pop('checksum') != _digest(data)):
            raise ValueError()
        if set(data) == {'version', 'target', 'record'}:
            _validate(data['record'])
        elif set(data) == {'version', 'target', 'before', 'after', 'old', 'new'}:
            _validate(data['old'])
            _validate(data['new'])
            if (not isinstance(data['after'], str) or data['before'] == data['after']
                    or data['before'] is not None and not isinstance(data['before'], str)):
                raise ValueError()
        else:
            raise ValueError()
        return data, version
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        raise SwitchError(409, _INVALID) from None


def _save(file, expected, **payload):
    data = dict(version=2, target=file.stem, **payload)
    data['checksum'] = _digest(data)
    check_git_target(file)
    _write_json(file, data, expected=expected, conflict=_CONFLICT)


def _finish(file, expected, record):
    if record is None:
        _verify_snapshot(file, expected, _CONFLICT)
        file.unlink()
    else:
        _save(file, expected, record=record)


def _resolve(data, raw):
    if data is None:
        return None, False
    if 'record' in data:
        return data['record'], False
    # 包括文件缺失的情况；不根据部分字段猜测断电时发生了什么。
    actual = None if raw is None else _hash(raw)
    if actual == data['before']:
        return data['old'], False
    if actual == data['after']:
        return data['new'], False
    return None, True


def settle_pending(cc, target, expected, version):
    """持写锁，核验预览中的两份版本；只收敛记录，不重放原生写入。"""
    file = _file(cc, target)
    data, actual = _load(file)
    if actual != version:
        raise SwitchError(409, _CONFLICT)
    if data is None or 'record' in data:
        return version
    raw, current = _read_snapshot(target)
    record, conflict = _resolve(data, raw)
    if current != expected or conflict:
        raise SwitchError(409, '快照恢复冲突，请人工核对或明确放弃跟踪')
    try:
        _verify_snapshot(target, expected, _CONFLICT)
        _finish(file, version, record)
        saved, version = _load(file)
        if (record is None and saved is not None or record is not None and
                (saved is None or saved.get('record') != record)):
            raise SwitchError(409, _CONFLICT)
        _verify_snapshot(target, expected, _CONFLICT)
        return version
    except (OSError, ValueError, RecursionError, OverflowError):
        raise SwitchError(500, '无法完成终端快照恢复，请核对私有目录') from None


def snapshot_version(cc, target):
    return _load(_file(cc, target))[1]


def _fields(data, record):
    env = data.get('env', {})
    result = {key: data[key] for key in record['top'] if key in data}
    result['env'] = {key: env[key] for key in record['keys'] if key in env}
    return result


def _restore(data, record):
    result = dict(data)
    env = dict(data.get('env', {}))
    for key in record['top']:
        result.pop(key, None)
    for key in record['keys']:
        env.pop(key, None)
    result.update(record['original'])
    env.update(record['original']['env'])
    if env or record['had_env']:
        result['env'] = env
    else:
        result.pop('env')
    return result


def _apply(data, bundle):
    top = {'model': bundle.model}
    if bundle.effort is not None:
        top['effortLevel'] = bundle.effort
    record = dict(profile=bundle.name, fingerprint=bundle.fingerprint, top=sorted(top),
                  keys=sorted(bundle.env), had_env='env' in data)
    record['original'] = _fields(data, record)
    result = dict(data, **top, env={**data.get('env', {}), **bundle.env})
    record['digest'] = _digest(_fields(result, record))
    _validate(record)
    return result, record


def _layers(cc, cwd, scope, target, expected, *, layers=None):
    if layers is None:
        layers = read_layers(cc.claude_dir, cwd)
    # 同为 local 的其他文件仍参加预检，只替换实际目标的层。
    layer = next((item for item in reversed(layers.layers) if item.path == target), None)
    if (layers.issues or layer is None or layer.scope != scope
            or layer.expected != expected or not isinstance(layer.data.get('env', {}), dict)):
        raise SwitchError(409, '无法核验原生设置，请检查作用域和文件路径')
    _verify_snapshot(target, expected, _CONFLICT)
    return layers, layer


def _check_sources(bundle, layers, scope):
    from .cc_launch import check_sources, _source_keys

    check_sources(bundle, layers)
    # 临时启动可覆盖所有原生层，用户快照却不能压过项目或 local。
    if scope == 'user' and any(next(_source_keys(item.scope, item.data), None) is not None
                               for item in layers.layers if item.scope != 'user'):
        raise SwitchError(409, '项目或本地模型设置优先于用户快照，请先核对对应文件')


def snapshot_view(cc, cwd, scope, *, bundles=None, layers=None):
    target = _target(cc, cwd, scope)
    result = dict(state='conflict', profile=None, target=str(target))
    try:
        file = _file(cc, target)
        data, version = _load(file)
        raw, expected = _read_snapshot(target)
        record, conflict = _resolve(data, raw)
        if conflict:
            return result
        if record is None:
            result['state'] = 'none'
        else:
            layers, layer = _layers(cc, cwd, scope, target, expected, layers=layers)
            if _digest(_fields(layer.data, record)) != record['digest']:
                result['state'] = 'modified'
            else:
                try:
                    name = record['profile']
                    bundle = cc.bundle(name) if bundles is None else bundles.get(name)
                except SwitchError:
                    bundle = None
                active = bundle is not None and bundle.fingerprint == record['fingerprint']
                if active:
                    _check_sources(bundle, layers, scope)
                result.update(profile=record['profile'], state='active' if active else 'stale')
        _verify_snapshot(file, version, _CONFLICT)
        _verify_snapshot(target, expected, _CONFLICT)
        return result
    except (SwitchError, OSError, ValueError, RecursionError):
        return dict(state='conflict', profile=None, target=str(target))


def snapshot_references(cc, name):
    """待恢复记录的两侧都保留引用，不能在删除时假设写入已完成。"""
    refs = []
    try:
        directory = storage.check_private_dir(cc.config_dir / 'snapshots')
        if directory is not None:
            for file in directory.iterdir():
                if file.suffix != '.json':
                    continue
                data, _ = _load(file)
                if data is None:
                    raise SwitchError(409, _INVALID)
                if any(record and record['profile'] == name for record in
                       (data.get('record'), data.get('old'), data.get('new'))):
                    refs.append('终端快照 ' + file.stem[:12])
        return refs
    except OSError:
        raise SwitchError(409, _INVALID) from None


def snapshot_change(cc, cwd, operation, *, ticket=None):
    if not isinstance(operation, dict):
        raise SwitchError(400, '无效的终端快照操作')
    action = operation.get('action')
    keys = {'action', 'scope'} | ({'profile'} if action == 'apply' else set())
    if (action not in ('apply', 'undo', 'forget') or set(operation) != keys or
            action == 'apply' and not isinstance(operation['profile'], str)):
        raise SwitchError(400, '无效的终端快照操作')
    try:
        if ticket is None:
            return _change(cc, cwd, operation, None)
        with cc._with_lock():
            return _change(cc, cwd, operation, ticket)
    except (OSError, ValueError, RecursionError, OverflowError):
        raise SwitchError(500, '终端快照操作失败，请核对目标文件与私有目录') from None


def _change(cc, cwd, operation, ticket):
    action, scope = operation['action'], operation['scope']
    target = _target(cc, cwd, scope)
    file = _file(cc, target)
    data, version = _load(file)
    raw, expected = _read_snapshot(target)
    old, conflict = _resolve(data, raw)
    versions = dict(record=version, target=expected, cwd=str(cwd or ''))
    changes = []
    warnings = []
    if action == 'forget':
        if data is None:
            raise SwitchError(409, '没有可放弃的终端快照')
        changes.append('放弃跟踪，保留当前文件，无法再通过 Capy 撤销')
    else:
        if conflict:
            raise SwitchError(409, '快照恢复冲突，请人工核对或明确放弃跟踪')
        if action == 'undo' and old is None:
            raise SwitchError(409, '没有可撤销的终端快照')
        layers, layer = _layers(cc, cwd, scope, target, expected)
        versions['layers'] = layers.fingerprint
        current = layer.data
        if old and _digest(_fields(current, old)) != old['digest']:
            raise SwitchError(409, '终端快照受管字段已手动修改，拒绝覆盖')
        result = _restore(current, old) if old else current
        new = None
        if action == 'apply':
            bundle = cc.bundle(operation['profile'])
            versions['profile'] = bundle.fingerprint
            # 先剥离上一份快照，否则旧值可能掩盖下层冲突。
            layer.data = result
            _check_sources(bundle, layers, scope)
            result, new = _apply(result, bundle)
        for record in (old, new):
            if record:
                changes.extend(record['top'] + ['env.' + key for key in record['keys']])
        warnings.append('目标文件可能写入明文凭据；请确认文件权限及 Git 忽略规则')
        if scope == 'user':
            warnings.append('用户设置影响所有项目，无法保证其他项目没有冲突')
        check_git_target(target)
        check_git_target(file)
        if expected is not None:
            try:
                storage.check_private_file(target, target.lstat(), sensitive=True)
            except storage.UnsafePath:
                raise SwitchError(400, '终端配置文件权限不安全，请先限制为当前用户可访问') from None
    _verify_snapshot(file, version, _CONFLICT)
    _verify_snapshot(target, expected, _CONFLICT)
    if ticket is None:
        return dict(target=str(target), changes=sorted(set(changes)), warnings=warnings,
                    ticket=preview_ticket(cc, target, versions, operation))
    verify_ticket(cc, ticket, target, versions, operation)
    if action == 'forget':
        _finish(file, version, None)
    else:
        version = settle_pending(cc, target, expected, version)
        # 与原生写助手使用同一 JSON 编码；相同字节时无需跨文件事务。
        output = (json.dumps(result, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        def verify_sources():
            if read_layers(cc.claude_dir, cwd).fingerprint != versions['layers']:
                raise SwitchError(409, _CONFLICT)
            if new is not None:
                try:
                    fingerprint = cc.bundle(new['profile']).fingerprint
                except SwitchError:
                    raise SwitchError(409, _CONFLICT) from None
                if fingerprint != versions['profile']:
                    raise SwitchError(409, _CONFLICT)
            _verify_snapshot(file, version, _CONFLICT)

        if output != raw:
            payload = dict(before=None if raw is None else _hash(raw),
                           after=_hash(output), old=old, new=new)
            _save(file, version, **payload)
            pending, version = _load(file)
            if pending != dict(version=2, target=file.stem, **payload):
                raise SwitchError(409, _CONFLICT)
            write_native(cc, target, result, expected, sensitive=True, verify_sources=verify_sources)
            actual, expected = _read_snapshot(target)
            if actual != output:
                raise SwitchError(409, _CONFLICT)
        else:
            verify_sources()
        _verify_snapshot(target, expected, _CONFLICT)
        _finish(file, version, new)
    return dict(changed=True, target=str(target))
