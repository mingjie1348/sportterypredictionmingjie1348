"""xG 来源分类与展示标签。"""
from __future__ import annotations

XG_SOURCE_LABELS = {
    'real': '真实xG',
    'shots_proxy': 'proxy占位符(射门代理，非真实Understat)',
    'proxy': 'proxy占位符(进球代理，非真实Understat)',
    None: 'xG缺失',
}
SHOT_PROXY_SOURCES = frozenset({'fd_shot', 'ns_shot'})
REAL_XG_SOURCES = frozenset({'understat', 'fbref', 'sofascore', 'fotmob'})


def is_known_xg_source(source):
    """未登记的来源保守视为代理，避免把未知数据冒充真实 xG。"""
    return source in SHOT_PROXY_SOURCES or source in REAL_XG_SOURCES


def classify_xg_source(home=None, away=None, *, force_proxy=False):
    """按主客两侧来源保守分类；未知或混合代理不得标成真实 xG。"""
    sides = [side for side in (home, away) if side]
    if not sides:
        return None
    kinds = {side.get('xg_kind') for side in sides if side.get('xg_kind')}
    sources = {side.get('source') for side in sides if side.get('source')}
    if 'proxy' in kinds:
        return 'proxy'
    if sources - (SHOT_PROXY_SOURCES | REAL_XG_SOURCES):
        return 'proxy'
    if sources & SHOT_PROXY_SOURCES:
        return 'shots_proxy'
    if 'shots_proxy' in kinds:
        return 'shots_proxy'
    if force_proxy or any(side.get('is_proxy') or side.get('has_xg') is False
                          for side in sides):
        return 'proxy'
    if kinds == {'real'}:
        return 'real'
    return 'proxy'


def xg_source_label(source):
    """返回可直接展示的来源标签；未知值按代理处理。"""
    return XG_SOURCE_LABELS.get(source, XG_SOURCE_LABELS['proxy'])
