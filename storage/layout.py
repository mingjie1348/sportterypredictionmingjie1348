"""storage.layout — 集中式数据布局注册表 (统一存储基础的单一真相源)。

重新设计存储基础后, 项目里所有「库 / 目录 / 结构化源 / 状态文件」的路径
都由本模块统一声明, 取代此前散落在 config.settings、webapp.store、
scripts.portal_db、各 data.* 模块里的硬编码。

分层:
  - PRIMARY_DB   : portal.db —— 项目正式主库 (门户/回测/验证的统一权威库)
  - SECONDARY    : 各业务域原始库 (regression / pred_snapshots / ...)
  - PORTAL_SOURCES: 已入库的结构化纯文本源, CI 无 .db 时据此现场重建主库
  - STATE_FILENAMES : 运行时反复重写、不入库的状态/标定 JSON
                       (6 份标定参数从 scripts.calibration_cycle.CALIBRATION_FILES 派生)

约定:
  - 只声明"模式/职责", 不逐日期列举产物;
  - 工作区根由 SPORTTERY_WORKSPACE 覆盖, 默认代码库根;
  - 纯标准库, 无第三方依赖, CI 可直接 import。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

# 契约化标定参数的文件名唯一来源（纯标准库模块，无循环依赖）
from domain.calibration_contract import CALIBRATION_FILES as _CALIBRATION_CONTRACT

CODE_ROOT = Path(__file__).resolve().parent.parent


def workspace_root() -> Path:
    """解析工作区根 (环境变量 SPORTTERY_WORKSPACE 优先)。"""
    return Path(os.environ.get('SPORTTERY_WORKSPACE') or CODE_ROOT).resolve()


# 业务域原始库 (与 storage.health.DATABASES 保持一致, 此处为权威声明)
SECONDARY_DB_FILENAMES: Dict[str, str] = {
    'historical_odds': 'historical_odds.db',
    'regression': 'regression.db',
    'pred_snapshots': 'pred_snapshots.db',
    'hhad_backtest': 'hhad_backtest.db',
}

# 业务库 → 迁移域 (与 storage.migrations.SCHEMA_VERSION_CATALOG 对齐)
DATABASE_DOMAINS: Dict[str, tuple] = {
    'historical_odds.db': ('historical_base', 'historical_derived'),
    'regression.db': ('verification',),
    'pred_snapshots.db': ('pred_snapshots', 'snapshot_archive'),
    'hhad_backtest.db': ('hhad_backtest',),
}

# 已入库结构化源的逻辑键 (CI 现场重建 portal.db 的输入)
PORTAL_SOURCE_FILENAMES: Dict[str, str] = {
    'verify_details': 'verify_details_snapshot.json',
    'verify_stats': 'verify_stats_snapshot.json',
    'v2_backtest': 'v2_backtest.json',
    'recheck': 'recheck_report.json',
    'discovered_batches': 'discovered_batches.json',
}

# 6 份契约化标定参数由唯一注册表派生 (逻辑键 = 文件名 stem, 兼容旧键名)
_CALIBRATION_STATE_FILES: Dict[str, str] = {
    Path(fname).stem: fname for fname, *_rest in _CALIBRATION_CONTRACT
}

# 运行时状态/标定文件 (每次运行重写, 不入库)
STATE_FILENAMES: Dict[str, str] = {
    'storage_health': 'storage_health.json',
    'drift_state': 'drift_state.json',
    'skill_state': 'skill_state.json',
    'memory_store': 'memory_store.json',
    'team_alias': 'team_alias.json',
    'team_names_db': 'team_names_db.json',
    'trap_stats': 'trap_stats.json',
    # 校准周期与反馈闭环产物
    'calibration_cycle': 'calibration_cycle.json',
    'model_calibration_candidate': 'model_calibration.candidate.json',
    'model_calibration_validation': 'model_calibration.validation.json',
    'calibration_ablation': 'calibration_ablation.json',
    'league_calibration_snapshot': 'league_calibration_snapshot.json',
    # V2 影子模型运行时工件 (不接生产)
    'v2_runtime': 'v2/runtime.json',
    **_CALIBRATION_STATE_FILES,
}


@dataclass(frozen=True)
class Layout:
    """不可变的数据布局; 所有路径相对 root 派生。"""
    root: Path

    # --- 目录 ---
    @property
    def predictions(self) -> Path:
        return self.root / 'predictions'

    @property
    def outputs(self) -> Path:
        return self.root / 'outputs'

    @property
    def site(self) -> Path:
        return self.root / 'site'

    @property
    def backups(self) -> Path:
        return self.predictions / 'backups'

    @property
    def baseline(self) -> Path:
        return self.root / 'baseline'

    @property
    def scripts(self) -> Path:
        return self.root / 'scripts'

    @property
    def storage_pkg(self) -> Path:
        return self.root / 'storage'

    # --- 主库 (正式权威库) ---
    @property
    def primary_db(self) -> Path:
        """项目正式主库 portal.db。"""
        return self.predictions / 'portal.db'

    # --- 业务域原始库 ---
    def secondary_db(self, key: str) -> Path:
        if key not in SECONDARY_DB_FILENAMES:
            raise KeyError(f'未知业务库: {key}')
        return self.predictions / SECONDARY_DB_FILENAMES[key]

    @property
    def regression_db(self) -> Path:
        return self.secondary_db('regression')

    @property
    def pred_snapshots_db(self) -> Path:
        return self.secondary_db('pred_snapshots')

    @property
    def historical_odds_db(self) -> Path:
        return self.secondary_db('historical_odds')

    @property
    def hhad_backtest_db(self) -> Path:
        return self.secondary_db('hhad_backtest')

    def databases(self) -> Dict[str, Path]:
        """逻辑键 → 库路径 (含主库)。"""
        dbs = {'portal': self.primary_db}
        for key in SECONDARY_DB_FILENAMES:
            dbs[key] = self.secondary_db(key)
        return dbs

    def database_domains(self) -> Dict[str, tuple]:
        """文件名 → 迁移域 (供 health/迁移盘点)。"""
        return dict(DATABASE_DOMAINS)

    # --- 结构化源 (CI 建库输入) ---
    def portal_source(self, key: str) -> Path:
        if key not in PORTAL_SOURCE_FILENAMES:
            raise KeyError(f'未知结构化源: {key}')
        return self.predictions / PORTAL_SOURCE_FILENAMES[key]

    @property
    def verify_details_snapshot(self) -> Path:
        return self.portal_source('verify_details')

    @property
    def verify_stats_snapshot(self) -> Path:
        return self.portal_source('verify_stats')

    @property
    def v2_backtest(self) -> Path:
        return self.portal_source('v2_backtest')

    @property
    def recheck_report(self) -> Path:
        return self.portal_source('recheck')

    @property
    def discovered_batches(self) -> Path:
        return self.portal_source('discovered_batches')

    def portal_sources(self) -> Dict[str, Path]:
        return {k: self.portal_source(k) for k in PORTAL_SOURCE_FILENAMES}

    def prediction_files(self) -> List[Path]:
        """已入库的 pred_*.json 批次文件 (排序)。"""
        return sorted(self.predictions.glob('pred_*.json'))

    # --- 状态/标定文件 ---
    def state_file(self, key: str) -> Path:
        if key not in STATE_FILENAMES:
            raise KeyError(f'未知状态文件: {key}')
        return self.predictions / STATE_FILENAMES[key]

    def state_files(self) -> Dict[str, Path]:
        return {k: self.state_file(k) for k in STATE_FILENAMES}

    # --- 通用解析 ---
    def resolve(self, rel) -> Path:
        """把相对路径解析到 root 下的绝对路径。"""
        return (self.root / os.fspath(rel)).resolve()

    def is_within(self, path) -> bool:
        """路径是否位于工作区根内 (防目录穿越)。"""
        candidate = Path(path).resolve()
        return candidate == self.root or self.root in candidate.parents


def get_layout(root=None) -> Layout:
    """返回布局实例; root 缺省时按环境变量/代码库根解析。"""
    return Layout(root=Path(root).resolve() if root is not None else workspace_root())


# 便捷单例 (与 config.SETTINGS 同为模块加载期解析)
LAYOUT = get_layout()
