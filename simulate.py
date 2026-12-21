#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""simulate.py — 去版本号入口 (委托 v215_simulate.py)

用法: python simulate.py <pred_xxx.json 或 周几>
"""
import os
import runpy

if __name__ == '__main__':
    _script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'v215_simulate.py')
    runpy.run_path(_script, run_name='__main__')
