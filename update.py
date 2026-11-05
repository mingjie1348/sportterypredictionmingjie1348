#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""update.py — 去版本号入口 (委托 v215_update.py)

用法: python update.py <日期> [场次范围]
"""
import runpy
import sys

if __name__ == '__main__':
    runpy.run_path('v215_update.py', run_name='__main__')
