"""V2 影子模型贝叶斯超参数寻优与三段式时间外评估 (不接生产)。"""
from __future__ import annotations

from datetime import datetime

from calibrate.bayesian import BayesianOptimizer, SearchDimension
from domain.rules import MIN_IMPROVEMENT_LOGLOSS_GAIN, MIN_IMPROVEMENT_RPS_GAIN
from prediction_v2.model import (
    ModelConfig,
    history_from_rows,
    paired_delta,
    summarize,
    walk_forward,
)
from verification.metrics import multiclass_metrics

V2_SEARCH_SPACE = (
    SearchDimension('n_estimators', 40, 400, 'int'),
    SearchDimension('max_depth', 2, 6, 'int'),
    SearchDimension('learning_rate', 0.01, 0.12, 'log'),
    SearchDimension('min_child_weight', 1.0, 50.0, 'log'),
    SearchDimension('subsample', 0.55, 1.0),
    SearchDimension('colsample_bytree', 0.55, 1.0),
    SearchDimension('reg_lambda', 0.1, 50.0, 'log'),
)
MIN_HOLDOUT_LOGOSS_GAIN = MIN_IMPROVEMENT_LOGLOSS_GAIN
MIN_HOLDOUT_RPS_GAIN = MIN_IMPROVEMENT_RPS_GAIN


def _valid_date(value, name):
    try:
        return datetime.strptime(value, '%Y-%m-%d').strftime('%Y-%m-%d')
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{name} 必须是 YYYY-MM-DD') from exc


def _config_params(config):
    return {dimension.name: getattr(config, dimension.name) for dimension in V2_SEARCH_SPACE}


def evaluate_config(samples, market, config, *, valid_from, fold_days, min_train):
    result = walk_forward(samples, market, valid_from=valid_from, fold_days=fold_days,
                          min_train=min_train, config=config)
    items = [(row['calibrated'], row['target']) for row in result.rows]
    metrics = multiclass_metrics(items)
    if metrics['n'] == 0:
        raise ValueError(f'{market} 从 {valid_from} 起没有可用时间外样本')
    metrics['folds'] = len(result.folds)
    metrics['date_range'] = [result.rows[0]['date'], result.rows[-1]['date']]
    return metrics


def holdout_gate(delta, n, min_oos, *, consistency,
                 min_logloss_gain=MIN_HOLDOUT_LOGOSS_GAIN,
                 min_rps_gain=MIN_HOLDOUT_RPS_GAIN):
    if n < min_oos:
        return False, f'留出样本不足 n={n}<{min_oos}'
    ll_ci = delta.get('dlogloss_ci') or [None, None]
    rps_ci = delta.get('drps_ci') or [None, None]
    if None in ll_ci or None in rps_ci:
        return False, '留出差异无法估计置信区间或零方差'
    if ll_ci[0] == ll_ci[1] or rps_ci[0] == rps_ci[1]:
        return False, '留出 bootstrap 零方差, 不据此判定增益'
    if ll_ci[1] >= 0 or rps_ci[1] >= 0:
        return False, '留出 LogLoss/RPS 差异置信区间跨 0 或未优于基线'
    if not consistency.get('passed'):
        return False, '分折/分年一致性门控未通过'
    if -delta['dlogloss'] < min_logloss_gain or -delta['drps'] < min_rps_gain:
        return False, '留出效应低于最小改善门槛'
    return True, '留出门控通过; 仅保留影子候选'


def _aligned_rows(base_rows, candidate_rows):
    keys = lambda rows: [(r['match_id'], r['date'], r['target']) for r in rows]
    if keys(base_rows) != keys(candidate_rows):
        raise ValueError('基线与候选留出评估的场次/日期/目标不一致')
    return base_rows, candidate_rows


def _period_rows(base_rows, candidate_rows, start, end):
    idx = [i for i, row in enumerate(base_rows) if start <= row['date'] <= end]
    base = multiclass_metrics([(base_rows[i]['calibrated'], base_rows[i]['target']) for i in idx])
    candidate = multiclass_metrics([
        (candidate_rows[i]['calibrated'], candidate_rows[i]['target']) for i in idx
    ])
    if base['n'] == 0:
        return None
    dlogloss = candidate['nll'] - base['nll']
    drps = candidate['rps'] - base['rps']
    return {
        'n': base['n'],
        'dlogloss': round(dlogloss, 6),
        'drps': round(drps, 6),
        'positive': dlogloss < 0 and drps < 0,
    }


