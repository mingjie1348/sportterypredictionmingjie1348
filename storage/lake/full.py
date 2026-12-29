"""storage.lake.full — 全库全表 Parquet 湖仓导出 (全数据模式唯一湖仓)。

本模块把工作区内**所有 SQLite 业务库的全部表**无损镜像为 Parquet:

    data/lake/databases/
      _manifest.json
      <namespace>/<table>/data.parquet
      historical_odds/odds_change_history/season=YYYY/month=MM/data.parquet

设计要点:
  - 只读源 SQLite; 通过 sqlite3 原生行 + PRAGMA 类型推断直接构建 Arrow Table,
    避免 pandas 对含 NULL 整数列的 float 推断漂移。
  - SQLite 动态类型导致的单列混合类型按无损规则拆分: 数值留原列 (Int64/double),
    字符串迁入 `<col>_str` (历史特例 odds_change_history.sporttery_match_id → match_num)。
  - 列顺序、行内容、NULL 全部保留; 写入前按主键/日期列稳定排序。
  - 产物独立目录 + 清单 sha256 + 原子替换, 不触碰任何 SQLite 读路径。

用法:
    from storage.lake.full import export_full_lake, load_full_manifest, full_lake_fresh
    manifest = export_full_lake()
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import pyarrow as pa
import pyarrow.parquet as pq

from storage.json_store import atomic_write_json

ROOT = Path(__file__).resolve().parents[2]
LAKE_REL = Path('data') / 'lake'
FULL_REL = LAKE_REL / 'databases'
FULL_MANIFEST_NAME = '_manifest.json'
FULL_CONTRACT_VERSION = 2

# SQLite 动态类型导致的单列 int/str 混合: 拆成 BIGINT + VARCHAR 两列 (信息无损)。
MIXED_ID_SPLIT = {
    'table': 'odds_change_history',
    'column': 'sporttery_match_id',
    'int_column': 'sporttery_match_id',
    'str_column': 'match_num',
}


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    """流式 sha256, 用于清单新鲜度校验。"""
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(chunk), b''):
            h.update(block)
    return h.hexdigest()


def partition_values(match_date: str) -> Optional[Tuple[str, str]]:
    """从 ISO 日期取 (season, month); 非法日期抛 ValueError。"""
    s = str(match_date)
    if len(s) < 7 or s[4] != '-':
        raise ValueError('非法 match_date: %r' % (match_date,))
    season, month = s[:4], s[5:7]
    if not (season.isdigit() and month.isdigit() and 1 <= int(month) <= 12):
        raise ValueError('非法 match_date: %r' % (match_date,))
    return season, month

# 已退役源 SQLite 的冻结归档命名空间: 源库删除后, 既有 Parquet 与清单条目
# 在后续全量导出时原样保留, 不随旧库一起消失 (全数据模式下湖仓为唯一事实源)。
FROZEN_NAMESPACES = frozenset({'sporttery_history'})

# 沿用 silver 的分区策略: 仅大体量赔率变动表按月分区, 其余单文件
MONTH_PARTITION_TABLES = {('historical_odds', 'odds_change_history')}
DEFAULT_COMPRESSION = 'zstd'
DEFAULT_COMPRESSION_LEVEL = 3
ROW_GROUP_SIZE = 100_000


def discover_databases(root=None) -> List[Path]:
    """返回所有需要入湖的 SQLite 库 (排除备份副本), 按路径排序保证确定性。"""
    root = Path(root) if root else ROOT
    dbs = list((root / 'predictions').glob('*.db'))
    dbs += list((root / 'baseline').glob('**/*.db')) if (root / 'baseline').exists() else []
    return sorted(p.resolve() for p in dbs if p.is_file())


def db_namespace(db_path, root=None) -> str:
    """为每个库生成唯一可读的命名空间 (predictions 下用文件名, 其余用路径段)。"""
    root = Path(root) if root else ROOT
    resolved = Path(db_path).resolve()
    try:
        rel = resolved.relative_to(root.resolve())
    except ValueError:
        return resolved.stem
    parts = list(rel.with_suffix('').parts)
    if len(parts) >= 2 and parts[0] == 'predictions':
        return parts[1]
    return '__'.join(parts)


def _table_names(conn: sqlite3.Connection) -> List[str]:
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _table_meta(conn: sqlite3.Connection, table: str) -> Tuple[List[str], List[str]]:
    info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    cols = [r[1] for r in info]
    pk = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])]
    return cols, pk


def _classify(value):
    if isinstance(value, bool):
        return 'bool'
    if isinstance(value, int):
        return 'int'
    if isinstance(value, float):
        return 'float'
    if isinstance(value, str):
        return 'str'
    if isinstance(value, (bytes, bytearray, memoryview)):
        return 'bytes'
    return 'other'


def _arrow_type(t: str):
    return {
        'int': pa.int64(), 'float': pa.float64(), 'str': pa.string(),
        'bool': pa.bool_(), 'bytes': pa.binary(),
    }[t]


def _build_table(rows: Sequence[tuple], cols: Sequence[str],
                 namespace: str, table: str) -> Tuple[pa.Table, Dict]:
    """从 sqlite3 原生行构建 Arrow Table; 返回 (tbl, normalization_stats)。"""
    columns: Dict[str, List] = {c: [] for c in cols}
    for row in rows:
        for c, v in zip(cols, row):
            columns[c].append(bytes(v) if isinstance(v, (bytearray, memoryview)) else v)

    data: Dict[str, List] = {}
    norms: Dict = {}
    split = MIXED_ID_SPLIT
    for c in cols:
        vals = columns[c]
        types = {_classify(v) for v in vals if v is not None}
        if not types:
            data[c] = pa.array(vals, type=pa.null())
            continue
        if len(types) == 1:
            t = next(iter(types))
            data[c] = pa.array(vals, type=_arrow_type(t))
            continue
        # 数值 + 字符串混合: 无损拆列
        num_types = types & {'int', 'float'}
        if types - {'int', 'float', 'str'} or not num_types or 'str' not in types:
            raise ValueError('%s.%s 存在无法无损拆分的混合类型: %s'
                             % (namespace, table, sorted(types)))
        special = (namespace == 'historical_odds' and table == split['table']
                   and c == split['column'])
        str_col = split['str_column'] if special else c + '_str'
        num_type = pa.float64() if 'float' in num_types else pa.int64()
        data[c] = pa.array([v if _classify(v) in num_types else None for v in vals],
                           type=num_type)
        data[str_col] = pa.array([v if isinstance(v, str) else None for v in vals],
                                 type=pa.string())
        norms['mixed_type_split'] = {
            'column': c, 'str_column': str_col,
            'numeric_kept': sum(1 for v in vals if _classify(v) in num_types),
            'str_moved': sum(1 for v in vals if isinstance(v, str)),
            'null': sum(1 for v in vals if v is None),
        }

    names = list(data)
    arrays = [data[n] for n in names]
    return pa.Table.from_arrays(arrays, names=names), norms


def _sort_keys(cols: Sequence[str], pk: Sequence[str], date_col: str) -> List[str]:
    keys = [c for c in pk if c in cols]
    if date_col in cols and date_col not in keys:
        keys.insert(0, date_col)
    if not keys:
        keys = [c for c in cols if c in ('match_date', 'verify_date', 'id', 'key', 'date')]
    for c in cols:
        if len(keys) >= 4:
            break
        if c not in keys:
            keys.append(c)
    return keys[:4]


def _write_table(tbl: pa.Table, namespace: str, table: str, stage: Path,
                 partition: Optional[str], date_col: str) -> List[Dict]:
    tdir = stage / namespace / table
    tdir.mkdir(parents=True, exist_ok=True)
    files: List[Dict] = []
    if partition == 'month' and date_col in tbl.column_names:
        dates = tbl[date_col].to_pylist()
        parts = [partition_values(d) if isinstance(d, str) and len(d) >= 7 else None
                 for d in dates]
        keys = sorted({p for p in parts if p is not None})
        missing = sum(1 for p in parts if p is None)
        if missing:
            raise ValueError('%s.%s 有 %d 行非法 %s, 无法按月分区'
                             % (namespace, table, missing, date_col))
        for season, month in keys:
            mask = pa.array([p == (season, month) for p in parts], type=pa.bool_())
            sub = tbl.filter(mask).cast(tbl.schema)
            pdir = tdir / ('season=%s' % season) / ('month=%s' % month)
            pdir.mkdir(parents=True, exist_ok=True)
            path = pdir / 'data.parquet'
            pq.write_table(sub, path, compression=DEFAULT_COMPRESSION,
                           compression_level=DEFAULT_COMPRESSION_LEVEL,
                           use_dictionary=True, row_group_size=ROW_GROUP_SIZE)
            files.append({
                'path': path.relative_to(stage).as_posix(),
                'rows': int(sub.num_rows),
                'size_bytes': path.stat().st_size,
                'sha256': sha256_file(path),
            })
    else:
        path = tdir / 'data.parquet'
        pq.write_table(tbl, path, compression=DEFAULT_COMPRESSION,
                       compression_level=DEFAULT_COMPRESSION_LEVEL,
                       use_dictionary=True, row_group_size=ROW_GROUP_SIZE)
        files.append({
            'path': path.relative_to(stage).as_posix(),
            'rows': int(tbl.num_rows),
            'size_bytes': path.stat().st_size,
            'sha256': sha256_file(path),
        })
    return files


def export_full_lake(root=None, out_dir=None, *, databases: Optional[List[str]] = None,
                     db_paths: Optional[Sequence] = None) -> Dict:
    """只读导出 SQLite 库的全部表到 Parquet, 返回 manifest。

    默认扫描工作区全部库; 也可显式传入 db_paths 导出指定库 (如单库临时导出)。
    """
    root = Path(root) if root else ROOT
    out_dir = Path(out_dir).resolve() if out_dir else (root / FULL_REL).resolve()
    db_paths = ([Path(p).resolve() for p in db_paths] if db_paths
                else discover_databases(root))
    if databases:
        allowed = set(databases)
        db_paths = [p for p in db_paths if db_namespace(p, root) in allowed]
        if len({db_namespace(p, root) for p in db_paths}) != len(allowed):
            raise ValueError('未知的库命名空间: %s' % sorted(allowed))

    stamp = '%d_%s' % (os.getpid(), datetime.now().strftime('%Y%m%d%H%M%S'))
    stage = out_dir.parent / (out_dir.name + '.stage-' + stamp)
    old = out_dir.parent / (out_dir.name + '.old-' + stamp)
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()
    manifest = {
        'contract_version': FULL_CONTRACT_VERSION,
        'generated_at': datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds'),
        'root': str(root),
        'databases': {},
        'normalizations': [],
        'totals': {},
    }
    try:
        for db_path in db_paths:
            ns = db_namespace(db_path, root)
            conn = sqlite3.connect(f'file:{db_path.as_posix()}?mode=ro', uri=True)
            db_entry = {
                'path': str(db_path),
                'size_bytes': db_path.stat().st_size,
                'sha256': sha256_file(db_path),
                'sqlite_row_counts': {},
                'tables': {},
            }
            try:
                for table in _table_names(conn):
                    cols, pk = _table_meta(conn, table)
                    rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
                    tbl, norm = _build_table(rows, cols, ns, table)
                    date_col = 'match_date' if 'match_date' in tbl.column_names else (
                        'verify_date' if 'verify_date' in tbl.column_names else '')
                    sort_keys = _sort_keys(tbl.column_names, pk, date_col)
                    if sort_keys:
                        tbl = tbl.sort_by([(c, 'ascending') for c in sort_keys])
                    partition = 'month' if (ns, table) in MONTH_PARTITION_TABLES else None
                    files = _write_table(tbl, ns, table, stage, partition, date_col)
                    written = sum(f['rows'] for f in files)
                    if written != len(rows):
                        raise RuntimeError('%s.%s 行数不一致: sqlite=%d parquet=%d'
                                           % (ns, table, len(rows), written))
                    db_entry['sqlite_row_counts'][table] = len(rows)
                    if norm:
                        manifest['normalizations'].append({'database': ns, 'table': table, **norm})
                    db_entry['tables'][table] = {
                        'namespace': ns,
                        'view': f'{ns}__{table}',
                        'partition': partition,
                        'sort_by': sort_keys,
                        'unique_key': list(pk),
                        'date_col': date_col,
                        'rows': written,
                        'columns': list(tbl.column_names),
                        'arrow_schema': {f.name: str(f.type) for f in tbl.schema},
                        'files': files,
                        'size_bytes': sum(f['size_bytes'] for f in files),
                    }
            finally:
                conn.close()
            manifest['databases'][ns] = db_entry

        # 冻结归档: 源库已退役的命名空间从旧湖仓原样迁入新 stage。
        old_manifest = load_full_manifest(out_dir, root)
        if old_manifest:
            for ns in sorted(FROZEN_NAMESPACES):
                if ns in manifest['databases'] or ns not in old_manifest['databases']:
                    continue
                src_ns = out_dir / ns
                if not src_ns.is_dir():
                    continue
                shutil.copytree(src_ns, stage / ns)
                db_entry = json.loads(json.dumps(old_manifest['databases'][ns]))
                db_entry['frozen_archive'] = True
                manifest['databases'][ns] = db_entry
                for norm in old_manifest.get('normalizations', []):
                    if norm.get('database') == ns:
                        manifest['normalizations'].append(dict(norm))

        # totals 基于最终 manifest (含冻结归档) 统计, 保证与视图/文件清单一致
        all_tables = [t for d in manifest['databases'].values() for t in d['tables'].values()]
        manifest['totals'] = {
            'databases': len(manifest['databases']),
            'tables': len(all_tables),
            'rows': sum(t['rows'] for t in all_tables),
            'parquet_files': sum(len(t['files']) for t in all_tables),
            'size_bytes': sum(t['size_bytes'] for t in all_tables),
        }
        atomic_write_json(stage / FULL_MANIFEST_NAME, manifest)
        renamed_old = False
        if out_dir.exists():
            os.rename(out_dir, old)
            renamed_old = True
        try:
            os.rename(stage, out_dir)
        except Exception:
            if renamed_old:
                os.rename(old, out_dir)
            raise
        if renamed_old:
            shutil.rmtree(old, ignore_errors=True)
        manifest['elapsed_s'] = round(time.perf_counter() - t0, 2)
        return manifest
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def load_full_manifest(out_dir=None, root=None) -> Optional[Dict]:
    root = Path(root) if root else ROOT
    out_dir = Path(out_dir).resolve() if out_dir else (root / FULL_REL).resolve()
    p = out_dir / FULL_MANIFEST_NAME
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else None


def full_lake_fresh(out_dir=None, root=None) -> bool:
    """校验清单内所有 Parquet 与源 SQLite 的 sha256 是否与当前一致。"""
    root = Path(root) if root else ROOT
    out_dir = Path(out_dir).resolve() if out_dir else (root / FULL_REL).resolve()
    m = load_full_manifest(out_dir, root)
    if not m or m.get('contract_version') != FULL_CONTRACT_VERSION:
        return False
    for ns, db in m['databases'].items():
        if ns not in FROZEN_NAMESPACES:
            src = Path(db['path'])
            if not src.is_file() or sha256_file(src) != db['sha256']:
                return False
        for t in db['tables'].values():
            for f in t['files']:
                p = out_dir / f['path']
                if not p.is_file() or sha256_file(p) != f['sha256']:
                    return False
    return True
