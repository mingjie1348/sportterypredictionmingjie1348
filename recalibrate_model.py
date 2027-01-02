#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""基于时间外验证结果安全重标定 HAD 主推概率。"""

import argparse
import glob
import hashlib
import json
import math
import os
import random
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

from domain.directions import HAD_DIRS
from domain.rules import MIN_IMPROVEMENT_BRIER_GAIN, MIN_IMPROVEMENT_RPS_GAIN
from engine.advanced_calibration import (
    CONF_BINS,
    MIN_CALIB_BIAS_PP,
    MIN_CALIB_BUCKET_N,
    MIN_CALIB_TOTAL_SAMPLES,
    apply_model_calibration,
    wilson_ci,
)
from engine.formatting import format_wdl_pct, parse_pct_triple
from verification.db_utils import latest_verified_history_filter
from storage.sqlite import connect_uri

WORKSPACE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(WORKSPACE, 'predictions', 'regression.db')
OUT = os.path.join(WORKSPACE, 'predictions', 'model_calibration.json')
CANDIDATE_OUT = os.path.join(WORKSPACE, 'predictions', 'model_calibration.candidate.json')
VALIDATION_OUT = os.path.join(WORKSPACE, 'predictions', 'model_calibration.validation.json')
DRIFT_STATE_FILE = os.path.join(WORKSPACE, 'predictions', 'drift_state.json')
BACKUP_DIR = os.path.join(WORKSPACE, 'predictions', 'backups', 'calibration')

DRIFT_POINT = '2026-08-09'
try:
    with open(DRIFT_STATE_FILE, encoding='utf-8') as _f:
        _ds = json.load(_f)
    if _ds.get('drift_point'):
        DRIFT_POINT = _ds['drift_point']
    elif _ds.get('cusum_drift_point'):
        DRIFT_POINT = _ds['cusum_drift_point']
except Exception:
    pass

RECENT_WEIGHT = 2.5
HOLDOUT_FRACTION = 0.25
MIN_HOLDOUT_SAMPLES = 200
MIN_BRIER_GAIN = MIN_IMPROVEMENT_BRIER_GAIN
MIN_RPS_GAIN = MIN_IMPROVEMENT_RPS_GAIN
MAX_LOG_LOSS_REGRESSION = 0.005
MAX_HIT_RATE_DROP = 0.01
BOOTSTRAP_SAMPLES = 1000
BACKUP_KEEP = 10


def parse_probs(s):
    """'62%/31%/6%' → (62, 31, 6); 统一严格解析 + 最大余数归一到 100"""
    vals = parse_pct_triple(s)
    if vals is None:
        return None
    text = format_wdl_pct(vals)
    return tuple(int(x.rstrip('%')) for x in text.split('/'))


def selected_probability(probs, pred_dir):
    """返回实际主推方向对应的标称概率; 方向缺失时回退到 argmax。"""
    idx = HAD_DIRS.index(pred_dir) if pred_dir in HAD_DIRS else probs.index(max(probs))
    return probs[idx] / 100.0, idx


def _load_rows(db_path):
    uri = Path(db_path).resolve().as_uri() + '?mode=ro'
    latest_history = latest_verified_history_filter()
    with closing(connect_uri(uri)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute('''
            SELECT match_date, verify_date, match_key, pred_had_probs,
                   pred_had_dir, actual_had, had_hit, league
            FROM verify_history
            WHERE match_date IS NOT NULL AND match_date != ''
              AND pred_had_probs IS NOT NULL AND actual_had IN ('胜','平','负')
              AND had_hit IS NOT NULL AND ''' + latest_history).fetchall()]


def _row_order(row):
    return (row.get('match_date') or '', row.get('verify_date') or '',
            row.get('match_key') or '')


def split_rows(rows):
    """按比赛日切分最新时间段作为留出集, 同一比赛日不跨两侧。"""
    ordered = sorted(rows, key=_row_order)
    if len(ordered) < MIN_HOLDOUT_SAMPLES * 2:
        return ordered, []
    holdout_n = max(MIN_HOLDOUT_SAMPLES,
                    int(math.ceil(len(ordered) * HOLDOUT_FRACTION)))
    cut = len(ordered) - holdout_n
    cut_date = ordered[cut].get('match_date')
    while cut > 0 and ordered[cut - 1].get('match_date') == cut_date:
        cut -= 1
    return ordered[:cut], ordered[cut:]


