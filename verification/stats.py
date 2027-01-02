"""verification.stats — 验证统计与校准分析 (主题子模块门面)

纯统计/校准/显著性/贝叶斯/技能分工具, 不联网、不写库。按主题拆分为
stats_significance / stats_calibration / stats_diagnostics / stats_skills,
并在此统一再导出, 保持 `from verification.stats import *` 契约不变。
"""

from engine.bayesian_stats import (  # noqa: F401
    _beta_cdf, _beta_pdf, _beta_ppf, _betacf, bayesian_hit_rate, beta_cdf,
)
from verification.stats_common import _CAL_DIRS, _CAL_HDIRS  # noqa: F401
from verification.stats_significance import _bh_fdr, _exact_binom_sf, _min_detectable_effect, _power_at, _shin_probs, _wilson_ci, calculate_significance, mcnemar_vs_market, stratified_significance
from verification.stats_calibration import _cal_bin_stats, _cal_parse_probs, _calibration_core, _calibration_samples, _calibration_slope_intercept, _fit_platt, _hosmer_lemeshow, _iso_predict, _logit, _platt_logloss, _recalibration_check, _sigmoid, _spiegelhalter_z, calibration_analysis, evaluate_conf_calibrator, load_calibration_history
from verification.stats_diagnostics import _aggregate_stats_by_date, _bca_ci, _chi2_sf, _gamma_p_series, _gamma_q_cf, _norm_cdf, _norm_ppf, _percentile_ci, bootstrap_confidence_interval, bootstrap_metrics, confusion_matrix_analysis, confusion_matrix_stratified, cusum_drift_detection, cusum_metric_drift
from verification.stats_skills import _num, _poisson_nll, _poisson_pmf, _wilson_interval, calculate_brier_score, logistic_factor_analysis, metric_skill_analysis, primary_direction_analysis, recompute_primary_hit, xg_lambda_analysis

__all__ = [
    '_CAL_DIRS',
    '_CAL_HDIRS',
    '_wilson_ci',
    '_exact_binom_sf',
    '_power_at',
    '_min_detectable_effect',
    'calculate_significance',
    '_bh_fdr',
    'stratified_significance',
    '_shin_probs',
    'mcnemar_vs_market',
    '_betacf',
    '_beta_cdf',
    '_beta_ppf',
    'bayesian_hit_rate',
    '_logit',
    '_sigmoid',
    '_cal_parse_probs',
    '_cal_bin_stats',
    '_hosmer_lemeshow',
    '_calibration_slope_intercept',
    '_spiegelhalter_z',
    '_fit_platt',
    '_platt_logloss',
    '_recalibration_check',
    '_iso_predict',
    'evaluate_conf_calibrator',
    '_calibration_samples',
    '_calibration_core',
    'load_calibration_history',
    'calibration_analysis',
    'confusion_matrix_analysis',
    'confusion_matrix_stratified',
    '_aggregate_stats_by_date',
    'cusum_drift_detection',
    'cusum_metric_drift',
    '_norm_cdf',
    '_gamma_p_series',
    '_gamma_q_cf',
    '_chi2_sf',
    '_norm_ppf',
    '_percentile_ci',
    '_bca_ci',
    'bootstrap_confidence_interval',
    'bootstrap_metrics',
    'logistic_factor_analysis',
    'calculate_brier_score',
    'metric_skill_analysis',
    '_wilson_interval',
    '_num',
    'recompute_primary_hit',
    'primary_direction_analysis',
    '_poisson_pmf',
    '_poisson_nll',
    'xg_lambda_analysis',
]
