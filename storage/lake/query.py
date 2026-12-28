"""storage.lake.query — 湖仓只读 SQL 校验与异常 (FullLakeReader 共用)。

旧 silver 湖仓与 LakeReader 已淘汰；本模块只保留全量湖仓查询所需的公共设施:
  - 异常: LakeError / LakeUnavailable / LakeStale / LakeReadOnlyViolation
  - 只读审查: validate_readonly_sql / _strip_literals (单语句、禁写、禁外部读取)
  - 工具: _check_ident / _jsonable / _ORDER_BY
"""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

_ALLOWED_HEAD = re.compile(r'^\s*(SELECT|WITH|EXPLAIN|DESCRIBE|DESC|SHOW|SUMMARIZE)\b', re.I)
_FORBIDDEN = re.compile(
    r'\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|REPLACE|MERGE|'
    r'COPY|ATTACH|DETACH|INSTALL|LOAD|EXPORT|IMPORT|CALL|SET|RESET|PRAGMA|'
    r'read_parquet|read_csv|read_json|read_ndjson|read_text|sqlite_scan|'
    r'postgres_scan|mysql_scan|duckdb|range|generate_series)\b', re.I)
_IDENT = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_ORDER_BY = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\s*(ASC|DESC)?$', re.I)


class LakeError(RuntimeError):
    """湖仓不可用或校验失败。"""


class LakeUnavailable(LakeError):
    """duckdb 未安装或湖仓导出产物不存在。"""


class LakeStale(LakeError):
    """湖仓与源 SQLite 不一致 (文件损坏或源库已更新)。"""


class LakeReadOnlyViolation(LakeError):
    """SQL 越出只读视图查询范围。"""


def _strip_literals(sql: str) -> str:
    """把字符串字面量与注释替换为空格, 保留标识符/关键字用于静态审查。"""
    out = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        # 单行注释
        if ch == '-' and i + 1 < n and sql[i + 1] == '-':
            j = sql.find('\n', i + 2)
            i = n if j < 0 else j + 1
            out.append(' ')
        # 块注释
        elif ch == '/' and i + 1 < n and sql[i + 1] == '*':
            j = sql.find('*/', i + 2)
            if j < 0:
                raise LakeReadOnlyViolation('未闭合的块注释')
            i = j + 2
            out.append(' ')
        # 单引号字符串 ('' 转义)
        elif ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(' ')
        # 美元引用 $$...$$
        elif ch == '$' and i + 1 < n and sql[i + 1] == '$':
            j = sql.find('$$', i + 2)
            if j < 0:
                raise LakeReadOnlyViolation('未闭合的 $$ 字面量')
            i = j + 2
            out.append(' ')
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def validate_readonly_sql(sql: str) -> str:
    """校验只读单语句; 返回去注释/字面量后的 SQL 供进一步检查。"""
    if not isinstance(sql, str) or not sql.strip():
        raise LakeReadOnlyViolation('SQL 不能为空')
    clean = _strip_literals(sql)
    if not _ALLOWED_HEAD.match(clean):
        raise LakeReadOnlyViolation('仅允许 SELECT/WITH/EXPLAIN/DESCRIBE/SHOW/SUMMARIZE 查询')
    if clean.count(';') > 1 or (clean.count(';') == 1 and clean.strip()[-1] != ';'):
        raise LakeReadOnlyViolation('仅允许单条 SQL 语句')
    bad = _FORBIDDEN.search(clean)
    if bad:
        raise LakeReadOnlyViolation('禁止的关键字/函数: %s' % bad.group(0))
    return clean


def _check_ident(name: str) -> str:
    if not isinstance(name, str) or not _IDENT.match(name):
        raise ValueError('非法标识符: %r' % (name,))
    return name


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, (float, Decimal)):
        f = float(value)
        return None if f != f or f in (float('inf'), float('-inf')) else f
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.decode('utf-8', 'replace')
    return str(value)
