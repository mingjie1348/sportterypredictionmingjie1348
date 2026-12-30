"""data.jc500 — 500.com 竞彩足球数据源 (GitHub 境外 runner 可直连)。

背景: 体彩官方 webapi.sporttery.cn 被 EdgeOne WAF 按出口 IP 拦截, GitHub
Actions 境外 runner 请求恒定返回 HTTP 567。500.com 的竞彩交易/直播页面在
境外多地域实测均为 200, 且直接给出竞彩场次编号、官方 SP 赔率 (胜平负/让球/
总进球/半全场/比分) 与完场赛果, 可作为境外链路的同口径替代源。

覆盖:
  - fetch_matches(): 在售场次 + HAD/HHAD (数据形状与体彩 Calculator API 一致)
  - enrich_bonus(): TTG/HAFU/CRS 官方玩法奖金 (写入 sporttery_bonus)
  - enrich_initial_signals(): 初赔信号 —
      * sporttery_bonus.had_init/hhad_init: 竞彩官方 SP 初赔历史
        (trade.500.com readpl, 与体彩 getFixedBonusV1 hadList/hhadList 同值)
      * init_ouzhi/init_yazhi/init_daxiao: 500.com 欧赔/亚盘/大小球初盘+即时
        (live.500.com 赔率 JSON, 同口径替代被 EdgeOne 挑战拦截的 odds.500.com)
  - discover_batches(): 按销售批次聚合, 供 scripts/discover_batches.py 兜底

注意: 解析只取页面显式字段; 缺失字段保持 None, 不做推断/补零。
"""
from __future__ import annotations

import re
import time
from collections import Counter

import requests

from .fetch500 import _parse_handicap_label
from .html_dom import find_all, find_first, parse_html, text_of

TRADE_URL = 'https://trade.500.com/jczq/'
PLAY_URL = 'https://trade.500.com/jczq/?playid={playid}&g=2'
# 500.com 赔率初盘/即时 (与 odds.500.com 欧赔历史页同源, 但无 EO 人机挑战)
LIVE_ODDS_URL = 'https://live.500.com/json/odds.php'
# 竞彩官方 SP 历史 (交易页奖金变化接口, 与体彩固定奖金 oddsHistory 同值)
SP_HIST_URL = 'https://trade.500.com/interface/request.php'
# 直播页赔率浮层可选公司 (cid → 名称); 实测仅 3/5 返回独立数据, 其余 cid 回退到 3
ODDS_COMPANY_CIDS = ((3, 'bet365'), (5, '澳彩'))
SP_PLAYID_HAD = 354    # 竞彩胜平负 (HAD)
SP_PLAYID_HHAD = 269   # 竞彩让球胜平负 (HHAD)
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept-Language': 'zh-CN,zh;q=0.9',
    'Referer': 'https://trade.500.com/jczq/',
}
SOURCE = '500.com'
_RESULT_MAP = {'3': 'h', '1': 'd', '0': 'a'}
_HAFU_MAP = {'3': '胜', '1': '平', '0': '负'}


def _retry_delay(response, attempt, base=1.0):
    """429 优先遵循 Retry-After, 否则指数退避; 其他异常保持线性退避。"""
    if response is not None:
        retry_after = response.headers.get('Retry-After')
        if retry_after:
            try:
                return max(0.5, min(30.0, float(retry_after)))
            except (TypeError, ValueError):
                pass
        if response.status_code == 429:
            return min(30.0, base * (2 ** attempt))
    return base * (attempt + 1)


def _get_html(url, timeout=15, retries=2):
    """请求并解码 500.com 页面, 返回 (html, error)。"""
    last = ''
    for attempt in range(retries + 1):
        resp = None
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            if resp.status_code == 200 and len(resp.content) > 800:
                return resp.content.decode('gb18030', errors='replace'), None
            last = f'HTTP {resp.status_code}'
        except Exception as exc:  # noqa: BLE001
            last = f'{type(exc).__name__}: {str(exc)[:100]}'
        if attempt < retries:
            time.sleep(_retry_delay(resp, attempt, base=1.5))
    return None, last or '未知错误'


def _get_json(url, params=None, timeout=15, retries=2):
    """请求 500.com JSON 接口, 返回 (data, error)。"""
    last = ''
    for attempt in range(retries + 1):
        resp = None
        try:
            resp = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
            if resp.status_code == 200:
                return resp.json(), None
            last = f'HTTP {resp.status_code}'
        except Exception as exc:  # noqa: BLE001
            last = f'{type(exc).__name__}: {str(exc)[:100]}'
        if attempt < retries:
            time.sleep(_retry_delay(resp, attempt, base=1.0))
    return None, last or '未知错误'


