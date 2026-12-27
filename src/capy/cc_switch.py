"""Capy 模型目录、私有配置文件与跨进程写锁。"""
import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from . import config, storage, util, model_catalog
from .model_catalog import ModelBundle
from .session_preferences import validate_profile_name


class SwitchError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


_PROCESS_LOCK = threading.RLock()
TEMPLATES_DIR = Path(__file__).resolve().parent / "resources" / "cc_switch_templates"
BUNDLED_PROFILES_DIR = TEMPLATES_DIR / "profiles"


def _file_kind(file):
    file = Path(file)
    boundary = storage.capy_ancestor(file)
    try:
        if boundary is not None and file != boundary:
            if storage.check_private_dir(file.parent) is None:
                return None
        info = file.lstat()
        if storage.is_redirect(info):
            return "link"
        if stat.S_ISREG(info.st_mode):
            if boundary is not None:
                storage.check_private_file(file, info)
            return "file"
        if stat.S_ISDIR(info.st_mode):
            if boundary is not None:
                storage.check_private_dir(file)
            return "dir"
    except FileNotFoundError:
        return None
    except storage.UnsafePath as exc:
        raise SwitchError(400, "Capy 配置路径或权限不安全") from exc
    except OSError as exc:
        raise SwitchError(500, "Capy 配置路径无法访问") from exc
    return "other"


def _checked_parent(file):
    """确认直接父目录不是符号链接或特殊文件（不存在的父目录留给后续缺失判断）。"""
    parent_kind = _file_kind(Path(file).parent)
    if parent_kind is not None and parent_kind != "dir":
        raise SwitchError(400, "Capy 配置路径不能是符号链接或非普通文件")


def _ensure_dir(directory):
    try:
        return storage.private_dir(directory)
    except storage.UnsafePath as exc:
        raise SwitchError(400, "Capy 配置路径或权限不安全") from exc
    except OSError as exc:
        raise SwitchError(500, "Capy 配置目录创建失败") from exc


_UNCHECKED = object()
_EDIT_CONFLICT = "配置已被外部修改，请刷新后重试"
_LOCAL_CONFLICT = "目标配置已变化，请刷新后重新确认"


