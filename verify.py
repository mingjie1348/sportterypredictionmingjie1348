#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify.py — 去版本号入口 (委托 v215_verify.py)

用法: python verify.py <批次编号或场次范围>
"""
import runpy
import sys

if __name__ == '__main__':
    runpy.run_path('v215_verify.py', run_name='__main__')
