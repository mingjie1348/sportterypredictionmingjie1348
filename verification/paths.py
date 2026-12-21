"""verification.paths — 验证脚本的路径唯一来源

拆分前由 v215_verify.py 顶部的 _WORKSPACE/PREDICTIONS_DIR/DB_PATH 提供,
口径不变: SPORTTERY_WORKSPACE 优先, 否则项目根目录 (本包上一级)。
"""
import os

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or PROJECT_ROOT
REPORT_DIR = os.environ.get('SPORTTERY_WORKSPACE') or WORKSPACE
PREDICTIONS_DIR = os.path.join(WORKSPACE, 'predictions')
DB_PATH = os.path.join(PREDICTIONS_DIR, 'regression.db')
