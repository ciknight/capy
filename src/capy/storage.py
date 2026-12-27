"""Capy 私有目录、只读校验与同目录原子写入。"""
from __future__ import annotations

import io
import json
import os
import stat
import uuid
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Optional


class UnsafePath(PermissionError):
    """路径重定向、身份不符或权限不能安全复核。"""


def is_redirect(info: os.stat_result) -> bool:
    # Python 3.9 的 Windows lstat 把目录联接报告为目录，不能只用 is_symlink。
    return (stat.S_ISLNK(info.st_mode) or
            bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def capy_ancestor(path: Path) -> Optional[Path]:
    for parent in (*reversed(path.parents), path):
        if os.path.normcase(parent.name) == '.capy':
            return parent
    return None


def _stat(path: Path) -> Optional[os.stat_result]:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _check_dir(path: Path, info: os.stat_result) -> None:
    if is_redirect(info) or not stat.S_ISDIR(info.st_mode):
        raise UnsafePath('私有目录不能是链接或非普通目录')
    if os.name == 'nt':
        _windows().check_directory(path)
    elif info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise UnsafePath('私有目录须由当前用户持有且不得向其他用户授权')


def _locations(path: Path):
    path = Path(path).absolute()
    if '..' in path.parts:
        raise UnsafePath('私有路径不能包含上级目录跳转')
    boundary = capy_ancestor(path) or path
    # Claude 根本身由用户指定；只规范化这一层，不展开 .capy 或其内部的链接。
    parent = boundary.parent.resolve()
    current = parent / boundary.name
    locations = [current]
    for name in path.relative_to(boundary).parts:
        current /= name
        locations.append(current)
    return parent, locations


def check_private_dir(path: Path) -> Optional[Path]:
    """复核已存在的私有目录链；不存在返回 None，不创建目录。"""
    _, locations = _locations(path)
    for folder in locations:
        info = _stat(folder)
        if info is None:
            return None
        _check_dir(folder, info)
    return locations[-1]


def private_dir(path: Path) -> Path:
    """逐级创建/复核 .capy 下的私有目录，不依赖全局 CLAUDE_DIR。"""
    parent, locations = _locations(path)
    # Claude 根并不属于 Capy；可创建不存在的根，但不改已有根的权限。
    parent.mkdir(parents=True, exist_ok=True)
    for folder in locations:
        info = _stat(folder)
        if info is None:
            try:
                if os.name == 'nt':
                    _windows().mkdir(folder)
                else:
                    folder.mkdir(mode=0o700)
            except FileExistsError:
                pass  # 并发创建者也必须通过同一检查
            info = folder.lstat()
        _check_dir(folder, info)
    return locations[-1]


def _regular(path: Path) -> Optional[os.stat_result]:
    info = _stat(path)
    if info is not None and (is_redirect(info) or not stat.S_ISREG(info.st_mode)
                             or info.st_nlink > 1):
        raise UnsafePath('私有文件不能是链接或非普通文件')
    return info


def file_version(info: Optional[os.stat_result]):
    # stat_result 的元组比较包含访问时间，却只按整秒比较修改时间；复核读取本身就可能改变前者。
    if info is None:
        return None
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid, info.st_gid,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _sensitive(path: Path) -> bool:
    boundary = capy_ancestor(path)
    if boundary is None:
        return False
    parts = tuple(os.path.normcase(part) for part in path.relative_to(boundary).parts)
    return (parts in {('private.json',), ('base.json',), ('config.toml',),
                      ('runtime', 'service.json')} or
            parts[:1] in {('profiles',), ('backups',), ('snapshots',)} or
            parts[:2] == ('runtime', 'settings'))


def check_private_file(path: Path, info: os.stat_result, *, sensitive=False) -> None:
    """父目录已验证时，复核文件身份和权限；不打开内容。"""
    if is_redirect(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise UnsafePath('私有文件不能是链接或非普通文件')
    if os.name == 'nt':
        _windows().check_file(path)
    elif info.st_uid != os.geteuid() or ((sensitive or _sensitive(path)) and info.st_mode & 0o077):
        raise UnsafePath('私有文件须由当前用户持有，敏感文件不得向其他用户授权')


def checked_file_stat(path: Path) -> os.stat_result:
    """复核 Capy 文件与目录链；供可读持久状态使用，兼容独立文件调用。"""
    path = Path(path)
    if capy_ancestor(path) is None:
        return path.stat()
    parent = check_private_dir(path.parent)
    if parent is None:
        raise FileNotFoundError()
    path = parent / path.name
    info = path.lstat()
    check_private_file(path, info)
    return info


def read_text(path: Path) -> str:
    """只读 UTF-8，逐级检查 .capy 中的父目录，并复核已打开文件的身份。"""
    path = Path(path)
    if capy_ancestor(path) is None:
        return path.read_text(encoding='utf-8')
    before = checked_file_stat(path)
    with path.open(encoding='utf-8') as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise UnsafePath('私有文件在打开期间发生变化')
        return stream.read()


@contextmanager
def _stage(path: Path, original: Optional[Path]):
    if os.name == 'nt':
        with _windows().new_file(path, original) as stream:
            yield stream
    else:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            yield stream


def _windows_reserved(path: Path) -> bool:
    # isreserved 自 Python 3.13 提供；3.9–3.12 使用 pathlib 的旧接口。
    isreserved = getattr(os.path, 'isreserved', None)
    return (isreserved(path.name) if isreserved else path.is_reserved()) or ':' in path.name


@contextmanager
def private_stage_dir(path: Path):
    """独占创建与目标同父目录的私有暂存目录；不接管既有目录。"""
    if os.name == 'nt':
        _windows().mkdir(path)
    else:
        path.mkdir(mode=0o700)
    try:
        _check_dir(path, path.lstat())
        yield path
    finally:
        try:
            path.rmdir()
        except OSError:
            pass


@contextmanager
def _same_directory_stage(path):
    yield path


def _write(path: Path, fill, *, private_parent: bool, before_replace=None,
           stage_path=None, sensitive=False) -> None:
    path = Path(path)
    if path.name in ('', '.', '..') or (os.name == 'nt' and
            (_windows_reserved(path) or path.name.endswith((' ', '.')))):
        raise UnsafePath('私有文件名无效')
    if private_parent:
        path = private_dir(path.parent) / path.name
    else:
        # Claude 自有 settings 的父目录不由 Capy 管理，不要求也不调整其权限。
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        parent = path.parent.lstat()
        if is_redirect(parent) or not stat.S_ISDIR(parent.st_mode):
            raise UnsafePath('目标配置目录不能是链接或非普通目录')
    before = _regular(path)
    if before is not None and private_parent:
        check_private_file(path, before, sensitive=sensitive)
    parent = path.parent.lstat()
    staging = stage_path or _same_directory_stage
    with staging(path.with_name(f'.capy-{uuid.uuid4().hex}.tmp')) as temp:
        if not os.path.samestat(parent, path.parent.lstat()):
            if before_replace is not None:
                before_replace()
            raise UnsafePath('目标配置目录在写入期间发生变化')
        created = False
        try:
            original = path if before is not None else None
            with _stage(temp, original) as stream:
                created = True
                fill(stream)
                stream.flush()
                os.fsync(stream.fileno())
            if private_parent:
                check_private_dir(path.parent)
            if before_replace is not None:
                before_replace()
            if (not os.path.samestat(parent, path.parent.lstat()) or
                    file_version(_regular(path)) != file_version(before)):
                raise UnsafePath('目标配置在写入期间发生变化')
            os.replace(temp, path)
            created = False
        finally:
            if created:
                try:
                    temp.unlink()
                except OSError:
                    pass


def write_private(path: Path, data: bytes, *, before_replace=None, stage_path=None) -> None:
    """以用户私有权限写入并原子替换；不跟随私有路径中的链接。"""
    _write(path, lambda stream: stream.write(data), private_parent=True,
           before_replace=before_replace, stage_path=stage_path, sensitive=True)


def write_settings(path: Path, data: bytes, *, before_replace=None, stage_path=None) -> None:
    """原子写 Claude 自有 settings；新文件权限私有，既有 Windows ACL 不放宽。"""
    _write(path, lambda stream: stream.write(data), private_parent=False,
           before_replace=before_replace, stage_path=stage_path)


def write_json(path: Path, payload, *, compact=False, before_replace=None) -> None:
    """同目录原子写 JSON；流式序列化，避免大型缓存同时持有完整字符串和字节。"""
    def fill(stream):
        text = io.TextIOWrapper(stream, encoding='utf-8', newline='')
        try:
            json.dump(payload, text, ensure_ascii=False, separators=(',', ':') if compact else None)
            text.flush()
        finally:
            text.detach()

    path = Path(path)
    _write(path, fill, private_parent=capy_ancestor(path) is not None,
           before_replace=before_replace)


@lru_cache(maxsize=1)
def _windows():
    return _WindowsPrivate()


class _WindowsPrivate:
    """使用原生 ACL：创建时即带权限，既有路径只复核，不改 ACL。"""

    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as w

        from .secret_write_guard import _Windows

        self.c, self.w = c, w
        self.win = win = _Windows()
        kernel = c.WinDLL('kernel32', use_last_error=True)
        advapi = c.WinDLL('advapi32', use_last_error=True)
        bind = win._bind
        self.create_dir = bind(kernel, 'CreateDirectoryW', w.BOOL, w.LPCWSTR, w.LPVOID)
        self.open_token = bind(advapi, 'OpenProcessToken', w.BOOL, w.HANDLE, w.DWORD,
                               c.POINTER(w.HANDLE))
        self.token_info = bind(advapi, 'GetTokenInformation', w.BOOL, w.HANDLE, c.c_int,
                               w.LPVOID, w.DWORD, c.POINTER(w.DWORD))
        self.from_sddl = bind(advapi, 'ConvertStringSecurityDescriptorToSecurityDescriptorW',
                              w.BOOL, w.LPCWSTR, w.DWORD, c.POINTER(w.LPVOID), w.LPVOID)
        self.sid_string = bind(advapi, 'ConvertSidToStringSidW', w.BOOL, w.LPVOID,
                               c.POINTER(w.LPVOID))
        self.get_ace = bind(advapi, 'GetAce', w.BOOL, w.LPVOID, w.DWORD, c.POINTER(w.LPVOID))

        token = w.HANDLE()
        if not self.open_token(win.current_process(), 8, c.byref(token)):  # TOKEN_QUERY
            raise UnsafePath('无法确认当前 Windows 用户')
        try:
            size = w.DWORD()
            self.token_info(token, 1, None, 0, c.byref(size))  # TokenUser
            if not size.value:
                raise UnsafePath('无法确认当前 Windows 用户')
            buffer = c.create_string_buffer(size.value)
            if not self.token_info(token, 1, buffer, size, c.byref(size)):
                raise UnsafePath('无法确认当前 Windows 用户')
            self.user = self._sid(c.cast(buffer, c.POINTER(w.LPVOID))[0])
        finally:
            win.close(token)
        self.trusted = {self.user, 'S-1-5-18', 'S-1-5-32-544'}  # 本人、SYSTEM、本机管理员

    def _sid(self, sid):
        c, w = self.c, self.w
        text = w.LPVOID()
        if not self.sid_string(sid, c.byref(text)):
            raise UnsafePath('无法确认 Windows ACL 的身份')
        try:
            return c.wstring_at(text)
        finally:
            self.win.local_free(text)

    @contextmanager
    def _new_descriptor(self, directory):
        c, w = self.c, self.w
        result = w.LPVOID()
        flags = 'OICI' if directory else ''
        if not self.from_sddl(f'O:{self.user}D:P(A;{flags};FA;;;{self.user})',
                              1, c.byref(result), None):
            raise UnsafePath('无法创建用户私有 Windows ACL')
        try:
            yield result
        finally:
            self.win.local_free(result)

    def _attributes(self, descriptor):
        from .secret_write_guard import _SecurityAttributes

        return _SecurityAttributes(self.c.sizeof(_SecurityAttributes), descriptor, False)

    def mkdir(self, path):
        c = self.c
        with self._new_descriptor(directory=True) as descriptor:
            if not self.create_dir(str(path), c.byref(self._attributes(descriptor))):
                error = c.get_last_error()
                if error == 183:  # ERROR_ALREADY_EXISTS
                    raise FileExistsError()
                raise c.WinError(error)

    @contextmanager
    def _opened(self, path, directory):
        from .secret_write_guard import (_BACKUP_SEMANTICS, _DIRECTORY, _OPEN_REPARSE_POINT,
                                         _READ_CONTROL, _REPARSE, _SHARE_DELETE,
                                         _SHARE_READ, _SHARE_WRITE)

        flags = _OPEN_REPARSE_POINT | (_BACKUP_SEMANTICS if directory else 0)
        win = self.win
        handle = win.opened(str(path), _READ_CONTROL, _SHARE_READ | _SHARE_WRITE | _SHARE_DELETE,
                            flags=flags)
        try:
            info = win.info(handle)
            if (info.attributes & _REPARSE or bool(info.attributes & _DIRECTORY) != directory
                    or not directory and info.links != 1):
                raise UnsafePath('私有路径不能是链接或非常规对象')
            yield handle
        finally:
            win.close(handle)

    def _check(self, path, directory):
        c, w, win = self.c, self.w, self.win
        owner, acl, descriptor = w.LPVOID(), w.LPVOID(), w.LPVOID()
        with self._opened(path, directory) as handle:
            if win.security(handle, 1, 5, c.byref(owner), None, c.byref(acl), None,
                            c.byref(descriptor)):  # SE_FILE_OBJECT, OWNER | DACL
                raise UnsafePath('无法检查 Windows ACL')
            try:
                if not owner or self._sid(owner) not in self.trusted or not acl:
                    raise UnsafePath('私有路径没有用户私有的 Windows ACL')
                # ACL 头的 AceCount 位于字节偏移 4；普通允许/拒绝 ACE 的 SID 位于偏移 8。
                count = w.WORD.from_address(acl.value + 4).value
                ace = w.LPVOID()
                for i in range(count):
                    if not self.get_ace(acl, i, c.byref(ace)):
                        raise UnsafePath('无法检查 Windows ACL 条目')
                    kind = c.c_ubyte.from_address(ace.value).value
                    if kind == 1:  # ACCESS_DENIED_ACE_TYPE
                        continue
                    if kind != 0 or self._sid(ace.value + 8) not in self.trusted:
                        raise UnsafePath('私有路径的 Windows ACL 向其他用户授权')
            finally:
                win.local_free(descriptor)

    def check_directory(self, path):
        self._check(path, directory=True)

    def check_file(self, path):
        self._check(path, directory=False)

    @contextmanager
    def _replacement_descriptor(self, original):
        from .secret_write_guard import _SE_DACL_PROTECTED

        if original is None:
            with self._new_descriptor(directory=False) as descriptor:
                yield descriptor
            return
        with self._opened(original, directory=False) as handle, self.win.descriptor(handle) as descriptor:
            # 保留原权限及完整性标签；保护 DACL 防止目标父目录向暂存文件追加 ACE。
            self.win.acl_signature(descriptor)
            if not self.win.set_control(descriptor, _SE_DACL_PROTECTED, _SE_DACL_PROTECTED):
                raise UnsafePath('无法保留原有 Windows ACL')
            yield descriptor

    @contextmanager
    def new_file(self, path, original):
        from .secret_write_guard import _CREATE_NEW, _READ, _WRITE

        win, c = self.win, self.c
        with self._replacement_descriptor(original) as descriptor:
            handle = win.opened(str(path), _READ | _WRITE, 0, disposition=_CREATE_NEW,
                                attributes=c.byref(self._attributes(descriptor)))
        try:
            stream = win.stream(handle, writable=True)
        except BaseException:
            win.close(handle)
            path.unlink()
            raise
        try:
            with stream:
                yield stream
        finally:
            win.close(handle)