def _fopt(v):
    if v is None or v == '':
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _rows_by_fid(root):
    """返回 {fixture_id: tr 节点}。"""
    out = {}
    for tr in find_all(root, 'tr'):
        fid = tr.get('data-fixtureid')
        if fid:
            out[str(fid)] = tr
    return out


def _odds_from_row(row):
    """提取 nspf (HAD) / spf (HHAD) 赔率。"""
    had, hhad = {}, {}
    for p in find_all(row, 'p'):
        typ = p.get('data-type')
        if typ not in ('nspf', 'spf'):
            continue
        slot = _RESULT_MAP.get(str(p.get('data-value') or '').strip())
        sp = _fopt(p.get('data-sp'))
        if not slot or sp is None or sp <= 0:
            continue
        (had if typ == 'nspf' else hhad)[slot] = sp
    had_out = had if had.get('h') and had.get('d') and had.get('a') else {}
    hhad_out = hhad if hhad.get('h') and hhad.get('d') and hhad.get('a') else {}
    goal_line = _fopt(row.get('data-rangqiu'))
    if hhad_out:
        hhad_out['goalLine'] = goal_line
    return had_out, hhad_out


def _ranks_from_row(row):
    """从主客队单元格提取排名 [7] / [8] (只认 title=排名第N 的 <i>, 跳过 VS)。"""
    td = find_first(row, 'td', cls='td-team')
    if td is None:
        return '', ''
    teams = find_all(td, 'i')
    ranks = []
    for i in teams:
        title = str(i.get('title') or '').strip()
        t = text_of(i).strip()
        if 'team-vs' in (i.get('class') or '').split() or t.upper() == 'VS':
            continue  # 中间的 VS 分隔符不是排名
        if title.startswith('排名'):
            m = re.search(r'(\d+)', title)
            ranks.append(m.group(1) if m else '')
        else:
            ranks.append('')
    return (ranks[0] if len(ranks) > 0 else ''), (ranks[1] if len(ranks) > 1 else '')


def _parse_match_row(row):
    """单行 → 与体彩 Calculator API 同形状的 match dict。"""
    matchnum = str(row.get('data-matchnum') or '').strip()
    m = re.fullmatch(r'(周[一二三四五六日])(\d{3})', matchnum)
    if not m:
        return None
    weekday, match_num = m.group(1), m.group(2)
    home = str(row.get('data-homesxname') or '').strip()
    away = str(row.get('data-awaysxname') or '').strip()
    if not home or not away:
        return None
    processdate = str(row.get('data-processdate') or '').strip()
    num_date = processdate[2:].replace('-', '') if re.fullmatch(r'\d{4}-\d{2}-\d{2}', processdate) else ''
    fid = str(row.get('data-fixtureid') or '').strip()
    subactive = str(row.get('data-subactive') or '')
    had, hhad = _odds_from_row(row)
    home_rank, away_rank = _ranks_from_row(row)
    key = f'{weekday}{match_num}'
    return {
        'match_num': match_num,
        'full_num': matchnum,
        'num_date': num_date,
        'weekday': weekday,
        'key': key,
        'match_id': None,          # 体彩 matchId 不存在于 500 页面; 固定奖金走 enrich_bonus
        'fixture_id': fid,         # 500.com fixture id (匹配分析页/奖金页)
        'zxid': str(row.get('data-id') or '').strip(),  # 交易页行 id (=体彩 matchId), SP 历史接口用
        'league': str(row.get('data-simpleleague') or '').strip(),
        'home': home,
        'away': away,
        'match_date': str(row.get('data-matchdate') or '').strip(),
        'match_time': str(row.get('data-matchtime') or '').strip()[:5],
        'HAD': had,
        'HHAD': hhad,
        'had_in_list': bool(had),
        'data_source': SOURCE,
        'betting_single': 'nspfdg:1' in subactive,
        'home_rank': home_rank,
        'away_rank': away_rank,
        'had_trend': '',
        'hhad_trend': '',
    }


