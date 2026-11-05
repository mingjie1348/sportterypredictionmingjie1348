"""engine — 预测引擎层

集中管理七步预测的纯计算逻辑（概率融合、比分矩阵、平局窗口、SWOT 融合、置信度）。

注意: predict_match 不在顶层导出，避免与 v215_e2e 形成循环导入。
使用时: from engine.predict import predict_match
"""
from .math import (
    poisson, negbin_pmf, skellam_pmf, _iv,
    normalize, shin_method, power_method,
    pool_margin, kelly_criterion,
)
from .scenario import (
    detect_form_slump, detect_defensive_away,
    detect_cross_market_trap, detect_zero_zero_mispricing,
)
from .stats import (
    dynamic_dc_rho, bayesian_shrinkage,
    ensemble_fuse, compute_js_agreement,
    elo_probabilities,
)
from .formatting import format_stars, stars_to_score
from .odds import odds_bin, ODDS_BINS
from .matrix import compute_dc_matrix, BP_RHO, LEAGUE_R_PARAM, LEAGUE_HT_RATIO, LEAGUE_R_N
from .markets import compute_scores, compute_half_full, compute_total_goals
from .form import parse_h2h_record, exponential_decay_form
from .calibration import calibrate_probabilities, LEAGUE_DRAW_RATE, CUP_DRAW_BASE
from .calibration import post_fusion_draw_calibration
from .advanced_calibration import apply_advanced_calibration

__all__ = [
    # math
    "poisson", "negbin_pmf", "skellam_pmf", "_iv",
    "normalize", "shin_method", "power_method",
    "pool_margin", "kelly_criterion",
    # scenario
    "detect_form_slump", "detect_defensive_away",
    "detect_cross_market_trap", "detect_zero_zero_mispricing",
    # stats
    "dynamic_dc_rho", "bayesian_shrinkage",
    "ensemble_fuse", "compute_js_agreement", "elo_probabilities",
    # formatting
    "format_stars", "stars_to_score",
    # odds
    "odds_bin", "ODDS_BINS",
    # matrix
    "compute_dc_matrix", "BP_RHO", "LEAGUE_R_PARAM", "LEAGUE_HT_RATIO", "LEAGUE_R_N",
    # markets
    "compute_scores", "compute_half_full", "compute_total_goals",
    # form
    "parse_h2h_record", "exponential_decay_form",
    # calibration
    "calibrate_probabilities", "LEAGUE_DRAW_RATE", "CUP_DRAW_BASE",
    "post_fusion_draw_calibration",
    "apply_advanced_calibration",
]

