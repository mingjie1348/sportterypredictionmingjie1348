"""storage.lake.reconcile — Parquet 影子镜像 vs SQLite 全量对账 (阶段①)。

对账口径 (逐表):
  1. manifest 契约/文件清单/源文件 sha256 一致;
  2. 行数、列名与 Arrow schema 一致;
  3. pyarrow Table.equals 精确比对 (排序后全字段、含 NULL, 零容差);
  4. 规范化拆分 (odds_change_history.sporttery_match_id) 无损可逆;
  5. 空值计数、数值列 min/max/sum、日期范围、业务唯一键重复数一致。

任一项失败 → report['ok'] = False, CLI 返回 1。
"""
from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import duckdb
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc

from storage.json_store import atomic_write_json
from storage.lake.export import _normalize_frame, load_manifest, sha256_file
from storage.lake.spec import CONTRACT_VERSION, MANIFEST_NAME, TABLES, parquet_glob


def _read_sqlite_canonical(conn: sqlite3.Connection, name: str) -> tuple:
    df = pd.read_sql_query('SELECT * FROM "%s"' % name, conn)
    df, norm = _normalize_frame(df, TABLES[name])
    return df, norm


def _read_duckdb_table(con: duckdb.DuckDBPyConnection,
                       out_dir: Path, name: str, columns: List[str]) -> pa.Table:
    sql = "SELECT %s FROM read_parquet('%s', hive_partitioning=true)" % (
        ', '.join('"%s"' % c for c in columns),
        parquet_glob(out_dir, name),
    )
    return con.sql(sql).to_arrow_table()


def _cast_to_schema(tbl: pa.Table, schema: pa.Schema) -> pa.Table:
    return tbl.select(schema.names).cast(schema)


def _sort_table(tbl: pa.Table, sort_by: List[str]) -> pa.Table:
    keys = [(c, 'ascending') for c in sort_by if c in tbl.column_names]
    return tbl.sort_by(keys) if keys else tbl


def _csv_hash(tbl: pa.Table, columns: List[str]) -> str:
    """确定性 CSV 摘要 (便于人工定位差异), 精确判定仍以 Table.equals 为准。"""
    df = tbl.select(columns).to_pandas()
    csv = df.to_csv(index=False, na_rep='\\N', float_format='%.17g', lineterminator='\n')
    return hashlib.sha256(csv.encode('utf-8')).hexdigest()


def _numeric_summary(tbl: pa.Table) -> Dict:
    out = {}
    for field in tbl.schema:
        if pa.types.is_integer(field.type) or pa.types.is_floating(field.type):
            col = tbl[field.name]
            out[field.name] = {
                'nulls': int(col.null_count),
                'min': pc.min(col).as_py(),
                'max': pc.max(col).as_py(),
                'sum': pc.sum(col).as_py(),
            }
    return out


def _duplicate_count(tbl: pa.Table, key: tuple) -> int:
    df = tbl.select(list(key)).to_pandas()
    return int(df.duplicated().sum())


