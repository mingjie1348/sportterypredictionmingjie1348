#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify.py — 去版本号入口 (委托 v215_verify.py)

用法: python verify.py <批次编号或场次范围>
"""
import os
import runpy

if __name__ == '__main__':
    _script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'v215_verify.py')
    runpy.run_path(_script, run_name='__main__')
