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
import threading
import time
from contextlib import contextmanager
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
VERSIONS_DIRNAME = 'versions'
POINTER_NAME = '_pointer.json'
KEEP_VERSIONS = 2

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


def partition_values(match_date: str, *, quarter: bool = False) -> Optional[Tuple[str, str]]:
    """从 ISO 日期取 (season, month) 或 (season, quarter); 非法日期抛 ValueError。"""
    s = str(match_date)
    if len(s) < 7 or s[4] != '-':
        raise ValueError('非法 match_date: %r' % (match_date,))
    season, month = s[:4], s[5:7]
    if not (season.isdigit() and month.isdigit() and 1 <= int(month) <= 12):
        raise ValueError('非法 match_date: %r' % (match_date,))
    if quarter:
        return season, 'Q%d' % ((int(month) - 1) // 3 + 1)
    return season, month


def auto_partition(ns: str, table: str, rows: int, est_bytes: int,
                   date_col: str) -> Optional[str]:
    """P2-1: 按行/体积阈值选择分区粒度 (month / quarter / 单文件)。"""
    if not date_col:
        return None
    if (ns, table) in MONTH_PARTITION_TABLES or rows >= AUTO_PARTITION_ROWS:
        return 'month'
    if rows >= AUTO_PARTITION_ROWS // 5 or est_bytes >= AUTO_PARTITION_BYTES:
        return 'quarter'
    return None

# 已退役源 SQLite 的冻结归档命名空间: 源库删除后, 既有 Parquet 与清单条目
# 在后续全量导出时原样保留, 不随旧库一起消失 (全数据模式下湖仓为唯一事实源)。
FROZEN_NAMESPACES = frozenset({'sporttery_history'})

# 沿用 silver 的分区策略: 仅大体量赔率变动表按月分区, 其余单文件
MONTH_PARTITION_TABLES = {('historical_odds', 'odds_change_history')}
DEFAULT_COMPRESSION = 'zstd'
DEFAULT_COMPRESSION_LEVEL = 3
ROW_GROUP_SIZE = 256_000
# P2-1: 按行/体积阈值自动分区; 小月份按季度合并, 避免碎片文件
AUTO_PARTITION_ROWS = 50_000
AUTO_PARTITION_BYTES = 8 * 1024 * 1024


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


def _parquet_glob(out_dir: Path, namespace: str, table: str) -> str:
    """DuckDB / pyarrow 读取单表 Parquet 的 glob (单文件与 hive 分区通用)。"""
    return (Path(out_dir) / namespace / table / '**' / '*.parquet').as_posix()


def _file_entry(path: Path, stage: Path, rows: int) -> Dict:
    digest = sha256_file(path)
    st = path.stat()
    return {
        'path': path.relative_to(stage).as_posix(),
        'rows': int(rows),
        'size_bytes': st.st_size,
        'mtime_ns': st.st_mtime_ns,
        'sha256': digest,
    }


def _write_table(tbl: pa.Table, namespace: str, table: str, stage: Path,
                 partition: Optional[str], date_col: str,
                 *, prev_entry: Optional[Dict] = None,
                 reuse_dir: Optional[Path] = None) -> List[Dict]:
    tdir = stage / namespace / table
    tdir.mkdir(parents=True, exist_ok=True)
    files: List[Dict] = []
    prev_by_path = {f['path']: f for f in (prev_entry or {}).get('files', [])}

    def _emit(sub: pa.Table, path: Path) -> None:
        rel = path.relative_to(stage).as_posix()
        prev = prev_by_path.get(rel)
        pq.write_table(sub, path, compression=DEFAULT_COMPRESSION,
                       compression_level=DEFAULT_COMPRESSION_LEVEL,
                       use_dictionary=True, row_group_size=ROW_GROUP_SIZE)
        entry = _file_entry(path, stage, sub.num_rows)
        if (prev and reuse_dir is not None and
                prev.get('sha256') == entry['sha256'] and
                prev.get('rows') == entry['rows']):
            src = reuse_dir / rel
            if src.is_file():
                path.unlink()
                try:
                    os.link(src, path)
                except OSError:
                    shutil.copy2(src, path)
                entry = dict(prev)
        files.append(entry)

    if partition in ('month', 'quarter') and date_col in tbl.column_names:
        is_q = partition == 'quarter'
        # 契约表保持 season=/month= 兼容; 自动分区表加 p_ 前缀避免与业务列 season 冲突
        legacy = (namespace, table) in MONTH_PARTITION_TABLES
        season_dir, month_dir, quarter_dir = (
            ('season', 'month', 'quarter') if legacy else ('p_season', 'p_month', 'p_quarter'))
        dates = tbl[date_col].to_pylist()
        parts = [partition_values(d, quarter=is_q) if isinstance(d, str) and len(d) >= 7 else None
                 for d in dates]
        keys = sorted({p for p in parts if p is not None})
        missing = sum(1 for p in parts if p is None)
        if missing:
            raise ValueError('%s.%s 有 %d 行非法 %s, 无法按%s分区'
                             % (namespace, table, missing, date_col, partition))
        for season, bucket in keys:
            mask = pa.array([p == (season, bucket) for p in parts], type=pa.bool_())
            sub = tbl.filter(mask).cast(tbl.schema)
            pdir = tdir / ('%s=%s' % (season_dir, season)) / (
                ('%s=%s' % (quarter_dir, bucket)) if is_q else ('%s=%s' % (month_dir, bucket)))
            pdir.mkdir(parents=True, exist_ok=True)
            _emit(sub, pdir / 'data.parquet')
    else:
        _emit(tbl, tdir / 'data.parquet')
    return files


@contextmanager
def lake_export_lock(out_dir: Path, timeout: float = 60.0):
    """跨进程导出互斥锁, 防止并发导出交错替换目录。"""
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    lock_path = out_dir.parent / (out_dir.name + '.export.lock')
    with open(lock_path, 'a+', encoding='utf-8') as fh:
        acquired = False
        deadline = time.monotonic() + timeout
        try:
            import fcntl
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('湖仓导出锁被占用: %s' % lock_path)
                    time.sleep(0.05)
        except ImportError:  # Windows
            import msvcrt
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('湖仓导出锁被占用: %s' % lock_path)
                    time.sleep(0.05)
        try:
            yield lock_path
        finally:
            if acquired:
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except ImportError:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def read_lake_pointer(out_dir: Path) -> Optional[Dict]:
    """读取当前版本指针 (兼容无指针的旧版湖仓)。"""
    p = Path(out_dir) / POINTER_NAME
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def resolve_lake_dir(out_dir=None, root=None) -> Path:
    """指针存在时解析到版本目录, 否则返回活动目录 (兼容旧路径)。"""
    root = Path(root) if root else ROOT
    out_dir = Path(out_dir).resolve() if out_dir else (root / FULL_REL).resolve()
    ptr = read_lake_pointer(out_dir)
    if ptr and ptr.get('version'):
        candidate = out_dir / VERSIONS_DIRNAME / str(ptr['version'])
        if (candidate / FULL_MANIFEST_NAME).is_file():
            return candidate
    return out_dir


def _version_numbers(versions_dir: Path) -> List[int]:
    if not versions_dir.is_dir():
        return []
    nums = []
    for p in versions_dir.iterdir():
        if p.is_dir() and p.name.startswith('v') and p.name[1:].isdigit():
            nums.append(int(p.name[1:]))
    return sorted(nums)


def _hardlink_tree(src: Path, dst: Path) -> None:
    """以硬链接复制版本快照到活动目录 (同 inode, 无额外空间开销)。"""
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        target = dst / item.name
        if item.is_dir():
            _hardlink_tree(item, target)
        elif item.is_file():
            try:
                os.link(item, target)
            except OSError:
                shutil.copy2(item, target)


def cleanup_old_versions(out_dir: Path, *, keep: int = KEEP_VERSIONS,
                         async_cleanup: bool = True) -> List[str]:
    """保留最近 keep 个版本, 清理更早版本 (默认后台异步执行)。"""
    versions_dir = Path(out_dir) / VERSIONS_DIRNAME
    nums = _version_numbers(versions_dir)
    stale = ['v%d' % n for n in nums[:-keep]] if keep > 0 else ['v%d' % n for n in nums]

    def _remove():
        for name in stale:
            shutil.rmtree(versions_dir / name, ignore_errors=True)

    if stale and async_cleanup:
        threading.Thread(target=_remove, name='lake-version-gc', daemon=True).start()
    elif stale:
        _remove()
    return stale


def export_full_lake(root=None, out_dir=None, *, databases: Optional[List[str]] = None,
                     db_paths: Optional[Sequence] = None, lock: bool = True,
                     async_cleanup: bool = True, incremental: bool = False) -> Dict:
    """只读导出 SQLite 库的全部表到 Parquet, 返回 manifest。

    默认扫描工作区全部库; 也可显式传入 db_paths 导出指定库 (如单库临时导出)。
    版本化目录 versions/vN + 原子指针切换 + 跨进程文件锁; 活动目录保持
    与旧版完全一致的 <ns>/<table>/data.parquet 与 _manifest.json 布局。
    incremental=True 时按源库 sha256 + 分区键复用未变库/表/分区, 仅对变更表逐字段对账。
    """
    try:
        if lock:
            with lake_export_lock(out_dir):
                manifest = _export_full_lake_unlocked(root, out_dir, databases=databases,
                                                      db_paths=db_paths,
                                                      async_cleanup=async_cleanup,
                                                      incremental=incremental)
        else:
            manifest = _export_full_lake_unlocked(root, out_dir, databases=databases,
                                                  db_paths=db_paths,
                                                  async_cleanup=async_cleanup,
                                                  incremental=incremental)
    except Exception:
        from storage.lake.observability import record_event
        record_event('export', ok=False, incremental=incremental, root=root,
                     errors=['导出异常'])
        raise
    from storage.lake.observability import record_event
    record_event('export', elapsed_s=manifest.get('elapsed_s'), ok=True,
                 incremental=incremental, root=root)
    return manifest


def _export_full_lake_unlocked(root=None, out_dir=None, *,
                               databases: Optional[List[str]] = None,
                               db_paths: Optional[Sequence] = None,
                               async_cleanup: bool = True,
                               incremental: bool = False) -> Dict:
    root = Path(root) if root else ROOT
    out_dir = Path(out_dir).resolve() if out_dir else (root / FULL_REL).resolve()
    db_paths = ([Path(p).resolve() for p in db_paths] if db_paths
                else discover_databases(root))
    if databases:
        allowed = set(databases)
        db_paths = [p for p in db_paths if db_namespace(p, root) in allowed]
        if len({db_namespace(p, root) for p in db_paths}) != len(allowed):
            raise ValueError('未知的库命名空间: %s' % sorted(allowed))

    versions_dir = out_dir / VERSIONS_DIRNAME
    versions_dir.mkdir(parents=True, exist_ok=True)
    version_name = 'v%d' % (max(_version_numbers(versions_dir), default=0) + 1)
    stamp = '%d_%s' % (os.getpid(), datetime.now().strftime('%Y%m%d%H%M%S'))
    stage = versions_dir / ('.stage-' + version_name + '_' + stamp)
    active_stage = out_dir.parent / (out_dir.name + '.stage-' + stamp)
    old = out_dir.parent / (out_dir.name + '.old-' + stamp)
    if stage.exists():
        shutil.rmtree(stage)
    if active_stage.exists():
        shutil.rmtree(active_stage)
    stage.mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()
    prev_manifest = load_full_manifest(out_dir, root) if incremental else None
    prev_dir = (resolve_lake_dir(out_dir, root)
                if prev_manifest and prev_manifest.get('contract_version') == FULL_CONTRACT_VERSION
                else None)
    inc = {
        'enabled': incremental,
        'reused_databases': [], 'rebuilt_databases': [],
        'reused_tables': [], 'rebuilt_tables': [],
        'changed_tables': [], 'reused_files': 0, 'written_files': 0,
    }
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
            db_sha = sha256_file(db_path)
            prev_db = ((prev_manifest or {}).get('databases') or {}).get(ns)
            if (incremental and prev_dir and prev_db and
                    prev_db.get('sha256') == db_sha and
                    not prev_db.get('frozen_archive')):
                # 源库 sha256 未变: 整库复用, 硬链接到新版本 stage
                db_entry = json.loads(json.dumps(prev_db))
                st = db_path.stat()
                db_entry['size_bytes'], db_entry['mtime_ns'] = st.st_size, st.st_mtime_ns
                _hardlink_tree(prev_dir / ns, stage / ns)
                manifest['databases'][ns] = db_entry
                for norm in (prev_manifest or {}).get('normalizations', []):
                    if norm.get('database') == ns:
                        manifest['normalizations'].append(dict(norm))
                inc['reused_databases'].append(ns)
                for t in db_entry['tables']:
                    inc['reused_tables'].append('%s.%s' % (ns, t))
                    inc['reused_files'] += len(db_entry['tables'][t]['files'])
                continue

            from storage.sqlite import connect as _db_connect, is_frozen_archive
            conn = _db_connect(db_path, read_only=True,
                               immutable=is_frozen_archive(db_path, root))
            st = db_path.stat()
            db_entry = {
                'path': str(db_path),
                'size_bytes': st.st_size,
                'mtime_ns': st.st_mtime_ns,
                'sha256': db_sha,
                'sqlite_row_counts': {},
                'tables': {},
            }
            inc['rebuilt_databases'].append(ns)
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
                    partition = auto_partition(ns, table, len(rows), tbl.nbytes, date_col)
                    prev_table = ((prev_db or {}).get('tables') or {}).get(table)
                    files = _write_table(tbl, ns, table, stage, partition, date_col,
                                         prev_entry=prev_table if incremental else None,
                                         reuse_dir=prev_dir if incremental else None)
                    written = sum(f['rows'] for f in files)
                    if written != len(rows):
                        raise RuntimeError('%s.%s 行数不一致: sqlite=%d parquet=%d'
                                           % (ns, table, len(rows), written))
                    db_entry['sqlite_row_counts'][table] = len(rows)
                    if norm:
                        manifest['normalizations'].append({'database': ns, 'table': table, **norm})
                    entry = {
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
                    same = (incremental and prev_table and
                            prev_table.get('files') == files and
                            prev_table.get('columns') == entry['columns'])
                    if same:
                        inc['reused_tables'].append('%s.%s' % (ns, table))
                        inc['reused_files'] += len(files)
                    else:
                        inc['rebuilt_tables'].append('%s.%s' % (ns, table))
                        inc['written_files'] += len(files)
                        if incremental and prev_table:
                            # 变更表逐字段对账: 新写 Parquet 与 SQLite 规范视图全字段精确比对
                            import pyarrow.parquet as pq
                            parts = [pq.read_table(stage / f['path'])
                                     .select(entry['columns']).cast(tbl.schema)
                                     for f in files]
                            actual = (pa.concat_tables(parts) if parts
                                      else tbl.slice(0, 0).cast(tbl.schema))
                            exact = actual.equals(tbl, check_metadata=False)
                            inc['changed_tables'].append({
                                'view': entry['view'], 'exact_equal': exact,
                                'files_reused': sum(1 for f in files if f in prev_table['files']),
                                'files_written': sum(1 for f in files if f not in prev_table['files']),
                            })
                            if not exact:
                                raise RuntimeError('%s.%s 增量变更表逐字段对账失败' % (ns, table))
                    db_entry['tables'][table] = entry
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
        manifest['version'] = version_name
        manifest['incremental'] = inc
        atomic_write_json(stage / FULL_MANIFEST_NAME, manifest)
        version_dir = versions_dir / version_name
        if version_dir.exists():
            shutil.rmtree(version_dir)
        os.rename(stage, version_dir)  # 原子发布版本快照

        # 活动目录用硬链接指向版本快照 (零额外空间), 并保留 versions/ 目录树
        _hardlink_tree(version_dir, active_stage)
        link_versions = active_stage / VERSIONS_DIRNAME
        link_versions.mkdir(parents=True, exist_ok=True)
        for num in _version_numbers(versions_dir):
            vname = 'v%d' % num
            _hardlink_tree(versions_dir / vname, link_versions / vname)

        renamed_old = False
        if out_dir.exists():
            os.rename(out_dir, old)
            renamed_old = True
        try:
            os.rename(active_stage, out_dir)
        except Exception:
            if renamed_old:
                os.rename(old, out_dir)
            raise
        if renamed_old:
            shutil.rmtree(old, ignore_errors=True)
        atomic_write_json(out_dir / POINTER_NAME, {
            'version': version_name,
            'generated_at': manifest['generated_at'],
            'manifest_sha256': sha256_file(out_dir / FULL_MANIFEST_NAME),
        })
        cleanup_old_versions(out_dir, keep=KEEP_VERSIONS, async_cleanup=async_cleanup)
        manifest['version'] = version_name
        manifest['elapsed_s'] = round(time.perf_counter() - t0, 2)
        return manifest
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        shutil.rmtree(active_stage, ignore_errors=True)
        raise


def load_full_manifest(out_dir=None, root=None) -> Optional[Dict]:
    root = Path(root) if root else ROOT
    out_dir = Path(out_dir).resolve() if out_dir else (root / FULL_REL).resolve()
    p = out_dir / FULL_MANIFEST_NAME
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else None


def _check_entry(path: Path, entry: Dict, *, verify_full: bool) -> bool:
    """校验单文件/源库; 快检用 size+mtime_ns, 差异时 sha256 复核避免误报。"""
    if not path.is_file():
        return False
    expected = entry.get('sha256')
    if (verify_full or expected is None or
            'mtime_ns' not in entry or 'size_bytes' not in entry):
        return sha256_file(path) == expected
    st = path.stat()
    if st.st_size == entry['size_bytes'] and st.st_mtime_ns == entry['mtime_ns']:
        return True
    return sha256_file(path) == expected


def full_lake_freshness(out_dir=None, root=None, *, verify_full: bool = False,
                        databases=None, views=None) -> Dict:
    """按库/按视图粒度检查湖仓新鲜度。

    verify_full=False (默认): 用 size_bytes/mtime_ns 快检, 仅在 stat 不一致时
    对该文件做 sha256 复核; 单库变更只会把该库及其视图标为 STALE, 不影响其它库。
    verify_full=True: 保留全量 sha256 校验 (对应 --verify-full)。
    """
    t0 = time.perf_counter()
    root = Path(root) if root else ROOT
    out_dir = Path(out_dir).resolve() if out_dir else (root / FULL_REL).resolve()
    mode = 'full_sha256' if verify_full else 'fast_stat'
    m = load_full_manifest(out_dir, root)
    if not m or m.get('contract_version') != FULL_CONTRACT_VERSION:
        return {
            'fresh': False, 'mode': mode, 'databases': {}, 'views': {},
            'stale_databases': [], 'stale_views': [], 'reason': 'missing_or_contract_mismatch',
            'elapsed_s': round(time.perf_counter() - t0, 4),
        }

    allowed_ns = set(databases) if databases is not None else None
    view_set = set(views) if views is not None else None
    view_index = {
        entry['view']: (ns, table, entry)
        for ns, db in m['databases'].items()
        for table, entry in db['tables'].items()
    }
    if view_set is not None:
        selected = {k: v for k, v in view_index.items() if k in view_set}
    else:
        selected = view_index

    needed_ns = (allowed_ns if allowed_ns is not None else
                 {ns for ns, _table, _e in selected.values()})
    db_status: Dict[str, str] = {}
    for ns, db in m['databases'].items():
        if ns not in needed_ns:
            continue
        if ns in FROZEN_NAMESPACES or db.get('frozen_archive'):
            db_status[ns] = 'FROZEN'
            continue
        ok = _check_entry(Path(db['path']), db, verify_full=verify_full)
        db_status[ns] = 'FRESH' if ok else 'STALE'

    view_status: Dict[str, str] = {}
    for view, (ns, _table, entry) in selected.items():
        if allowed_ns is not None and ns not in allowed_ns:
            continue
        if db_status.get(ns) == 'STALE':
            view_status[view] = 'STALE'
            continue
        ok = all(_check_entry(out_dir / f['path'], f, verify_full=verify_full)
                 for f in entry['files'])
        view_status[view] = 'FRESH' if ok else 'STALE'

    stale_dbs = sorted(k for k, v in db_status.items() if v == 'STALE')
    stale_views = sorted(k for k, v in view_status.items() if v == 'STALE')
    return {
        'fresh': not stale_dbs and not stale_views,
        'mode': mode,
        'databases': db_status,
        'views': view_status,
        'stale_databases': stale_dbs,
        'stale_views': stale_views,
        'elapsed_s': round(time.perf_counter() - t0, 4),
    }


def view_freshness(view_names, out_dir=None, root=None, *, verify_full: bool = False) -> Dict:
    """按视图名检查新鲜度 (单库变更不会波及其它库的视图)。"""
    return full_lake_freshness(out_dir, root, verify_full=verify_full, views=view_names)


def full_lake_fresh(out_dir=None, root=None, *, verify_full: bool = False,
                    databases=None, views=None) -> bool:
    """湖仓是否新鲜; 默认快检, verify_full=True 时全量 sha256。"""
    return bool(full_lake_freshness(out_dir, root, verify_full=verify_full,
                                    databases=databases, views=views)['fresh'])