def reconcile_lake(db_path, out_dir, *, report_path=None,
                   con: Optional[duckdb.DuckDBPyConnection] = None) -> Dict:
    """逐表核对 Parquet 与 SQLite; 返回报告并更新 manifest.reconciliation。"""
    db_path = Path(db_path).resolve()
    out_dir = Path(out_dir).resolve()
    manifest = load_manifest(out_dir)
    errors: List[str] = []
    if manifest is None:
        return {'ok': False, 'errors': ['manifest 不存在: %s' % (out_dir / MANIFEST_NAME)], 'tables': {}}
    if manifest['contract_version'] != CONTRACT_VERSION:
        errors.append('契约版本不匹配: %s != %s' % (manifest['contract_version'], CONTRACT_VERSION))
    db_sha = sha256_file(db_path)
    if manifest['source']['sha256'] != db_sha:
        errors.append('源 SQLite 自导出后已变化 (src=%s now=%s)'
                      % (manifest['source']['sha256'][:12], db_sha[:12]))

    own_con = con is None
    duck = con or duckdb.connect()
    report: Dict = {
        'generated_at': datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds'),
        'ok': False,
        'db': str(db_path),
        'db_sha256': db_sha,
        'out_dir': str(out_dir),
        'tables': {},
        'errors': errors,
    }
    try:
        sq = sqlite3.connect('file:%s?mode=ro' % db_path.as_posix(), uri=True)
        try:
            for name, spec in TABLES.items():
                entry = manifest['tables'].get(name)
                if entry is None:
                    errors.append('%s: manifest 缺表' % name)
                    continue
                # 文件清单核对
                for f in entry['files']:
                    p = out_dir / f['path']
                    if not p.exists():
                        errors.append('%s: 缺文件 %s' % (name, f['path']))
                    elif sha256_file(p) != f['sha256']:
                        errors.append('%s: 文件校验和不符 %s' % (name, f['path']))

                df_sq, norm_sq = _read_sqlite_canonical(sq, name)
                cols = entry['columns']
                schema = pa.schema([pa.field(c, pa.type_for_alias(t))
                                    for c, t in entry['arrow_schema'].items()])
                tbl_sq = _sort_table(pa.Table.from_pandas(df_sq[cols], schema=schema,
                                                          preserve_index=False), spec.sort_by)
                tbl_dq = _sort_table(_cast_to_schema(
                    _read_duckdb_table(duck, out_dir, name, cols), schema), spec.sort_by)

                equal = tbl_sq.equals(tbl_dq, check_metadata=False)
                if not equal:
                    errors.append('%s: Parquet 与 SQLite 行级内容不一致' % name)
                if tbl_sq.num_rows != entry['rows'] or tbl_dq.num_rows != entry['rows']:
                    errors.append('%s: 行数不一致 (sqlite=%d duckdb=%d manifest=%d)'
                                  % (name, tbl_sq.num_rows, tbl_dq.num_rows, entry['rows']))
                if tbl_sq.column_names != tbl_dq.column_names:
                    errors.append('%s: 列名不一致' % name)

                num_sq, num_dq = _numeric_summary(tbl_sq), _numeric_summary(tbl_dq)
                if num_sq != num_dq:
                    errors.append('%s: 数值列聚合不一致' % name)
                dup_sq = _duplicate_count(tbl_sq, spec.unique_key)
                dup_dq = _duplicate_count(tbl_dq, spec.unique_key)
                if dup_sq or dup_dq:
                    errors.append('%s: 业务唯一键重复 (sqlite=%d duckdb=%d)'
                                  % (name, dup_sq, dup_dq))

                # 混合列拆分无损验证
                split_check = None
                if norm_sq.get('mixed_id_split'):
                    n = norm_sq['mixed_id_split']
                    split_check = {
                        **n,
                        'parquet_int_nonnull': int(tbl_dq.num_rows - tbl_dq[n['int_column']].null_count),
                        'parquet_str_nonnull': int(tbl_dq.num_rows - tbl_dq[n['str_column']].null_count),
                        'lossless': (tbl_dq.num_rows - tbl_dq[n['int_column']].null_count == n['int_kept']
                                     and tbl_dq.num_rows - tbl_dq[n['str_column']].null_count == n['str_moved']),
                    }
                    if not split_check['lossless']:
                        errors.append('%s: 混合 ID 拆分有损: %s' % (name, split_check))

                date_col = spec.date_col
                if date_col in tbl_sq.column_names:
                    dmin, dmax = pc.min(tbl_sq[date_col]).as_py(), pc.max(tbl_sq[date_col]).as_py()
                else:
                    dmin = dmax = None

                report['tables'][name] = {
                    'rows': int(tbl_sq.num_rows),
                    'columns': cols,
                    'exact_table_equal': equal,
                    'csv_sha256_sqlite': _csv_hash(tbl_sq, cols),
                    'csv_sha256_duckdb': _csv_hash(tbl_dq, cols),
                    'numeric_summary_equal': num_sq == num_dq,
                    'unique_key': list(spec.unique_key),
                    'unique_key_duplicates': {'sqlite': dup_sq, 'duckdb': dup_dq},
                    'date_range': {'min': dmin, 'max': dmax},
                    'mixed_id_split': split_check,
                    'files': len(entry['files']),
                    'size_bytes': sum(f['size_bytes'] for f in entry['files']),
                }
        finally:
            sq.close()
    finally:
        if own_con:
            duck.close()

    report['ok'] = not errors
    if report_path:
        report_path = Path(report_path)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(report_path, report)
        report['report_path'] = str(report_path)

    manifest['reconciliation'] = {
        'ok': report['ok'],
        'generated_at': report['generated_at'],
        'errors': errors,
        'report_path': str(report_path) if report_path else None,
    }
    atomic_write_json(out_dir / MANIFEST_NAME, manifest)
    return report
