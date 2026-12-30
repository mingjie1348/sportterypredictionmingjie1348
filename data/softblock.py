"""data.softblock — 软拦截 / 空壳 / 异常页识别 (只标记, 不推断字段)

解决「真的没数据」与「被反爬拦住但返回 200」无法区分的问题。
本模块只做判定, 不产出任何赔率/比分等字段值; 判定为拦截时调用方必须
放弃该次解析 (缺失一律 None/空), 不得据此猜测。

判定顺序:
1. HTTP 状态码 (403/428/429/503/520/521/522/567 等) → 拦截/限流
2. 期望 JSON 却返回 HTML/空 → content_type_mismatch (软拦截)
3. 200 且命中 WAF/JS 挑战/验证码特征 → waf_challenge
4. 200 但正文极短 (空壳) → empty_shell
5. 其他 → ok (是否「结构变更」由调用方用 DOM 锚点判断)
"""
from __future__ import annotations

# 明确属于拦截/限流/挑战的 HTTP 状态
BLOCK_STATUS = frozenset({403, 405, 406, 412, 418, 428, 429, 503, 520, 521, 522, 567})

# 强特征 (命中即判定为软拦截)
_STRONG_MARKERS = (
    'checking...',
    'checking',
    'cf-browser-verification',
    'challenge-platform',
    'cf-challenge',
    'just a moment',
    'cf-please-wait',
    '__jsluid',
    '验证码',
    '安全验证',
    '访问过于频繁',
    '访问频繁',
    '请求过于频繁',
    'captcha',
    'you have been blocked',
    'access denied',
    'forbidden',
    'ddos',
    'waf',
)

# 弱特征 (短页面才判定, 避免正常页面脚本误报)
_WEAK_MARKERS = (
    'window.location',
    'location.href',
    'http-equiv="refresh"',
    'settimeout',
    '请开启javascript',
    'enable javascript',
    'requires javascript',
    '请稍候',
    '正在验证',
)

# 明确「页面不存在」的特征 (属于源端 404, 不是本场无数据)
_NOT_FOUND_MARKERS = (
    'path404',
    '找不到页面',
    '页面不存在',
    '404 not found',
)

EMPTY_SHELL_MAX = 200      # 正文低于该字节数视为空壳
WEAK_MARKER_MAX = 1500     # 弱特征仅在正文短于该长度时生效
# nowscore 3in1Odds.aspx 源端不再下发赔率表时返回的空壳标题 (200 但无 <table>)
NOWSCORE_EMPTY_TITLE = 'VS,指数走势'


def _match_marker(text, markers):
    low = text.lower()
    for m in markers:
        if m in low:
            return m
    return None


def classify(status, headers=None, text='', url_type='html', expect_json=False):
    """判定一次响应的性质。

    参数:
        status: HTTP 状态码 (int; None 视为未知)
        headers: 响应头 dict (可空)
        text: 响应正文
        url_type: 调用方给的 URL 类型标签 (仅用于记录; 如 '500_ouzhi_json')
        expect_json: 该端点是否期望 JSON

    返回 dict:
        {'verdict': 'ok'|'soft_block'|'empty_shell'|'http_error'|'not_found',
         'reason': str, 'marker': str|None, 'detail': str,
         'is_blocked': bool}
    """
    body = (text or '')
    stripped = body.strip()
    out = {'verdict': 'ok', 'reason': 'ok', 'marker': None, 'detail': '',
           'is_blocked': False, 'url_type': url_type, 'bytes': len(body)}

    try:
        code = int(status) if status is not None else None
    except (TypeError, ValueError):
        code = None

    # 1. HTTP 状态
    if code is not None and code != 200:
        head = stripped[:2000]
        marker = _match_marker(head, _STRONG_MARKERS)
        if code in BLOCK_STATUS:
            out.update(verdict='soft_block', is_blocked=True,
                       reason='http_status_blocked', marker=marker,
                       detail=f'HTTP {code}: {stripped[:80]!r}')
            return out
        nf = _match_marker(head, _NOT_FOUND_MARKERS)
        if code == 404 or nf:
            out.update(verdict='not_found', reason='not_found',
                       marker=nf or 'http_404', detail=f'HTTP {code}')
            return out
        out.update(verdict='http_error', reason='http_status',
                   detail=f'HTTP {code}: {stripped[:80]!r}')
        return out

    # 2. 期望 JSON
    if expect_json:
        if not stripped or stripped[0] not in '{[':
            marker = _match_marker(stripped[:2000], _STRONG_MARKERS)
            out.update(verdict='soft_block', is_blocked=True,
                       reason='content_type_mismatch', marker=marker,
                       detail=('html_instead_of_json: ' if stripped.startswith('<')
                               else 'non_json_body: ') + repr(stripped[:80]))
            return out
        # 空 JSON 对象/数组属于「正常但无数据」, 由调用方按字段缺失处理
        return out

    # 3. 200 但命中 WAF / JS 挑战 / 验证码
    marker = _match_marker(stripped[:2000], _STRONG_MARKERS)
    if marker:
        out.update(verdict='soft_block', is_blocked=True, reason='waf_challenge',
                   marker=marker, detail=repr(stripped[:80]))
        return out
    if len(stripped) < WEAK_MARKER_MAX:
        weak = _match_marker(stripped, _WEAK_MARKERS)
        if weak:
            out.update(verdict='soft_block', is_blocked=True, reason='js_challenge',
                       marker=weak, detail=repr(stripped[:80]))
            return out

    # 3b. nowscore 3in1 空壳页: HTTP 200 但只有导航壳、无任何赔率表
    #     与「表结构变更」区分, 避免误报 structure_changed 误导数据源排查
    if (url_type == 'nowscore_3in1' and NOWSCORE_EMPTY_TITLE in body
            and '<table' not in body.lower()):
        out.update(verdict='empty_shell', reason='empty_odds_shell',
                   marker=NOWSCORE_EMPTY_TITLE,
                   detail='nowscore 3in1 页面未下发赔率表 (空壳)')
        return out

    # 4. 空壳
    if len(stripped) < EMPTY_SHELL_MAX:
        out.update(verdict='empty_shell', reason='empty_shell',
                   detail=repr(stripped[:80]))
        return out

    # 5. 正常 (结构是否变更由调用方用 DOM 锚点判断)
    return out
