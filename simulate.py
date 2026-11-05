#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""simulate.py — 去版本号入口 (委托 v215_simulate.py)

用法: python simulate.py <pred_xxx.json 或 周几>
"""
import runpy
import sys

if __name__ == '__main__':
    runpy.run_path('v215_simulate.py', run_name='__main__')
