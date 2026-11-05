"""data.sporttery — 体彩官方数据源（核心，不可替换）

从 v215_verify.py 提取的取数逻辑，行为完全一致。
包含: 赛果API(getUniformMatchResultV1) + 比分直播API(zqbfzb) + 赛果解析。
"""
from __future__ import annotations

import re
import time

import requests

from domain.enums import DataSourceName
from .base import DataSource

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
        for attempt in range(3):
            try:
                r = requests.get(SPORTTERY_RESULT_URL, params=params, headers=SPORTTERY_HEADERS, timeout=15)
                if r.status_code == 200:
                    break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise

        if not r or r.status_code != 200:
            break

        data = r.json()
        val = data.get('value', {})
        results = val.get('matchResult', [])
        if not results:
            break

        for m in results:
            key = m.get('matchNumStr', '')
            match_date = m.get('matchDate', '')
            if key:
                if key not in all_results or match_date > all_results[key].get('matchDate', ''):
                    all_results[key] = m

        total_pages = val.get('pages', 1)
        if page >= total_pages:
            break
        page += 1

    return all_results


def _fetch_live_score(match_id):
    """用 getMatchLiveV1 获取单场完整比分(含半场)。"""
    if not match_id:
        return None
    try:
        r = requests.get(ZQBFZB_LIVE_API_URL,
                        params={'matchIds': str(match_id), 'eventTc': 'goals,penalty_shootout',
                                'method': 'live'},
                        headers=ZQBFZB_HEADERS, timeout=15)
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception:
        return None
    if data.get('errorCode') != '0':
        return None
    for item in data.get('value', []):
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
    try:
        r = requests.get(ZQBFZB_API_URL, params={'method': 'all'},
                        headers=ZQBFZB_HEADERS, timeout=15)
        if r.status_code != 200:
            return {}
        data = r.json()
    except Exception:
        return {}

    if data.get('errorCode') != '0':
        return {}

    match_info_list = data.get('value', {}).get('matchInfoList', [])
    if not match_info_list:
        return {}

    all_matches = {}
    for grp in match_info_list:
        for m in grp.get('subMatchList', []):
            key = m.get('matchNumStr', '')
            if key:
                all_matches[key] = m

    results = {}
    for key in match_keys:
        m = all_matches.get(key)
        if not m:
            continue

        score = m.get('sectionsNo999', '')
        half = m.get('sectionsNo1', '')
        status = m.get('matchStatusName', '')

        if ':' not in score:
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

        if ':' in score:
            parts = score.split(':')
            h_s, a_s = int(parts[0]), int(parts[1])
            result['winFlag'] = 'H' if h_s > a_s else ('D' if h_s == a_s else 'A')
        else:
            result['winFlag'] = ''

        results[key] = result

    return results


def parse_result(match_data):
    """解析单场比赛结果(支持sporttery API和500.com两种数据源)"""
    source = match_data.get('source', 'sporttery')

    if source == '500.com' and 'home_score' in match_data:
        total_goals = match_data['home_score'] + match_data['away_score']
        _finished = bool(match_data.get('finished', True))
        return {
            'home': match_data.get('homeTeam', ''),
            'away': match_data.get('awayTeam', ''),
            'league': match_data.get('league', ''),
            'home_score': match_data['home_score'],
            'away_score': match_data['away_score'],
            'half_home': match_data.get('half_home', 0),
            'half_away': match_data.get('half_away', 0),
            'had_result': match_data['had_result'],
            'hhad_result': match_data['hhad_result'],
            'goal_line': match_data['goal_line'],
            'had_odds': {'h': 0, 'd': 0, 'a': 0},
            'total_goals': total_goals,
            'match_status': '完' if _finished else '',
            'win_flag': '',
            'data_available': _finished,
            'source': '500.com',
        }

    full_score = match_data.get('sectionsNo999', '')
    home_score = None
    away_score = None
    if ':' in full_score:
        parts = full_score.split(':')
        home_score = int(parts[0])
        away_score = int(parts[1])
    else:
        match_score = match_data.get('matchScore', '')
        if ':' in match_score:
            parts = match_score.split(':')
            home_score = int(parts[0])
            away_score = int(parts[1])

    half_score = match_data.get('sectionsNo1', '')
    half_home = half_away = 0
    if ':' in half_score:
        parts = half_score.split(':')
        half_home = int(parts[0])
        half_away = int(parts[1])

    win_flag = match_data.get('winFlag', '')
    had_result = {'H': '胜', 'D': '平', 'A': '负'}.get(win_flag, '')

    if home_score is None or away_score is None:
        had_result = had_result or '数据未获取'
        hhad_result = '数据未获取'
        total_goals = -1
        goal_line_str = match_data.get('goalLine', '0')
        try:
            goal_line = float(goal_line_str)
        except Exception:
            goal_line = 0.0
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
                'h': float(match_data.get('h') or 0),
                'd': float(match_data.get('d') or 0),
                'a': float(match_data.get('a') or 0),
            },
            'total_goals': total_goals,
            'match_status': match_data.get('matchResultStatus', ''),
            'win_flag': win_flag,
            'source': 'sporttery',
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

    goal_line_str = match_data.get('goalLine', '0')
    try:
        goal_line = float(goal_line_str)
    except Exception:
        goal_line = 0.0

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
            'h': float(match_data.get('h') or 0),
            'd': float(match_data.get('d') or 0),
            'a': float(match_data.get('a') or 0),
        },
        'total_goals': total_goals,
        'match_status': match_data.get('matchResultStatus', ''),
        'win_flag': win_flag,
        'source': 'sporttery',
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
