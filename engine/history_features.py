"""engine.history_features — 历史比赛库（historical_odds.db）特征查询

从 data.history 迁入，行为完全一致：
  - compute_rest_days: 主客队休息天数
  - compute_form_score: 近 n 场场均积分
  - compute_h2h: 历史交锋统计

数据库连接通过 conn_fn 注入（v215 传入 _get_adv_db，复用其进程级单例），
本模块不自行打开数据库；未注入时视为无历史库，直接返回空结果。
"""
from datetime import datetime


def _get_conn(conn_fn):
    """通过注入的取连接函数获取数据库连接; 未注入或取失败时返回 None"""
    if conn_fn is None:
        return None
    try:
        return conn_fn()
    except Exception:
        return None


def compute_rest_days(home_team, away_team, match_date_str, conn_fn=None):
    """计算主客队休息天数 (距上一场比赛的天数)
    返回: (home_rest_days, away_rest_days) 或 (None, None)
    """
    conn = _get_conn(conn_fn)
    if not conn or not match_date_str or not home_team or not away_team:
        return None, None
    try:
        c = conn.cursor()
        md = match_date_str[:10]
        d_match = datetime.strptime(md, '%Y-%m-%d')

        c.execute('''SELECT MAX(match_date) FROM historical_matches
                     WHERE (home_team=? OR away_team=?) AND match_date<? AND home_score IS NOT NULL''',
                  (home_team, home_team, md))
        row = c.fetchone()
        home_rest = (d_match - datetime.strptime(row[0][:10], '%Y-%m-%d')).days if row and row[0] else None

        c.execute('''SELECT MAX(match_date) FROM historical_matches
                     WHERE (home_team=? OR away_team=?) AND match_date<? AND home_score IS NOT NULL''',
                  (away_team, away_team, md))
        row = c.fetchone()
        away_rest = (d_match - datetime.strptime(row[0][:10], '%Y-%m-%d')).days if row and row[0] else None

        return home_rest, away_rest
    except Exception:
        return None, None


def compute_form_score(team, match_date_str, n=5, conn_fn=None):
    """计算球队近期状态 (最近n场场均积分, 0-3)
    返回: float 或 None
    """
    conn = _get_conn(conn_fn)
    if not conn or not match_date_str or not team:
        return None
    try:
        c = conn.cursor()
        md = match_date_str[:10]
        c.execute('''SELECT home_team, away_team, result FROM historical_matches
                     WHERE (home_team=? OR away_team=?) AND match_date<?
                     AND result IN ('H','D','A')
                     ORDER BY match_date DESC LIMIT ?''',
                  (team, team, md, n))
        rows = c.fetchall()
        if not rows:
            return None
        points = 0
        for home, away, result in rows:
            if home == team:
                points += 3 if result == 'H' else (1 if result == 'D' else 0)
            else:
                points += 3 if result == 'A' else (1 if result == 'D' else 0)
        return points / len(rows)
    except Exception:
        return None


def compute_h2h(home_team, away_team, match_date_str=None, conn_fn=None):
    """计算比赛日前的H2H历史交锋统计
    返回: {'home_wins', 'away_wins', 'draws', 'total', 'avg_goals'} 或 None
    """
    conn = _get_conn(conn_fn)
    if not conn or not home_team or not away_team or not match_date_str:
        return None
    try:
        c = conn.cursor()
        md = match_date_str[:10]
        c.execute('''SELECT home_team, away_team, home_score, away_score, result
                     FROM historical_matches
                     WHERE ((home_team=? AND away_team=?) OR (home_team=? AND away_team=?))
                     AND match_date<? AND result IN ('H','D','A')
                     ORDER BY match_date DESC LIMIT 10''',
                  (home_team, away_team, away_team, home_team, md))
        rows = c.fetchall()
        if not rows:
            return None
        home_wins = away_wins = draws = 0
        total_goals = 0
        for h, a, hs, as_, r in rows:
            total_goals += hs + as_
            if r == 'D':
                draws += 1
            elif (h == home_team and r == 'H') or (a == home_team and r == 'A'):
                home_wins += 1
            else:
                away_wins += 1
        return {
            'home_wins': home_wins, 'away_wins': away_wins, 'draws': draws,
            'total': len(rows), 'avg_goals': round(total_goals / len(rows), 2),
        }
    except Exception:
        return None
