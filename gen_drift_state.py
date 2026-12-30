#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CUSUM 漂移响应生成器 (Ultra 13.5): 从 regression.db 动态计算, 不再硬编码

历史: Ultra 13.4 版硬编码了污染期数值 (42.9%→36.8%, 6.1pp, 漂移点08-10)。
  2026-08-15 跨周污染修复后, 清洁数据的真实漂移为 51.5%→38.2% (13.2pp),
  CUSUM 检出点前移至 08-09。本版全部改为动态计算。

流程:
  1. 从 verify_stats 加载验证批次 → v215_verify.cusum_drift_detection
     (P2-6: 采用主验证默认基线口径 target_rate=None, 不再硬编码 0.5)
  2. 按检出漂移点切分, 从 verify_history 计算 漂移前/后命中率 (仅计有预测场次)
  3. 漂移后按预测方向统计失准 (direction_weakness)
  4. 方向一致性护栏 (P2-6):
       CUSUM 检出「上升」但实测命中率下降 ≥2pp, 或检出「下降」但实测退化 <2pp,
       均判定为口径冲突/噪音 → 解除响应, 避免误降权 Power/Elo。
  5. 权重乘数随漂移幅度缩放:
       基准响应 (漂移6pp时): market×1.12 / power×0.85 / poisson×1.0 / elo×0.70
       scale = min(1.5, drift_pp / 6.0)   — 上限1.5, 防过度反应
       mult = 1 + (基准-1) × scale        — market上限1.30, power/elo下限0.50
  6. 原子写 predictions/drift_state.json (v215_e2e._get_drift_multipliers 读取)

由自动流水线/每日桥接在验证后调用, 非检出漂移时写入 drift_detected=false + 全1.0乘数。
"""

import json
import math
import os
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

WORKSPACE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(WORKSPACE, 'predictions', 'regression.db')
DRIFT_STATE_FILE = os.path.join(WORKSPACE, 'predictions', 'drift_state.json')

sys.path.insert(0, WORKSPACE)
from engine.formatting import stars_to_score  # noqa: E402
from engine.thresholds import STAR_TIER_HIGH  # noqa: E402
from v215_verify import cusum_drift_detection   # noqa: E402  (口径与主验证一致)
from verification.db_utils import latest_verified_history_filter  # noqa: E402

# 基准响应 (漂移 6pp 时的乘数), 按 CUSUM 建议: 降权Power/Elo, 偏向市场
BASE_MULT = {'market': 1.12, 'power': 0.85, 'poisson': 1.00, 'elo': 0.70}
BASE_DRIFT_PP = 6.0      # 基准响应对应的漂移幅度
SCALE_CAP = 1.5          # 缩放上限 (漂移>9pp后不再加码)
MULT_BOUND = (0.50, 1.30)  # 乘数安全边界
MIN_DRIFT_SIDE_N = 20     # 漂移前后每侧最少可判定样本, 防 n=1 触发满额响应


def load_stats():
    import sqlite3
    uri = Path(DB).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT verify_date, has_pred, had_hits, had_rate
            FROM verify_stats
            WHERE had_rate IS NOT NULL AND has_pred > 0
            ORDER BY verify_date""").fetchall()
    return [dict(r) for r in rows]


def match_rates(point):
    """按漂移点切分 verify_history, 返回 (前[n,h,rate], 后[n,h,rate]), 仅计有预测场次"""
    import sqlite3
    uri = Path(DB).resolve().as_uri() + '?mode=ro'
    latest_history = latest_verified_history_filter()
    out = []
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        c = conn.cursor()
        for op in ('<', '>='):
            n, h = c.execute(f"""
                SELECT COUNT(*), COALESCE(SUM(had_hit), 0)
                FROM verify_history
                WHERE verify_date {op} ? AND had_hit IS NOT NULL AND """
                + latest_history, (point,)).fetchone()
            out.append((n, h, h / n if n else None))
    return out[0], out[1]


