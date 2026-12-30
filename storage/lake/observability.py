"""storage.lake.observability — 湖仓导出/对账/查询耗时与 STALE/校验失败计数。

以原子 JSON 追加到 data/lake/observability.json (回归测试可用自定义 root),
供 storage.health.run_health 与每日健康报告读取。只写统计, 不触碰任何 SQLite 或 Parquet。
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from storage.json_store import atomic_write_json
from storage.lake.full import LAKE_REL, ROOT

_LOCK = threading.Lock()
MAX_EVENTS = 200


def metrics_path(root=None) -> Path:
    base = Path(root) if root else ROOT
    return base / LAKE_REL / 'observability.json'


def _blank() -> Dict[str, Any]:
    return {
        'schema': 'storage.lake.observability.v1',
        'updated_at': None,
        'counters': {
            'export_count': 0, 'export_incremental_count': 0,
            'reconcile_count': 0, 'reconcile_fail_count': 0,
            'query_count': 0, 'query_duckdb_count': 0, 'query_sqlite_point_count': 0,
            'freshness_check_count': 0, 'stale_count': 0,
            'validation_fail_count': 0,
        },
        'timings': {
            'export_last_s': None, 'export_avg_s': None, 'export_max_s': None,
            'reconcile_last_s': None, 'reconcile_avg_s': None,
            'query_last_s': None, 'query_avg_s': None,
            'freshness_last_s': None,
        },
        'last_errors': [],
        'events': [],
    }


def load_observability(root=None) -> Dict[str, Any]:
    p = metrics_path(root)
    if not p.is_file():
        return _blank()
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return _blank()
    base = _blank()
    base.update(data)
    base['counters'] = {**base['counters'], **(data.get('counters') or {})}
    base['timings'] = {**base['timings'], **(data.get('timings') or {})}
    return base


def record_event(kind: str, *, elapsed_s: Optional[float] = None,
                 ok: bool = True, stale: bool = False,
                 route: Optional[str] = None, incremental: bool = False,
                 errors: Optional[List[str]] = None, root=None) -> Dict[str, Any]:
    """记录一次导出/对账/查询/新鲜度事件并更新滚动统计。"""
    with _LOCK:
        data = load_observability(root)
        c, t = data['counters'], data['timings']
        dt = float(elapsed_s) if elapsed_s is not None else None
        if kind == 'export':
            c['export_count'] += 1
            c['export_incremental_count'] += int(incremental)
            if dt is not None:
                prev = c['export_count'] - 1
                avg = (t['export_avg_s'] or 0.0)
                t['export_avg_s'] = round((avg * prev + dt) / c['export_count'], 4)
                t['export_last_s'] = round(dt, 4)
                t['export_max_s'] = round(max(t['export_max_s'] or 0.0, dt), 4)
        elif kind == 'reconcile':
            c['reconcile_count'] += 1
            c['reconcile_fail_count'] += int(not ok)
            if dt is not None:
                prev = c['reconcile_count'] - 1
                avg = (t['reconcile_avg_s'] or 0.0)
                t['reconcile_avg_s'] = round((avg * prev + dt) / c['reconcile_count'], 4)
                t['reconcile_last_s'] = round(dt, 4)
        elif kind == 'query':
            c['query_count'] += 1
            c['query_duckdb_count'] += int(route != 'sqlite_point')
            c['query_sqlite_point_count'] += int(route == 'sqlite_point')
            if dt is not None:
                prev = c['query_count'] - 1
                avg = (t['query_avg_s'] or 0.0)
                t['query_avg_s'] = round((avg * prev + dt) / c['query_count'], 4)
                t['query_last_s'] = round(dt, 4)
        elif kind == 'freshness':
            c['freshness_check_count'] += 1
            c['stale_count'] += int(stale or not ok)
            if dt is not None:
                t['freshness_last_s'] = round(dt, 4)
        if not ok or errors:
            c['validation_fail_count'] += 1
            data['last_errors'] = (list(errors or [kind]) + data['last_errors'])[:20]
        data['updated_at'] = datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')
        data['events'] = ([{
            'kind': kind, 'at': data['updated_at'], 'ok': ok, 'stale': stale,
            'route': route, 'elapsed_s': round(dt, 4) if dt is not None else None,
            'errors': errors or [],
        }] + data['events'])[:MAX_EVENTS]
        atomic_write_json(metrics_path(root), data)
        return data
