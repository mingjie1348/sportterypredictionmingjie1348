"""轻量高斯过程贝叶斯寻优 (纯函数, 无 IO, 无第三方依赖)。"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence


@dataclass(frozen=True)
class SearchDimension:
    name: str
    lower: float
    upper: float
    kind: str = 'float'

    def __post_init__(self):
        if not self.name or any(c.isspace() for c in self.name):
            raise ValueError('参数名必须是非空且不含空白的标识符')
        if self.kind not in {'float', 'int', 'log'}:
            raise ValueError('kind 必须是 float/int/log')
        if not math.isfinite(self.lower) or not math.isfinite(self.upper) or self.lower >= self.upper:
            raise ValueError('参数边界必须有限且 lower < upper')
        if self.kind == 'log' and self.lower <= 0:
            raise ValueError('log 参数下界必须为正')
        if self.kind == 'int' and (not float(self.lower).is_integer() or not float(self.upper).is_integer()):
            raise ValueError('int 参数边界必须为整数')

    def decode(self, unit: float) -> float:
        x = max(0.0, min(1.0, float(unit)))
        if self.kind == 'log':
            value = math.exp(math.log(self.lower) + x * (math.log(self.upper) - math.log(self.lower)))
        else:
            value = self.lower + x * (self.upper - self.lower)
        value = max(self.lower, min(self.upper, value))
        return int(round(value)) if self.kind == 'int' else value

    def encode(self, value: float) -> float:
        value = float(value)
        if not math.isfinite(value) or not self.lower <= value <= self.upper:
            raise ValueError(f'{self.name} 越界: {value}')
        if self.kind == 'log':
            x = (math.log(value) - math.log(self.lower)) / (math.log(self.upper) - math.log(self.lower))
        else:
            x = (value - self.lower) / (self.upper - self.lower)
        return max(0.0, min(1.0, x))


@dataclass(frozen=True)
class Trial:
    index: int
    params: dict
    value: float
    details: dict = field(default_factory=dict)
    acquisition: Optional[float] = None
    predicted_mean: Optional[float] = None
    predicted_std: Optional[float] = None


@dataclass(frozen=True)
class OptimizationResult:
    trials: tuple[Trial, ...]
    best: Trial
    kernel: dict


def _cholesky(matrix):
    n = len(matrix)
    lower = [[0.0] * n for _ in range(n)]
    for i in range(n):
        li = lower[i]
        mi = matrix[i]
        for j in range(i + 1):
            lj = lower[j]
            acc = 0.0
            for k in range(j):
                acc += li[k] * lj[k]
            value = mi[j] - acc
            if i == j:
                if value <= 1e-12:
                    raise ValueError('核矩阵不正定')
                li[j] = math.sqrt(value)
            else:
                li[j] = value / lj[j]
    return lower


def _invert_lower(lower):
    """下三角 Cholesky 因子的逆 C = L^-1, 预计算一次供预测阶段 O(n^2) 求解。"""
    n = len(lower)
    inv = [[0.0] * n for _ in range(n)]
    for i in range(n):
        li = lower[i]
        invi = inv[i]
        invi[i] = 1.0 / li[i]
        for j in range(i):
            acc = 0.0
            for k in range(j, i):
                acc += li[k] * inv[k][j]
            invi[j] = -acc / li[i]
    return inv


def _solve_lower(lower, rhs):
    out = []
    for i, value in enumerate(rhs):
        out.append((value - sum(lower[i][j] * out[j] for j in range(i))) / lower[i][i])
    return out


def _solve_upper_from_lower(lower, rhs):
    n = len(rhs)
    out = [0.0] * n
    for i in range(n - 1, -1, -1):
        out[i] = (rhs[i] - sum(lower[j][i] * out[j] for j in range(i + 1, n))) / lower[i][i]
    return out


def _matern52(a, b, length_scale):
    scaled = sum(((x - y) / length_scale) ** 2 for x, y in zip(a, b))
    radius = math.sqrt(5.0 * scaled)
    return math.exp(-radius) * (1.0 + radius + 5.0 * scaled / 3.0)


def _fit_gp(points, values, length_scales=None, noises=None):
    n = len(points)
    mean = sum(values) / n
    variance = sum((v - mean) ** 2 for v in values) / n
    std = math.sqrt(variance)
    if std <= 1e-12:
        return {'mean': mean, 'std': 0.0, 'alpha': [0.0] * n,
                'lower': [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)],
                'length_scale': 1.0, 'noise': 1e-6, 'constant': True}
    normalized = [(v - mean) / std for v in values]
    if length_scales is None or noises is None:
        from engine.bayesian_config import load_bayesian_params
        gp_cfg = load_bayesian_params()['gp']
        if length_scales is None:
            length_scales = tuple(gp_cfg.get('length_scales') or (0.06, 0.10, 0.16, 0.25, 0.40, 0.65, 1.0, 1.6))
        if noises is None:
            noises = tuple(gp_cfg.get('noises') or (1e-6, 1e-4, 1e-3, 0.01, 0.03, 0.10))
    best = None
    # 核基矩阵只依赖 length_scale, 与 noise 无关: 每个 length_scale 只算一次,
    # 再对 noises 逐一对角加噪 (与逐组合重算完全等价, 省去 5/6 的核构造)
    for length_scale in length_scales:
        base = [[_matern52(a, b, length_scale) for b in points] for a in points]
        for noise in noises:
            kernel = [[base[i][j] + (noise if i == j else 0.0)
                       for j in range(n)] for i in range(n)]
            try:
                lower = _cholesky(kernel)
            except ValueError:
                continue
            alpha = _solve_upper_from_lower(lower, _solve_lower(lower, normalized))
            score = (-0.5 * sum(y * a for y, a in zip(normalized, alpha))
                     - sum(math.log(lower[i][i]) for i in range(n)))
            if best is None or score > best[0]:
                best = (score, length_scale, noise, lower, alpha)
    if best is None:
        raise ValueError('无法拟合高斯过程核')
    _, length_scale, noise, lower, alpha = best
    return {'mean': mean, 'std': std, 'alpha': alpha, 'lower': lower,
            'inv_lower': _invert_lower(lower),
            'length_scale': length_scale, 'noise': noise, 'constant': False}


def _predict_gp(model, points, point):
    if model['constant']:
        return model['mean'], 0.0
    length_scale = model['length_scale']
    inv_ls2 = 1.0 / (length_scale * length_scale)
    _dist = math.dist
    _sqrt = math.sqrt
    _exp = math.exp
    covariance = []
    # 内联 Matérn-5/2: 平方距离用 C 实现的 math.dist 一次算出 (逐维 Python
    # 循环是原热点), 再做核变换
    for observed in points:
        delta = _dist(point, observed)
        scaled = delta * delta * inv_ls2
        radius = _sqrt(5.0 * scaled)
        covariance.append(_exp(-radius) * (1.0 + radius + 5.0 * scaled / 3.0))
    mean = model['mean'] + model['std'] * math.sumprod(covariance, model['alpha'])
    inv_lower = model.get('inv_lower')
    if inv_lower is not None:
        solved_sq = 0.0
        for row in inv_lower:
            w = math.sumprod(row, covariance)
            solved_sq += w * w
    else:
        solved = _solve_lower(model['lower'], covariance)
        solved_sq = sum(v * v for v in solved)
    variance = max(1e-12, 1.0 - solved_sq)
    return mean, model['std'] * math.sqrt(variance)


def _expected_improvement(best, mean, std, xi):
    improvement = best - mean - xi
    if std <= 1e-12:
        return max(0.0, improvement)
    z = improvement / std
    cdf = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
    pdf = math.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)
    return improvement * cdf + std * pdf


class BayesianOptimizer:
    """以 Matérn-5/2 高斯过程 + 期望改进最小化确定性目标。"""

    def __init__(self, dimensions: Sequence[SearchDimension], *, seed=42, n_initial=5,
                 n_candidates=None, initial_points: Optional[Sequence[dict]] = None, xi=None):
        self.dimensions = tuple(dimensions)
        if not self.dimensions or len({d.name for d in self.dimensions}) != len(self.dimensions):
            raise ValueError('搜索维度必须非空且参数名唯一')
        if n_candidates is None or xi is None:
            from engine.bayesian_config import load_bayesian_params
            gp_cfg = load_bayesian_params()['gp']
            if n_candidates is None:
                n_candidates = gp_cfg['n_candidates']
            if xi is None:
                xi = gp_cfg['xi']
        if n_initial < 1 or n_candidates < 1 or xi < 0:
            raise ValueError('n_initial/n_candidates 必须为正, xi 必须非负')
        self.seed = int(seed)
        self.n_initial = int(n_initial)
        self.n_candidates = int(n_candidates)
        self.xi = float(xi)
        self.initial_points = tuple(dict(p) for p in (initial_points or ()))

    def _decode(self, units):
        return {d.name: d.decode(x) for d, x in zip(self.dimensions, units)}

    def _encode(self, params):
        if set(params) != {d.name for d in self.dimensions}:
            raise ValueError('目标参数键必须与搜索维度完全一致')
        return [d.encode(params[d.name]) for d in self.dimensions]

    def _key(self, params):
        return tuple(params[d.name] for d in self.dimensions)

    def _latin_hypercube(self, rng):
        columns = []
        for _ in self.dimensions:
            order = list(range(self.n_candidates))
            rng.shuffle(order)
            columns.append([(rank + rng.random()) / self.n_candidates for rank in order])
        return [[columns[j][i] for j in range(len(self.dimensions))]
                for i in range(self.n_candidates)]

    def _candidate_units(self, observed):
        rng = random.Random(self.seed + len(observed) * 7919)
        candidates = self._latin_hypercube(rng)
        ranked = sorted(observed, key=lambda item: item[1])[:3]
        for point, _value, _details in ranked:
            for scale in (0.025, 0.075, 0.18):
                for _ in range(max(1, self.n_candidates // 9)):
                    candidates.append([max(0.0, min(1.0, x + rng.gauss(0.0, scale))) for x in point])
        return candidates

    def _suggest(self, trials):
        points = [self._encode(t.params) for t in trials]
        values = [t.value for t in trials]
        model = _fit_gp(points, values)
        seen = {self._key(t.params) for t in trials}
        trial_keys = set(seen)
        best_value = min(values)
        best = None
        # 候选只生成一次: 原实现在 acquisition<=1e-15 分支会用同一 seed
        # 重新生成完全相同的候选列表 (B-P2-1 修复重复生成)
        candidate_units = self._candidate_units(
            list(zip(points, values, [t.details for t in trials])))
        for units in candidate_units:
            params = self._decode(units)
            key = self._key(params)
            if key in seen:
                continue
            seen.add(key)
            rounded = self._encode(params)
            mean, std = _predict_gp(model, points, rounded)
            acquisition = _expected_improvement(best_value, mean, std, self.xi)
            distance = min(math.dist(rounded, p) for p in points)
            rank = (acquisition, distance)
            if best is None or rank > best[0]:
                best = (rank, params, acquisition, mean, std)
        if best is None:
            raise ValueError('搜索空间已耗尽')
        _, params, acquisition, mean, std = best
        if acquisition <= 1e-15:
            candidates = []
            for units in candidate_units:
                candidate = self._decode(units)
                if self._key(candidate) in trial_keys:
                    continue
                encoded = self._encode(candidate)
                distance = min(math.dist(encoded, p) for p in points)
                candidates.append((distance, candidate))
            if candidates:
                params = max(candidates, key=lambda item: item[0])[1]
                mean, std = _predict_gp(model, points, self._encode(params))
                acquisition = _expected_improvement(best_value, mean, std, self.xi)
        return params, acquisition, mean, std, model

    def optimize(self, objective: Callable[[dict], object], n_trials: int):
        if n_trials < 1:
            raise ValueError('n_trials 必须为正')
        if len(self.initial_points) > self.n_initial:
            raise ValueError('initial_points 不能超过 n_initial')
        trials = []
        seen = set()
        model = None
        for index in range(n_trials):
            acquisition = mean = std = None
            if index < len(self.initial_points):
                supplied = self.initial_points[index]
                if set(supplied) != {d.name for d in self.dimensions}:
                    raise ValueError('initial_points 参数键必须与搜索维度完全一致')
                self._encode(supplied)
                params = {dimension.name: (int(round(supplied[dimension.name]))
                                           if dimension.kind == 'int' else supplied[dimension.name])
                          for dimension in self.dimensions}
            elif index < self.n_initial:
                rng = random.Random(self.seed + index * 104729)
                units = self._latin_hypercube(rng)[index % self.n_candidates]
                params = self._decode(units)
                attempts = 0
                while self._key(params) in seen and attempts < self.n_candidates:
                    units = self._latin_hypercube(rng)[attempts % self.n_candidates]
                    params = self._decode(units)
                    attempts += 1
            else:
                params, acquisition, mean, std, model = self._suggest(trials)
            key = self._key(params)
            if key in seen:
                raise ValueError('目标产生重复参数点')
            seen.add(key)
            outcome = objective(dict(params))
            if isinstance(outcome, tuple):
                if len(outcome) != 2 or not isinstance(outcome[1], dict):
                    raise ValueError('目标返回值必须为数值或 (数值, dict)')
                value, details = outcome
            else:
                value, details = outcome, {}
            value = float(value)
            if not math.isfinite(value):
                raise ValueError('目标值必须有限')
            trials.append(Trial(index, params, value, dict(details), acquisition, mean, std))
        best = min(trials, key=lambda trial: (trial.value, trial.index))
        if model is None:
            points = [self._encode(t.params) for t in trials]
            model = _fit_gp(points, [t.value for t in trials])
        kernel = {key: model[key] for key in ('length_scale', 'noise', 'constant')}
        return OptimizationResult(tuple(trials), best, kernel)