def _read_snapshot(file):
    """内容与已打开文件的身份一起取样；缺失与空文件区别对待。"""
    file = Path(file)
    _checked_parent(file)
    try:
        info = file.lstat()
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        raise SwitchError(500, "Capy 配置文件无法读取") from exc
    try:
        if storage.capy_ancestor(file) is not None:
            storage.check_private_file(file, info)
        elif (storage.is_redirect(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1):
            raise storage.UnsafePath()
    except storage.UnsafePath as exc:
        raise SwitchError(400, "Capy 配置路径或权限不安全") from exc
    except OSError as exc:
        raise SwitchError(500, "Capy 配置文件无法读取") from exc
    version = storage.file_version(info)
    try:
        with file.open('rb') as stream:
            opened = storage.file_version(os.fstat(stream.fileno()))
            # Windows 的 fstat 与 lstat 的 ctime 语义可能不同；分别复核各自的时间戳。
            if version[:-1] != opened[:-1]:
                raise SwitchError(409, _EDIT_CONFLICT)
            raw = stream.read()
            if opened != storage.file_version(os.fstat(stream.fileno())):
                raise SwitchError(409, _EDIT_CONFLICT)
        if version != storage.file_version(file.lstat()):
            raise SwitchError(409, _EDIT_CONFLICT)
    except FileNotFoundError as exc:
        raise SwitchError(409, _EDIT_CONFLICT) from exc
    except OSError as exc:
        raise SwitchError(500, "Capy 配置文件无法读取") from exc
    return raw, (version, hashlib.sha256(raw).hexdigest())


def _verify_snapshot(file, expected, conflict):
    try:
        _, actual = _read_snapshot(file)
    except SwitchError as exc:
        raise SwitchError(409, conflict) from exc
    if actual != expected:
        raise SwitchError(409, conflict)


def _write_json(file, data, *, expected=_UNCHECKED, conflict=_EDIT_CONFLICT, verify=None):
    file = Path(file)

    def before_replace():
        if verify is not None:
            verify()
        _verify_snapshot(file, expected, conflict)

    checked = expected is not _UNCHECKED
    try:
        raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if checked:
            _verify_snapshot(file, expected, conflict)
        writer = (storage.write_private if storage.capy_ancestor(file) is not None
                  else storage.write_settings)
        writer(file, raw, before_replace=before_replace if checked else None,
               stage_path=git_stage_path if checked else None)
    except storage.UnsafePath as exc:
        if checked:
            _verify_snapshot(file, expected, conflict)
        raise SwitchError(400, "Capy 配置路径或权限不安全") from exc
    except (OSError, TypeError, ValueError) as exc:
        if checked:
            _verify_snapshot(file, expected, conflict)
        raise SwitchError(500, "Capy 配置保存失败，请检查目录权限或磁盘空间") from exc


def _parse_json_raw(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError()
            result[key] = value
        return result

    try:
        return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique,
                          parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
    except (ValueError, RecursionError):
        raise SwitchError(500, "Capy 配置无法解析") from None


def _read_json_raw(file, missing_message="Capy 配置文件不存在"):
    raw, _ = _read_snapshot(file)
    if raw is None:
        raise SwitchError(404, missing_message)
    return _parse_json_raw(raw), raw


class _GitNotIgnored(SwitchError):
    pass


def check_git_target(target):
    """只在写入前检查实际目标；非仓库路径不启动 Git。"""
    target = Path(target)
    root = target.parent
    error = "无法验证 Git 保护，拒绝写入配置"
    while True:
        try:
            (root / ".git").lstat()
        except FileNotFoundError:
            if root.parent == root:
                return
            root = root.parent
        except OSError as exc:
            raise SwitchError(400, error) from exc
        else:
            break

    name = "git.exe" if os.name == "nt" else "git"
    cwd = os.path.normcase(os.getcwd())
    repo = os.path.normcase(str(root))
    for directory in (os.environ.get("PATH") or "").split(os.pathsep):
        if not directory or not os.path.isabs(directory):
            continue
        directory = os.path.realpath(directory)
        if os.path.normcase(directory) in (cwd, repo):
            continue
        binary = os.path.join(directory, name)
        if os.path.isfile(binary):
            break
    else:
        raise SwitchError(400, "无法验证 Git 保护：未找到 git，拒绝写入配置")

    # 不能让调用者的 Git 环境把检查引向另一份索引或工作树。
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("GIT_") or key.upper() in
           ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")}
    relative = target.relative_to(root).as_posix()

    def git(*args):
        try:
            return subprocess.run([binary, *args], cwd=str(root), env=env,
                                  capture_output=True, timeout=5,
                                  creationflags=util.child_creation_flags())
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SwitchError(400, error) from exc

    # Windows 上 Git 索引中的大小写拼法可能与写入路径不同，仍是同一个文件。
    pathspec = (":(icase,literal)" if os.name == "nt" else ":(literal)") + relative
    tracked = git("ls-files", "-z", "--", pathspec)
    if tracked.returncode != 0:
        raise SwitchError(400, error)
    if tracked.stdout:
        raise SwitchError(400, "目标配置已被 Git 跟踪，拒绝写入配置")
    ignored = git("check-ignore", "-q", "--", relative)
    if ignored.returncode == 1:
        raise _GitNotIgnored(400, "目标配置未被 Git 忽略，请先加入忽略规则")
    if ignored.returncode != 0:
        raise SwitchError(400, error)


@contextmanager
def git_stage_path(temp):
    """在写出凭据前检查实际暂存位置；不修改项目/用户已有忽略规则。"""
    try:
        check_git_target(temp)
    except _GitNotIgnored:
        # 只忽略 settings.local.json 的仓库也可用。同一父目录下建立私有子目录，
        # Git 规则只在该目录内生效，替换仍不依赖外部目录或跨卷复制。
        with storage.private_stage_dir(temp.with_suffix('')) as folder:
            ignore = folder / '.gitignore'
            staged = folder / temp.name
            try:
                with ignore.open('xb') as stream:
                    stream.write(b'*\n')
                check_git_target(staged)
                yield staged
            finally:
                # 清理失败时，保留已经生效的 Git 保护。
                try:
                    staged.lstat()
                except FileNotFoundError:
                    try:
                        ignore.unlink()
                    except OSError:
                        pass
                except OSError:
                    pass
    else:
        yield temp


def _backup(config_dir, file, raw):
    """只备份最初读取的版本，不把后来出现的外部内容复制到另一个文件。"""
    backups = Path(config_dir) / "backups"
    dest = backups / f"{file.name}.{int(time.time() * 1000)}-{uuid.uuid4()}.bak"
    check_git_target(dest)
    try:
        storage.write_private(dest, raw, stage_path=git_stage_path)
    except storage.UnsafePath as exc:
        raise SwitchError(400, "Capy 备份路径或权限不安全") from exc
    except OSError as exc:
        raise SwitchError(500, "备份原配置失败") from exc
    return str(dest)


class CCSwitch:
    def __init__(self, claude_dir, home=None):
        self.home = Path(home or Path.home())  # 兼容构造签名，不参与数据路径选择
        self.claude_dir = config.canonical_claude_root(claude_dir)
        self.config_dir = self.claude_dir / ".capy"
        self.profile_dir = self.config_dir / "profiles"
        self.settings_path = self.claude_dir / "settings.json"
        self.private_path = self.config_dir / 'private.json'
        self.manifest_path = self.config_dir / 'profiles.manifest.json'
        self._catalog_cache = None

    @contextmanager
    def _with_lock(self):
        with _PROCESS_LOCK:
            _ensure_dir(self.config_dir)
            lock = self.config_dir / '.write-lock'
            # 保留锁文件，不能删除等待者已打开的 inode。进程退出时系统关闭句柄并释放锁。
            kind = _file_kind(lock)
            if kind == 'dir':
                raise SwitchError(503, '存在旧版 .write-lock 目录，请确认没有其他写入者后检查')
            if kind not in (None, 'file'):
                raise SwitchError(400, 'Capy 配置锁路径不安全')
            flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
            try:
                fd = os.open(lock, flags, 0o600)
            except OSError:
                raise SwitchError(500, '无法打开 Capy 配置锁') from None
            try:
                try:
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    raise SwitchError(503, '配置繁忙，请稍后重试') from None
                try:
                    current = storage.checked_file_stat(lock)
                    if not os.path.samestat(current, os.fstat(fd)):
                        raise storage.UnsafePath()
                except (OSError, storage.UnsafePath):
                    raise SwitchError(400, 'Capy 配置锁路径不安全') from None
                yield
            finally:
                os.close(fd)

    @staticmethod
    def _name(name):
        try:
            return validate_profile_name(name)
        except ValueError:
            raise SwitchError(400, '配置名称无效') from None

    def _profile_path(self, name):
        return self.profile_dir / (self._name(name) + '.json')

    @classmethod
    def _names(cls, directory):
        kind = _file_kind(directory)
        if kind is None:
            return []
        if kind != 'dir':
            raise SwitchError(400, '模型目录不安全')
        try:
            files = [file for file in directory.iterdir() if file.name.lower().endswith('.json')]
            if any(file.suffix != '.json' for file in files):
                raise SwitchError(400, '模型文件名须以 .json 结尾')
            names = sorted(cls._name(file.stem) for file in files)
        except OSError:
            raise SwitchError(500, '模型目录无法读取') from None
        if len({name.casefold() for name in names}) != len(names):
            raise SwitchError(409, '模型名称重复')
        return names

    @staticmethod
    def _validated(data, validate):
        try:
            return validate(data)
        except ValueError as exc:
            raise SwitchError(400, str(exc)) from None

    @staticmethod
    def _manifest(data):
        if (type(data) is not dict or data.keys() != {'version', 'profiles'} or
                type(data['version']) is not int or data['version'] != 2 or
                type(data['profiles']) is not dict):
            raise ValueError('内置模型清单无效')
        for name, digest in data['profiles'].items():
            validate_profile_name(name)
            if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
                raise ValueError('内置模型清单无效')
        return data['profiles']

    def _read(self, *, target=None):
        """全目录复核用于写入；执行只读取目标及私有连接文件，两者均复核内容。"""
        if target is None:
            names = self._names(self.profile_dir)
            paths = [self.private_path, self.manifest_path, *(self._profile_path(n) for n in names)]
        else:
            names = [target]
            paths = [self.private_path, self._profile_path(target)]
        files = {path: _read_snapshot(path) for path in paths}
        for path, (_, expected) in files.items():
            _verify_snapshot(path, expected, _EDIT_CONFLICT)
        if target is None and self._names(self.profile_dir) != names:
            raise SwitchError(409, _EDIT_CONFLICT)
        if target is not None:
            path = paths[-1]
            if (files[path][0] is None or
                    (os.name == 'nt' and Path(os.path.realpath(path)).name != path.name)):
                raise SwitchError(404, '模型配置不存在')
        data = {path: _parse_json_raw(raw) for path, (raw, _) in files.items() if raw is not None}
        legacy = any(
            (path == self.manifest_path and isinstance(value, list)) or
            (isinstance(value, dict) and 'version' not in value and
             ((path == self.private_path and bool(value.keys() & {'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL'}))
              or (path.parent == self.profile_dir and bool(value.keys() & {'env', 'modelSettings', 'effortLevel'}))))
            for path, value in data.items())
        if legacy:
            paths = '、'.join(str(p.relative_to(self.config_dir)) for p in data)
            raise SwitchError(409, '旧版配置，请手动备份并移走后重新初始化：' + paths)
        if self.private_path not in data:
            if names or self.manifest_path in data:
                raise SwitchError(409, '模型目录缺少 private.json，请先核对现有文件')
            return files, {}, {}, {}
        connections = self._validated(data[self.private_path], model_catalog.validate_private)['connections']
        manifest = self._validated(data[self.manifest_path], self._manifest) if self.manifest_path in data else {}
        profiles = {}
        for name in names:
            path = self._profile_path(name)
            if path not in data:
                raise SwitchError(409, _EDIT_CONFLICT)
            profile = self._validated(data[path], lambda value: model_catalog.validate_profile(value, stored=True))
            if profile['connection'] not in connections:
                raise SwitchError(409, '模型引用的连接不存在')
            profiles[name] = profile
        return files, connections, profiles, manifest

    def _ready(self):
        result = self._read()
        if not result[1]:
            raise SwitchError(409, '模型目录未初始化')
        return result

    @staticmethod
    def _revision(files, path):
        return hashlib.sha256(repr(files[path][1]).encode()).hexdigest()

    def _catalog_versions(self):
        # 命中前仍检查目录成员、重定向、权限、硬链接及文件身份；不打开正文。
        names = self._names(self.profile_dir)
        paths = [self.private_path, self.manifest_path, *(self._profile_path(n) for n in names)]
        versions = {}
        for path in paths:
            try:
                versions[path] = storage.file_version(storage.checked_file_stat(path))
            except FileNotFoundError:
                versions[path] = None
            except storage.UnsafePath:
                raise SwitchError(400, 'Capy 配置路径或权限不安全') from None
            except OSError:
                raise SwitchError(409, _EDIT_CONFLICT) from None
        return versions

    def catalog(self, *, bundles=None):
        from .settings_write import sign_version
        result = dict(state='uninitialized', connections=[], profiles=[], issues=[])
        try:
            cache = self._catalog_cache
            if bundles is None and cache is not None and self._catalog_versions() == cache[0]:
                return deepcopy(cache[1])
            files, connections, profiles, _ = self._read()
        except SwitchError as exc:
            result['state'] = 'legacy' if exc.message.startswith('旧版配置') else 'invalid'
            result['issues'].append(exc.message)
            return result
        if connections:
            result['state'] = 'ready'
        revision = self._revision(files, self.private_path)
        for name, record in sorted(connections.items()):
            result['connections'].append(dict(name=name, safe_url=model_catalog.safe_url(record['url']),
                                              token_set=True, revision=revision))
        for name, profile in profiles.items():
            options = model_catalog.model_options(profile)
            ignored = (['subagentModel'] if 'subagentModel' in profile else [])
            if 'API_TIMEOUT_MS' in profile.get('options', {}):
                ignored.append('options.API_TIMEOUT_MS')
            bundle = self._bundle(name, files, connections, profile)
            if bundles is not None:
                bundles[name] = bundle
            result['profiles'].append(dict(name=name, connection=profile['connection'],
                                           default_model=profile['model'], default_effort=profile.get('effort'),
                                           bundle_revision=sign_version('bundle', bundle.fingerprint),
                                           model_options=options, ignored_fields=ignored,
                                           revision=self._revision(files, self._profile_path(name))))
        # 只保留公共投影，不能缓存原始快照或执行环境。
        versions = {path: expected[0] if expected else None for path, (_, expected) in files.items()}
        self._catalog_cache = versions, deepcopy(result)
        return result

    def bundle(self, name):
        name = self._name(name)
        files, connections, profiles, _ = self._read(target=name)
        return self._bundle(name, files, connections, profiles[name])

    def _bundle(self, name, files, connections, profile):
        record = connections[profile['connection']]
        # 只绑定所选连接，不让无关连接的写入使排队任务失效。
        fingerprint = hashlib.sha256(json.dumps([name, self._revision(files, self._profile_path(name)),
                                                record], sort_keys=True).encode()).hexdigest()
        return ModelBundle(name, profile['connection'], profile['model'], profile.get('effort'),
                           model_catalog.compile_env(profile, record), fingerprint)

    def profile_edit(self, name):
        path = self._profile_path(name)
        files, _, profiles, _ = self._ready()
        if name not in profiles:
            raise SwitchError(404, '模型配置不存在')
        content = deepcopy(profiles[name])
        content.pop('subagentModel', None)
        if 'options' in content:
            content['options'].pop('API_TIMEOUT_MS', None)
        return dict(name=name, content=content, revision=self._revision(files, path))

    def _save(self, files, path, data):
        raw, expected = files.get(path, (None, None))
        check_git_target(path)
        if raw is not None:
            _backup(self.config_dir, path, raw)

        def verify():
            for other, (_, version) in files.items():
                if other != path:
                    _verify_snapshot(other, version, _EDIT_CONFLICT)

        _write_json(path, data, expected=expected, verify=verify)
        written = _read_snapshot(path)
        if written[0] is None or _parse_json_raw(written[0]) != data:
            raise SwitchError(409, _EDIT_CONFLICT)
        files[path] = written

    def init(self, token, base_url):
        with self._with_lock():
            files, connections, _, _ = self._read()
            if connections:
                raise SwitchError(409, '模型目录已初始化，请单独编辑连接')
            record = self._validated(dict(url=base_url, token=token), model_catalog.validate_connection)
            self._save(files, self.private_path, dict(version=2, connections={'default': record}))
            return self._sync_locked(files, {'default': record}, {}, {})

    def sync(self):
        with self._with_lock():
            return self._sync_locked(*self._ready())

    def _sync_locked(self, files, connections, profiles, manifest):
        result = dict(synced=[], preserved=[], changed=[])
        managed = {}
        templates = {}
        for name in self._names(BUNDLED_PROFILES_DIR):
            data, _ = _read_json_raw(BUNDLED_PROFILES_DIR / (name + '.json'))
            templates[name] = self._validated(data, model_catalog.validate_profile)
        if not templates:
            raise SwitchError(500, '缺少内置模型配置')
        for name, data in templates.items():
            path = self._profile_path(name)
            raw, expected = files.get(path, (None, None))
            if (data['connection'] not in connections or
                    any(k != name and k.casefold() == name.casefold() for k in profiles) or
                    (raw is not None and expected[1] != manifest.get(name))):
                result['preserved'].append(name)
                continue
            if profiles.get(name) != data:
                self._save(files, path, data)
                result['changed'].append(name)
            managed[name] = files[path][1][1]
            result['synced'].append(name)
        if managed != manifest:
            self._save(files, self.manifest_path, dict(version=2, profiles=managed))
        return result

    def _check_revision(self, files, path, revision):
        if not revision or revision != self._revision(files, path):
            raise SwitchError(409, _EDIT_CONFLICT)

    def profile_save(self, name, content, create=False, revision=None):
        path = self._profile_path(name)
        content = self._validated(content, model_catalog.validate_profile)
        with self._with_lock():
            files, connections, profiles, _ = self._ready()
            if content['connection'] not in connections:
                raise SwitchError(400, '连接不存在')
            if create is True:
                if any(k.casefold() == name.casefold() for k in profiles):
                    raise SwitchError(409, '模型配置已存在')
            else:
                if name not in profiles:
                    raise SwitchError(404, '模型配置不存在')
                self._check_revision(files, path, revision)
            self._save(files, path, content)

    def connection_save(self, name, url, token, revision=None):
        name = self._name(name)
        record = self._validated(dict(url=url, token=token), model_catalog.validate_connection)
        with self._with_lock():
            files, connections, _, _ = self._ready()
            if name in connections or revision is not None:
                self._check_revision(files, self.private_path, revision)
            connections[name] = record
            self._save(files, self.private_path, dict(version=2, connections=connections))

    def delete(self, kind, name, revision):
        name = self._name(name)
        with self._with_lock():
            files, connections, profiles, manifest = self._ready()
            if kind == 'connection':
                if name not in connections:
                    raise SwitchError(404, '连接不存在')
                self._check_revision(files, self.private_path, revision)
                refs = [k for k, p in profiles.items() if p['connection'] == name]
                if refs:
                    raise SwitchError(409, '连接仍被模型引用：' + '、'.join(refs))
                if len(connections) == 1:
                    raise SwitchError(409, '不能删除最后一条连接')
                del connections[name]
                self._save(files, self.private_path, dict(version=2, connections=connections))
                return
            if kind != 'profile' or name not in profiles:
                raise SwitchError(404, '模型配置不存在')
            path = self._profile_path(name)
            self._check_revision(files, path, revision)
            from .model_choices import ChoiceStore, references
            from .terminal_snapshot import snapshot_references
            refs = references(ChoiceStore(self).snapshot(), name) + snapshot_references(self, name)
            if refs:
                raise SwitchError(409, '模型仍被引用：' + '、'.join(refs))
            raw, expected = files[path]
            check_git_target(path)
            _backup(self.config_dir, path, raw)
            if name in manifest:
                del manifest[name]
                self._save(files, self.manifest_path, dict(version=2, profiles=manifest))
            _verify_snapshot(path, expected, _EDIT_CONFLICT)
            try:
                path.unlink()
            except OSError:
                raise SwitchError(500, '无法删除模型配置') from None
