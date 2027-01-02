"""data.fetch500 — 500.com 降级备用数据源

比分数据优先从 live.500.com 的「行级 DOM」解析:
- 每场比赛是一个 <tr ... fid="...">, 场次编号/主客队/比分/半场/盘口都在本行内
- 不再用 find(key) + 固定窗口切片 (旧实现会把公司序号/邻居场次混进比分)
- 行级定位失败时才对该场次回退旧切片逻辑, 并在 fetch_diag 记 legacy_fallback

缺失一律 None/空: 比分、半场、让球盘拿不到就是 None, 不用 0/固定值兜底。
软拦截/空壳页面不解析、不推断任何字段。
"""
from __future__ import annotations

import re
import time

import requests

from domain.enums import DataSourceName
from . import fetch_diag
from .base import DataSource
from .html_dom import child_nodes, find_all, find_first, parse_html, text_of
from .softblock import classify as classify_response

HEADERS_500 = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
    'Accept-Language': 'zh-CN,zh;q=0.9',
}

SOURCE = 'fetch500'
LIVE_URL = 'https://live.500.com/'

# 500.com 亚盘/让球盘中文标签 → 数值
_HANDICAP_LABELS = {
    '平手': 0.0,
    '平手/半球': 0.25,
    '半球': 0.5,
    '半球/一球': 0.75,
    '一球': 1.0,
    '一球/球半': 1.25,
    '球半': 1.5,
    '球半/两球': 1.75,
    '两球': 2.0,
    '两球/两球半': 2.25,
    '两球半': 2.5,
    '两球半/三球': 2.75,
    '三球': 3.0,
    '三球/三球半': 3.25,
    '三球半': 3.5,
    # 简写
    '平/半': 0.25,
    '半/一': 0.75,
    '一/球半': 1.25,
    '球半/两': 1.75,
    '两/两半': 2.25,
    '两半': 2.5,
    '两半/三': 2.75,
}


def _parse_handicap_label(label):
    """中文盘口标签 → 数值 (受让为负)。无法识别返回 None, 绝不按平手盘处理。"""
    if not label:
        return None
    s = re.sub(r'\s+', '', str(label))
    s = s.replace('（', '(').replace('）', ')')
    # 去掉括号中的升降提示
    s = re.sub(r'\(.*?\)', '', s)
    negative = s.startswith('受')
    if negative:
        s = s[1:]
    if s in _HANDICAP_LABELS:
        val = _HANDICAP_LABELS[s]
        return -val if negative else val
    m = re.fullmatch(r'[+\-]?\d+(?:\.\d+)?', s)
    if m:
        val = float(s)
        return -abs(val) if negative else val
    return None


def _row_for_key(rows, key):
    """在该行内寻找场次编号 (如 周日001), 优先用行内文本精确匹配。"""
    pat = re.compile(re.escape(key) + r'(?!\d)')
    for row in rows:
        if not row.get('fid'):
            continue
        cells = child_nodes(row, 'td')
        if not cells:
            continue
        head = text_of(cells[0])
        if pat.search(head):
            return row
        # 兼容编号出现在行内其他单元格的情况 (仍限定在本行)
        if pat.search(text_of(row)):
            return row
    return None


def _score_from_pk(row):
    """比分列: 行内 div.pk 的第一个/最后一个比分锚点 (主/客)"""
    pk = find_first(row, 'div', cls='pk')
    if pk is None:
        return None, None
    anchors = find_all(pk, 'a')
    if len(anchors) < 2:
        return None, None
    home_a = next((a for a in anchors if a.has_class('clt1')), anchors[0])
    away_a = next((a for a in anchors if a.has_class('clt3')), anchors[-1])
    hs = text_of(home_a)
    as_ = text_of(away_a)
    if re.fullmatch(r'\d+', hs) and re.fullmatch(r'\d+', as_):
        return int(hs), int(as_)
    return None, None


