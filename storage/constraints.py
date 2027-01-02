"""storage.constraints — 外键/唯一约束只读审计与 verify_history 重复行安全清理。

项目多数历史库未声明 SQLite 外键 (由业务层维护引用), 本模块同时校验:
  - 声明的外键 (PRAGMA foreign_key_check);
  - 声明的 UNIQUE 约束重复行;
  - storage.health._ORPHAN_CHECKS 中登记的业务引用孤儿;
  - verify_history 的逻辑重复键 (match_date, home, away, pred_file)。

清理默认 dry-run; apply=True 时先备份源库再按 MIN(id) 保留最早一条,
其它重复行删除, 并重新校验唯一性。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from storage.backup import backup_database
from storage.sqlite import connect, transaction

# verify_history 逻辑重复键: 同比赛日 + 同主客 + 同预测文件的重复验证行
VERIFY_HISTORY_DEDUP_KEY = ('match_date', 'home', 'away', 'pred_file')
_UNIQUE_RE = re.compile(r'UNIQUE\s*\(([^)]+)\)', re.I)
_IDENT_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def validate_identifier(ident: str) -> str:
    """校验 SQL 标识符仅含安全字符, 拒绝任何注入形态。"""
    if not isinstance(ident, str) or not _IDENT_RE.fullmatch(ident):
        raise ValueError(f'非法 SQL 标识符: {ident!r}')
    return ident


def quote_ident(ident: str) -> str:
    """白名单校验后加双引号引用 SQL 标识符。"""
    return '"' + validate_identifier(ident) + '"'


_quote = quote_ident


def _table_names(conn: sqlite3.Connection) -> List[str]:
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def audit_database(path: Path, *, label: Optional[str] = None) -> Dict[str, Any]:
    """只读检查单库的外键、唯一约束与业务孤儿引用。"""
    from storage.health import _ORPHAN_CHECKS
    path = Path(path)
    result: Dict[str, Any] = {
        'label': label or path.name, 'path': str(path),
        'foreign_key_violations': [], 'unique_violations': [],
        'orphan_checks': [], 'ok': True,
    }
    if not path.is_file():
        result['ok'] = False
        result['error'] = '数据库不存在'
        return result
    conn = connect(path, read_only=True)
    try:
        result['foreign_key_violations'] = [
            list(row) for row in conn.execute('PRAGMA foreign_key_check')]
        for table in _table_names(conn):
            ddl = conn.execute(
                'SELECT sql FROM sqlite_master WHERE type=\'table\' AND name=?',
                (table,)).fetchone()[0] or ''
            for match in _UNIQUE_RE.finditer(ddl):
                cols = [c.strip().strip('"') for c in match.group(1).split(',')]
                col_sql = ', '.join(_quote(c) for c in cols)
                try:
                    groups = conn.execute(
                        'SELECT %s, COUNT(*) AS n FROM %s GROUP BY %s HAVING n > 1'
                        % (col_sql, _quote(table), col_sql)).fetchall()
                except sqlite3.Error as exc:
                    result['unique_violations'].append({
                        'table': table, 'columns': cols, 'error': str(exc)})
                    continue
                for row in groups:
                    result['unique_violations'].append({
                        'table': table, 'columns': cols,
                        'key': list(row[:-1]), 'count': int(row[-1]),
                    })
        for name, sql, note in _ORPHAN_CHECKS.get(path.name, ()):
            try:
                count = int(conn.execute(sql).fetchone()[0])
                result['orphan_checks'].append({'name': name, 'count': count, 'note': note})
            except sqlite3.Error as exc:
                result['orphan_checks'].append({'name': name, 'error': str(exc)})
    finally:
        conn.close()
    result['ok'] = (not result['foreign_key_violations'] and
                    not result['unique_violations'] and
                    all(not item.get('count') and not item.get('error')
                        for item in result['orphan_checks']))
    return result


def audit_constraints(root=None) -> Dict[str, Any]:
    """审计工作区所有活跃 SQLite 库的外键/唯一/业务引用约束。"""
    from storage.layout import get_layout
    root = Path(root) if root else get_layout().root
    items = []
    for name, path in get_layout(root).databases().items():
        if path.is_file() and name != 'portal':
            items.append(audit_database(path, label=name))
    return {
        'ok': all(item['ok'] for item in items),
        'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        'databases': items,
        'violations': {
            'foreign_key': sum(len(i['foreign_key_violations']) for i in items),
            'unique': sum(len(i['unique_violations']) for i in items),
            'orphans': sum(x.get('count', 0) for i in items for x in i['orphan_checks']),
        },
    }


def verify_history_duplicates(path: Path) -> List[Dict[str, Any]]:
    """列出 verify_history 中需清理的逻辑重复行 (保留每组 MIN(id))。"""
    conn = connect(path, read_only=True)
    try:
        has = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='verify_history'").fetchone()
        if not has:
            return []
        cols = ', '.join(_quote(c) for c in VERIFY_HISTORY_DEDUP_KEY)
        rows = conn.execute(
            'SELECT %s, COUNT(*) AS n, MIN(id) AS keep_id, GROUP_CONCAT(id) AS ids '
            'FROM verify_history GROUP BY %s HAVING n > 1'
            % (cols, cols)).fetchall()
        out = []
        for row in rows:
            key = list(row[:len(VERIFY_HISTORY_DEDUP_KEY)])
            count, keep_id, ids = int(row[-3]), int(row[-2]), [int(x) for x in row[-1].split(',')]
            out.append({
                'key': dict(zip(VERIFY_HISTORY_DEDUP_KEY, key)),
                'count': count, 'keep_id': keep_id,
                'delete_ids': [i for i in ids if i != keep_id],
            })
        return out
    finally:
        conn.close()


def cleanup_verify_history_duplicates(root=None, *, apply: bool = False,
                                      backup: bool = True) -> Dict[str, Any]:
    """清理 verify_history 逻辑重复行; apply=False 仅输出计划。"""
    from storage.layout import get_layout
    root = Path(root) if root else get_layout().root
    path = root / 'predictions' / 'regression.db'
    dups = verify_history_duplicates(path)
    delete_ids = sorted({i for d in dups for i in d['delete_ids']})
    report: Dict[str, Any] = {
        'path': str(path), 'groups': len(dups), 'delete_count': len(delete_ids),
        'delete_ids': delete_ids, 'applied': False, 'backup': None,
        'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
    }
    if not apply or not delete_ids:
        return report
    if backup:
        report['backup'] = str(backup_database(
            path, backup_dir=root / 'predictions' / 'backups', prefix='regression_dedup'))
    conn = connect(path)
    try:
        with transaction(conn, immediate=True):
            conn.executemany(
                'DELETE FROM verify_history WHERE id = ?',
                [(i,) for i in delete_ids])
        after = verify_history_duplicates(path)
        report['remaining_groups'] = len(after)
        report['applied'] = True
    finally:
        conn.close()
    return report
