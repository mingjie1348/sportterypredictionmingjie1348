"""storage.lake.export — SQLite → Parquet 影子导出 (阶段①, 零侵入)。

只读源库, 全部产物写入独立目录 (默认 data/lake/silver), 不触碰任何现有
SQLite 读路径。写入协议: 临时目录生成 → 行数校验 → manifest → 原子替换。

用法:
    from storage.lake.export import export_lake
    manifest = export_lake('predictions/historical_odds.db', 'data/lake/silver')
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
from typing import Dict, List, Optional

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from storage.json_store import atomic_write_json
from storage.lake.spec import (
    CONTRACT_VERSION, MANIFEST_NAME, MIXED_ID_SPLIT, TABLES,
    TableSpec, partition_values, table_dir,
)


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(chunk), b''):
            h.update(block)
    return h.hexdigest()


def _normalize_frame(df: pd.DataFrame, spec: TableSpec) -> tuple:
    """按契约规范化 DataFrame, 返回 (df, normalization_stats)。"""
    stats = {}
    split = MIXED_ID_SPLIT
    if spec.name == split['table'] and split['column'] in df.columns:
        col = split['column']
        raw = df[col]
        is_str = raw.map(lambda v: isinstance(v, str))
        is_num = raw.map(lambda v: isinstance(v, (int, float)) and not isinstance(v, bool))
        is_null = raw.isna()
        if not (is_str | is_num | is_null).all():
            bad = raw[~(is_str | is_num | is_null)].head(3).tolist()
            raise ValueError('%s.%s 存在未预期类型: %r' % (spec.name, col, bad))
        str_part = raw.where(is_str)
        num_part = raw.where(is_num)
        df = df.copy()
        insert_at = df.columns.get_loc(col) + 1
        df.insert(insert_at, split['str_column'], str_part.astype('object'))
        df[col] = pd.array(num_part.tolist(), dtype='Int64')
        stats['mixed_id_split'] = {
            'column': col,
            'int_column': split['int_column'],
            'str_column': split['str_column'],
            'int_kept': int(is_num.sum()),
            'str_moved': int(is_str.sum()),
            'null': int(is_null.sum()),
        }

    # 逐列类型一致性校验 (只允许单类型 + NULL)
    for col in df.columns:
        s = df[col]
        types = {type(v).__name__ for v in s.dropna().tolist()}
        # 抽样加速: 全量类型集合在 pandas 列上通常是同质的; 混合列显式报错
        if len(types) > 1:
            raise ValueError('%s.%s 列类型不唯一: %s' % (spec.name, col, sorted(types)))
        if not types:
            continue
        t = next(iter(types))
        if t in ('int',):
            df[col] = s.astype('Int64')
        elif t == 'float':
            df[col] = s.astype('float64')
        elif t == 'str':
            df[col] = s.astype('object')
        elif t == 'bool':
            df[col] = s.astype('boolean')
        else:
            raise ValueError('%s.%s 不支持的列类型: %s' % (spec.name, col, t))
    return df, stats


def _write_table(df: pd.DataFrame, spec: TableSpec, stage: Path,
                 schema: pa.Schema) -> List[Dict]:
    tdir = table_dir(stage, spec.name)
    tdir.mkdir(parents=True, exist_ok=True)
    files = []
    if spec.partition == 'month':
        parts = df[spec.date_col].map(partition_values)
        keys = sorted(set(parts.tolist()))
        for season, month in keys:
            mask = parts == (season, month)
            sub = df.loc[mask]
            pdir = tdir / ('season=%s' % season) / ('month=%s' % month)
            pdir.mkdir(parents=True, exist_ok=True)
            path = pdir / 'data.parquet'
            # 所有分区强制同一 Arrow schema: 避免全 NULL 分区被写成 NULL 类型
            # 导致 DuckDB 跨分区读取时 VARCHAR/NULL schema 冲突。
            tbl = pa.Table.from_pandas(sub, preserve_index=False).cast(schema)
            pq.write_table(tbl, path, compression=spec.compression,
                           compression_level=spec.compression_level,
                           use_dictionary=True, row_group_size=spec.row_group_size)
            files.append({
                'path': path.relative_to(stage).as_posix(),
                'rows': int(tbl.num_rows),
                'size_bytes': path.stat().st_size,
                'sha256': sha256_file(path),
            })
    elif spec.partition is None:
        path = tdir / 'data.parquet'
        tbl = pa.Table.from_pandas(df, preserve_index=False).cast(schema)
        pq.write_table(tbl, path, compression=spec.compression,
                       compression_level=spec.compression_level,
                       use_dictionary=True, row_group_size=spec.row_group_size)
        files.append({
            'path': path.relative_to(stage).as_posix(),
            'rows': int(tbl.num_rows),
            'size_bytes': path.stat().st_size,
            'sha256': sha256_file(path),
        })
    else:
        raise ValueError('未知分区策略: %r' % (spec.partition,))
    return files


def export_lake(db_path, out_dir, *, tables: Optional[List[str]] = None) -> Dict:
    """只读导出 SQLite 指定表到 Parquet 影子树, 返回 manifest dict。"""
    db_path = Path(db_path).resolve()
    out_dir = Path(out_dir).resolve()
    if not db_path.exists():
        raise FileNotFoundError(db_path)
    names = list(tables) if tables else list(TABLES)
    unknown = [n for n in names if n not in TABLES]
    if unknown:
        raise ValueError('未登记的表: %s' % unknown)

    stamp = '%d_%s' % (os.getpid(), datetime.now().strftime('%Y%m%d%H%M%S'))
    stage = out_dir.parent / (out_dir.name + '.stage-' + stamp)
    old = out_dir.parent / (out_dir.name + '.old-' + stamp)
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()
    try:
        conn = sqlite3.connect('file:%s?mode=ro' % db_path.as_posix(), uri=True)
        manifest = {
            'contract_version': CONTRACT_VERSION,
            'generated_at': datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds'),
            'source': {
                'path': str(db_path),
                'size_bytes': db_path.stat().st_size,
                'sha256': sha256_file(db_path),
                'sqlite_row_counts': {},
            },
            'normalizations': [],
            'tables': {},
            'reconciliation': None,
        }
        try:
            for name in names:
                spec = TABLES[name]
                df = pd.read_sql_query('SELECT * FROM "%s"' % name, conn)
                sqlite_rows = len(df)
                df, norm_stats = _normalize_frame(df, spec)
                sort_cols = [c for c in spec.sort_by if c in df.columns]
                df = df.sort_values(sort_cols, kind='mergesort', na_position='last').reset_index(drop=True)
                pa_schema = pa.Table.from_pandas(df, preserve_index=False).schema
                files = _write_table(df, spec, stage, pa_schema)
                written = sum(f['rows'] for f in files)
                if written != sqlite_rows:
                    raise RuntimeError('%s 行数不一致: sqlite=%d parquet=%d'
                                       % (name, sqlite_rows, written))

                manifest['source']['sqlite_row_counts'][name] = sqlite_rows
                if norm_stats:
                    manifest['normalizations'].append({'table': name, **norm_stats})
                manifest['tables'][name] = {
                    'partition': spec.partition,
                    'sort_by': list(spec.sort_by),
                    'unique_key': list(spec.unique_key),
                    'date_col': spec.date_col,
                    'rows': written,
                    'columns': [f.name for f in pa_schema],
                    'arrow_schema': {f.name: str(f.type) for f in pa_schema},
                    'files': files,
                    'size_bytes': sum(f['size_bytes'] for f in files),
                }
        finally:
            conn.close()

        atomic_write_json(stage / MANIFEST_NAME, manifest)
        # 原子切换: old 先让位, 失败则回滚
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


def load_manifest(out_dir) -> Optional[Dict]:
    p = Path(out_dir) / MANIFEST_NAME
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else None
