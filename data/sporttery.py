"""data.sporttery — 体彩官方数据源（核心，不可替换）

从 v215_verify.py 提取的取数逻辑，行为完全一致。
包含: 赛果API(getUniformMatchResultV1) + 比分直播API(zqbfzb) + 赛果解析。
"""
from __future__ import annotations

import re
import time

import requests

from domain.enums import DataSourceName
from . import fetch_diag
from .base import DataSource
from .softblock import classify as classify_response

SOURCE = 'sporttery'

# ============================================================
# 常量（与 v215_verify.py 原常量一致）
# ============================================================
SPORTTERY_RESULT_URL = "https://webapi.sporttery.cn/gateway/uniform/football/getUniformMatchResultV1.qry"
SPORTTERY_HEADERS = {
    'User-Agent': 'Mozilla/5.0',
    'Referer': 'https://www.lottery.gov.cn/jc/zqsgkj/',
    'Accept': 'application/json',
}

ZQBFZB_API_URL = "https://webapi.sporttery.cn/gateway/uniform/fb/getMatchDataPageListV1.qry"
ZQBFZB_LIVE_API_URL = "https://webapi.sporttery.cn/gateway/uniform/fb/getMatchLiveV1.qry"
ZQBFZB_HEADERS = {
    'User-Agent': 'Mozilla/5.0',
    'Referer': 'https://www.sporttery.cn/jc/zqbfzb/',
    'Accept': 'application/json',
}


