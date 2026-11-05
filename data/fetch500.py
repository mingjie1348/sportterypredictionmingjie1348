"""data.fetch500 — 500.com 降级备用数据源

从 v215_verify.py 提取的 fetch_500_results，行为完全一致。
仅在 nowscore/sporttery 无比分时使用。
"""
from __future__ import annotations

import re

import requests

from domain.enums import DataSourceName
from .base import DataSource

HEADERS_500 = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
    'Accept-Language': 'zh-CN,zh;q=0.9',
}


def fetch_500_results(match_keys):
    """从500.com直播页面获取比分数据(sporttery API无比分时的备用方案)
    返回 {matchNumStr: {score data}}
    """
    try:
        r = requests.get('https://live.500.com/', headers=HEADERS_500, timeout=15)
        r.encoding = 'gb2312'
        html = r.text
    except Exception:
        return {}

    results = {}
    for key in match_keys:
        idx = html.find(key)
        if idx == -1:
            continue
        chunk = html[max(0, idx-200):idx+3000]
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
            continue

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
        goal_line = float(gl_str_match.group(1)) if gl_str_match else 0.0

        half_home = half_away = 0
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

        adjusted_home = home_score + goal_line
        if adjusted_home > away_score:
            hhad_result = '让胜'
        elif adjusted_home == away_score:
            hhad_result = '让平'
        else:
            hhad_result = '让负'

        results[key] = {
            'homeTeam': home,
            'awayTeam': away,
            'home_score': home_score,
            'away_score': away_score,
            'half_home': half_home,
            'half_away': half_away,
            'had_result': had_result,
            'hhad_result': hhad_result,
            'goal_line': goal_line,
            'finished': finished,
            'source': '500.com',
        }

    return results


class Fetch500Source(DataSource):
    """500.com 降级备用数据源适配器"""
    name = DataSourceName.FETCH500

    def fetch_results(self, match_keys):
        return fetch_500_results(match_keys)
