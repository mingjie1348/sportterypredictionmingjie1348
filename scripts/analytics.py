#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DuckDB 可选分析层 CLI — Parquet 湖仓直读 → 聚合 → 快照 → 写回主库。

纯数据库设计的一环: 全部业务表已导出至 Parquet 湖仓 (data/lake/databases/),
分析层由 DuckDB 直接 read_parquet 做多维 OLAP 聚合 (主库变化时自动重导出
Parquet), 产出 predictions/analytics_snapshot.json 并把同一份快照 UPSERT
进主库的 analytics 表, 供静态门户展示; 不生成任何 HTML/PDF 报告文件。

duckdb 是**可选依赖**: 未安装时打印提示并以 0 退出 (优雅降级), 因此云端
--soft 流水线与门户构建不会因分析层缺失而中断。

用法:
    python scripts/analytics.py --export          # 聚合 + 导出快照 + 写回主库
    python scripts/analytics.py --export --json   # 同时把快照打到 stdout
    python scripts/analytics.py --query "SELECT ..."   # 任意只读分析 SQL
    python scripts/analytics.py --check           # 只报告可用性与引擎版本
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
for _p in (str(ROOT), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from storage.duckdb_analytics import (  # noqa: E402
    Analytics, DuckDBUnavailable, available, engine_version,
)


def main(argv=None):
    p = argparse.ArgumentParser(description='DuckDB 可选分析层 (portal.db 多维聚合)')
    p.add_argument('--export', action='store_true', help='聚合并导出快照 + 写回主库')
    p.add_argument('--query', help='在分析库上执行任意只读 SQL, 输出 JSON 行')
    p.add_argument('--json', action='store_true', help='--export 时同时输出快照 JSON')
    p.add_argument('--check', action='store_true', help='只检查分析层可用性')
    p.add_argument('--db', help='自定义 portal.db 路径 (测试用)')
    args = p.parse_args(argv)

    if not available():
        print('[analytics] 跳过: duckdb 未安装 (可选依赖, pip install duckdb); '
              '门户与回测数据不受影响')
        return 0
    if args.check:
        print(f'[analytics] 可用: duckdb {engine_version()}')
        return 0

    db = Path(args.db).resolve() if args.db else None
    try:
        a = Analytics()
        if args.query:
            print(json.dumps(a.query(args.query, db), ensure_ascii=False, indent=2))
            return 0
        if args.export:
            snap = a.run(db)
            if args.json:
                print(json.dumps(snap, ensure_ascii=False, indent=2))
            else:
                ov = snap.get('overview') or {}
                dims = snap.get('dimensions') or {}
                print(f'[analytics] {snap["engine"]} · 快照 {a.snapshot_path.name} '
                      f'· 已写回 {a.layout.primary_db.name}.analytics')
                print(f'[analytics] 关联场次 {ov.get("n", 0)} · '
                      f'HAD 命中率 {ov.get("had_rate")}% · 平均 ROI {ov.get("avg_roi")} · '
                      f'维度 {len(dims)} 组 · 趋势 {len(snap.get("trend") or [])} 点')
            return 0
    except DuckDBUnavailable as exc:
        print(f'[analytics] 跳过: {exc}')
        return 0
    except Exception as exc:  # noqa: BLE001 - 可选分析层失败不阻断流水线
        print(f'[analytics] 警告: 分析失败但门户构建不受影响: {exc}', file=sys.stderr)
        return 0

    p.print_help()
    return 0


if __name__ == '__main__':
    sys.exit(main())
