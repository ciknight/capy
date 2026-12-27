"""每个 Claude 根只允许一个看板；锁随句柄关闭自动释放。"""
from contextlib import contextmanager
import os
from pathlib import Path

from .service.common import ServiceError


@contextmanager
def exclusive(root: Path):
    from .storage import private_dir
    path = private_dir(root / 'runtime') / 'serve.lock'
    if path.is_symlink():
        raise ServiceError('服务锁路径异常')
    # 不能 unlink：等待者可能已打开同一个 inode。锁区允许越过 EOF。
    with path.open('a+b') as handle:
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ServiceError('无法取得服务锁，请先停止同一配置目录的看板（capy service status）') from exc
        yield