# ============================================================
# 赛果API (getUniformMatchResultV1)
# ============================================================
def fetch_match_results(date_range):
    """从sporttery赛果API获取比赛结果 (Ultra 2.0: 增加重试机制)
    返回 {matchNumStr: {match data}}
    """
    if not date_range:
        from datetime import datetime, timedelta
        today = datetime.now()
        date_range = ((today - timedelta(days=2)).strftime('%Y-%m-%d'),
                      today.strftime('%Y-%m-%d'))

    all_results = {}
    page = 1
    while True:
        params = {
            'matchBeginDate': date_range[0],
            'matchEndDate': date_range[1],
            'leagueId': '',
            'pageSize': '30',
            'pageNo': str(page),
            'isFix': '0',
            'matchPage': '1',
            'pcOrWap': '1',
        }
        r = None
        t0 = time.perf_counter()
        fetch_diag.mark_request()
        for attempt in range(3):
            try:
                r = requests.get(SPORTTERY_RESULT_URL, params=params, headers=SPORTTERY_HEADERS, timeout=15)
                if r.status_code == 200:
                    break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                reason, detail = fetch_diag.classify_exception(e)
                fetch_diag.record(SOURCE, 'sporttery_result_api', reason, stage='http',
                                  url=SPORTTERY_RESULT_URL,
                                  elapsed_ms=(time.perf_counter() - t0) * 1000,
                                  detail=f'page={page}; {detail}')
                raise

        if not r or r.status_code != 200:
            if r is not None:
                chk = classify_response(r.status_code, r.headers, getattr(r, 'text', ''),
                                        url_type='sporttery_result_api', expect_json=True)
                fetch_diag.record(
                    SOURCE, 'sporttery_result_api',
                    fetch_diag.SOFT_BLOCK if chk['is_blocked'] else chk['reason'],
                    stage='response', url=SPORTTERY_RESULT_URL, http_status=r.status_code,
                    elapsed_ms=(time.perf_counter() - t0) * 1000,
                    marker=chk['marker'], verdict=chk['verdict'],
                    detail=f'page={page}; {chk["detail"]}',
                    content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
            else:
                fetch_diag.record(SOURCE, 'sporttery_result_api',
                                  fetch_diag.SOURCE_UNAVAILABLE, stage='http',
                                  url=SPORTTERY_RESULT_URL,
                                  elapsed_ms=(time.perf_counter() - t0) * 1000,
                                  detail=f'page={page}; no_response')
            break

        chk = classify_response(200, r.headers, r.text, url_type='sporttery_result_api',
                                expect_json=True)
        if chk['verdict'] != 'ok':
            fetch_diag.record(
                SOURCE, 'sporttery_result_api',
                fetch_diag.SOFT_BLOCK if chk['is_blocked'] else chk['reason'],
                stage='response', url=SPORTTERY_RESULT_URL, http_status=200,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                marker=chk['marker'], verdict=chk['verdict'],
                detail=f'page={page}; {chk["detail"]}',
                content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
            break

        try:
            data = r.json()
        except ValueError as e:
            fetch_diag.record(SOURCE, 'sporttery_result_api', fetch_diag.INVALID_JSON,
                              stage='parse', url=SPORTTERY_RESULT_URL, http_status=200,
                              elapsed_ms=(time.perf_counter() - t0) * 1000,
                              detail=f'page={page}; {e}',
                              content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
            raise
        # 结构校验: 顶层可能不是对象
        if not isinstance(data, dict):
            fetch_diag.record(SOURCE, 'sporttery_result_api', fetch_diag.STRUCTURE_CHANGED,
                              stage='parse', url=SPORTTERY_RESULT_URL, http_status=200,
                              elapsed_ms=(time.perf_counter() - t0) * 1000,
                              detail=f'page={page}; root_type={type(data).__name__}',
                              content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
            break
        # 结构校验: value 可能为 null/数组/字符串, 直接 .get 会 AttributeError
        val = data.get('value')
        if not isinstance(val, dict):
            fetch_diag.record(SOURCE, 'sporttery_result_api', fetch_diag.STRUCTURE_CHANGED,
                              stage='parse', url=SPORTTERY_RESULT_URL, http_status=200,
                              elapsed_ms=(time.perf_counter() - t0) * 1000,
                              detail=f'page={page}; value_type={type(val).__name__}',
                              content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
            break
        results = val.get('matchResult')
        if not isinstance(results, list):
            fetch_diag.record(SOURCE, 'sporttery_result_api', fetch_diag.STRUCTURE_CHANGED,
                              stage='parse', url=SPORTTERY_RESULT_URL, http_status=200,
                              elapsed_ms=(time.perf_counter() - t0) * 1000,
                              detail=f'page={page}; matchResult_type={type(results).__name__}',
                              content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
            break
        if not results:
            fetch_diag.record(SOURCE, 'sporttery_result_api', fetch_diag.RECORD_ABSENT,
                              stage='parse', url=SPORTTERY_RESULT_URL, http_status=200,
                              elapsed_ms=(time.perf_counter() - t0) * 1000,
                              detail=f'page={page}; matchResult_empty',
                              content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
            break

        for m in results:
            if not isinstance(m, dict):
                continue
            key = m.get('matchNumStr', '')
            match_date = m.get('matchDate', '')
            if key:
                if key not in all_results or match_date > all_results[key].get('matchDate', ''):
                    all_results[key] = m

        try:
            total_pages = int(val.get('pages') or 1)
        except (TypeError, ValueError):
            total_pages = 1
        if page >= total_pages:
            break
        page += 1

    return all_results


def _fetch_live_score(match_id):
    """用 getMatchLiveV1 获取单场完整比分(含半场)。"""
    if not match_id:
        return None
    t0 = time.perf_counter()
    fetch_diag.mark_request()
    try:
        r = requests.get(ZQBFZB_LIVE_API_URL,
                        params={'matchIds': str(match_id), 'eventTc': 'goals,penalty_shootout',
                                'method': 'live'},
                        headers=ZQBFZB_HEADERS, timeout=15)
        if r.status_code != 200:
            fetch_diag.record(SOURCE, 'sporttery_live_api', fetch_diag.HTTP_STATUS,
                              stage='response', url=ZQBFZB_LIVE_API_URL,
                              fixture_id=match_id, http_status=r.status_code,
                              elapsed_ms=(time.perf_counter() - t0) * 1000,
                              detail=f'HTTP {r.status_code}',
                              content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
            return None
        data = r.json()
    except Exception as e:
        reason, detail = fetch_diag.classify_exception(e)
        fetch_diag.record(SOURCE, 'sporttery_live_api', reason, stage='http',
                          url=ZQBFZB_LIVE_API_URL, fixture_id=match_id,
                          elapsed_ms=(time.perf_counter() - t0) * 1000, detail=detail)
        return None
    if not isinstance(data, dict) or data.get('errorCode') != '0':
        fetch_diag.record(SOURCE, 'sporttery_live_api', fetch_diag.FIELD_MISSING,
                          stage='parse', url=ZQBFZB_LIVE_API_URL, fixture_id=match_id,
                          elapsed_ms=(time.perf_counter() - t0) * 1000,
                          detail=('root_type=%s' % type(data).__name__)
                          if not isinstance(data, dict) else f'errorCode={data.get("errorCode")}',
                          content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
        return None
    items = data.get('value')
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get('matchId') == match_id:
            return {
                'sectionsNo999': item.get('sectionsNo999', ''),
                'sectionsNo1': item.get('sectionsNo1', ''),
                'matchStatus': item.get('matchStatus', ''),
                'matchStatusName': item.get('matchStatusName', ''),
            }
    return None


def fetch_zqbfzb_results(match_keys):
    """从sporttery比分直播页面API获取赛果 (主数据源)
    返回 {matchNumStr: {match data}}
    """
    t0 = time.perf_counter()
    fetch_diag.mark_request()
    try:
        r = requests.get(ZQBFZB_API_URL, params={'method': 'all'},
                        headers=ZQBFZB_HEADERS, timeout=15)
        if r.status_code != 200:
            chk = classify_response(r.status_code, r.headers, getattr(r, 'text', ''),
                                    url_type='sporttery_zqbfzb_api', expect_json=True)
            fetch_diag.record(
                SOURCE, 'sporttery_zqbfzb_api',
                fetch_diag.SOFT_BLOCK if chk['is_blocked'] else chk['reason'],
                stage='response', url=ZQBFZB_API_URL, http_status=r.status_code,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                marker=chk['marker'], verdict=chk['verdict'], detail=chk['detail'],
                content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
            return {}
        data = r.json()
    except Exception as e:
        reason, detail = fetch_diag.classify_exception(e)
        fetch_diag.record(SOURCE, 'sporttery_zqbfzb_api', reason, stage='http',
                          url=ZQBFZB_API_URL,
                          elapsed_ms=(time.perf_counter() - t0) * 1000, detail=detail)
        return {}

    if not isinstance(data, dict) or data.get('errorCode') != '0':
        fetch_diag.record(SOURCE, 'sporttery_zqbfzb_api', fetch_diag.FIELD_MISSING,
                          stage='parse', url=ZQBFZB_API_URL, http_status=200,
                          elapsed_ms=(time.perf_counter() - t0) * 1000,
                          detail=('root_type=%s' % type(data).__name__)
                          if not isinstance(data, dict) else f'errorCode={data.get("errorCode")}',
                          content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
        return {}

    val = data.get('value')
    if not isinstance(val, dict):
        fetch_diag.record(SOURCE, 'sporttery_zqbfzb_api', fetch_diag.STRUCTURE_CHANGED,
                          stage='parse', url=ZQBFZB_API_URL, http_status=200,
                          elapsed_ms=(time.perf_counter() - t0) * 1000,
                          detail=f'value_type={type(val).__name__}',
                          content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
        return {}
    match_info_list = val.get('matchInfoList')
    if not isinstance(match_info_list, list):
        fetch_diag.record(SOURCE, 'sporttery_zqbfzb_api', fetch_diag.STRUCTURE_CHANGED,
                          stage='parse', url=ZQBFZB_API_URL, http_status=200,
                          elapsed_ms=(time.perf_counter() - t0) * 1000,
                          detail=f'matchInfoList_type={type(match_info_list).__name__}',
                          content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
        return {}
    if not match_info_list:
        fetch_diag.record(SOURCE, 'sporttery_zqbfzb_api', fetch_diag.RECORD_ABSENT,
                          stage='parse', url=ZQBFZB_API_URL, http_status=200,
                          elapsed_ms=(time.perf_counter() - t0) * 1000,
                          detail='matchInfoList_empty',
                          content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
        return {}

    all_matches = {}
    for grp in match_info_list:
        if not isinstance(grp, dict):
            continue
        sub_list = grp.get('subMatchList')
        if not isinstance(sub_list, list):
            continue
        for m in sub_list:
            if not isinstance(m, dict):
                continue
            key = m.get('matchNumStr', '')
            if key:
                all_matches[key] = m

    results = {}
    for key in match_keys:
        m = all_matches.get(key)
        if not isinstance(m, dict):
            continue
        try:
            results[key] = _parse_zqbfzb_match(key, m)
        except Exception as e:
            # 单场解析异常隔离到该场, 不影响整批; 与取数失败分开记录
            fetch_diag.record(SOURCE, 'sporttery_zqbfzb_api', fetch_diag.PARSE_ERROR,
                              stage='parse', url=ZQBFZB_API_URL, http_status=200,
                              match_num=key,
                              elapsed_ms=(time.perf_counter() - t0) * 1000,
                              detail=f'{key}; {type(e).__name__}: {e}',
                              content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
            continue

    return results


def _parse_zqbfzb_match(key, m):
    """单场赛果转换 (纯解析, 不吞异常); 结构/比分非法由调用方隔离到该场"""
    score = m.get('sectionsNo999', '')
    half = m.get('sectionsNo1', '')
    status = m.get('matchStatusName', '')

    # score 可能为 None/字典, 先用类型守卫再判断是否含比分
    if not isinstance(score, str) or ':' not in score:
        live = _fetch_live_score(m.get('matchId'))
        if live:
            score = live.get('sectionsNo999', score)
            half = live.get('sectionsNo1', half)
            if not status:
                status = live.get('matchStatusName', '')

    result = {
        'matchNumStr': key,
        'homeTeam': m.get('homeTeamAllName') or m.get('homeTeamAbbName', ''),
        'awayTeam': m.get('awayTeamAllName') or m.get('awayTeamAbbName', ''),
        'leagueNameAbbr': m.get('leagueAbbName', ''),
        'matchDate': m.get('matchDate', ''),
        'sectionsNo999': score,
        'sectionsNo1': half,
        'h': m.get('h', ''),
        'd': m.get('d', ''),
        'a': m.get('a', ''),
        'matchResultStatus': status,
        'matchId': m.get('matchId'),
        'source': 'zqbfzb',
    }

    if isinstance(score, str) and ':' in score:
        parts = score.split(':')
        try:
            h_s, a_s = int(parts[0]), int(parts[1])
        except (TypeError, ValueError, IndexError):
            # P2-6: 非数字比分 (如 'a:b') 不抛异常, 归为无比分 (调用方按缺赛果处理)
            result['winFlag'] = ''
        else:
            result['winFlag'] = 'H' if h_s > a_s else ('D' if h_s == a_s else 'A')
    else:
        result['winFlag'] = ''

    return result


def _float_or_none(value):
    """数值字段解析: 缺失/空/非法 → None (禁止 0 占位; 真实 '0' 仍返回 0.0)"""
    if value is None:
        return None
    try:
        s = str(value).strip()
        if not s:
            return None
        return float(s)
    except (TypeError, ValueError):
        return None


def _match_date_or_none(value):
    text = str(value or '').strip()
    return text if re.fullmatch(r'\d{4}-\d{2}-\d{2}', text) else None


def parse_result(match_data):
    """解析单场比赛结果(支持sporttery API和500.com两种数据源)"""
    source = match_data.get('source', 'sporttery')
    match_date = _match_date_or_none(
        match_data.get('matchDate') or match_data.get('match_date'))

    if source == '500.com' and 'home_score' in match_data:
        home_score = match_data.get('home_score')
        away_score = match_data.get('away_score')
        total_goals = (home_score + away_score
                       if home_score is not None and away_score is not None else None)
        _finished = bool(match_data.get('finished', True))
        return {
            'home': match_data.get('homeTeam', ''),
            'away': match_data.get('awayTeam', ''),
            'league': match_data.get('league', ''),
            'home_score': home_score,
            'away_score': away_score,
            # 半场/让球盘/赔率缺失一律 None, 由入库层写 NULL
            'half_home': match_data.get('half_home'),
            'half_away': match_data.get('half_away'),
            # P2-6: 缺键不抛 KeyError; 单场解析失败由调用方隔离, 不拖垮整批
            'had_result': (match_data.get('had_result') or '数据未获取'),
            'hhad_result': (match_data.get('hhad_result') or '数据未获取'),
            'goal_line': match_data.get('goal_line'),
            'had_odds': {'h': None, 'd': None, 'a': None},
            'total_goals': total_goals,
            'match_status': '完' if _finished else '',
            'win_flag': '',
            'half_available': (match_data.get('half_home') is not None
                               and match_data.get('half_away') is not None),
            'hhad_available': match_data.get('goal_line') is not None,
            'data_available': _finished and home_score is not None and away_score is not None,
            'source': '500.com',
            'match_date': match_date,
        }

    full_score = match_data.get('sectionsNo999')
    home_score = None
    away_score = None
    # 结构校验 + 受保护 int(): 非字符串/非法比分 → None (走"数据未获取"分支), 不抛异常
    if isinstance(full_score, str) and ':' in full_score:
        parts = full_score.split(':')
        try:
            home_score, away_score = int(parts[0]), int(parts[1])
        except (TypeError, ValueError):
            home_score = away_score = None
    if home_score is None:
        match_score = match_data.get('matchScore')
        if isinstance(match_score, str) and ':' in match_score:
            parts = match_score.split(':')
            try:
                home_score, away_score = int(parts[0]), int(parts[1])
            except (TypeError, ValueError):
                home_score = away_score = None

    half_score = match_data.get('sectionsNo1', '')
    # 半场缺失 → None (与真实半场 0:0 区分)
    half_home = half_away = None
    if isinstance(half_score, str) and ':' in half_score:
        parts = str(half_score).split(':')
        try:
            half_home, half_away = int(parts[0]), int(parts[1])
        except (TypeError, ValueError):
            half_home = half_away = None

    win_flag = match_data.get('winFlag', '')
    had_result = {'H': '胜', 'D': '平', 'A': '负'}.get(win_flag, '')

    if home_score is None or away_score is None:
        had_result = had_result or '数据未获取'
        hhad_result = '数据未获取'
        total_goals = -1
        # 让球盘缺失/非法 → None (禁止按平手盘 0.0 处理)
        goal_line = _float_or_none(match_data.get('goalLine'))
        return {
            'home': match_data.get('homeTeam', ''),
            'away': match_data.get('awayTeam', ''),
            'league': match_data.get('leagueNameAbbr', ''),
            'home_score': None,
            'away_score': None,
            'half_home': half_home,
            'half_away': half_away,
            'had_result': had_result,
            'hhad_result': hhad_result,
            'goal_line': goal_line,
            'had_odds': {
                'h': _float_or_none(match_data.get('h')),
                'd': _float_or_none(match_data.get('d')),
                'a': _float_or_none(match_data.get('a')),
            },
            'total_goals': total_goals,
            'match_status': match_data.get('matchResultStatus', ''),
            'win_flag': win_flag,
            'half_available': half_home is not None and half_away is not None,
            'hhad_available': goal_line is not None,
            'source': 'sporttery',
            'match_date': match_date,
            'data_available': False,
        }

    if not had_result and home_score + away_score > 0:
        if home_score > away_score:
            had_result = '胜'
        elif home_score == away_score:
            had_result = '平'
        else:
            had_result = '负'
    if not had_result and home_score == 0 and away_score == 0:
        had_result = '平'

    # 让球盘缺失/非法 → None (禁止按平手盘 0.0 处理)
    goal_line = _float_or_none(match_data.get('goalLine'))

    # 让球盘未知时无法判定让球结果 → None (不得按平手盘计算)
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

    total_goals = home_score + away_score

    return {
        'home': match_data.get('homeTeam', ''),
        'away': match_data.get('awayTeam', ''),
        'league': match_data.get('leagueNameAbbr', ''),
        'home_score': home_score,
        'away_score': away_score,
        'half_home': half_home,
        'half_away': half_away,
        'had_result': had_result,
        'hhad_result': hhad_result,
        'goal_line': goal_line,
        'had_odds': {
            'h': _float_or_none(match_data.get('h')),
            'd': _float_or_none(match_data.get('d')),
            'a': _float_or_none(match_data.get('a')),
        },
        'total_goals': total_goals,
        'match_status': match_data.get('matchResultStatus', ''),
        'win_flag': win_flag,
        'half_available': half_home is not None and half_away is not None,
        'hhad_available': goal_line is not None,
        'source': 'sporttery',
        'match_date': match_date,
        'data_available': True,
    }


# ============================================================
# DataSource 适配器
# ============================================================
class SportterySource(DataSource):
    """体彩官方数据源适配器"""
    name = DataSourceName.SPORTTERY

    def fetch_results(self, match_keys):
        # zqbfzb 优先，赛果API补充（与 v215_verify.py Phase2 逻辑一致）
        zq = fetch_zqbfzb_results(match_keys)
        api = fetch_match_results(None) if not zq else {}
        merged = dict(api)
        merged.update(zq)
        return {k: v for k, v in merged.items() if k in match_keys}

    def fetch_matches(self, date_range):
        return fetch_match_results(date_range)

    def fetch_live_results(self, match_keys):
        """比分直播页赛果 (Phase2 优先比分源)"""
        return fetch_zqbfzb_results(match_keys)

    def fetch_official_results(self, date_range):
        """体彩官方按日期赛果/赔率补充"""
        return fetch_match_results(date_range)
