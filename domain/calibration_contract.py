"""domain.calibration_contract — 契约化标定参数注册表 (单一真相源)。"""

CALIBRATION_FILES = (
    ('model_calibration.json', 'generated_at', 'gated',
     ('version', 'overall', 'probability_correction')),
    ('model_upgrades_params.json', 'trained_at', 'gated',
     ('dc_model',)),
    ('advanced_calibration.json', 'generated_at', 'static',
     ('total_matches', 'ht_ft_transition')),
    ('odds_movement_calibration.json', 'generated_at', 'static',
     ('total_matches_analyzed', 'overall', 'calibration')),
    ('odds_change_analysis_calibration.json', 'generated_at', 'static',
     ('total_had_sample', 'draw_change')),
    ('sporttery_pools_calibration.json', 'generated_at', 'static',
     ('ttg', 'hafu', 'crs')),
)