def direction_weakness(point):
    """漂移后各预测方向命中率"""
    import sqlite3
    uri = Path(DB).resolve().as_uri() + '?mode=ro'
    latest_history = latest_verified_history_filter()
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        c = conn.cursor()
        c.execute("""
            SELECT pred_had_dir, COUNT(*), SUM(had_hit)
            FROM verify_history
            WHERE verify_date >= ? AND had_hit IS NOT NULL
              AND pred_had_dir IN ('胜','平','负') AND """ + latest_history + """
            GROUP BY pred_had_dir""", (point,))
        rows = c.fetchall()
    return {d: round(h / n, 2) for d, n, h in rows if n}


def star_distribution_monitor():
    """P1-9: 星级分布与高星断崖监控 (只读 verify_history, 不影响权重乘数)

    口径: verify_history.pred_had_conf = post_swot (预测文件 SWOT 融合后星级)。
    高星阈值 STAR_TIER_HIGH (4.0★)。按月统计高星占比, 最近两个月均有 >=20
    个可判定星级样本时, 若高星占比下降 >=5pp 或由 >=5% 跌至 0, 标记断崖,
    提示高置信反馈 (data.feedback) 与高档校准 (calibrate_confidence) 空转风险。
    """
    import sqlite3
    uri = Path(DB).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute(
            "SELECT verify_date, pred_had_conf FROM verify_history "
            "WHERE had_hit IS NOT NULL AND pred_had_conf IS NOT NULL "
            "ORDER BY verify_date").fetchall()
    by_month = {}
    for date, conf in rows:
        score = stars_to_score(conf)
        if score is None:
            continue
        month = str(date or '')[:7]
        if not month:
            continue
        b = by_month.setdefault(month, {'n': 0, 'high_ge_4': 0, 'sum': 0.0})
        b['n'] += 1
        b['sum'] += score
        if score >= STAR_TIER_HIGH:
            b['high_ge_4'] += 1
    months = sorted(by_month)
    summary = {}
    for m in months:
        b = by_month[m]
        summary[m] = {
            'n': b['n'],
            'high_ge_4': b['high_ge_4'],
            'high_rate': round(b['high_ge_4'] / b['n'], 4),
            'mean_score': round(b['sum'] / b['n'], 3),
        }
    cliff = False
    drop_pp = 0.0
    note = '高星占比无显著断崖'
    if len(months) >= 2:
        prev_m, cur_m = months[-2], months[-1]
        py, pm = int(prev_m[:4]), int(prev_m[5:7])
        cy, cm = int(cur_m[:4]), int(cur_m[5:7])
        consecutive = (cy * 12 + cm) - (py * 12 + pm) == 1
        if not consecutive:
            note = f'最近两月 {prev_m}/{cur_m} 不连续(跨空档), 不判定高星断崖'
        prev, cur = summary[prev_m], summary[cur_m]
        if consecutive and prev['n'] >= 20 and cur['n'] >= 20:
            drop_pp = round((prev['high_rate'] - cur['high_rate']) * 100, 1)
            cliff = (cur['high_ge_4'] == 0 and prev['high_rate'] >= 0.05) or drop_pp >= 5.0
            if cliff:
                note = (f"{months[-2]} 高星(>={STAR_TIER_HIGH:g}★)占比 "
                        f"{prev['high_rate']*100:.1f}%({prev['high_ge_4']}/{prev['n']}) → "
                        f"{months[-1]} {cur['high_rate']*100:.1f}%({cur['high_ge_4']}/{cur['n']}), "
                        f"下降{abs(drop_pp):.1f}pp; 高置信反馈与高档校准样本不足, 仅监控不调权")
    return {
        'caliber': 'post_swot',
        'source': 'regression.db.verify_history.pred_had_conf',
        'high_threshold': STAR_TIER_HIGH,
        'total': sum(b['n'] for b in summary.values()),
        'by_month': summary,
        'high_star_cliff': cliff,
        'high_star_drop_pp': drop_pp,
        'note': note,
    }


