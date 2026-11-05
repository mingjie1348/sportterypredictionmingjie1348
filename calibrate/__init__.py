"""calibrate — 校准与训练层

集中管理赔率校准、Dixon-Coles 攻防强度、平局窗口、置信度校准。
"""
from .trainer import (
    MIN_SAMPLES,
    DrawWindowModel,
    Isotonic,
    apply_odds_calibrator,
    build_draw_window_samples,
    calibrated_confidence,
    dc_lambda,
    dc_ratio_fit,
    fit_confidence_calibrator,
    fit_odds_calibrator,
    hhad_from_matrix,
    load_upgrades,
    train_all,
)

__all__ = [
    "MIN_SAMPLES", "train_all", "load_upgrades",
    "fit_odds_calibrator", "apply_odds_calibrator", "Isotonic",
    "dc_ratio_fit", "dc_lambda",
    "DrawWindowModel", "build_draw_window_samples",
    "fit_confidence_calibrator", "calibrated_confidence",
    "hhad_from_matrix",
]
