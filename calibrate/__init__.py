"""calibrate — 贝叶斯参数寻优（原训练层 re-export shim 已随 P3-7 清理）。"""
from .bayesian import BayesianOptimizer, SearchDimension

__all__ = ['BayesianOptimizer', 'SearchDimension']