def fetch_matches(match_numbers=None, target_date=None,
                  target_num_date=None, target_weekday=None, timeout=15):
    """从 500.com 竞彩交易页获取指定场次, 返回 {周X编号: match dict}。

    参数语义与 v215_e2e.fetch_sporttery_matches 保持一致:
      match_numbers: 3 位编号集合 (None=不限)
      target_num_date: 销售编号日期 YYMMDD
      target_weekday: 周几前缀 (如 '周六')
      target_date: 实际比赛日期 YYYY-MM-DD
    """
    html, err = _get_html(TRADE_URL, timeout=timeout)
    if err:
        print(f'  [500.com] 交易页获取失败: {err}')
        return {}
    root = parse_html(html)
    if root is None:
        print('  [500.com] 交易页 HTML 解析失败')
        return {}
    wanted = {str(n)[-3:].zfill(3) for n in match_numbers} if match_numbers else None
    matches = {}
    for row in find_all(root, 'tr'):
        if not row.get('data-fixtureid'):
            continue
        item = _parse_match_row(row)
        if not item:
            continue
        if wanted is not None and item['match_num'] not in wanted:
            continue
        if target_num_date and item['num_date'] != str(target_num_date):
            continue
        if target_weekday and item['weekday'] != target_weekday:
            continue
        if target_date and item['match_date'] != str(target_date):
            continue
        matches[item['key']] = item
    if not matches:
        print(f'  [500.com] 交易页无匹配场次 '
              f'(num_date={target_num_date or "-"} weekday={target_weekday or "-"} '
              f'numbers={len(wanted) if wanted else "all"})')
    return matches


def _parse_pool_row(row, kind):
    """解析单行某玩法赔率。kind: ttg / hafu / crs"""
    if kind == 'ttg':
        out = {}
        for p in find_all(row, 'p'):
            if p.get('data-type') != 'jqs':
                continue
            val = str(p.get('data-value') or '').strip()
            sp = _fopt(p.get('data-sp'))
            if val.isdigit() and sp is not None and sp > 1:
                out[int(val)] = sp
        return out or None
    if kind == 'hafu':
        out = {}
        for p in find_all(row, 'p'):
            if p.get('data-type') != 'bqc':
                continue
            val = str(p.get('data-value') or '').strip()
            m = re.fullmatch(r'([013])-([013])', val)
            sp = _fopt(p.get('data-sp'))
            if m and sp is not None and sp > 1:
                out[_HAFU_MAP[m.group(1)] + _HAFU_MAP[m.group(2)]] = sp
        return out or None
    if kind == 'crs':
        crs, other = {}, {}
        for p in find_all(row, 'p'):
            if p.get('data-type') != 'bf':
                continue
            val = str(p.get('data-value') or '').strip()
            sp = _fopt(p.get('data-sp'))
            if sp is None or sp <= 1:
                continue
            if val in ('胜其它', '平其它', '负其它'):
                other[val] = sp
                continue
            m = re.fullmatch(r'(\d+):(\d+)', val)
            if m:
                crs[f'{int(m.group(1))}-{int(m.group(2))}'] = sp
        if crs or other:
            return {'crs': crs, 'crs_other': other}
        return None
    return None


def enrich_bonus(matches, timeout=15):
    """为 matches 补齐 sporttery_bonus 的 ttg/hafu/crs (500.com 官方玩法页)。

    只填充成功解析的玩法; 页面失败/缺场次保持缺失, 下游已有降级逻辑。
    返回实际补齐的场次数。
    """
    if not matches:
        return 0
    by_fid = {str(v.get('fixture_id')): k for k, v in matches.items() if v.get('fixture_id')}
    if not by_fid:
        return 0
    filled = set()
    for playid, kind in ((270, 'ttg'), (272, 'hafu'), (271, 'crs')):
        html, err = _get_html(PLAY_URL.format(playid=playid), timeout=timeout)
        if err:
            print(f'  [500.com] 玩法页 {kind} 获取失败: {err}')
            continue
        root = parse_html(html)
        if root is None:
            continue
        for fid, row in _rows_by_fid(root).items():
            key = by_fid.get(fid)
            if not key:
                continue
            parsed = _parse_pool_row(row, kind)
            if not parsed:
                continue
            bonus = matches[key].setdefault('sporttery_bonus', {})
            if kind == 'crs':
                if parsed.get('crs'):
                    bonus['crs'] = parsed['crs']
                if parsed.get('crs_other'):
                    bonus['crs_other'] = parsed['crs_other']
            else:
                bonus[kind] = parsed
            filled.add(key)
    return len(filled)


