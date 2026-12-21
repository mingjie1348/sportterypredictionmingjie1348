"""V2 市场锚定概率模型、时间外回测与校准 (影子, 不接生产)。"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from scipy.optimize import minimize_scalar

from prediction_v2.selection import (
    SelectionPolicy, evaluate_rows, summarize_outcomes,
)

WEIGHT_GRID = (0.0, 0.05, 0.10, 0.20, 0.30, 0.50, 0.75, 1.0)
SELECTION_POLICIES = (
    ('value', SelectionPolicy()),
    ('confidence', SelectionPolicy(min_ev=-1.0)),
    ('low_odds', SelectionPolicy(min_ev=-1.0, max_odds=1.80)),
)
MIN_HISTORICAL_LOGOSS_GAIN = 0.002
MIN_HISTORICAL_RPS_GAIN = 0.001


@dataclass(frozen=True)
class ModelConfig:
    n_estimators: int = 180
    max_depth: int = 3
    learning_rate: float = 0.035
    min_child_weight: float = 12.0
    subsample: float = 0.85
    colsample_bytree: float = 0.85
    reg_lambda: float = 8.0
    random_state: int = 42


@dataclass(frozen=True)
class FoldResult:
    market: str
    start: str
    end: str
    n: int
    train_n: int
    weight: float
    temperature: float


@dataclass(frozen=True)
class BacktestResult:
    market: str
    rows: tuple[dict, ...]
    folds: tuple[FoldResult, ...]
    config: ModelConfig
    valid_from: str
    min_train: int


def matrix(samples):
    return np.asarray([[np.nan if v is None else float(v) for v in s.features]
                       for s in samples], dtype=np.float64)


def targets(samples):
    return np.asarray([s.target for s in samples], dtype=np.int64)


def market_probs(samples):
    return np.asarray([s.market_probs for s in samples], dtype=np.float64)


@dataclass(frozen=True)
class NativeModel:
    booster: object


def fit_model(samples, config=ModelConfig()):
    try:
        from xgboost import DMatrix, train
    except ImportError as exc:
        raise RuntimeError('V2 需要 xgboost; 请先安装 requirements.txt 中的依赖') from exc
    data = DMatrix(matrix(samples), label=targets(samples))
    params = {
        'objective': 'multi:softprob', 'num_class': 3,
        'max_depth': config.max_depth, 'eta': config.learning_rate,
        'min_child_weight': config.min_child_weight, 'subsample': config.subsample,
        'colsample_bytree': config.colsample_bytree, 'lambda': config.reg_lambda,
        'seed': config.random_state, 'nthread': 1, 'tree_method': 'hist',
        'eval_metric': 'mlogloss', 'verbosity': 0,
    }
    return NativeModel(train(params, data, num_boost_round=config.n_estimators))


def predict_model(model, samples):
    from xgboost import DMatrix
    p = model.booster.predict(DMatrix(matrix(samples)))
    return _normalize(np.asarray(p, dtype=np.float64).reshape(len(samples), 3))


def _normalize(p):
    p = np.clip(np.asarray(p, dtype=np.float64), 1e-12, 1.0)
    return p / p.sum(axis=1, keepdims=True)


def blend(market, model, weight):
    market = np.asarray(market, dtype=np.float64)
    model = np.asarray(model, dtype=np.float64)
    return _normalize((1.0 - weight) * market + weight * model)


def fit_temperature(probs, y):
    p = _normalize(probs)
    y = np.asarray(y, dtype=np.int64)
    if len(y) < 50:
        return 1.0
    logp = np.log(np.clip(p, 1e-12, 1.0))

    def loss(log_t):
        t = math.exp(float(log_t))
        z = logp / t
        z -= z.max(axis=1, keepdims=True)
        q = np.exp(z)
        q /= q.sum(axis=1, keepdims=True)
        return float(-np.log(np.clip(q[np.arange(len(y)), y], 1e-12, 1.0)).mean())

    opt = minimize_scalar(loss, bounds=(math.log(0.6), math.log(1.8)), method='bounded')
    return float(math.exp(opt.x)) if opt.success else 1.0


def apply_temperature(probs, temperature):
    if temperature is None or abs(temperature - 1.0) < 1e-9:
        return _normalize(probs)
    z = np.log(np.clip(_normalize(probs), 1e-12, 1.0)) / temperature
    z -= z.max(axis=1, keepdims=True)
    q = np.exp(z)
    return q / q.sum(axis=1, keepdims=True)


def proper_scores(probs, y):
    p = _normalize(probs)
    y = np.asarray(y, dtype=np.int64)
    n = len(y)
    if n == 0:
        return {'n': 0}
    onehot = np.eye(3)[y]
    brier = float(np.mean(np.sum((p - onehot) ** 2, axis=1)))
    logloss = float(-np.log(np.clip(p[np.arange(n), y], 1e-12, 1.0)).mean())
    cdf_p = np.cumsum(p, axis=1)[:, :2]
    cdf_y = np.cumsum(onehot, axis=1)[:, :2]
    rps = float(np.mean(np.sum((cdf_p - cdf_y) ** 2, axis=1)) / 2.0)
    pred = p.argmax(axis=1)
    conf = p[np.arange(n), pred]
    bins = np.minimum((conf * 10).astype(int), 9)
    ece = 0.0
    for b in range(10):
        mask = bins == b
        if mask.any():
            ece += float(mask.mean()) * abs(float(conf[mask].mean() - (pred[mask] == y[mask]).mean()))
    return {
        'n': n, 'brier': round(brier, 6), 'logloss': round(logloss, 6),
        'rps': round(rps, 6), 'hit': round(float((pred == y).mean()), 6),
        'mean_conf': round(float(conf.mean()), 6), 'ece': round(ece, 6),
    }


def calibration_bins(probs, y, n_bins=10):
    p = _normalize(probs)
    y = np.asarray(y, dtype=np.int64)
    pred = p.argmax(axis=1)
    conf = p[np.arange(len(y)), pred]
    bins = np.minimum((conf * n_bins).astype(int), n_bins - 1)
    out = []
    for b in range(n_bins):
        mask = bins == b
        if not mask.any():
            continue
        k = int((pred[mask] == y[mask]).sum())
        n = int(mask.sum())
        out.append({'bin': b, 'n': n, 'mean_conf': round(float(conf[mask].mean()), 4),
                    'hit_rate': round(k / n, 4), 'hits': k})
    return out


def _period_consistency(market, candidate, y, dates, folds, min_period_n):
    def segment(label, start, end):
        idx = np.asarray([i for i, date in enumerate(dates) if start <= date <= end], dtype=int)
        if len(idx) == 0:
            return None
        market_scores = proper_scores(market[idx], y[idx])
        candidate_scores = proper_scores(candidate[idx], y[idx])
        dlogloss = candidate_scores['logloss'] - market_scores['logloss']
        drps = candidate_scores['rps'] - market_scores['rps']
        return {
            'label': label, 'start': start, 'end': end, 'n': len(idx),
            'dlogloss': round(float(dlogloss), 6),
            'drps': round(float(drps), 6),
            'positive': dlogloss < 0 and drps < 0,
            'eligible': len(idx) >= min_period_n,
        }

    fold_segments = [item for fold in folds
                     if (item := segment(f'{fold.start}..{fold.end}', fold.start, fold.end))]
    years = sorted({date[:4] for date in dates})
    year_segments = [item for year in years
                     if (item := segment(year, f'{year}-01-01', f'{year}-12-31'))]

    def summarize_period(items, min_periods):
        eligible = [item for item in items if item['eligible']]
        return {
            'min_n': min_period_n, 'min_periods': min_periods,
            'evaluated': len(eligible),
            'positive': sum(item['positive'] for item in eligible),
            'passed': len(eligible) >= min_periods and all(item['positive'] for item in eligible),
            'segments': items,
        }

    fold_stats = summarize_period(fold_segments, 2)
    year_stats = summarize_period(year_segments, 1)
    return {
        'passed': fold_stats['passed'] and year_stats['passed'],
        'folds': fold_stats, 'years': year_stats,
    }


def _historical_gate(delta, consistency, n, min_oos):
    reasons = []
    if n < min_oos:
        reasons.append(f'OOS 样本不足 n={n}<{min_oos}')
    for name, label in (('dlogloss_ci', 'LogLoss'), ('drps_ci', 'RPS')):
        ci = delta.get(name) or [None, None]
        if None in ci:
            reasons.append(f'{label} 比赛日聚类置信区间不可估计')
        elif ci[0] == ci[1]:
            reasons.append(f'{label} 比赛日聚类 bootstrap 零方差')
        elif ci[1] >= 0:
            reasons.append(f'{label} 比赛日聚类置信区间未完全优于市场')
    if not consistency.get('passed'):
        reasons.append('分折/分年方向一致性未通过')
    dlogloss, drps = delta.get('dlogloss'), delta.get('drps')
    if dlogloss is None or -dlogloss < MIN_HISTORICAL_LOGOSS_GAIN:
        reasons.append(f'LogLoss 改善低于 {MIN_HISTORICAL_LOGOSS_GAIN:.3f}')
    if drps is None or -drps < MIN_HISTORICAL_RPS_GAIN:
        reasons.append(f'RPS 改善低于 {MIN_HISTORICAL_RPS_GAIN:.3f}')
    return {
        'passed': not reasons,
        'n_ok': n >= min_oos,
        'cluster_ci_ok': all(
            (delta.get(name) and None not in delta[name]
             and delta[name][0] != delta[name][1] and delta[name][1] < 0)
            for name in ('dlogloss_ci', 'drps_ci')
        ),
        'consistency_ok': bool(consistency.get('passed')),
        'effect_ok': (dlogloss is not None and drps is not None
                      and -dlogloss >= MIN_HISTORICAL_LOGOSS_GAIN
                      and -drps >= MIN_HISTORICAL_RPS_GAIN),
        'minimum_effects': {
            'logloss_gain': MIN_HISTORICAL_LOGOSS_GAIN,
            'rps_gain': MIN_HISTORICAL_RPS_GAIN,
        },
        'reason': '历史门控通过; 仍需独立前向验证, 当前不切生产' if not reasons
                  else '; '.join(reasons),
    }


def paired_delta(base_probs, cand_probs, y, n_boot=1000, seed=42, clusters=None):
    """candidate-base 的 LogLoss/RPS 差; 负值表示候选更好。"""
    bp, cp, yy = _normalize(base_probs), _normalize(cand_probs), np.asarray(y)
    n = len(yy)
    if n == 0:
        return {'n': 0, 'dlogloss': None, 'dlogloss_ci': [None, None],
                'drps': None, 'drps_ci': [None, None],
                'bootstrap_unit': 'match' if clusters is None else 'cluster',
                'n_clusters': None if clusters is None else 0}
    b_ll = -np.log(np.clip(bp[np.arange(n), yy], 1e-12, 1.0))
    c_ll = -np.log(np.clip(cp[np.arange(n), yy], 1e-12, 1.0))
    onehot = np.eye(3)[yy]
    b_cdf, c_cdf = np.cumsum(bp, axis=1)[:, :2], np.cumsum(cp, axis=1)[:, :2]
    y_cdf = np.cumsum(onehot, axis=1)[:, :2]
    b_rps = np.sum((b_cdf - y_cdf) ** 2, axis=1) / 2.0
    c_rps = np.sum((c_cdf - y_cdf) ** 2, axis=1) / 2.0
    dll, drps = c_ll - b_ll, c_rps - b_rps
    rng = np.random.default_rng(seed)
    if clusters is None:
        idx = rng.integers(0, n, size=(n_boot, n))
        ll_boot, rps_boot = dll[idx].mean(axis=1), drps[idx].mean(axis=1)
    else:
        if len(clusters) != n:
            raise ValueError('clusters 长度必须与样本数一致')
        groups = {}
        for index, key in enumerate(clusters):
            groups.setdefault(key, []).append(index)
        group_ids = list(groups)
        group_indices = [np.asarray(groups[key], dtype=int) for key in group_ids]
        ll_draws, rps_draws = [], []
        for _ in range(n_boot):
            picked = rng.integers(0, len(group_ids), size=len(group_ids))
            idx = np.concatenate([group_indices[i] for i in picked])
            ll_draws.append(float(dll[idx].mean()))
            rps_draws.append(float(drps[idx].mean()))
        ll_boot, rps_boot = np.asarray(ll_draws), np.asarray(rps_draws)

    def interval(draws):
        if len(draws) == 0 or float(np.ptp(draws)) <= 1e-12:
            return [None, None]
        return [round(float(v), 6) for v in np.quantile(draws, [0.025, 0.975])]

    return {
        'n': n,
        'dlogloss': round(float(dll.mean()), 6),
        'dlogloss_ci': interval(ll_boot),
        'drps': round(float(drps.mean()), 6),
        'drps_ci': interval(rps_boot),
        'bootstrap_unit': 'match' if clusters is None else 'cluster',
        'n_clusters': None if clusters is None else len(set(clusters)),
    }


def history_from_rows(rows):
    if not rows:
        return []
    return [{
        'market': np.asarray([row['market'] for row in rows], dtype=np.float64),
        'model': np.asarray([row['model'] for row in rows], dtype=np.float64),
        'y': np.asarray([row['target'] for row in rows], dtype=np.int64),
    }]


def _date_folds(samples, valid_from, fold_days):
    dates = sorted({s.date for s in samples if s.date >= valid_from})
    if not dates:
        return []
    from datetime import datetime, timedelta
    start = datetime.strptime(valid_from, '%Y-%m-%d')
    end = datetime.strptime(dates[-1], '%Y-%m-%d')
    out = []
    while start <= end:
        stop = min(start + timedelta(days=fold_days - 1), end)
        a, b = start.strftime('%Y-%m-%d'), stop.strftime('%Y-%m-%d')
        part = [s for s in samples if a <= s.date <= b]
        if part:
            out.append((a, b, part))
        start = stop + timedelta(days=1)
    return out


def _best_weight(history):
    if not history:
        return 0.0
    market = np.concatenate([x['market'] for x in history])
    model = np.concatenate([x['model'] for x in history])
    y = np.concatenate([x['y'] for x in history])
    best, best_loss = 0.0, float('inf')
    for w in WEIGHT_GRID:
        loss = proper_scores(blend(market, model, w), y)['logloss']
        if loss < best_loss:
            best, best_loss = w, loss
    return best


def walk_forward(samples, market, valid_from='2025-01-01', fold_days=90,
                 min_train=1000, config=ModelConfig(), initial_history=None):
    part = tuple(s for s in samples if s.market == market)
    rows, folds, history = [], [], list(initial_history or [])
    for start, end, test in _date_folds(part, valid_from, fold_days):
        train = [s for s in part if s.date < start]
        if len(train) < min_train:
            continue
        weight = _best_weight(history)
        temp = fit_temperature(
            np.concatenate([blend(x['market'], x['model'], weight) for x in history])
            if history else market_probs(train[-min(500, len(train)):]),
            np.concatenate([x['y'] for x in history])
            if history else targets(train[-min(500, len(train)):]),
        )
        model = fit_model(train, config)
        mp, xp = market_probs(test), predict_model(model, test)
        bp = blend(mp, xp, weight)
        cp = apply_temperature(bp, temp)
        yy = targets(test)
        for i, s in enumerate(test):
            rows.append({
                'match_id': s.match_id, 'date': s.date, 'league': s.league,
                'market_name': market, 'home': s.home, 'away': s.away,
                'target': int(yy[i]),
                'odds': list(s.odds), 'goal_line': s.goal_line,
                'data_quality': round(sum(v is not None for v in s.features[7:])
                                      / max(1, len(s.features) - 7), 6),
                'market': mp[i].tolist(), 'model': xp[i].tolist(),
                'blend': bp[i].tolist(), 'calibrated': cp[i].tolist(),
            })
        folds.append(FoldResult(market, start, end, len(test), len(train), weight, temp))
        history.append({'market': mp, 'model': xp, 'y': yy})
    return BacktestResult(market, tuple(rows), tuple(folds), config, valid_from, min_train)


def _odds_band(odds):
    return '<=1.50' if odds <= 1.5 else ('1.50-2.00' if odds <= 2.0 else
           ('2.00-3.00' if odds <= 3.0 else ('3.00-5.00' if odds <= 5.0 else '>5.00')))


def _selection_comparison(result, name, policy):
    market = evaluate_rows(result.rows, 'market', policy)
    candidate = evaluate_rows(result.rows, 'calibrated', policy)
    mroi = np.asarray([0.0 if x['roi'] is None else x['roi'] for x in market])
    croi = np.asarray([0.0 if x['roi'] is None else x['roi'] for x in candidate])
    delta = croi - mroi
    rng = np.random.default_rng(42)
    idx = rng.integers(0, len(delta), size=(1000, len(delta)))
    boot = delta[idx].mean(axis=1)
    market_summary = summarize_outcomes(market)
    candidate_summary = summarize_outcomes(candidate)
    return {
        'name': name, 'policy': policy.__dict__, 'probability_source': 'calibrated',
        'market': market_summary, 'candidate': candidate_summary,
        'sample_sufficient': min(market_summary['bets'], candidate_summary['bets']) >= 200,
        'candidate_positive_roi': (candidate_summary['roi'] is not None
                                   and candidate_summary['roi'] > 0),
        'droi_per_match': round(float(delta.mean()), 6),
        'droi_ci': [round(float(v), 6) for v in np.quantile(boot, [0.025, 0.975])],
        'note': '探索性策略网格, 每场至多一注; 未下注记 0, 不构成独立前向验证或生产切换',
    }


def summarize(result, min_oos=200, selection_policies=SELECTION_POLICIES):
    if not result.rows:
        return {'market': result.market, 'n': 0, 'verdict': '无时间外样本'}
    y = np.asarray([r['target'] for r in result.rows])
    methods = {name: np.asarray([r[name] for r in result.rows])
               for name in ('market', 'model', 'blend', 'calibrated')}
    scores = {name: proper_scores(p, y) for name, p in methods.items()}
    fold_scores = []
    for fold in result.folds:
        idx = [i for i, r in enumerate(result.rows) if fold.start <= r['date'] <= fold.end]
        fy = y[idx]
        fold_scores.append({
            'start': fold.start, 'end': fold.end, 'n': len(idx),
            'train_n': fold.train_n, 'weight': fold.weight,
            'temperature': round(fold.temperature, 6),
            'market_logloss': proper_scores(methods['market'][idx], fy)['logloss'],
            'model_logloss': proper_scores(methods['model'][idx], fy)['logloss'],
            'blend_logloss': proper_scores(methods['blend'][idx], fy)['logloss'],
            'calibrated_logloss': proper_scores(methods['calibrated'][idx], fy)['logloss'],
            'market_rps': proper_scores(methods['market'][idx], fy)['rps'],
            'calibrated_rps': proper_scores(methods['calibrated'][idx], fy)['rps'],
        })
    leagues = sorted({r['league'] for r in result.rows})
    by_league = []
    for league in leagues:
        idx = [i for i, r in enumerate(result.rows) if r['league'] == league]
        if len(idx) < 50:
            continue
        by_league.append({
            'league': league, 'n': len(idx),
            'market_logloss': proper_scores(methods['market'][idx], y[idx])['logloss'],
            'calibrated_logloss': proper_scores(methods['calibrated'][idx], y[idx])['logloss'],
            'market_rps': proper_scores(methods['market'][idx], y[idx])['rps'],
            'calibrated_rps': proper_scores(methods['calibrated'][idx], y[idx])['rps'],
        })
    by_league.sort(key=lambda x: (-x['n'], x['league']))
    bands = ('<=1.50', '1.50-2.00', '2.00-3.00', '3.00-5.00', '>5.00')
    odds_calibration = []
    market_pred = methods['market'].argmax(axis=1)
    calibrated_pred = methods['calibrated'].argmax(axis=1)
    market_conf = methods['market'][np.arange(len(y)), market_pred]
    calibrated_conf = methods['calibrated'][np.arange(len(y)), calibrated_pred]
    selected_odds = np.asarray([r['odds'][int(p)] for r, p in zip(result.rows, market_pred)])
    for band in bands:
        idx = [i for i, odds in enumerate(selected_odds) if _odds_band(odds) == band]
        if not idx:
            continue
        odds_calibration.append({
            'odds_band': band, 'n': len(idx),
            'mean_selected_odds': round(float(selected_odds[idx].mean()), 4),
            'market_hit': round(float((market_pred[idx] == y[idx]).mean()), 4),
            'calibrated_hit': round(float((calibrated_pred[idx] == y[idx]).mean()), 4),
            'market_mean_conf': round(float(market_conf[idx].mean()), 4),
            'calibrated_mean_conf': round(float(calibrated_conf[idx].mean()), 4),
        })
    dates = [r['date'] for r in result.rows]
    delta = paired_delta(methods['market'], methods['calibrated'], y, clusters=dates)
    consistency = _period_consistency(
        methods['market'], methods['calibrated'], y, dates, result.folds,
        min_period_n=max(20, min_oos // 10),
    )
    gate = _historical_gate(delta, consistency, len(y), min_oos)
    passed = gate['passed']
    verdict = ('历史门控通过; 仍需独立前向验证, 当前不切生产' if passed else
               f"维持市场基线 (OOS n={len(y)}, 门控 n={min_oos}; {gate['reason']})")
    return {
        'market': result.market, 'n': len(y), 'valid_from': result.valid_from,
        'verdict': verdict, 'historical_gate_passed': passed,
        'historical_gate': gate, 'period_consistency': consistency,
        'folds': fold_scores, 'scores': scores, 'by_league': by_league,
        'odds_calibration': odds_calibration,
        'calibration_bins': calibration_bins(methods['calibrated'], y),
        'blend_vs_market': paired_delta(methods['market'], methods['blend'], y, clusters=dates),
        'calibrated_vs_market': delta,
        'selection_comparisons': [
            _selection_comparison(result, name, policy)
            for name, policy in selection_policies
        ],
    }