def _atomic_write_bytes(path, payload):
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path) + '.',
                               dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _atomic_write_json(path, data):
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
    _atomic_write_bytes(path, payload)


def _candidate_id(candidate):
    payload = json.dumps(candidate, ensure_ascii=False, sort_keys=True).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()[:16]


def build_calibration(rows, drift_point=DRIFT_POINT, generated_at=None):
    bins_data = {}
    prob_sample_count = 0
    for row in rows:
        p = parse_probs(row.get('pred_had_probs'))
        if not p:
            continue
        prob_sample_count += 1
        conf, _ = selected_probability(p, row.get('pred_had_dir'))
        w = RECENT_WEIGHT if (row.get('match_date') or '') >= drift_point else 1.0
        for lo, hi, lbl in CONF_BINS:
            if lo <= conf < hi:
                b = bins_data.setdefault(lbl, [0.0, 0.0, 0.0, 0, 0])
                b[0] += (row.get('had_hit') or 0) * w
                b[1] += w
                b[2] += conf * w
                b[3] += 1
                b[4] += row.get('had_hit') or 0
                break

    gates = {
        'min_total_samples': MIN_CALIB_TOTAL_SAMPLES,
        'min_bucket_n': MIN_CALIB_BUCKET_N,
        'min_bias_pp': MIN_CALIB_BIAS_PP,
        'require_ci_excludes_zero': True,
        'ci_basis': 'bias_pp = 实际命中率 - 标称概率',
        'total_samples': len(rows),
        'probability_samples': prob_sample_count,
        'total_ok': prob_sample_count >= MIN_CALIB_TOTAL_SAMPLES,
    }

    prob_corr = {}
    for _, _, lbl in CONF_BINS:
        if lbl not in bins_data:
            continue
        w_hit, w_n, conf_sum, raw_n, raw_hit = bins_data[lbl]
        actual_rate = w_hit / w_n
        nominal = conf_sum / w_n
        bias_pp = (actual_rate - nominal) * 100
        lo_act, hi_act = wilson_ci(raw_hit, raw_n)
        ci_lo = ci_hi = None
        if lo_act is not None:
            ci_lo, ci_hi = (lo_act - nominal) * 100, (hi_act - nominal) * 100
        if not gates['total_ok']:
            applied, reason = False, f"有效概率样本{prob_sample_count}<门槛{MIN_CALIB_TOTAL_SAMPLES}"
        elif raw_n < MIN_CALIB_BUCKET_N:
            applied, reason = False, f"桶样本{raw_n}<门槛{MIN_CALIB_BUCKET_N}"
        elif ci_lo is None:
            applied, reason = False, "偏差95%CI不可计算"
        elif ci_lo <= 0 <= ci_hi:
            applied, reason = False, f"偏差95%CI[{ci_lo:+.1f},{ci_hi:+.1f}]pp跨0"
        elif abs(bias_pp) <= MIN_CALIB_BIAS_PP:
            applied, reason = False, f"偏差{bias_pp:+.1f}pp未超{MIN_CALIB_BIAS_PP}pp"
        else:
            applied, reason = True, None
        factor = round(actual_rate / nominal, 3) if (applied and nominal > 0.05) else 1.0
        prob_corr[lbl] = {
            'n': raw_n,
            'nominal_pct': round(nominal * 100, 1),
            'actual_pct': round(actual_rate * 100, 1),
            'bias_pp': round(bias_pp, 1),
            'ci95_low_pp': round(ci_lo, 1) if ci_lo is not None else None,
            'ci95_high_pp': round(ci_hi, 1) if ci_hi is not None else None,
            'correction_factor': factor,
            'applied': applied,
            'gate_reason': reason,
        }

    dir_data = {}
    lg_data = {}
    for row in rows:
        w = RECENT_WEIGHT if (row.get('match_date') or '') >= drift_point else 1.0
        pred_dir = row.get('pred_had_dir')
        if pred_dir:
            d = dir_data.setdefault(pred_dir, [0.0, 0.0])
            d[0] += (row.get('had_hit') or 0) * w
            d[1] += w
        league = row.get('league')
        if league:
            d = lg_data.setdefault(league, [0.0, 0.0])
            d[0] += (row.get('had_hit') or 0) * w
            d[1] += w
    total_n = sum(d[1] for d in dir_data.values())
    overall = sum(d[0] for d in dir_data.values()) / total_n if total_n else 0.45

    dir_corr = {}
    for direction in HAD_DIRS:
        if direction not in dir_data or dir_data[direction][1] < 4:
            continue
        hits, n = dir_data[direction]
        rate = hits / n
        dir_corr[f'预测{direction}'] = {
            'n': int(round(n)),
            'hit_rate': round(rate * 100, 1),
            'vs_overall_pp': round((rate - overall) * 100, 1),
            'bias_pp': round((rate - 0.45) * 100, 1),
        }

    league_corr = {}
    for league, (hits, n) in sorted(lg_data.items(), key=lambda x: -x[1][1]):
        if n < 6:
            continue
        rate = hits / n
        league_corr[league] = {
            'n': int(round(n)),
            'hit_rate': round(rate * 100, 1),
            'vs_overall_pp': round((rate - overall) * 100, 1),
        }

    all_hits = sum(1 for row in rows if row.get('had_hit'))
    return {
        'version': 'Ultra 13.7',
        'generated_at': generated_at or datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'description': ('HAD主推概率残差校准; 仅使用时间切分训练集, '
                        f'应用门槛: 总样本≥{MIN_CALIB_TOTAL_SAMPLES}, 单桶n≥{MIN_CALIB_BUCKET_N}, '
                        f'|偏差|>{MIN_CALIB_BIAS_PP}pp且95%CI不跨0'),
        'gates': gates,
        'drift_recalibration': {
            'triggered_by': 'CUSUM drift detection (v215_verify Ultra 8.0)',
            'drift_point': drift_point,
            'recent_weight': RECENT_WEIGHT,
            'samples_total': len(rows),
            'data_note': 'verify_history每个验证日最新run; 训练/留出按比赛日隔离',
        },
        'overall': {
            'model_hit_rate': round(all_hits / len(rows) * 100, 1) if rows else None,
            'samples': len(rows),
        },
        'probability_correction': prob_corr,
        'direction_correction': dir_corr,
        'league_correction': league_corr,
    }


