#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""predict.py — 去版本号入口 (委托 v215_e2e.py)

用法: python predict.py <批次编号> [场次范围]
"""
import runpy
import sys

if __name__ == '__main__':
    runpy.run_path('v215_e2e.py', run_name='__main__')
