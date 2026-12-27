"""原生服务启动入口。仅在监听成功后公布实例，退出不删除其他实例的状态。"""
from contextlib import ExitStack
from dataclasses import asdict
import json
import logging
import os
from pathlib import Path
import secrets
import sys
import threading

import psutil

from .common import Instance, ServiceError, ServiceSpec, stop_path
from .logs import discard_output, file_handler


# 只从已知的 server/instance 错误中选择固定诊断，不把异常对象或文字写进日志。
_SERVICE_FAILURES = {
    '无法绑定看板或本机回调端口，请检查监听地址和端口占用': '无法绑定端口，请检查监听地址和端口占用',
    '服务锁路径异常': '服务锁路径异常，请检查运行目录',
    '无法取得服务锁，请先停止同一配置目录的看板（capy service status）': '无法取得服务锁，请先停止同一配置根的看板',
    '服务收尾超时或有任务未正常退出': '关停超时或有任务未正常退出',
    '扫描或监听线程意外退出': '扫描或监听线程意外退出',
}
_FAILURE = '服务启动或运行失败'


def _watch(path, stop):
    while not stop.wait(0.25):
        if path.is_file():
            stop.set()


def _serve(root, options, logger):
    from .. import server, storage, util
    spec = ServiceSpec(root, Path(util.console_python()), Path.home(), '')
    stop = threading.Event()
    record = spec.runtime / 'service.json'
    instance = None

    def ready(port):
        nonlocal instance
        instance = Instance(os.getpid(), psutil.Process().create_time(), port, secrets.token_hex(16))
        storage.write_private(record, json.dumps(asdict(instance)).encode('utf-8'))
        if os.name == 'nt':
            threading.Thread(target=_watch, args=(stop_path(spec, instance), stop), daemon=True).start()
        logger.info('[Capy] 服务已就绪，本机端口 %d', port)
        if options.host != '127.0.0.1':
            logger.warning('[Capy] 看板监听非回环地址，接口无鉴权；仅限可信网络')

    def cleanup():
        if instance is not None:
            try:
                if json.loads(record.read_text(encoding='utf-8')) == asdict(instance):
                    record.unlink()
            except (OSError, ValueError):
                pass
            stop_path(spec, instance).unlink(missing_ok=True)

    try:
        return server.run(options, stop=stop, ready=ready, cleanup=cleanup)
    finally:
        stop.set()


def run(root: Path) -> int:
    with ExitStack() as stack:
        logger = logging.Logger('capy.service')  # 不加入根 logger，也不接收其它模块的记录。
        if os.name != 'nt':
            journal = stack.enter_context(os.fdopen(os.dup(2), 'w', encoding='utf-8'))
            handler = logging.StreamHandler(journal)
            stack.callback(handler.close)
            logger.addHandler(handler)
        stack.enter_context(discard_output(logger))
        stack.callback(setattr, logging, 'raiseExceptions', logging.raiseExceptions)
        logging.raiseExceptions = False  # 处理器写入失败时也不回显记录或异常。
        stack.callback(setattr, threading, 'excepthook', threading.excepthook)
        threading.excepthook = lambda _: logger.error('[Capy] 后台线程意外退出')
        try:
            from .. import config, settings, storage
            base = config.capy_root(root)
            bad_config = False
            try:
                options = settings.load_options(base / 'config.toml', {})
            except settings.ConfigError:
                bad_config = True
                options = settings.ServeOptions()
            if os.name == 'nt':
                path = storage.private_dir(base / 'logs') / 'capy.log'
                handler = file_handler(path, options.max_size_mb * 1024 * 1024, options.backup_count)
                stack.callback(handler.close)
                logger.addHandler(handler)
            else:
                # 用户管理器不读取 shell 启动文件，补常见的用户级 CLI 安装位置。
                os.environ['PATH'] = os.pathsep.join([os.environ.get('PATH') or os.defpath,
                                                      str(Path.home() / '.local/bin')])
            if bad_config:
                logger.error('[Capy] 后台服务配置无效，请运行 capy doctor 检查 config.toml')
                return 2
            result = _serve(root, options, logger)
            if result == 0:
                logger.info('[Capy] 服务已停止')
            return result
        except ServiceError as exc:
            reason = exc.args[0] if len(exc.args) == 1 and type(exc.args[0]) is str else None
            logger.error('[Capy] %s，请使用 capy doctor 检查环境', _SERVICE_FAILURES.get(reason, _FAILURE))
        except Exception:
            logger.error('[Capy] %s，请使用 capy doctor 检查环境', _FAILURE)
        return 1
