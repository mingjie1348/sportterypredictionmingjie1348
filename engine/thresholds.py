"""engine.thresholds — 跨模块共用的分歧阈值单一来源

数值锁定 (2026-11-20): 强分歧阈值与 domain/rules.py 同源,
调整必须先改 domain.rules (需所有者批准), 再由此派生, 禁止各模块各写一份。
"""
from domain.rules import STRONG_DISAGREEMENT_THRESHOLD

# 强分歧 (5pp): 模型概率 vs 市场隐含概率的最大单方向差 (星级顶档护栏)
STRONG_DISAGREEMENT_PP = STRONG_DISAGREEMENT_THRESHOLD * 100.0

# 市场锚 λ 自适应分档 (fusion_pipeline): 模型与市场锚的分歧
MARKET_ANCHOR_AGREE_PP = 8.0     # <8pp: 互相印证 → 模型权重上调
MARKET_ANCHOR_STRONG_PP = 20.0   # >20pp: 强分歧 → 退向市场
