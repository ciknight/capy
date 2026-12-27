"""后台日志只接收服务入口主动生成的诊断，不接收任意 stdout/stderr。"""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re

from .. import storage


class _PrivateLog(RotatingFileHandler):
    def _open(self):
        # 轮转与首次打开都走这里；在写任何字节前校验链接数、目录权限和句柄身份。
        path = Path(self.baseFilename)
        if storage.capy_ancestor(path) is not None:
            storage.private_dir(path.parent)
        try:
            before = storage.checked_file_stat(path)
        except FileNotFoundError:
            before = None
        flags = os.O_APPEND | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0)
        if before is None:
            flags |= os.O_CREAT | os.O_EXCL
        fd = os.open(path, flags, 0o600)
        try:
            actual = os.fstat(fd)
            if (actual.st_nlink != 1 or not os.path.samestat(actual, storage.checked_file_stat(path))
                    or (before is not None and not os.path.samestat(before, actual))):
                raise storage.UnsafePath('日志文件身份或链接数异常')
            return os.fdopen(fd, 'a', encoding='utf-8')
        except BaseException:
            os.close(fd)
            raise


def file_handler(path, size, count):
    handler = _PrivateLog(path, maxBytes=size, backupCount=count, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    return handler


_HTTP = re.compile(r'\[http\] (GET|POST|DELETE|HEAD|\?) /([a-z-]{1,32}) (收到|-> [1-5][0-9]{2}|-> -)')
_JOB = re.compile(r'\[msg\] job [^ ]+ (done|failed|cancelled)')
_HOSTED = re.compile(r'\[hosted\] [^ ]+ 第 [0-9]+ 轮 (done|failed|cancelled) job=.*')
_EVENTS = {
    '[scan] 错误': '扫描异常',
    '[scan] 解析转录行失败': '转录解析失败',
    '[liveness] 读取 CLI 会话注册表失败': 'CLI 会话注册表读取失败',
    '[webhook] 失败': 'Webhook 发送失败',
    '[msg] 任务通知失败': '任务通知失败',
    '[scan] 重新加载登记不完整': '重载登记不完整',
    '[secrets] 新记录检测失败': '新记录检测失败',
    '[backfill] 子进程异常退出': '回填子进程异常退出',
    '[scan-cache] 保存失败': '扫描缓存保存失败',
    '[system] 推迟睡眠评估失败': '推迟睡眠评估失败',
    '[system] 残留进程采样失败': '残留进程采样失败',
    '[Capy] 初次扫描完成': '初次扫描完成',
}


class _Diagnostics:
    """print 每次写入独立识别，绝不拼接、逐行放行或转录任意尾部。"""
    encoding = 'utf-8'

    def __init__(self, logger):
        self.logger = logger

    def write(self, text):
        if len(text) > 4096 or not text.startswith('[') or len(text.splitlines()) != 1:
            return len(text)
        http = _HTTP.fullmatch(text)
        if http:
            from ..http_api import _HTTP_LOG_ROUTES
            method, route, outcome = http.groups()
            if route in _HTTP_LOG_ROUTES or route == 'other':
                self.logger.info('[http] %s /%s %s', method, route, outcome)
        elif job := _JOB.fullmatch(text):
            self.logger.info('[msg] 任务 %s', job[1])
        elif hosted := _HOSTED.fullmatch(text):
            self.logger.info('[hosted] 托管回合 %s', hosted[1])
        else:
            for prefix, event in _EVENTS.items():
                if text.startswith(prefix):
                    self.logger.info('[Capy] %s', event)
                    break
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        return False


@contextmanager
def discard_output(logger):
    # 子进程、原生库、sys.__stderr__ 都可能绕开 Python 流重定向。
    # _service 是独立进程；标准描述符直到进程退出都指向空设备，避免退出时
    # 缓冲区回写或残留线程把原文写回 journal。pythonw 可能没有标准流。
    with open(os.devnull, 'w', encoding='utf-8') as null:
        for fd in (1, 2):
            if null.fileno() != fd:
                os.dup2(null.fileno(), fd)
        with redirect_stdout(_Diagnostics(logger)), redirect_stderr(null):
            yield