def _probability_vector(raw):
    p = parse_probs(raw)
    if not p:
        return None
    total = sum(p)
    if total <= 0:
        return None
    return [v / total for v in p]


def _sample_losses(row, probs):
    actual_idx = HAD_DIRS.index(row['actual_had'])
    _, selected_idx = selected_probability(
        tuple(int(round(v * 100)) for v in probs), row.get('pred_had_dir'))
    target = [1.0 if i == actual_idx else 0.0 for i in range(3)]
    brier = sum((p - y) ** 2 for p, y in zip(probs, target))
    rps = 0.5 * sum((sum(probs[:i + 1]) - sum(target[:i + 1])) ** 2 for i in range(3))
    log_loss = -math.log(max(probs[actual_idx], 1e-12))
    return {
        'date': row['match_date'],
        'brier': brier,
        'rps': rps,
        'log_loss': log_loss,
        'hit': 1.0 if selected_idx == actual_idx else 0.0,
    }


def _metrics(losses):
    if not losses:
        return None
    n = len(losses)
    return {
        'samples': n,
        'hit_rate': round(sum(x['hit'] for x in losses) / n, 4),
        'brier': round(sum(x['brier'] for x in losses) / n, 6),
        'rps': round(sum(x['rps'] for x in losses) / n, 6),
        'log_loss': round(sum(x['log_loss'] for x in losses) / n, 6),
    }


def _cluster_bootstrap_gain(baseline, candidate):
    """按比赛日聚类的配对 bootstrap, 返回基线减候选的 Brier 增益区间。"""
    clusters = {}
    for b, c in zip(baseline, candidate):
        if b['date'] != c['date']:
            raise ValueError('bootstrap样本日期不一致')
        entry = clusters.setdefault(b['date'], [0.0, 0])
        entry[0] += b['brier'] - c['brier']
        entry[1] += 1
    if len(clusters) < 2:
        return None, None
    values = list(clusters.values())
    rng = random.Random(20261128)
    gains = []
    for _ in range(BOOTSTRAP_SAMPLES):
        gain = count = 0.0
        for _ in values:
            idx = rng.randrange(len(values))
            gain += values[idx][0]
            count += values[idx][1]
        gains.append(gain / count if count else 0.0)
    gains.sort()
    lo = gains[int(0.025 * (len(gains) - 1))]
    hi = gains[int(0.975 * (len(gains) - 1))]
    mean = sum(x[0] for x in values) / sum(x[1] for x in values)
    return round(mean, 6), [round(lo, 6), round(hi, 6)]