def _half_score_from_row(row, pk_node):
    """半场列: 行内形如 '0 - 0' 的独立单元格 (排除比分列本身)"""
    for cell in child_nodes(row, 'td'):
        if pk_node is not None and cell is pk_node.parent:
            continue
        t = text_of(cell)
        m = re.fullmatch(r'(\d+)\s*-\s*(\d+)', t)
        if m:
            return int(m.group(1)), int(m.group(2))
    return None, None


def _goal_line_from_row(row):
    """竞彩让球盘: 优先取行内显式标记 sp_rq/sp_sr (如 (-1)/(+2))。

    历史完场行的 div.pk 里还带全场比分锚点 (clt1/clt3), 不能把比分数字
    当盘口解析, 因此跳过 clt1/clt3; 其次才看盘口中文标签/属性。
    """
    for el in find_all(row, 'span'):
        cls = ' '.join((el.get('class') or '').split())
        if 'sp_rq' in cls or 'sp_sr' in cls:
            t = text_of(el).strip()
            m = re.fullmatch(r'[\(（]([+\-]?\d+(?:\.\d)?)[\)）]', t)
            if m:
                return float(m.group(1))
    pk = find_first(row, 'div', cls='pk')
    if pk is None:
        return None
    for a in find_all(pk, 'a'):
        if a.has_class('clt1') or a.has_class('clt3'):
            continue  # 比分锚点, 不是盘口
        label = text_of(a)
        if not label:
            continue
        val = _parse_handicap_label(label)
        if val is not None:
            return val
    # 兜底: data-pb / data-ao 属性 (仍是页面显式标注, 非推断)
    for a in find_all(pk, 'a'):
        if a.has_class('clt1') or a.has_class('clt3'):
            continue
        for attr in ('data-pb', 'data-ao'):
            v = a.get(attr)
            if v:
                val = _parse_handicap_label(v)
                if val is not None:
                    return val
    return None


def _parse_live_row(row):
    """行级解析。找不到比分返回 None (该场未开赛/无比分, 不属于结构变更)。"""
    home = away = ''
    gy = row.get('gy') or ''
    parts = [p.strip() for p in gy.split(',')]
    if len(parts) >= 3 and parts[1] and parts[2]:
        home, away = parts[1], parts[2]

    if not home or not away:
        anchors = find_all(row, 'a')
        teams = [text_of(a) for a in anchors if a.has_class('team_link')]
        if len(teams) >= 2:
            home, away = teams[0], teams[1]

    home_score, away_score = _score_from_pk(row)
    if home_score is None or away_score is None:
        return None

    pk = find_first(row, 'div', cls='pk')
    half_home, half_away = _half_score_from_row(row, pk)

    goal_line = _goal_line_from_row(row)

    cells = child_nodes(row, 'td')
    status_text = text_of(cells[4]) if len(cells) > 4 else ''
    finished = ('完' in status_text) or ('完' in text_of(row))

    if home_score > away_score:
        had_result = '胜'
    elif home_score == away_score:
        had_result = '平'
    else:
        had_result = '负'

    if goal_line is None:
        hhad_result = None
    else:
        adjusted_home = home_score + goal_line
        if adjusted_home > away_score:
            hhad_result = '让胜'
        elif adjusted_home == away_score:
            hhad_result = '让平'
        else:
            hhad_result = '让负'

    return {
        'homeTeam': home,
        'awayTeam': away,
        'home_score': home_score,
        'away_score': away_score,
        'half_home': half_home,
        'half_away': half_away,
        'had_result': had_result,
        'hhad_result': hhad_result,
        'goal_line': goal_line,
        'half_available': half_home is not None and half_away is not None,
        'hhad_available': goal_line is not None,
        'finished': finished,
        'source': '500.com',
    }


