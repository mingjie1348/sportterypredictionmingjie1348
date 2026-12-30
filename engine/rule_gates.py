"""engine.rule_gates — 规则离线增益门控 (影子, 不自动改生产)

与 advanced_calibration.calib_gate 同构:
  - 统计条目由离线消融脚本生成 (n / gain / 95%CI / 分年一致性)
  - 缺失条目 → 保持现状 (default), 绝不因缺数据而静默停用
  - 明确负增益且 CI 不跨 0 → 标记停用, 供人工复核后接线
  - 正增益但 CI 跨 0 或样本不足 → 只记录, 不下结论

gain 口径: 损失(A) - 损失(B), 正数表示新规则更好 (Brier/NLL 越低越好)。
本模块仅供离线消融与历史 A/B 回放, 不接生产主链; RULES 中的退役规则
(如 hhad_draw_coverage) 仅保留历史标签供消融对照, 不参与生产主推覆盖。
"""
from __future__ import annotations

import json
import os

MIN_N = 1000
# 纯前向埋点规则: 样本只随新预测累积 (约 7 场/天), 1000 场需约 5 个月且
# 远大于整个 verify_history 体量; 前向规则改用 200 起判, CI/分年门控不变。
FORWARD_MIN_N = 200
MIN_GAIN = 0.0

RULES = {
    'draw_calib': 'HAD 融合后平局校准',
    'market_anchor': 'HAD 市场锚 (λ_m 混合)',
    'ttg_bias': 'TTG 总进球偏置 (+0.35)',
    'online_goal_bias': '在线进球偏差修正',
    'hhad_step11_deflate': 'HHAD 让平 Step11 收缩',
    'hhad_reliability_pull': 'HHAD 可靠性降权',
    'hhad_draw_coverage': 'HHAD 让平覆盖规则 (2026-12-30 生产退役, 仅历史消融)',
}


def evaluate_gate(entry, min_n=MIN_N, min_gain=MIN_GAIN):
    """返回 (是否建议启用, 原因)。缺失/不完整一律不启用但原因可诊断。"""
    if not entry:
        return False, '无离线消融统计'
    n = entry.get('n')
    if n is None:
        return False, '缺少样本数'
    if n < min_n:
        return False, f'样本{n}<门槛{min_n}'
    gain = entry.get('gain')
    if gain is None:
        return False, '缺少增益'
    lo, hi = entry.get('ci_low'), entry.get('ci_high')
    if lo is None or hi is None:
        return False, '缺少增益95%CI'
    if gain <= min_gain:
        return False, f'增益{gain:+.5f}<=阈值{min_gain:+.5f}'
    if lo <= 0 <= hi:
        return False, f'增益CI[{lo:+.5f},{hi:+.5f}]跨0'
    folds_n = entry.get('folds_n')
    folds_pos = entry.get('folds_positive')
    if folds_n and folds_pos is not None:
        if folds_pos * 2 < folds_n:
            return False, f'分年一致 {folds_pos}/{folds_n} 不足半数'
    return True, None


def decide(stats, min_n=FORWARD_MIN_N, min_gain=MIN_GAIN):
    """stats: {rule: entry} → {rule: {'enabled','reason','gain','n'}}。"""
    out = {}
    for name in RULES:
        entry = (stats or {}).get(name)
        ok, reason = evaluate_gate(entry, min_n, min_gain)
        out[name] = {
            'enabled': ok,
            'reason': reason,
            'label': RULES[name],
            'n': (entry or {}).get('n'),
            'gain': (entry or {}).get('gain'),
        }
    return out


def load(path):
    """读取消融统计 JSON; 文件不存在/损坏返回 {} (保持现状)。"""
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_enabled(stats, name, default=True, min_n=FORWARD_MIN_N):
    """离线消融查询入口 (不接生产主链)。

    stats 缺失该规则 → 返回 default (保持现状), 不因缺数据停用。
    stats 存在 → 以门控结论为准。
    """
    entry = (stats or {}).get(name)
    if entry is None:
        return default
    ok, _ = evaluate_gate(entry, min_n=min_n)
    return ok
