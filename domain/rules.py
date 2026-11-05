"""domain.rules — 铁律常量与校验函数

所有者锁定的硬性约束（2026-07-28 起），任何改动须所有者明确批准：
  - 资金配比 60/30/10
  - 强分歧阈值 5%
  - 数据源优先级 sporttery > nowscore > 500.com
  - 缺失数据不伪造、不默认、不反推
"""
from __future__ import annotations

from .enums import DataSourceName

# ============================================================
# 铁律常量（🔒 锁定 — 禁止修改）
# ============================================================

# 资金配比：稳胆票 60% / 平衡票 30% / 博冷票 10%
FUND_ALLOCATION: tuple[float, float, float] = (0.60, 0.30, 0.10)

# 强分歧阈值：概率差 < 5% 视为强分歧，触发双选兜底
STRONG_DISAGREEMENT_THRESHOLD: float = 0.05

# 数据源优先级（数字越小越优先）
DATA_SOURCE_PRIORITY: dict[DataSourceName, int] = {
    DataSourceName.SPORTTERY: 0,    # 核心：不可替换不可绕过
    DataSourceName.NOWSCORE: 1,     # 主力辅助
    DataSourceName.FETCH500: 2,     # 降级备用
    DataSourceName.LEISU: 3,        # SWOT 情报（可选）
}

# 校准器最小样本量（与 model_upgrades.py MIN_SAMPLES 保持一致）
MIN_SAMPLES: dict[str, int] = {
    "odds_cal": 150,
    "fusion_weights": 50,
    "draw_window": 40,
    "conf_ece": 40,
    "dc_fit": 120,
}


# ============================================================
# 校验函数
# ============================================================

def validate_fund_allocation(allocation: tuple[float, float, float]) -> bool:
    """校验资金配比是否为锁定的 60/30/10（容差 1e-9）"""
    expected = FUND_ALLOCATION
    return all(abs(a - e) < 1e-9 for a, e in zip(allocation, expected))


def validate_disagreement_threshold(threshold: float) -> bool:
    """校验强分歧阈值是否为锁定的 5%"""
    return abs(threshold - STRONG_DISAGREEMENT_THRESHOLD) < 1e-9


def assert_iron_rules(
    allocation: tuple[float, float, float] = FUND_ALLOCATION,
    threshold: float = STRONG_DISAGREEMENT_THRESHOLD,
) -> None:
    """运行时铁律断言 — 违反则抛 AssertionError

    用法：在涉及配比/阈值的关键路径开头调用。
    """
    assert validate_fund_allocation(allocation), (
        f"资金配比被篡改: {allocation}, 锁定值 {FUND_ALLOCATION}"
    )
    assert validate_disagreement_threshold(threshold), (
        f"强分歧阈值被篡改: {threshold}, 锁定值 {STRONG_DISAGREEMENT_THRESHOLD}"
    )


def sorted_data_sources(
    sources: list[DataSourceName],
) -> list[DataSourceName]:
    """按铁律优先级对数据源排序"""
    return sorted(sources, key=lambda s: DATA_SOURCE_PRIORITY.get(s, 99))