def _legacy_fetch_one(html, key):
    """旧实现 (find + 固定窗口切片), 仅在该场行级定位失败时兜底。

    行为与改造前逐字一致: 返回 dict 或 None。
    """
    idx = html.find(key)
    if idx == -1:
        return None
    chunk = html[max(0, idx - 200):idx + 3000]
    clean = re.sub(r'<[^>]+>', '|', chunk)
    clean = re.sub(r'\|+', '|', clean)
    clean = clean.replace('&nbsp;', ' ')
    clean = re.sub(r'\s+', ' ', clean).strip()

    gl_match_tmp = None
    score_match = re.search(r'\([+\-]\d+(?:\.\d)?\).*?\|(\d+)\|-?\|(\d+)\|', clean)
    if not score_match:
        score_match = re.search(r'\|(\d+)\|-\|(\d+)\|', clean)
    if not score_match:
        gl_match_tmp = re.search(r'\([+\-]\d+(?:\.\d)?\)', clean)
        if gl_match_tmp:
            after_gl = clean[gl_match_tmp.start():]
            score_match = re.search(r'(\d+)\s*-\s*(\d+)', after_gl)

    if not score_match:
        return None

    home_score = int(score_match.group(1))
    away_score = int(score_match.group(2))

    gl_match = re.search(r'\|([^\|]+)\|(\([+\-]\d+(?:\.\d)?\))', clean)
    home = gl_match.group(1).strip() if gl_match else ''
    home = re.sub(r'^\d+', '', home).strip()

    away_match = re.search(r'\|(\d+)\|-?\|(\d+)\|\s*\|([^\|]+)', clean)
    if not away_match:
        away_match = re.search(r'(\d+)\s*-\s*(\d+)\s*\|([^\|]+)', clean)
    away = away_match.group(3).strip() if away_match else ''
    away = re.sub(r'^\d+', '', away).strip()

    gl_str_match = re.search(r'\(([+\-]\d+(?:\.\d)?)\)', clean)
    goal_line = float(gl_str_match.group(1)) if gl_str_match else None

    half_home = half_away = None
    if score_match:
        half_abs_end = score_match.end() + (gl_match_tmp.start() if gl_match_tmp else 0)
        half_region = clean[half_abs_end:half_abs_end + 300]
        half_match = re.search(r'(\d+)\s*:\s*(\d+)', half_region)
        if not half_match:
            half_match = re.search(r'(\d+)\s+-\s+(\d+)', half_region)
        if half_match:
            half_home = int(half_match.group(1))
            half_away = int(half_match.group(2))

    finished = '完' in clean[:400]

    if home_score > away_score:
        had_result = '胜'
    elif home_score == away_score:
        had_result = '平'
    else:
        had_result = '负'

    if goal_line is None:
        hhad_result = None
    else:
        adjusted_home = home_score + goal_line
        if adjusted_home > away_score:
            hhad_result = '让胜'
        elif adjusted_home == away_score:
            hhad_result = '让平'
        else:
            hhad_result = '让负'

    return {
        'homeTeam': home,
        'awayTeam': away,
        'home_score': home_score,
        'away_score': away_score,
        'half_home': half_home,
        'half_away': half_away,
        'had_result': had_result,
        'hhad_result': hhad_result,
        'goal_line': goal_line,
        'half_available': half_home is not None and half_away is not None,
        'hhad_available': goal_line is not None,
        'finished': finished,
        'source': '500.com',
    }


