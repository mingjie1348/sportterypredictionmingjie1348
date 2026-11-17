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
from .calibration import post_fusion_hhad_draw_calibration
from .advanced_calibration import apply_advanced_calibration
from .intent import analyze_bookmaker_intent
from .odds_change import apply_odds_change_analysis_calibration
from .fusion import compute_fuse_weights, infer_goal_line_from_had, match_difficulty_score
from .cross_market import compute_cross_market_value, HYBRID_PROB_TOLERANCE, DOUBLE_QUALIFY_PROB
from .odds_calibration import (calibrate_shin_probs, calibrate_global_odds_bias,
                                calibrate_odds_change_signal)
from .quality import assess_data_quality
from .lambda_model import (load_team_context, compute_lambdas,
                           opponent_adjusted_lambdas)
from .lambda_adjust import apply_scenario_corrections, apply_ttg_bias_adjustment
from .confidence import (compute_confidence, calibrate_hit_rate,
                         calibrate_hhad_hit_rate, hit_rate_to_score)
from .fusion_pipeline import run_fusion_pipeline
from .hhad_pipeline import run_hhad_pipeline
from .score_calibration import apply_zero_zero_calibration
from .odds_pipeline import run_odds_pipeline
from .data_extract import extract_market_data
from .score_predictions import build_score_predictions
from .confidence_calc import run_confidence_calc
from .lambda_pipeline import run_lambda_pipeline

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
    "post_fusion_hhad_draw_calibration",
    "apply_advanced_calibration",
    # intent
    "analyze_bookmaker_intent",
    "apply_odds_change_analysis_calibration",
    # fusion
    "compute_fuse_weights", "infer_goal_line_from_had", "match_difficulty_score",
    # cross_market / quality
    "compute_cross_market_value", "HYBRID_PROB_TOLERANCE", "DOUBLE_QUALIFY_PROB",
    "assess_data_quality",
    # lambda_model
    "load_team_context", "compute_lambdas", "opponent_adjusted_lambdas",
    # lambda_adjust
    "apply_scenario_corrections", "apply_ttg_bias_adjustment",
    # confidence
    "compute_confidence", "calibrate_hit_rate", "calibrate_hhad_hit_rate",
    "hit_rate_to_score",
    # fusion_pipeline
    "run_fusion_pipeline",
    # hhad_pipeline
    "run_hhad_pipeline",
    # score_calibration
    "apply_zero_zero_calibration",
    # odds_pipeline
    "run_odds_pipeline",
    # data_extract
    "extract_market_data",
    # score_predictions
    "build_score_predictions",
    # confidence_calc
    "run_confidence_calc",
    # lambda_pipeline
    "run_lambda_pipeline",
    # odds_calibration
    "calibrate_shin_probs", "calibrate_global_odds_bias", "calibrate_odds_change_signal",
]

