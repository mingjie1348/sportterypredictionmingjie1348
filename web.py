#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Web 控制台入口 (本地使用与管理)

    python web.py                          # http://127.0.0.1:8765
    python web.py --open                   # 启动并打开浏览器
    python web.py --port 9000              # 换端口
    python web.py --host 0.0.0.0 --token X # 局域网访问 (口令必填)

路由/任务/文件访问边界见 webapp/ 包; 所有操作复用现有 CLI 脚本。
"""
import sys

# Windows 控制台默认 GBK, 统一 UTF-8 输出 (与 run.py 一致)
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8')
    except Exception:
        pass

from webapp.server import main

if __name__ == '__main__':
    sys.exit(main())