def discover_batches():
    """返回当前在售批次聚合, 形状对齐 discover_batches.discover() 的 grouped 语义。

    返回 {num_date: {'keys': [...], 'weekdays': set()}}; 失败返回 None。
    """
    html, err = _get_html(TRADE_URL)
    if err:
        print(f'  [500.com] 批次发现失败: {err}')
        return None
    root = parse_html(html)
    if root is None:
        return None
    grouped = {}
    for row in find_all(root, 'tr'):
        if not row.get('data-fixtureid'):
            continue
        item = _parse_match_row(row)
        if not item or not item['num_date']:
            continue
        bucket = grouped.setdefault(item['num_date'], {'keys': [], 'weekdays': set()})
        bucket['keys'].append(item['key'])
        if item['weekday']:
            bucket['weekdays'].add(item['weekday'])
    return grouped or None


# ============================================================
# 初赔信号: 500.com 欧赔/亚盘/大小球 初盘 + 即时 + 竞彩官方 SP 初赔
# ============================================================
def _parse_goal_line_text(text):
    """大小球盘口文本 → 数值: '2.5/3' → 2.75, '3' → 3.0; 非法返回 None"""
    s = str(text or '').strip().replace('／', '/')
    if not s:
        return None
    vals = []
    for part in s.split('/'):
        try:
            vals.append(float(part.strip()))
        except (TypeError, ValueError):
            return None
    return sum(vals) / len(vals) if vals else None


def _parse_live_odds_payload(data):
    """解析 live.500.com/json/odds.php 返回的 [亚盘, 欧赔, 大小] 三组初盘+即时。

    每组 = [初盘, 即时]; 欧赔为 [胜,平,负], 亚盘/大小为 [水位1, 盘口文本, 水位2]。
    返回 {'ouzhi': {...}, 'yazhi': {...}, 'daxiao': {...}} 或 None。
    """
    if not isinstance(data, list) or len(data) < 3:
        return None
    ya, oz, dx = data[0], data[1], data[2]
    out = {}
    if isinstance(oz, list) and len(oz) >= 2:
        try:
            init = tuple(float(x) for x in oz[0][:3])
            inst = tuple(float(x) for x in oz[1][:3])
        except (TypeError, ValueError, IndexError):
            init = inst = None
        if init and inst and len(init) == 3 and len(inst) == 3 \
                and all(v > 1.0 for v in init + inst):
            out['ouzhi'] = {'initial': init, 'instant': inst}
    for key, src in (('yazhi', ya), ('daxiao', dx)):
        if not (isinstance(src, list) and len(src) >= 2):
            continue
        sides = []
        for side in (src[0], src[1]):
            if not (isinstance(side, (list, tuple)) and len(side) >= 3):
                sides = None
                break
            try:
                water1, water2 = float(side[0]), float(side[2])
            except (TypeError, ValueError):
                sides = None
                break
            if key == 'yazhi':
                line = _parse_handicap_label(side[1])
                line = -line if line is not None else None  # 500 盘口页约定: 主让为负
            else:
                line = _parse_goal_line_text(side[1])
                line = -abs(line) if line is not None else None  # 与 init_daxiao 既有符号一致
            if line is None:
                sides = None
                break
            sides.append({'handicap': line, 'over': water1, 'under': water2})
        if sides:
            out[key] = {'initial': sides[0], 'instant': sides[1]}
    return out or None


def fetch_initial_odds(fid, timeout=15):
    """抓 500.com 欧赔/亚盘/大小球 初盘+即时 (live JSON, 免人机挑战)。

    返回 (init_ouzhi, init_yazhi, init_daxiao), 形状与 v215_e2e.fetch_initial_*
    完全一致; 全部失败时对应项为 None。
    """
    comps = []
    for cid, name in ODDS_COMPANY_CIDS:
        data, _err = _get_json(LIVE_ODDS_URL, params={'fid': fid, 'cid': cid}, timeout=timeout)
        parsed = _parse_live_odds_payload(data) if data else None
        if parsed:
            parsed['company'] = name
            comps.append(parsed)
    if not comps:
        return None, None, None
    n = len(comps)

    init_ouzhi = None
    _oz = [c['ouzhi'] for c in comps if c.get('ouzhi')]
    if _oz:
        nz = len(_oz)
        avg_init = tuple(round(sum(c['initial'][i] for c in _oz) / nz, 4) for i in range(3))
        avg_inst = tuple(round(sum(c['instant'][i] for c in _oz) / nz, 4) for i in range(3))
        init_ouzhi = {
            'avg_instant': avg_inst,
            'avg_initial': avg_init,
            'change_w': round(avg_inst[0] - avg_init[0], 3),
            'change_d': round(avg_inst[1] - avg_init[1], 3),
            'change_l': round(avg_inst[2] - avg_init[2], 3),
            'num_valid': nz,
        }

    def _agg(name, field):
        items = [c[name] for c in comps if c.get(name)]
        if not items:
            return None
        m = len(items)

        def _side(key):
            vals = [it[key] for it in items]
            return {
                field: Counter(v['handicap'] for v in vals).most_common(1)[0][0],
                'over_avg': round(sum(v['over'] for v in vals) / m, 3),
                'under_avg': round(sum(v['under'] for v in vals) / m, 3),
            }
        return {'instant': _side('instant'), 'initial': _side('initial'), 'num_valid': m}

    init_yazhi = _agg('yazhi', 'handicap_mode')
    init_daxiao = _agg('daxiao', 'goal_line_mode')
    return init_ouzhi, init_yazhi, init_daxiao


