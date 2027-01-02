"""verification.stats_common — 验证统计共享常量 (避免主题模块间循环导入)。"""

from engine.bayesian_stats import (  # noqa: F401
    _beta_cdf, _beta_pdf, _beta_ppf, _betacf, bayesian_hit_rate, beta_cdf,
)
_CAL_DIRS = ['胜', '平', '负']
_CAL_HDIRS = ['让胜', '让平', '让负']
_CAL_DIRS = ['胜', '平', '负']
_CAL_HDIRS = ['让胜', '让平', '让负']