def evaluate_candidate(rows, candidate):
    baseline_losses = []
    candidate_losses = []
    for row in rows:
        probs = _probability_vector(row.get('pred_had_probs'))
        if not probs:
            continue
        _, selected_idx = selected_probability(
            tuple(int(round(v * 100)) for v in probs), row.get('pred_had_dir'))
        adjusted, _ = apply_model_calibration(probs, selected_idx, candidate)
        baseline_losses.append(_sample_losses(row, probs))
        candidate_losses.append(_sample_losses(row, adjusted))

    baseline = _metrics(baseline_losses)
    adjusted = _metrics(candidate_losses)
    brier_gain, brier_ci = _cluster_bootstrap_gain(baseline_losses, candidate_losses)
    deltas = None
    if baseline and adjusted:
        deltas = {
            'hit_rate': round(adjusted['hit_rate'] - baseline['hit_rate'], 6),
            'brier': round(adjusted['brier'] - baseline['brier'], 6),
            'rps': round(adjusted['rps'] - baseline['rps'], 6),
            'log_loss': round(adjusted['log_loss'] - baseline['log_loss'], 6),
        }
    applied_buckets = sum(1 for v in candidate.get('probability_correction', {}).values()
                          if v.get('applied'))
    checks = {
        'holdout_samples': bool(adjusted and adjusted['samples'] >= MIN_HOLDOUT_SAMPLES),
        'applied_buckets': applied_buckets > 0,
        'brier_gain': bool(deltas and deltas['brier'] <= -MIN_BRIER_GAIN),
        'rps_gain': bool(deltas and deltas['rps'] <= -MIN_RPS_GAIN),
        'log_loss_non_inferior': bool(deltas and deltas['log_loss'] <= MAX_LOG_LOSS_REGRESSION),
        'hit_rate_non_inferior': bool(deltas and deltas['hit_rate'] >= -MAX_HIT_RATE_DROP),
        'brier_gain_ci': bool(brier_ci and brier_ci[0] > 0),
    }
    return {
        'method': 'chronological_holdout_cluster_bootstrap_by_match_date',
        'baseline': baseline,
        'candidate': adjusted,
        'deltas_candidate_minus_baseline': deltas,
        'brier_gain_baseline_minus_candidate': brier_gain,
        'brier_gain_ci95': brier_ci,
        'applied_buckets': applied_buckets,
        'thresholds': {
            'min_holdout_samples': MIN_HOLDOUT_SAMPLES,
            'min_brier_gain': MIN_BRIER_GAIN,
            'min_rps_gain': MIN_RPS_GAIN,
            'max_log_loss_regression': MAX_LOG_LOSS_REGRESSION,
            'max_hit_rate_drop': MAX_HIT_RATE_DROP,
            'bootstrap_samples': BOOTSTRAP_SAMPLES,
        },
        'checks': checks,
        'passed': all(checks.values()),
    }


def _backup_production():
    if not os.path.exists(OUT):
        return None
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    path = os.path.join(BACKUP_DIR, f'model_calibration.{stamp}.json')
    with open(OUT, 'rb') as f:
        _atomic_write_bytes(path, f.read())
    backups = sorted(glob.glob(os.path.join(BACKUP_DIR, 'model_calibration.*.json')),
                     key=os.path.getmtime, reverse=True)
    for old in backups[BACKUP_KEEP:]:
        os.unlink(old)
    return path


def rollback_latest():
    backups = sorted(glob.glob(os.path.join(BACKUP_DIR, 'model_calibration.*.json')),
                     key=os.path.getmtime, reverse=True)
    if not backups:
        print('[重标定回滚] 没有可用备份')
        return 1
    latest = backups[0]
    with open(latest, 'rb') as f:
        _atomic_write_bytes(OUT, f.read())
    print(f'[重标定回滚] 已恢复 {latest} → {OUT}')
    return 0