def fetch_sp_history(zxid, timeout=15):
    """抓 500.com 竞彩官方 SP 历史 (与体彩 getFixedBonusV1 oddsHistory 同值)。

    返回 {'had': {'initial': {...}, 'latest': {...}, 'steps': n},
          'hhad': {...}} 或 None。列表最新在前, 初赔取末尾。
    """
    zxid = str(zxid or '').strip()
    if not zxid:
        return None
    out = {}
    for name, playid in (('had', SP_PLAYID_HAD), ('hhad', SP_PLAYID_HHAD)):
        data, _err = _get_json(
            SP_HIST_URL,
            params={'q': 'public.readfile', 'step': 'readpl',
                    'zxid': zxid, 'playid': playid},
            timeout=timeout)
        lst = (data or {}).get('list') if isinstance(data, dict) else None
        if not isinstance(lst, list) or not lst:
            continue
        parsed = []
        for item in lst:
            if not isinstance(item, dict):
                continue
            w, d, l = _fopt(item.get('win')), _fopt(item.get('draw')), _fopt(item.get('lost'))
            if w and d and l and w > 1.0 and d > 1.0 and l > 1.0:
                parsed.append((w, d, l))
        if not parsed:
            continue
        latest, initial = parsed[0], parsed[-1]
        out[name] = {
            'initial': {'h': initial[0], 'd': initial[1], 'a': initial[2]},
            'latest': {'h': latest[0], 'd': latest[1], 'a': latest[2]},
            'steps': len(parsed),
        }
    return out or None


def enrich_initial_signals(matches, timeout=15):
    """为 500.com 兜底场次补齐初赔信号 (只填缺失项, 不覆盖已有值)。

    - sporttery_bonus.had_init/hhad_init: 竞彩官方 SP 初赔 → 庄家意图/赔率变动校准
    - init_ouzhi/init_yazhi/init_daxiao: 500.com 欧赔/亚盘/大小球初盘+即时
      → 市场锚 / 初赔摘要 / 初盘盘口
    返回 {'sp': 命中场次数, 'odds': 命中场次数}。
    """
    if not matches:
        return {'sp': 0, 'odds': 0}
    sp_n = odds_n = 0
    for _key, mi in matches.items():
        if not isinstance(mi, dict):
            continue
        hist = fetch_sp_history(mi.get('zxid'), timeout=timeout)
        if hist:
            bonus = mi.setdefault('sporttery_bonus', {})
            if hist.get('had') and not bonus.get('had_init'):
                bonus['had_init'] = hist['had']['initial']
            if hist.get('hhad') and not bonus.get('hhad_init'):
                hhad_init = dict(hist['hhad']['initial'])
                gl = (mi.get('HHAD') or {}).get('goalLine')
                if gl is not None:
                    hhad_init['goalLine'] = gl
                bonus['hhad_init'] = hhad_init
            if hist.get('had') or hist.get('hhad'):
                sp_n += 1
        if mi.get('init_ouzhi') and mi.get('init_yazhi') and mi.get('init_daxiao'):
            continue
        fid = str(mi.get('fixture_id') or '').strip()
        if not fid:
            continue
        io, iy, idx = fetch_initial_odds(fid, timeout=timeout)
        if io and not mi.get('init_ouzhi'):
            mi['init_ouzhi'] = io
        if iy and not mi.get('init_yazhi'):
            mi['init_yazhi'] = iy
        if idx and not mi.get('init_daxiao'):
            mi['init_daxiao'] = idx
        if io or iy or idx:
            odds_n += 1
    return {'sp': sp_n, 'odds': odds_n}