def fetch_500_results(match_keys, date=None):
    """从500.com直播页面获取比分数据(sporttery API无比分时的备用方案)
    返回 {matchNumStr: {score data}}

    date: 'YYYY-MM-DD' 时请求 live.500.com/?e=YYYY-MM-DD 的历史完场页
          (对应竞彩开盘日, 含当日凌晨/次日凌晨完赛场次); 不传则取当前直播页。
    """
    t0 = time.perf_counter()
    fetch_diag.mark_request()
    url = LIVE_URL + (f'?e={date}' if date else '')
    try:
        r = requests.get(url, headers=HEADERS_500, timeout=15)
        r.encoding = 'gb2312'
        html = r.text
    except Exception as e:
        reason, detail = fetch_diag.classify_exception(e)
        fetch_diag.record(SOURCE, '500_live', reason, stage='http',
                          url=LIVE_URL, detail=detail,
                          elapsed_ms=(time.perf_counter() - t0) * 1000)
        return {}

    elapsed = (time.perf_counter() - t0) * 1000
    ctype = (getattr(r, 'headers', None) or {}).get('Content-Type')
    check = classify_response(r.status_code, r.headers, html, url_type='500_live')
    if check['verdict'] != 'ok':
        fetch_diag.record(
            SOURCE, '500_live',
            fetch_diag.SOFT_BLOCK if check['is_blocked'] else check['reason'],
            stage='response', url=LIVE_URL, http_status=r.status_code,
            elapsed_ms=elapsed, html_len=len(html), marker=check['marker'],
            verdict=check['verdict'], detail=check['detail'], content_type=ctype)
        return {}

    root = parse_html(html)
    if root is None:
        fetch_diag.record(SOURCE, '500_live', fetch_diag.STRUCTURE_CHANGED,
                          stage='dom', url=LIVE_URL, http_status=r.status_code,
                          elapsed_ms=elapsed, html_len=len(html),
                          detail='html_unparsable', content_type=ctype)
        return {}

    rows = [tr for tr in find_all(root, 'tr') if tr.get('fid')]
    if not rows:
        fetch_diag.record(SOURCE, '500_live', fetch_diag.STRUCTURE_CHANGED,
                          stage='dom', url=LIVE_URL, http_status=r.status_code,
                          elapsed_ms=elapsed, html_len=len(html),
                          detail='anchor_missing: tr[fid]', content_type=ctype)

    results = {}
    for key in match_keys:
        row = _row_for_key(rows, key)
        if row is not None:
            parsed = _parse_live_row(row)
            if parsed is None:
                # 行结构正常但比分列为空 (未开赛/暂无比分): 字段级缺失, 不做别的推断
                fetch_diag.record(SOURCE, '500_live', fetch_diag.FIELD_MISSING,
                                  stage='parse', match_num=key,
                                  fixture_id=row.get('fid'), url=LIVE_URL,
                                  http_status=r.status_code, elapsed_ms=elapsed,
                                  detail='score_cell_empty', content_type=ctype)
                continue
            results[key] = parsed
            continue

        # 行级未定位: 页面是否根本没有该场 (本来就没有) vs 结构变化
        if re.search(re.escape(key) + r'(?!\d)', html):
            legacy = _legacy_fetch_one(html, key)
            if legacy is not None:
                fetch_diag.record(SOURCE, '500_live', fetch_diag.LEGACY_FALLBACK,
                                  stage='parse', match_num=key, url=LIVE_URL,
                                  http_status=r.status_code, elapsed_ms=elapsed,
                                  detail='row_not_found_used_legacy_slice', content_type=ctype)
                results[key] = legacy
            else:
                fetch_diag.record(SOURCE, '500_live', fetch_diag.STRUCTURE_CHANGED,
                                  stage='parse', match_num=key, url=LIVE_URL,
                                  http_status=r.status_code, elapsed_ms=elapsed,
                                  detail='row_not_found_and_key_present', content_type=ctype)
        else:
            fetch_diag.record(SOURCE, '500_live', fetch_diag.RECORD_ABSENT,
                              stage='lookup', match_num=key, url=LIVE_URL,
                              http_status=r.status_code, elapsed_ms=elapsed,
                              detail='match_num_not_on_live_page', content_type=ctype)

    return results


class Fetch500Source(DataSource):
    """500.com 降级备用数据源适配器"""
    name = DataSourceName.FETCH500

    def fetch_results(self, match_keys, date=None):
        return fetch_500_results(match_keys, date=date)
