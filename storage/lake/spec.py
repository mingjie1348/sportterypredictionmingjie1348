"""storage.lake.spec — Parquet 湖仓契约 (阶段① 影子镜像)。

设计原则:
  - 阶段① 只做**无损镜像**: 不删行、不改业务语义, 仅处理 SQLite 动态类型
    造成的单列跨类型脏数据, 并把规范化规则写入 manifest 供对账验证。
  - 分区粒度按数据量决定: 只有 odds_change_history (34万行) 按月分区,
    其余 1.5~3 万行的小表单文件存储, 避免小文件退化。
  - 所有 *_date 列统一 10 位 ISO 字符串 (YYYY-MM-DD), 当前库已满足。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple

LAKE_REL = Path('data') / 'lake'
SILVER_REL = LAKE_REL / 'silver'
MANIFEST_NAME = '_manifest.json'
CONTRACT_VERSION = 1

# SQLite 动态类型导致的单列 int/str 混合: 拆成 BIGINT + VARCHAR 两列, 信息无损。
MIXED_ID_SPLIT = {
    'table': 'odds_change_history',
    'column': 'sporttery_match_id',
    'int_column': 'sporttery_match_id',
    'str_column': 'match_num',
}


@dataclass(frozen=True)
class TableSpec:
    name: str
    partition: Optional[str]        # None=单文件, 'month'=season=YYYY/month=MM/
    sort_by: Tuple[str, ...]
    unique_key: Tuple[str, ...]
    date_col: str = 'match_date'
    compression: str = 'zstd'
    compression_level: int = 3
    row_group_size: int = 100_000


TABLES: Dict[str, TableSpec] = {
    'historical_matches': TableSpec(
        name='historical_matches',
        partition=None,
        sort_by=('match_date', 'league', 'home_team', 'away_team'),
        unique_key=('match_date', 'league', 'home_team', 'away_team'),
    ),
    'odds_change_history': TableSpec(
        name='odds_change_history',
        partition='month',
        sort_by=('match_date', 'league', 'home_team', 'away_team',
                 'odds_type', 'seq', 'update_time'),
        unique_key=('match_date', 'league', 'home_team', 'away_team',
                    'odds_type', 'seq', 'update_time'),
        row_group_size=100_000,
    ),
    'team_xg': TableSpec(
        name='team_xg',
        partition=None,
        sort_by=('match_date', 'league', 'home_team', 'away_team'),
        unique_key=('match_date', 'league', 'home_team', 'away_team'),
    ),
    'team_rolling_stats': TableSpec(
        name='team_rolling_stats',
        partition=None,
        sort_by=('match_date', 'sporttery_match_id', 'team_name'),
        unique_key=('sporttery_match_id', 'team_name'),
    ),
    'team_elo_history': TableSpec(
        name='team_elo_history',
        partition=None,
        sort_by=('match_date', 'sporttery_match_id', 'team_name'),
        unique_key=('sporttery_match_id', 'team_name'),
    ),
}


def table_dir(out_dir: Path, name: str) -> Path:
    return Path(out_dir) / name


def parquet_glob(out_dir: Path, name: str) -> str:
    """DuckDB read_parquet 用的 glob (支持单文件与 hive 分区目录)。"""
    return str((table_dir(out_dir, name) / '**' / '*.parquet').as_posix())


def partition_values(match_date: str) -> Optional[Tuple[str, str]]:
    """从 ISO 日期取 (season, month); 非法日期抛 ValueError。"""
    s = str(match_date)
    if len(s) < 7 or s[4] != '-':
        raise ValueError('非法 match_date: %r' % (match_date,))
    season, month = s[:4], s[5:7]
    if not (season.isdigit() and month.isdigit() and 1 <= int(month) <= 12):
        raise ValueError('非法 match_date: %r' % (match_date,))
    return season, month
