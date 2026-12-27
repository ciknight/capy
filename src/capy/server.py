"""前台和登录服务共用的启动与停机路径。"""
from contextlib import ExitStack
from http.server import ThreadingHTTPServer as HTTPServer
import os
import secrets
import signal
import socket
import threading
import time
from typing import Callable, Optional

from . import cc_launch, config, util
from .core import Monitor
from .http_api import make_handler
from .instance import exclusive
from .service.common import ServiceError
from .settings import ServeOptions


def _listen(address, handler):
    listener = HTTPServer(address, handler, bind_and_activate=False)
    try:
        if os.name == 'nt':
            listener.allow_reuse_address = False
            listener.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.server_bind()
        listener.server_activate()
        return listener
    except BaseException:
        listener.server_close()
        raise


def _shutdown(mon, scanner, listeners):
    deadline = time.monotonic() + 30
    mon.begin_shutdown()
    for listener in listeners:
        listener.shutdown()
    failures = threading.Event()
    # shutdown() 只停止接入，已进入执行路径的 HTTP 线程仍可能正在创建进程。
    # 单独等待一次性 worker，使其退出宽限与托管收尾并行，均计入同一总预算。
    def drain_jobs():
        try:
            if not mon.drain_oneshots(deadline):
                failures.set()
        except Exception:
            failures.set()

    jobs = threading.Thread(target=drain_jobs, daemon=True)
    jobs.start()
    with mon.launches:
        if not mon.launches.wait_for(lambda: not mon.launching,
                                     timeout=max(0, deadline - time.monotonic())):
            failures.set()
        hosts = list(mon.hosted.values())

    def stop_host(host):
        try:
            host.stop()
            # alive() 表示是否接收新消息，stopping 时就为假，不代表进程已退出。
            proc = host.proc
            if proc is not None and proc.poll() is None:
                from .hosted import _terminate_process
                _terminate_process(proc, grace=1.0, lock=host.write_lock)
                proc.wait(timeout=2)
            if not host.wait_closed(deadline):
                failures.set()
        except Exception:
            failures.set()

    workers = [threading.Thread(target=stop_host, args=(h,), daemon=True) for h in hosts]
    for worker in workers:
        worker.start()
    for worker in [scanner, jobs, *workers]:
        worker.join(max(0, deadline - time.monotonic()))
        if worker.is_alive():
            failures.set()
    if failures.is_set():
        raise ServiceError('服务收尾超时或有任务未正常退出')


def run(options: ServeOptions, *, stop: threading.Event,
        ready: Optional[Callable[[int], None]] = None,
        cleanup: Optional[Callable[[], None]] = None) -> int:
    with ExitStack() as stack:
        stack.enter_context(exclusive(config.capy_root()))
        if cleanup is not None:
            stack.callback(cleanup)  # 必须在释放单实例锁前清理运行记录
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous = signal.signal(sig, lambda *_: stop.set())
                stack.callback(signal.signal, sig, previous)

        # 所有套接字成功后才允许 Monitor 初始化，避免半启动的进程写数据。
        try:
            first = stack.enter_context(_listen((options.host, options.port), None))
            port = first.server_port
            servers = [first]
            if options.host not in ('0.0.0.0', '127.0.0.1'):
                servers.append(stack.enter_context(_listen(('127.0.0.1', port), None)))
        except OSError as exc:
            raise ServiceError('无法绑定看板或本机回调端口，请检查监听地址和端口占用') from exc

        # 只在持有实例锁、监听全部成功的主进程清扫；冷回填 worker 也会构造 Monitor。
        cc_launch.sweep_stale_settings()
        mon = Monitor(options.stale, options.webhook, options.permission_timeout)
        mon.claude_bin = util.resolve_claude_bin(options.claude_bin)
        if os.name == 'nt' and not util.is_windows_native_exe(mon.claude_bin):
            util.safe_log('[Capy] 未找到原生 claude.exe；建议通过 --claude-bin 显式指定')
        mon.claude_args = list(options.claude_args)
        mon.msg_timeout = options.message_timeout
        mon.scan_subagents = options.scan_subagents
        mon.http_port = port
        mon.hook_token = secrets.token_hex(16)
        handler = make_handler(mon, options.refresh)
        scanner = threading.Thread(target=mon.run, args=(options.interval,), daemon=True)
        started = []
        scanner.start()
        stack.callback(_shutdown, mon, scanner, started)
        loops = []
        for listener in servers:
            listener.RequestHandlerClass = handler
            loop = threading.Thread(target=listener.serve_forever, args=(0.2,), daemon=True)
            loop.start()
            started.append(listener)
            loops.append(loop)
        util.safe_log(f'[Capy] 看板 http://{options.host}:{port}；本机 http://127.0.0.1:{port}')
        if options.host != '127.0.0.1':
            util.safe_log('[Capy] 警告：接口无鉴权，可远程执行 Claude 和控制电源，仅限可信网络')
        if ready is not None:
            ready(port)
        while not stop.wait(0.5):
            if not scanner.is_alive() or not all(t.is_alive() for t in loops):
                raise ServiceError('扫描或监听线程意外退出')
        return 0
