"""engine.form — 近况与交锋纯函数（无 IO）

从 v215_e2e.py 迁入，行为完全一致。
_MU / UPGRADES 通过依赖注入传入，缺省时跳过可选升级块。
"""
from __future__ import annotations

import math
import re


def parse_h2h_record(h2h_str, mu=None, upgrades=None):
    """解析交锋记录字符串 → (wins, draws, losses, total, home_win_rate)

    支持格式:
      '11胜10和19负'
      '主队近40次交锋 11胜10平19负'
    返回 home_win_rate = wins / total (主队视角胜率)

    升级4: 小样本贝塔收缩 — 5场4胜(80%)不代表真实压制力,
    向联赛基准(42/27/31)收缩, 样本越小收缩越强, 避免小样本极端率误导交锋压制判定。
    """
    if not h2h_str:
        return None
    # 先尝试从带前缀的格式提取
    m = re.search(r'(\d+)胜(\d+)(?:和|平)(\d+)负', h2h_str)
    if not m:
        return None
    w, d, l = int(m.group(1)), int(m.group(2)), int(m.group(3))
    total = w + d + l
    if total == 0:
        return None
    raw_rate = w / total
    home_wr = raw_rate
    if mu and (upgrades or {}).get('h2h_shrink'):
        try:
            _shrunk = mu.h2h_beta_shrink(w, d, l)
            home_wr = _shrunk[0]
        except Exception:
            pass
    return {'wins': w, 'draws': d, 'losses': l, 'total': total,
            'home_win_rate': home_wr, 'home_win_rate_raw': raw_rate}


def exponential_decay_form(form_str, decay_rate=0.15, mu=None, upgrades=None):
    """指数衰减近况权重 — 含平局信息 (Ultra 5.0 改进)

    Ultra 4.0 忽略平局, 只计W/L。Ultra 5.0 改进:
      - 平局 = 半胜半负 (win_rate += 0.5×weight, loss_rate += 0.5×weight)
      - 更准确反映球队实力 (平局表示实力接近)
      - 避免忽略~25%的比赛信息

    原理: 越近的比赛越能反映球队当前状态, 用指数衰减函数赋权:
      weight_i = exp(-λ * (n - i - 1))  for i-th most recent match (0=最近)

    参数:
      form_str: 近况字符串 (如 "WWLDWL")
      decay_rate: 衰减率 (默认0.15, 值越大衰减越快)
    返回:
      weighted_win_rate: 加权胜率 (0-1, 含平局0.5权重)
      weighted_loss_rate: 加权败率 (0-1, 含平局0.5权重)
      total_weight: 总权重
    """
    if not form_str or len(form_str) == 0:
        return 0.5, 0.5, 0.0

    n = len(form_str)
    total_weight = 0.0
    win_weight = 0.0
    loss_weight = 0.0

    for i, ch in enumerate(form_str):
        weight = math.exp(-decay_rate * (n - i - 1))
        total_weight += weight
        if ch == 'W':
            win_weight += weight
        elif ch == 'L':
            loss_weight += weight
        elif ch == 'D':
            # Ultra 5.0: 平局 = 半胜半负
            win_weight += weight * 0.5
            loss_weight += weight * 0.5

    if total_weight > 0:
        wr = win_weight / total_weight
        lr = loss_weight / total_weight
        # 升级3: Glicko-2 近况评分混合 (含不确定性降权)
        # 指数衰减只按时间加权, 不区分"连胜弱旅"与"连胜强队"的含金量差异;
        # Glicko-2 通过评分差期望+RD不确定性给出更稳的近况估计。
        # 对手强度数据不可得时用均值0.5, RD越大(样本少/波动大)混合权重越低。
        if mu and (upgrades or {}).get('glicko2_form'):
            try:
                _results = []
                for ch in form_str:
                    _s = 1.0 if ch == 'W' else (0.5 if ch == 'D' else 0.0)
                    _results.append((_s, 0.5))  # 对手强度未知取均值
                _g_mu, _g_rd, _g_exp = mu.glicko2_form(_results)
                # RD∈[0.3,1.2]: rd小(可靠)→权重0.40, rd大(不可靠)→权重0.15
                _gw = min(0.40, max(0.15, 0.40 - (_g_rd - 0.3) * 0.28))
                wr = (1 - _gw) * wr + _gw * _g_exp
                lr = (1 - _gw) * lr + _gw * (1 - _g_exp)
            except Exception:
                pass
        return wr, lr, total_weight
    return 0.5, 0.5, 0.0