def period_consistency(base_rows, candidate_rows, folds, *, min_period_n):
    """留出期分折/分年方向一致性; 每个纳入门控的区间都须两项损失均下降。"""
    fold_segments = []
    for fold in folds:
        item = _period_rows(base_rows, candidate_rows, fold.start, fold.end)
        if item is not None:
            fold_segments.append(dict(
                label=f'{fold.start}..{fold.end}', start=fold.start, end=fold.end, **item))
    years = sorted({row['date'][:4] for row in base_rows})
    year_segments = []
    for year in years:
        item = _period_rows(base_rows, candidate_rows, f'{year}-01-01', f'{year}-12-31')
        if item is not None:
            year_segments.append(dict(label=year, start=f'{year}-01-01',
                                      end=f'{year}-12-31', **item))

    def summarize_period(items, min_periods):
        eligible = [item for item in items if item['n'] >= min_period_n]
        return {
            'min_n': min_period_n,
            'min_periods': min_periods,
            'evaluated': len(eligible),
            'positive': sum(item['positive'] for item in eligible),
            'passed': len(eligible) >= min_periods and all(item['positive'] for item in eligible),
            'segments': items,
        }

    fold_stats = summarize_period(fold_segments, 2)
    year_stats = summarize_period(year_segments, 1)
    return {
        'passed': fold_stats['passed'] and year_stats['passed'],
        'folds': fold_stats,
        'years': year_stats,
    }