def scaled_multipliers(drift_pp):
    # Ultra 13.16: 统一返回 (mult, scale) 元组 — 原版 drift_pp<=0 分支只返回dict导致解包崩溃
    if drift_pp is None or isinstance(drift_pp, bool):
        return {k: 1.0 for k in BASE_MULT}, 0.0
    try:
        drift_pp = float(drift_pp)
    except (TypeError, ValueError, OverflowError):
        return {k: 1.0 for k in BASE_MULT}, 0.0
    if not math.isfinite(drift_pp) or drift_pp <= 0:
        return {k: 1.0 for k in BASE_MULT}, 0.0
    scale = min(SCALE_CAP, drift_pp / BASE_DRIFT_PP)
    mult = {}
    for k, base in BASE_MULT.items():
        v = 1 + (base - 1) * scale
        v = max(MULT_BOUND[0], min(MULT_BOUND[1], v))
        mult[k] = round(v, 2)
    return mult, round(scale, 2)


def _write_state(state):
    """原子写入, 防止自动刷新期间预测子进程读到半写 JSON。"""
    tmp = f'{DRIFT_STATE_FILE}.tmp-{os.getpid()}'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, DRIFT_STATE_FILE)


def _off_state(note, *, result=None, point='', extra=None):
    """构造「响应解除」状态 (全1.0乘数), 保留 CUSUM 检出轨迹供追溯。"""
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    state = {
        'drift_detected': False,
        'weight_multipliers': {k: 1.0 for k in BASE_MULT},
        'activated_at': now,
        'refreshed_at': now,
        'source': 'v215_verify.py CUSUM (Ultra 8.0, 基线口径 auto)',
        'note': note,
    }
    if result is not None:
        state['cusum_flagged'] = True
        state['cusum_drift_point'] = point
        state['cusum_direction'] = result.get('drift_direction', '无')
        state['cusum_pos'] = result.get('cusum_pos', 0)
        state['cusum_neg'] = result.get('cusum_neg', 0)
        state['cusum_control_limit'] = result.get('control_limit')
        state['cusum_target_rate'] = result.get('target_rate')
    if extra:
        state.update(extra)
    return state


