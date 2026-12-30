"""domain.directions — 方向编码单一转换入口（P2-11）

三套并存编码统一在此互转，避免转换逻辑分散：
  - 中文方向：胜/平/负、让胜/让平/让负
  - 赛果标志 winFlag：H/D/A（外部 API 原样字段）
  - 目标索引 target：0/1/2（0=主胜或让胜，1=平或让平，2=客胜或让负）

转换失败一律返回 None（不猜测、不模糊匹配）。
"""
from __future__ import annotations

from math import isfinite

HAD_DIRS = ('胜', '平', '负')
HHAD_DIRS = ('让胜', '让平', '让负')
WIN_FLAGS = ('H', 'D', 'A')

# 验证侧方向白名单（末字对齐：受让胜/让胜→胜 等）
DIR_ALIASES = {
    '胜': '胜', '平': '平', '负': '负',
    '让胜': '胜', '让平': '平', '让负': '负',
    '受让胜': '胜', '受让平': '平', '受让负': '负',
}

# 扩展标签（含展示标签与 winFlag）→ 目标索引
_LABEL_TO_IDX = {
    **{k: HAD_DIRS.index(v) for k, v in DIR_ALIASES.items()},
    '主胜': 0, '平局': 1, '客胜': 2,
    'H': 0, 'D': 1, 'A': 2,
}


def dir_to_index(label):
    """任意受支持方向标签 → 目标索引 0/1/2；无法识别返回 None。"""
    if not isinstance(label, str):
        return None
    return _LABEL_TO_IDX.get(label.strip().replace(' ', ''))


def index_to_dir(idx, *, hhad=False):
    """目标索引 → 中文方向标签；越界或非整数返回 None。"""
    if isinstance(idx, bool) or not isinstance(idx, int) or idx not in (0, 1, 2):
        return None
    return (HHAD_DIRS if hhad else HAD_DIRS)[idx]


def win_flag_to_index(flag):
    """winFlag('H'/'D'/'A') → 目标索引；非法返回 None。"""
    if not isinstance(flag, str):
        return None
    return {'H': 0, 'D': 1, 'A': 2}.get(flag.strip().upper())


def index_to_win_flag(idx):
    """目标索引 → winFlag('H'/'D'/'A')；越界返回 None。"""
    if isinstance(idx, bool) or not isinstance(idx, int) or idx not in (0, 1, 2):
        return None
    return WIN_FLAGS[idx]


def score_to_had_index(home_score, away_score):
    """比分 → HAD 目标索引；任一侧缺失返回 None（绝不默认 0）。"""
    if home_score is None or away_score is None:
        return None
    return 0 if home_score > away_score else (2 if home_score < away_score else 1)


def score_to_hhad_index(home_score, away_score, goal_line):
    """比分 + 让球数 → HHAD 目标索引；任一必要字段缺失返回 None。"""
    if home_score is None or away_score is None or goal_line is None:
        return None
    adjusted = (home_score - away_score) + goal_line
    return 0 if adjusted > 0 else (2 if adjusted < 0 else 1)


def normalize_pct_triple(vals, *, expected=3, tol_pp=2.0):
    """统一百分制三元组校验与归一化；非法返回 None（绝不 0 占位）。

    规则：长度 == expected、每项有限且在 [0, 100]、总和在 100±tol_pp 内。
    兼容历史产物的 98%–102% 舍入偏差，保证下游计算基于概率和 1。
    """
    if vals is None:
        return None
    try:
        nums = [float(x) for x in vals]
    except (TypeError, ValueError, OverflowError):
        return None
    if len(nums) != expected or any(not isfinite(v) or v < 0 or v > 100 for v in nums):
        return None
    total = sum(nums)
    if not isfinite(total) or abs(total - 100.0) > tol_pp:
        return None
    return [v / total for v in nums]


def parse_pct_triple(p_str, *, expected=3, tol_pp=2.0):
    """严格解析 '32%/29%/38%' → 归一化概率列表；非法返回 None。"""
    if not p_str or not isinstance(p_str, str):
        return None
    parts = p_str.split('/')
    if len(parts) != expected:
        return None
    try:
        vals = [float(x.strip().rstrip('%')) for x in parts]
    except (TypeError, ValueError, OverflowError):
        return None
    return normalize_pct_triple(vals, expected=expected, tol_pp=tol_pp)
