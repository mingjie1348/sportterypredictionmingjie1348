"""engine.bayesian_config — 贝叶斯相关参数统一配置 (B-P1-4)

配置来源优先级:
  1. 环境变量 SPORTTERY_BAYESIAN_PARAMS 指定的 JSON 文件
  2. 项目根目录 predictions/bayesian_params.json
  3. 内置默认值 (与本文件 _DEFAULTS 一致, 即配置缺失时的行为基线)

文件缺失 → 使用内置默认值; 文件仅覆盖其中部分键 → 其余键回退默认值;
文件不可解析/校验失败 → 打印告警并使用内置默认值 (零崩溃)。
所有消费者通过 load_bayesian_params() 读取, 拿到的是深拷贝, 可安全修改。
"""
from __future__ import annotations

import copy
import json
import math
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULTS = {
    'schema': 'bayesian_params.v1',
    'version': 1,
    # B-P1-1: Dirichlet CI 源相关折减 (market/power 同源赔率, poisson 经市场校准)
    'dirichlet': {
        'alpha_scale': 2.0,
        'z_score': 1.96,
        'n_eff_min': 1.0,
        'n_eff_max': 5000.0,
        'correlation_discount': 0.5,
    },
    # B-P0-5 / P1-4: 历史命中率反馈规则
    'feedback': {
        'prior_strength': 5.0,
        'min_samples': {'league': 3, 'direction': 5, 'high_conf': 3},
        'prob_below_global': 0.85,
        'warning_prob': 0.90,
        'severe_prob': 0.90,
        'high_conf_warning_level': 0.50,
        'high_conf_severe_level': 0.45,
        'high_conf_cap_level': 0.40,
        'penalty_per_trigger': 0.5,
        'max_penalty_per_match': 1.0,
        'cap_score': 3.5,
    },
    # B-P1-2: λ 收缩
    'lambda_shrink': {
        'fallback_k': 4.0,
        'fallback_default_n': 10.0,
        'ratio_k': 8.0,
        'ratio_small_sample_k': 30.0,
    },
    # B-P1-3: HHAD 让球线历史基率先验
    'hhad_prior': {
        'min_n': 60,
        # 0 = 关闭时间衰减 (walk-forward 消融: 衰减使先验 Brier 单调变差)
        'half_life_days': 0.0,
        'weight_cap': 0.15,
        'k_shrink': 150.0,
        'side_weight_discount': 0.5,
    },
    # H2H Beta 收缩先验
    'h2h': {
        'prior_wdl': [0.42, 0.27, 0.31],
        'prior_n': 6.0,
    },
    # V2 影子 GP 超参寻优 (P2-1 可调网格/候选数)
    'gp': {
        'length_scales': [0.06, 0.10, 0.16, 0.25, 0.40, 0.65, 1.0, 1.6],
        'noises': [1e-6, 1e-4, 1e-3, 0.01, 0.03, 0.10],
        'xi': 0.01,
        'n_candidates': 1024,
    },
    # 影子层级模型参数 (仅 shadow_bayes_had 使用)
    'bayes_had': {
        'prior_strength': 12.0,
        'half_life_days': 180,
        'window_days': 730,
        'rho_sample': 1500,
    },
}

_CACHE = {}


def default_params_path():
    env = os.environ.get('SPORTTERY_BAYESIAN_PARAMS')
    if env:
        return env
    return os.path.join(_ROOT, 'predictions', 'bayesian_params.json')


def _deep_merge(base, override):
    out = copy.deepcopy(base)
    if not isinstance(override, dict):
        return out
    for key, value in override.items():
        if key in out and isinstance(out[key], dict) and isinstance(value, dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _validate(params):
    """轻量校验: 数值键必须有限, 关键参数为正; 返回错误列表。"""
    errors = []

    def _num(section, key, *, positive=False, nonneg=False):
        value = params.get(section, {}).get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f'{section}.{key} 必须为数值')
            return
        if not math.isfinite(float(value)):
            errors.append(f'{section}.{key} 必须为有限数值')
        elif positive and float(value) <= 0:
            errors.append(f'{section}.{key} 必须 > 0')
        elif nonneg and float(value) < 0:
            errors.append(f'{section}.{key} 必须 >= 0')

    _num('dirichlet', 'alpha_scale', positive=True)
    _num('dirichlet', 'z_score', positive=True)
    _num('dirichlet', 'n_eff_min', positive=True)
    _num('dirichlet', 'n_eff_max', positive=True)
    _num('dirichlet', 'correlation_discount', positive=True)
    if (params['dirichlet']['correlation_discount'] > 1.0):
        errors.append('dirichlet.correlation_discount 必须在 (0, 1] 内')
    _num('feedback', 'prior_strength', positive=True)
    _num('feedback', 'prob_below_global', positive=True)
    _num('feedback', 'warning_prob', positive=True)
    _num('feedback', 'severe_prob', positive=True)
    _num('feedback', 'penalty_per_trigger', nonneg=True)
    _num('feedback', 'max_penalty_per_match', nonneg=True)
    _num('lambda_shrink', 'fallback_k', positive=True)
    _num('hhad_prior', 'min_n', positive=True)
    _num('hhad_prior', 'half_life_days', nonneg=True)
    _num('hhad_prior', 'weight_cap', positive=True)
    _num('hhad_prior', 'k_shrink', positive=True)
    _num('h2h', 'prior_n', nonneg=True)
    _num('gp', 'xi', nonneg=True)
    _num('gp', 'n_candidates', positive=True)
    min_samples = params.get('feedback', {}).get('min_samples')
    if not isinstance(min_samples, dict) or not all(
            isinstance(min_samples.get(k), (int, float)) and min_samples.get(k) >= 0
            for k in ('league', 'direction', 'high_conf')):
        errors.append('feedback.min_samples 必须包含非负的 league/direction/high_conf')
    return errors


def load_bayesian_params(path=None, *, use_cache=True):
    """读取贝叶斯参数 (内置默认值 ← JSON 覆盖); 失败回退默认值。"""
    target = path or default_params_path()
    if use_cache and target in _CACHE:
        return copy.deepcopy(_CACHE[target])
    merged = copy.deepcopy(DEFAULTS)
    if os.path.isfile(target):
        try:
            with open(target, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError('配置文件顶层必须为 JSON 对象')
            merged = _deep_merge(DEFAULTS, raw)
            errors = _validate(merged)
            if errors:
                print(f"[bayesian_config] ⚠️ 配置校验失败, 回退内置默认值: {'; '.join(errors)}")
                merged = copy.deepcopy(DEFAULTS)
        except Exception as exc:
            print(f"[bayesian_config] ⚠️ 配置读取失败({type(exc).__name__}: {exc}), 回退内置默认值")
            merged = copy.deepcopy(DEFAULTS)
    if use_cache:
        _CACHE[target] = merged
    return copy.deepcopy(merged)


def clear_cache():
    """测试/配置热更新用: 清空进程内缓存。"""
    _CACHE.clear()
