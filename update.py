#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""update.py — 去版本号入口 (委托 v215_update.py)

用法: python update.py <日期> [场次范围]
"""
import os
import runpy

if __name__ == '__main__':
    _script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'v215_update.py')
    runpy.run_path(_script, run_name='__main__')