def _evaluate_period(samples, market, *, valid_from, baseline_config, candidate_config,
                     fold_days, min_train, min_oos, bootstrap_reps, seed,
                     baseline_history=None, candidate_history=None):
    baseline_result = walk_forward(
        samples, market, valid_from=valid_from, fold_days=fold_days,
        min_train=min_train, config=baseline_config, initial_history=baseline_history,
    )
    if candidate_config == baseline_config:
        candidate_result = baseline_result
    else:
        candidate_result = walk_forward(
            samples, market, valid_from=valid_from, fold_days=fold_days,
            min_train=min_train, config=candidate_config, initial_history=candidate_history,
        )
    base_rows, candidate_rows = _aligned_rows(baseline_result.rows, candidate_result.rows)
    if not base_rows:
        raise ValueError(f'{market} 从 {valid_from} 起没有可用评估样本')
    y = [row['target'] for row in base_rows]
    delta = paired_delta(
        [row['calibrated'] for row in base_rows],
        [row['calibrated'] for row in candidate_rows],
        y, n_boot=bootstrap_reps, seed=seed,
        clusters=[row['date'] for row in base_rows],
    )
    consistency = period_consistency(
        base_rows, candidate_rows, baseline_result.folds,
        min_period_n=max(20, min_oos // 10),
    )
    passed, reason = holdout_gate(delta, len(base_rows), min_oos, consistency=consistency)
    return {
        'baseline_result': baseline_result,
        'candidate_result': candidate_result,
        'baseline': summarize(baseline_result, min_oos=min_oos),
        'candidate': summarize(candidate_result, min_oos=min_oos),
        'candidate_vs_v2_baseline': delta,
        'period_consistency': consistency,
        'historical_gate_passed': passed,
        'promotion_allowed': False,
        'reason': reason,
    }


def _period_report(evaluation):
    return {
        'baseline': evaluation['baseline'],
        'candidate': evaluation['candidate'],
        'candidate_vs_v2_baseline': evaluation['candidate_vs_v2_baseline'],
        'period_consistency': evaluation['period_consistency'],
        'minimum_effects': {
            'logloss_gain': MIN_HOLDOUT_LOGOSS_GAIN,
            'rps_gain': MIN_HOLDOUT_RPS_GAIN,
        },
        'historical_gate_passed': evaluation['historical_gate_passed'],
        'promotion_allowed': False,
        'reason': evaluation['reason'],
    }


def tune_market(samples, market, *, tune_from, confirm_from, final_test_from,
                n_trials=24, n_initial=6, seed=42, n_candidates=1024, fold_days=90,
                min_train=1000, min_oos=200, bootstrap_reps=1000):
    tune_from = _valid_date(tune_from, 'tune_from')
    confirm_from = _valid_date(confirm_from, 'confirm_from')
    final_test_from = _valid_date(final_test_from, 'final_test_from')
    if not tune_from < confirm_from < final_test_from:
        raise ValueError('必须满足 tune_from < confirm_from < final_test_from')
    if n_trials < 1 or n_initial < 1 or n_initial > n_trials:
        raise ValueError('n_trials/n_initial 必须为正且 n_initial <= n_trials')
    if fold_days < 1 or min_train < 1 or min_oos < 1 or bootstrap_reps < 2:
        raise ValueError('折天数/训练样本/留出样本/重采样次数必须为正')
    samples = tuple(samples)
    development = tuple(s for s in samples if s.date < confirm_from)
    pre_final = tuple(s for s in samples if s.date < final_test_from)
    confirmation = tuple(s for s in pre_final if s.date >= confirm_from)
    final_test = tuple(s for s in samples if s.date >= final_test_from)
    for label, part in (('调参开发集', development), ('确认集', confirmation),
                        ('最终测试集', final_test)):
        if not any(s.market == market for s in part):
            raise ValueError(f'{market} {label}为空')

    baseline_config = ModelConfig(random_state=seed)

    def objective(params):
        config = ModelConfig(random_state=seed, **params)
        metrics = evaluate_config(development, market, config, valid_from=tune_from,
                                  fold_days=fold_days, min_train=min_train)
        return metrics['nll'], metrics

    optimizer = BayesianOptimizer(
        V2_SEARCH_SPACE, seed=seed, n_initial=n_initial, n_candidates=n_candidates,
        initial_points=[_config_params(baseline_config)],
    )
    optimization = optimizer.optimize(objective, n_trials)
    candidate_config = ModelConfig(random_state=seed, **optimization.best.params)
    confirmation_eval = _evaluate_period(
        pre_final, market, valid_from=confirm_from,
        baseline_config=baseline_config, candidate_config=candidate_config,
        fold_days=fold_days, min_train=min_train, min_oos=min_oos,
        bootstrap_reps=bootstrap_reps, seed=seed,
    )
    confirmation_report = _period_report(confirmation_eval)
    if confirmation_eval['historical_gate_passed']:
        final_eval = _evaluate_period(
            samples, market, valid_from=final_test_from,
            baseline_config=baseline_config, candidate_config=candidate_config,
            fold_days=fold_days, min_train=min_train, min_oos=min_oos,
            bootstrap_reps=bootstrap_reps, seed=seed,
            baseline_history=history_from_rows(confirmation_eval['baseline_result'].rows),
            candidate_history=history_from_rows(confirmation_eval['candidate_result'].rows),
        )
        final_report = dict(_period_report(final_eval), evaluated=True, evaluation_count=1)
        final_passed = final_eval['historical_gate_passed']
        evidence_status = ('final_test_passed_shadow_only' if final_passed
                           else 'final_test_failed_shadow_only')
    else:
        final_report = {
            'evaluated': False,
            'evaluation_count': 0,
            'historical_gate_passed': False,
            'promotion_allowed': False,
            'reason': '确认门控未通过, 最终测试保持未触碰',
        }
        final_passed = False
        evidence_status = 'confirmation_failed_final_test_untouched'

    return {
        'schema': 'prediction_v2.bayes_tuning.market.v2',
        'market': market,
        'mode': 'offline_shadow',
        'evidence_status': evidence_status,
        'production_action': 'none_shadow_only',
        'production_changed': False,
        'production_evidence_complete': False,
        'promotion_allowed': False,
        'evidence_limitations': [
            '历史 closing odds 无可靠开球时间, 未证明 pre-kickoff',
            '最终测试只评估一次, 仍需独立前向验证',
            '市场输入为历史 closing snapshot, 不等同真实时点盘口',
        ],
        'split': {
            'tune_from': tune_from,
            'confirm_from': confirm_from,
            'final_test_from': final_test_from,
            'development_end_exclusive': confirm_from,
            'confirmation_end_exclusive': final_test_from,
            'selection_scope': 'development_only',
            'n_development': sum(s.market == market for s in development),
            'n_confirmation': sum(s.market == market for s in confirmation),
            'n_final_test': sum(s.market == market for s in final_test),
            'n_confirmation_evaluated': len(confirmation_eval['baseline_result'].rows),
            'n_final_test_evaluated': (len(final_eval['baseline_result'].rows)
                                       if confirmation_eval['historical_gate_passed'] else 0),
        },
        'optimizer': {
            'algorithm': 'gaussian_process_matern52_expected_improvement',
            'metric': 'multiclass_nll',
            'seed': seed,
            'n_trials': n_trials,
            'n_initial': n_initial,
            'n_candidates': n_candidates,
            'kernel': optimization.kernel,
            'search_space': [dimension.__dict__ for dimension in V2_SEARCH_SPACE],
        },
        'baseline_config': baseline_config.__dict__,
        'candidate_config': candidate_config.__dict__,
        'best_trial': optimization.best.index,
        'best_development_nll': optimization.best.value,
        'trials': [
            {
                'trial': trial.index,
                'params': trial.params,
                'development_nll': trial.value,
                'metrics': trial.details,
                'acquisition': trial.acquisition,
                'predicted_mean': trial.predicted_mean,
                'predicted_std': trial.predicted_std,
            }
            for trial in optimization.trials
        ],
        'confirmation': confirmation_report,
        'final_test': final_report,
        'historical_gate_passed': (confirmation_eval['historical_gate_passed']
                                   and final_passed),
    }
