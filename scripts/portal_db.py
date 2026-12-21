#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""portal.db 命令行入口 (薄兼容层)。

重新设计存储基础后, 统一主库的全部数据逻辑已迁入 storage.store.PortalStore,
由统一访问门面 storage.store.get_store().portal 提供。本文件仅保留原有的 CLI
与函数签名 (build / ensure / read_payload / export_snapshots), 供
scripts/pipeline.py、scripts/build_site.py 与既有调用方无缝使用。

    python scripts/portal_db.py --build     # (重)建统一主库
    python scripts/portal_db.py --stats     # 打印各表行数
    python scripts/portal_db.py --payload   # 输出页面 payload (JSON)
    python scripts/portal_db.py --db PATH   # 自定义库路径
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
for _p in (str(ROOT), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from storage import get_store, PORTAL_SCHEMA_VERSION, PORTAL_TABLES  # noqa: E402
from storage import schema as _schema  # noqa: E402
from storage.layout import LAYOUT  # noqa: E402

# 兼容常量 (路径统一由集中式布局注册表提供)
DB_PATH = LAYOUT.primary_db
REGRESSION_DB = LAYOUT.regression_db
VD_SNAPSHOT = LAYOUT.verify_details_snapshot
VS_SNAPSHOT = LAYOUT.verify_stats_snapshot
V2_PATH = LAYOUT.v2_backtest
RECHECK_PATH = LAYOUT.recheck_report
PRED_FILE_RE = re.compile(r'^pred_([0-9A-Za-z_\u4e00-\u9fa5]+)\.json$')
SCHEMA = _schema.PORTAL_SCHEMA
SCHEMA_VERSION = PORTAL_SCHEMA_VERSION

__all__ = [
    'DB_PATH', 'REGRESSION_DB', 'VD_SNAPSHOT', 'VS_SNAPSHOT', 'V2_PATH',
    'RECHECK_PATH', 'PRED_FILE_RE', 'SCHEMA', 'SCHEMA_VERSION', 'PORTAL_TABLES',
    'build', 'ensure', 'read_payload', 'export_snapshots', 'stats', 'main',
]


def _portal():
    return get_store().portal


def build(db_path=None, export=True):
    """(重)建统一主库, 返回统计 dict (委托 PortalStore)。"""
    return _portal().build(db_path, export=export)


def ensure(db_path=None):
    """确保主库存在; 不存在则现场建库。"""
    return _portal().ensure(db_path)


def read_payload(db_path=None):
    """从统一主库读出页面 payload。"""
    return _portal().read_payload(db_path)


def export_snapshots():
    """从业务库导出逐场/统计快照。"""
    return _portal().export_snapshots()


def stats(db_path=None):
    return _portal().stats(db_path)


def main(argv=None):
    p = argparse.ArgumentParser(description='统一门户数据库 (统一存储基础门面)')
    p.add_argument('--build', action='store_true', help='(重)建库')
    p.add_argument('--stats', action='store_true', help='打印各表行数')
    p.add_argument('--payload', action='store_true', help='输出页面 payload JSON')
    p.add_argument('--db', help='自定义库路径')
    args = p.parse_args(argv)
    db = args.db or str(DB_PATH)
    if args.build:
        s = build(db)
        print('[portal_db] 建库完成:', json.dumps(s, ensure_ascii=False))
    if args.stats:
        ensure(db)
        for t, n in stats(db).items():
            print(f'  {t}: {n}')
    if args.payload:
        print(json.dumps(read_payload(db), ensure_ascii=False))
    if not (args.build or args.stats or args.payload):
        p.print_help()
    return 0


if __name__ == '__main__':
    sys.exit(main())
