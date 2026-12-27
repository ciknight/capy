"""python -m capy 入口；Windows 进程池导入时不启动服务。"""
from .cli import main

if __name__ == '__main__':
    raise SystemExit(main())
