"""engine.thresholds — 跨模块共用的分歧/星级/评分阈值单一来源

数值锁定 (2026-11-20; P1-8 / P2-10 扩展): 强分歧、星级分档与评分权重
只在本文档定义, 禁止各模块各写一份。
"""

# 强分歧阈值: 概率差 < 5% 视为强分歧
STRONG_DISAGREEMENT_THRESHOLD = 0.05

# 强分歧 (5pp): 模型概率 vs 市场隐含概率的最大单方向差 (星级顶档护栏)
STRONG_DISAGREEMENT_PP = STRONG_DISAGREEMENT_THRESHOLD * 100.0

# 市场锚 λ 自适应分档 (fusion_pipeline): 模型与市场锚的分歧
MARKET_ANCHOR_AGREE_PP = 8.0     # <8pp: 互相印证 → 模型权重上调
MARKET_ANCHOR_STRONG_PP = 20.0   # >20pp: 强分歧 → 退向市场

# goalLine 反推: 触发侧赔率 <1.20 才保留 ±2 档 (历史一致率 ~70%);
# 否则封顶为 ±1 (历史一致率 ~2%~18%, 而 ±1 本身 ~100%)
GOAL_LINE_TWO_CAP_ODDS = 1.20

# 评估/复盘侧星级分档阈值单一来源 (P1-8; 合法星级值域 0.5–5.0 半星)
STAR_TIER_MIN = 0.5       # 最低合法半星 (½)
STAR_TIER_LOW = 2.0       # 常规低/次档分界
STAR_TIER_MID = 2.5       # 校准中档下限 (2.5–3.5★)
STAR_TIER_STRAT = 3.0     # 分层/二分阈值 (≥3.0★)
STAR_TIER_HIGH = 4.0      # 高置信阈值 (≥4.0★)

CALIBRATION_TIERS = ('高(4.0+)', '中(2.5-3.5)', '低(<2.5)')
CALIBRATION_EXPECTED = {'高(4.0+)': 60, '中(2.5-3.5)': 45, '低(<2.5)': 0}
CALIBRATION_LABELS = {'高(4.0+)': '★★★★+',
                      '中(2.5-3.5)': '★★~★★★½',
                      '低(<2.5)': '★½~★★'}
BAND_LABELS = ('<3★', '3-4★', '>=4★')


def star_tier_calibration(score):
    """校准三档; 0.5★ (½) 归入低档, 缺失返回 None。"""
    if score is None:
        return None
    if score >= STAR_TIER_HIGH:
        return '高(4.0+)'
    if score >= STAR_TIER_MID:
        return '中(2.5-3.5)'
    return '低(<2.5)'


def star_tier_band(score):
    """端到端评估三档: <3★ / 3-4★ / >=4★。"""
    if score is None:
        return None
    if score >= STAR_TIER_HIGH:
        return '>=4★'
    if score >= STAR_TIER_STRAT:
        return '3-4★'
    return '<3★'


# 评分/调节权重单一来源 (P2-10)
DIFFICULTY_WEIGHTS = {'gap': 0.30, 'consistency': 0.25,
                      'dq': 0.25, 'concentration': 0.20}
INTENT_MARKET_DIVERGENCE_PP = 15.0   # 模型-市场分歧 >15pp 降星
INTENT_MARKET_PENALTY_STAR = -0.5
CUP_CONF_CAP = {1: 4.5, 2: 4.0, 3: 3.5}  # 杯赛首回合分差 → 置信度封顶
CUP_CONF_CAP_MIN = 3.0                    # 4球及以上


def star_tier_stratified(score):
    """分层显著性四档; ½ 归入 ★, 避免低于下限落入无星级。"""
    if score is None:
        return '无星级/缺失'
    if score >= STAR_TIER_HIGH:
        return '★★★★+'
    if score >= STAR_TIER_STRAT:
        return '★★★'
    if score >= STAR_TIER_LOW:
        return '★★'
    if score >= STAR_TIER_MIN:
        return '★'
    return '无星级'