def main():
    stats = load_stats()
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    star_mon = star_distribution_monitor()
    meta = {
        'source_batches': len(stats),
        'source_matches': sum(s['has_pred'] for s in stats),
        'as_of_date': stats[-1]['verify_date'] if stats else '',
        'refreshed_at': now,
        'star_distribution': star_mon,
    }
    print(f'[漂移响应] 验证批次 {len(stats)} 个, 场次 {meta["source_matches"]}')
    print(f'  星级分布: 高星断崖={"是" if star_mon["high_star_cliff"] else "否"} '
          f'({star_mon["high_star_drop_pp"]:+.1f}pp)')

    # ===== 1. CUSUM 检测 (与主验证 v215_verify 口径一致: target_rate=None 取前3批基线) =====
    result = cusum_drift_detection(stats, threshold=3.0)
    detected = bool(result['drift_detected'])
    point = result['drift_point'] or ''
    print(f'  CUSUM: pos={result["cusum_pos"]:.3f} 漂移={"是" if detected else "否"} '
          f'{result["drift_direction"]} @ {point or "-"}')

    if not detected or not point:
        state = _off_state(
            f'CUSUM未检出漂移 ({result["interpretation"][:60]}), 响应解除',
            extra=meta)
        _write_state(state)
        print('[漂移响应] 未检出漂移 → 已写入全1.0乘数 (响应解除)')
        return

    # ===== 2. 漂移前后命中率 (清洁数据) =====
    (pre_n, pre_h, pre_r), (post_n, post_h, post_r) = match_rates(point)
    if (pre_r is None or post_r is None
            or pre_n < MIN_DRIFT_SIDE_N or post_n < MIN_DRIFT_SIDE_N):
        state = _off_state(
            f'CUSUM检出{point}, 但漂移前后存在无有效判定或样本<{MIN_DRIFT_SIDE_N}的一侧 '
            f'(pre={pre_n}, post={post_n}), 响应解除',
            result=result, point=point, extra=meta)
        _write_state(state)
        print('[漂移响应] 漂移前后样本不足 → 已写入全1.0乘数 (响应解除)')
        return
    drift_pp = (pre_r - post_r) * 100
    print(f'  漂移前(<{point}): {pre_h}/{pre_n} = {pre_r*100:.1f}%')
    print(f'  漂移后(≥{point}): {post_h}/{post_n} = {post_r*100:.1f}%')
    print(f'  漂移幅度: {drift_pp:+.1f}pp')

    # ===== Ultra 13.16 + P2-6: 实测无退化 & 方向一致性护栏 =====
    # CUSUM 是累积量, 检出点与方向可能被早期小样本波动主导:
    #   - 实测退化 <2pp: 噪音, 不触发降权
    #   - CUSUM 报「上升」而实测命中率下降 ≥2pp: 方向与退化事实冲突,
    #     不得据此对 Power/Elo 降权 — 解除响应, 仅保留检出轨迹供追溯。
    MIN_DRIFT_PP = 2.0
    if drift_pp < MIN_DRIFT_PP or '上升' in result['drift_direction']:
        if '上升' in result['drift_direction']:
            note = (f'CUSUM累积量于{point}越限且方向为「上升」, 但实测漂移{drift_pp:+.1f}pp'
                    f'(漂移后{post_r*100:.1f}% vs 漂移前{pre_r*100:.1f}%), '
                    f'方向与退化事实冲突 → 权重响应解除(全1.0)')
            label = 'CUSUM方向与实测冲突'
            extra = {'direction_conflict': True}
        else:
            note = (f'CUSUM累积量于{point}越限, 但实测漂移{drift_pp:+.1f}pp<{MIN_DRIFT_PP}pp'
                    f'(补录清洁赛果后漂移后{post_r*100:.1f}% vs 漂移前{pre_r*100:.1f}%), '
                    f'无实际退化 → 权重响应解除(全1.0)')
            label = '无退化'
            extra = {}
        extra.update({
            'measured_drift_pp': round(drift_pp, 1),
            'pre_hit_rate': round(pre_r, 3),
            'post_hit_rate': round(post_r, 3),
        })
        state = _off_state(note, result=result, point=point, extra={**meta, **extra})
        _write_state(state)
        print(f'[漂移响应] {label} ({drift_pp:+.1f}pp) → 已写入全1.0乘数 (响应解除)')
        return

    # ===== 3. 方向失准 =====
    dw = direction_weakness(point)
    print(f'  漂移后方向命中: {dw}')

    # ===== 4. 权重乘数 (随漂移幅度缩放) =====
    mult, scale = scaled_multipliers(drift_pp)
    print(f'  响应缩放: {scale}× (基准{BASE_DRIFT_PP}pp, 实际{drift_pp:.1f}pp, 上限{SCALE_CAP})')

    state = {
        'drift_detected': True,
        'drift_direction': result['drift_direction'],
        'drift_point': point,

        'baseline_hit_rate': round(pre_r, 3),
        'recent_hit_rate': round(post_r, 3),
        'drift_magnitude_pp': round(drift_pp, 1),

        'weight_multipliers': mult,
        'multiplier_basis': {
            'base': BASE_MULT,
            'base_drift_pp': BASE_DRIFT_PP,
            'scale': scale,
            'rule': 'mult = 1 + (base-1) × min(1.5, drift_pp/6.0), 边界[0.50,1.30]',
        },

        'direction_weakness': dw,

        'cusum_pos': result['cusum_pos'],
        'early_warning': result.get('early_warning', False),
        'consecutive_low': result.get('consecutive_low', False),

        'activated_at': now,
        'source': 'v215_verify.py CUSUM (Ultra 8.0, 基线口径 auto) + regression.db 清洁数据',
        'note': (f'CUSUM漂移响应: 漂移{drift_pp:.1f}pp → '
                 f'市场×{mult["market"]}/Power×{mult["power"]}/Elo×{mult["elo"]} '
                 f'(缩放{scale}×); 配合 recalibrate_model.py 同步重标定'),
    }
    state.update(meta)

    _write_state(state)
    print(f'[漂移响应] 已写入 {DRIFT_STATE_FILE}')
    print(f'  乘数: ' + '  '.join(f'{k}×{v}' for k, v in mult.items()))


if __name__ == '__main__':
    main()
