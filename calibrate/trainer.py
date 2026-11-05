"""calibrate.trainer — 校准与训练层接口

当前通过 re-export model_upgrades 建立接口，后续将逐步把训练逻辑
（isotonic 赔率校准、Dixon-Coles、平局窗口、置信度校准）迁入本模块。

保证: from calibrate.trainer import train_all 与原 model_upgrades.train_all 行为完全一致。
"""
from model_upgrades import (
    MIN_SAMPLES,
    DrawWindowModel,
    Isotonic,
    apply_odds_calibrator,
    bp_matrix,
    build_draw_window_samples,
    calibrated_confidence,
    dc_lambda,
    dc_ratio_fit,
    fit_confidence_calibrator,
    fit_odds_calibrator,
    h2h_beta_shrink,
    hhad_from_matrix,
    kalman_blend_goal_line,
    learn_fusion_weights,
    load_upgrades,
    matrix_wdl,
    robust_goal_line,
    train_all,
)

__all__ = [
    "MIN_SAMPLES", "train_all", "load_upgrades",
    "fit_odds_calibrator", "apply_odds_calibrator", "Isotonic",
    "dc_ratio_fit", "dc_lambda", "bp_matrix", "matrix_wdl",
    "DrawWindowModel", "build_draw_window_samples",
    "fit_confidence_calibrator", "calibrated_confidence",
    "h2h_beta_shrink", "learn_fusion_weights", "hhad_from_matrix",
    "robust_goal_line", "kalman_blend_goal_line",
]
