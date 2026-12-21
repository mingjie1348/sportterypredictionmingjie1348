#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""predict.py — 去版本号入口 (委托 v215_e2e.py)

用法: python predict.py <批次编号> [场次范围]
"""
import os
import runpy

if __name__ == '__main__':
    _script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'v215_e2e.py')
    runpy.run_path(_script, run_name='__main__')