def _print_validation(report):
    print('\n===== 时间外验证 =====')
    print(f"留出样本: {report['candidate']['samples'] if report['candidate'] else 0}"
          f"/{MIN_HOLDOUT_SAMPLES}")
    if report['baseline'] and report['candidate']:
        print(f"Brier: {report['baseline']['brier']:.6f} → {report['candidate']['brier']:.6f}")
        print(f"RPS: {report['baseline']['rps']:.6f} → {report['candidate']['rps']:.6f}")
        print(f"LogLoss: {report['baseline']['log_loss']:.6f} → {report['candidate']['log_loss']:.6f}")
        print(f"命中率: {report['baseline']['hit_rate']:.1%} → {report['candidate']['hit_rate']:.1%}")
        print(f"Brier增益95%CI: {report['brier_gain_ci95']}")
    for name, ok in report['checks'].items():
        print(f"  {name}: {'通过' if ok else '未通过'}")


def main(argv=()):
    parser = argparse.ArgumentParser(description='安全重标定 HAD 主推概率')
    parser.add_argument('--dry-run', action='store_true', help='只生成候选和验证报告, 不晋升')
    parser.add_argument('--rollback', action='store_true', help='恢复最近一次晋升前的生产参数')
    args = parser.parse_args(argv)
    if args.rollback:
        return rollback_latest()

    incumbent_sha256 = (hashlib.sha256(Path(OUT).read_bytes()).hexdigest()
                        if os.path.exists(OUT) else None)
    rows = _load_rows(DB)
    train, holdout = split_rows(rows)
    print(f'[重标定] 总样本{len(rows)}; 训练{len(train)}; 留出{len(holdout)}')
    candidate = build_calibration(train)
    report = evaluate_candidate(holdout, candidate)
    candidate_id = _candidate_id(candidate)
    promoted = bool(report['passed'] and not args.dry_run)
    status = ('promoted' if promoted else
              'validated_not_applied' if report['passed'] else
              'insufficient_data' if len(holdout) < MIN_HOLDOUT_SAMPLES else 'rejected')
    candidate['promotion'] = {
        'status': status,
        'candidate_id': candidate_id,
        'train_samples': len(train),
        'holdout_samples': len(holdout),
        'train_through': train[-1]['match_date'] if train else None,
        'holdout_from': holdout[0]['match_date'] if holdout else None,
        'holdout_through': holdout[-1]['match_date'] if holdout else None,
        'validation_report': VALIDATION_OUT,
        'production_changed': promoted,
    }

    _atomic_write_json(CANDIDATE_OUT, candidate)
    backup = None
    if promoted:
        backup = _backup_production()
        _atomic_write_json(OUT, candidate)
    validation = {
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'status': status,
        'candidate_id': candidate_id,
        'production_changed': promoted,
        'production_path': OUT,
        'candidate_path': CANDIDATE_OUT,
        'backup_path': backup,
        'incumbent_sha256': incumbent_sha256,
        'sample_policy': {
            'total_samples': len(rows),
            'min_total_samples': MIN_CALIB_TOTAL_SAMPLES,
            'generation_gated': len(rows) < MIN_CALIB_TOTAL_SAMPLES,
            'train_samples': len(train),
            'holdout_samples': len(holdout),
            'min_holdout_samples': MIN_HOLDOUT_SAMPLES,
            'note': ('受控冻结: 生成门槛与留出门槛均为统计保护, 样本不足时不晋升, '
                     '避免小样本噪声改写生产概率'),
        },
        'validation': report,
    }
    _atomic_write_json(VALIDATION_OUT, validation)

    _print_validation(report)
    print(f'\n[重标定] 状态={status}; 候选={CANDIDATE_OUT}; 报告={VALIDATION_OUT}')
    if promoted:
        print(f'[重标定] 验证通过, 已原子晋升 {OUT}; 回滚备份 {backup}')
    elif report['passed']:
        print('[重标定] 验证通过但 dry-run, 未修改生产参数')
    else:
        print('[重标定] 验证未通过, 保留生产参数; 候选仅供参考')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
