"""data.offline_replay — P1-5 同输入离线重放 (不联网、不重新取数)

输入一律取自已落盘预测文件 (prob_state 落盘 / HAD/HHAD 展示字段 / 比分分布 /
bookmaker_intent / historical_feedback / sporttery_pools), 在"同一份输入"上只切换
策略规则, 用于把"规则变化"和"赔率/数据源刷新"分开归因。

口径保证:
  - 概率: 直接使用落盘的 prob_state (不重算模型), 与生产写入快照完全同源。
  - HHAD 主推: 与生产同一函数 engine.hhad_pipeline.apply_draw_coverage
    (on=覆盖规则开; off=纯 argmax), 不复制阈值。
  - 星级: 调用生产 compute_confidence, 入参从落盘字段还原; 任何缺失输入
    记入 missing, 不填 0/均值/估算。还原不了星级就明确标注, 不用展示字段冒充。
    口径 = pre_swot (SWOT 融合前的生产星级), 与 pred_snapshots.stars_caliber
    为 pre_swot 的行同源; 不读取预测文件里 SWOT 融合后的 HAD.conf。
  - 票单: 生产 build_candidates + build_all_bets 同一路径; 仅把 HHAD 方向/赔率/
    星级替换为变体值, 不改 2/3/5 串关结构; 金额未配置时 stake/potential_payout
    为 None, 不参与对比。
  - 变体赔率: 只从"同分布同盘口"的另一份落盘快照读取 (had.final 与
    hhad.final_probs 均在 1e-6 内一致); 找不到就保持 None 并标注, 不估算。
"""
import copy
import json
from datetime import datetime

from data.pred_log import _pct_vec, _hhad_key, _stars
from engine.bet_decision import build_all_bets, build_candidates
from engine.confidence import compute_confidence
from engine.cross_market import _hhad_display_label
from engine.formatting import format_odds_display
from engine.hhad_pipeline import apply_draw_coverage

HHAD_DIRS = ('让胜', '让平', '让负')
_EPS = 1e-6


def load_pred(path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def _had_probs(result):
    ps = (result.get('prob_state') or {}).get('had') or {}
    probs = ps.get('final')
    if not probs:
        probs = _pct_vec((result.get('HAD') or {}).get('p'))
    return probs if probs and len(probs) == 3 else None


def _hhad_probs(result):
    ps = (result.get('prob_state') or {}).get('hhad') or {}
    probs = ps.get('final_probs')
    if not probs:
        probs = _pct_vec((result.get('HHAD') or {}).get('p'))
    return probs if probs and len(probs) == 3 else None


def _poisson_wdl(result):
    wdl = (result.get('score') or {}).get('wdl')
    if not wdl:
        return None
    try:
        vals = [float(v) / 100.0 for v in str(wdl).split('/')]
    except ValueError:
        return None
    return vals if len(vals) == 3 else None


def _argmax(probs):
    return probs.index(max(probs))


def replay_stars(result, meta, hhad_idx, hhad_odds):
    """用生产 compute_confidence 重算星级; 返回 (had_stars, hhad_stars, conf, missing)"""
    had_probs = _had_probs(result)
    hhad_probs = _hhad_probs(result)
    missing = []
    # 生产的 had_min_idx 是 HAD 决策方向下标 (可能因市场优先/平局降级 != argmax),
    # 必须取落盘 HAD.dir 还原, 不能用 argmax 冒充。
    had_dir = (result.get('HAD') or {}).get('dir')
    had_min_idx = {'胜': 0, '平': 1, '负': 2}.get(had_dir)
    if had_min_idx is None:
        # HAD 未开盘时展示 dir 为"未开盘", 生产内部仍有决策方向 → 取 prob_state 落盘值
        ps_had = (result.get('prob_state') or {}).get('had') or {}
        decided = ps_had.get('decided_dir') or ps_had.get('final_argmax_dir')
        had_min_idx = {'胜': 0, '平': 1, '负': 2}.get(decided)
        if had_min_idx is None:
            missing.append('HAD.dir/prob_state.had.decided_dir')
    poisson = _poisson_wdl(result)
    if poisson is None:
        missing.append('score.wdl')
    dq = result.get('data_quality')
    if not dq:
        missing.append('data_quality')
    xg = result.get('xg_data') or {}
    if not xg:
        missing.append('xg_data')
    hhad_open = (result.get('HHAD') or {}).get('dir') not in (None, '', '未开盘')
    if had_min_idx is None:
        # 决策方向缺失无法还原生产星级, 明确返回 None, 不用 argmax 顶替
        return None, None, {}, missing
    ctx = {
        'had_probs': had_probs, 'hhad_final_probs': hhad_probs,
        'had_min_idx': had_min_idx, 'hhad_final_idx': hhad_idx,
        'dq': dq,
        '_xg_is_proxy': bool(((xg.get('home') or {}).get('is_proxy') or
                              (xg.get('away') or {}).get('is_proxy'))),
        '_xg_data': xg, '_xg_home': xg.get('home'), '_xg_away': xg.get('away'),
        'scores': {'poisson_wdl': poisson} if poisson else {},
        'model_agreement': result.get('model_agreement'),
        # 只表达"是否开盘"这一事实, 不填赔率数值 (confidence 只判断 'h' 是否存在)
        'hhad': {'h': None, 'd': None, 'a': None} if hhad_open else {},
        'had_dir': (result.get('HAD') or {}).get('dir'),
        'hhad_dir': HHAD_DIRS[hhad_idx],
        'odds': (result.get('HAD') or {}).get('odds'),
        'hhad_odds_val': hhad_odds,
        'bookmaker_intent': result.get('bookmaker_intent'),
        'cup_leg_penalty_info': result.get('cup_leg_penalty'),
        'sp': {'league': (meta or {}).get('league')},
    }
    fb = result.get('historical_feedback')
    conf = compute_confidence(ctx, feedback_fn=lambda **_: fb)
    return (_stars(conf.get('had_conf')), _stars(conf.get('hhad_conf')),
            conf, missing)


def replay_match(result, meta, rule='on', alt_odds=None, alt_source=None):
    """单场重放: 概率取落盘值, HHAD 主推按规则变体, 星级按生产函数重算

    返回 dict; ok=False 表示概率/星级输入不足, 不做伪造。
    """
    had_probs, hhad_probs = _had_probs(result), _hhad_probs(result)
    if not had_probs or not hhad_probs:
        return {'ok': False, 'missing': ['prob_state.had.final' if not had_probs
                                         else 'prob_state.hhad.final_probs']}
    argmax_idx = _argmax(hhad_probs)
    idx, covered = apply_draw_coverage(hhad_probs, argmax_idx, enabled=(rule == 'on'))
    stored_dir = (result.get('HHAD') or {}).get('dir')
    stored_idx = {'让胜': 0, '让平': 1, '让负': 2}.get(_hhad_key(stored_dir))
    if stored_idx == idx:
        odds = (result.get('HHAD') or {}).get('odds')
        odds_src = 'file'
    else:
        odds = alt_odds
        odds_src = alt_source
    had_stars, hhad_stars, conf, missing = replay_stars(result, meta, idx, odds)
    if odds is None:
        missing = missing + ['HHAD变体赔率']
    return {
        'ok': True,
        'had_probs': had_probs, 'hhad_probs': hhad_probs,
        'argmax_idx': argmax_idx, 'hhad_idx': idx, 'covered': covered,
        'pick': _hhad_display_label(HHAD_DIRS[idx],
                                    (result.get('HHAD') or {}).get('handicap')),
        'pick_p': hhad_probs[idx], 'pick_odds': odds,
        'odds_source': odds_src, 'had_stars': had_stars, 'hhad_stars': hhad_stars,
        'had_conf': conf.get('had_conf'), 'hhad_conf': conf.get('hhad_conf'),
        'missing': missing,
    }


def result_from_star_inputs(si):
    """从归档 star_inputs 还原 compute_confidence 所需的 result 形状

    只使用归档里保存的输入, 不读预测文件; 缺失字段构造为 None (不填 0/均值)。
    """
    if not isinstance(si, dict):
        return None
    had_probs = si.get('had_probs')
    hhad_probs = si.get('hhad_probs')
    if not had_probs or not hhad_probs:
        return None
    hhad_dir = si.get('hhad_dir')
    xg_proxy = si.get('xg_is_proxy')
    wdl = si.get('poisson_wdl')
    decided = si.get('had_decided_dir')
    if decided not in ('胜', '平', '负'):
        decided = si.get('had_dir')
    return {
        'prob_state': {
            'had': {'final': had_probs, 'decided_dir': decided},
            'hhad': {'final_probs': hhad_probs},
        },
        'HAD': {'dir': si.get('had_dir'), 'odds': si.get('had_odds')},
        'HHAD': {'dir': hhad_dir, 'odds': si.get('hhad_odds'),
                 'handicap': si.get('hhad_handicap')},
        'score': {'wdl': '/'.join(str(float(v)) for v in wdl) if wdl else None},
        'data_quality': {'score': si.get('dq_score')},
        'xg_data': {
            'cv_quality_avg': si.get('xg_cv_quality_avg'),
            'home': {'is_proxy': xg_proxy, 'overperformance': si.get('xg_overperformance_home')},
            'away': {'is_proxy': xg_proxy, 'overperformance': si.get('xg_overperformance_away')},
        },
        'model_agreement': si.get('model_agreement'),
        'historical_feedback': si.get('historical_feedback'),
        'bookmaker_intent': {'tier': si.get('bookmaker_tier'),
                             'tier_label': si.get('bookmaker_tier_label'),
                             'note': si.get('bookmaker_note'),
                             'conf_delta': si.get('bookmaker_conf_delta')},
        'cup_leg_penalty': {'applied': si.get('cup_leg_applied'),
                            'conf_cap': si.get('cup_leg_conf_cap')},
    }


def replay_from_star_inputs(si, rule='on', alt_odds=None):
    """用归档输入重放 (等价 replay_match, 但不依赖预测文件)"""
    result = result_from_star_inputs(si)
    if result is None:
        return {'ok': False, 'missing': ['star_inputs.had_probs/hhad_probs']}
    meta = {'league': si.get('league')}
    return replay_match(result, meta, rule=rule, alt_odds=alt_odds)


def infer_rule_from_inputs(si):
    """从归档的 HHAD 概率与落盘 pick 推断当时规则状态 (on/off)"""
    probs = (si or {}).get('hhad_probs')
    if not probs:
        return None
    argmax = _argmax(probs)
    stored = (si or {}).get('hhad_pick_idx')
    if probs[1] >= 0.30 and argmax != 1:
        return 'on' if stored == 1 else 'off'
    return 'on'


def _sel_type(idx, handicap):
    """与 cross_market 伪单选口径一致 (仅用于替换展示字段)"""
    try:
        h = float(handicap)
    except (TypeError, ValueError):
        return None, None, None
    if h == int(h):
        if h > 0 and idx == 0:
            return '伪单选', '胜+平', '2元覆盖HAD胜平双选(4元), 省一半成本'
        if h < 0 and idx == 2:
            return '伪单选', '平+负', '2元覆盖HAD平负双选(4元), 省一半成本'
    return '真单选', ('胜', '平', '负')[idx], None


def variant_result(result, replay):
    """把重放结果写回结果副本的 HHAD / cross_market 主推字段 (票单口径所需)"""
    r = copy.deepcopy(result)
    h = r.setdefault('HHAD', {})
    h['dir'] = replay['pick']
    h['odds'] = replay['pick_odds']
    h['conf'] = replay['hhad_conf']
    cm = r.setdefault('cross_market', {})
    idx = replay['hhad_idx']
    handicap = h.get('handicap')
    for field in ('hhad_primary_bet', 'primary_bet'):
        pb = cm.get(field)
        if not pb or not str(pb.get('option', '')).startswith('HHAD'):
            continue
        sel, coverage, adv = _sel_type(idx, handicap)
        prob = round(replay['hhad_probs'][idx] * 100, 1)
        odds = replay['pick_odds']
        pb = dict(pb)
        pb.update({'option': 'HHAD' + replay['pick'], 'prob': prob, 'odds': odds,
                   'ev_pct': round((replay['hhad_probs'][idx] * odds - 1) * 100, 1)
                   if odds else None,
                   'selection_type': sel, 'coverage': coverage, 'cost_advantage': adv})
        cm[field] = pb
    return r


def build_tickets(results, meta):
    """生产同路径重建票单 (不写库)"""
    candidates = build_candidates(results, meta)
    return build_all_bets(candidates, results, meta)


def _member_sig(bet):
    return tuple(sorted((m.get('key'), m.get('market'), m.get('option'))
                        for m in bet.get('matches') or []))


def _slot(bet):
    kind = bet.get('kind')
    if kind == 'special':
        return f"special:{bet.get('special_market') or ''}"
    if kind == 'single':
        sig = _member_sig(bet)
        return f"single:{sig[0] if sig else ''}"
    return str(kind)


def _odds_key(value):
    return None if value is None else round(float(value), 4)


def _diff_ticket(a, b):
    am = {(m.get('key'), m.get('market'), m.get('option')): m for m in a.get('matches') or []}
    bm = {(m.get('key'), m.get('market'), m.get('option')): m for m in b.get('matches') or []}
    added = [f"{k} {mk}{op}{format_odds_display(bm[(k, mk, op)].get('odds'))}"
             for (k, mk, op) in bm if (k, mk, op) not in am]
    removed = [f"{k} {mk}{op}{format_odds_display(am[(k, mk, op)].get('odds'))}"
               for (k, mk, op) in am if (k, mk, op) not in bm]
    member_odds_changed = [
        f"{k} {mk}{op}{format_odds_display(am[(k, mk, op)].get('odds'))}"
        f"→{format_odds_display(bm[(k, mk, op)].get('odds'))}"
        for (k, mk, op) in am if (k, mk, op) in bm
        and _odds_key(am[(k, mk, op)].get('odds')) != _odds_key(bm[(k, mk, op)].get('odds'))
    ]
    odds_a, odds_b = a.get('total_odds'), b.get('total_odds')
    return {
        'slot': _slot(b), 'status': 'changed',
        'added': added, 'removed': removed,
        'member_odds_changed': member_odds_changed,
        'bet_type': (a.get('bet_type'), b.get('bet_type')),
        'n_bets': (a.get('n_bets'), b.get('n_bets')),
        'stake': (a.get('stake'), b.get('stake')),
        'total_odds': (odds_a, odds_b),
        'changed': bool(added or removed or member_odds_changed
                        or a.get('bet_type') != b.get('bet_type')
                        or a.get('n_bets') != b.get('n_bets')
                        or a.get('stake') != b.get('stake')
                        or _odds_key(odds_a) != _odds_key(odds_b)),
    }


def ticket_diff(a_bets, b_bets):
    """按槽位配对比较两套票单; 只返回有差异的项"""
    a_slots, b_slots = {}, {}
    for t in a_bets:
        a_slots.setdefault(_slot(t), t)
    for t in b_bets:
        b_slots.setdefault(_slot(t), t)
    out = []
    for slot in sorted(set(a_slots) | set(b_slots)):
        a, b = a_slots.get(slot), b_slots.get(slot)
        if a and b:
            d = _diff_ticket(a, b)
            if d['changed']:
                out.append(d)
        else:
            t = b or a
            out.append({'slot': slot, 'status': 'only_b' if b else 'only_a',
                        'added': [], 'removed': [],
                        'bet_type': (None, t.get('bet_type')) if b else (t.get('bet_type'), None),
                        'n_bets': (None, t.get('n_bets')) if b else (t.get('n_bets'), None),
                        'stake': (None, t.get('stake')) if b else (t.get('stake'), None),
                        'total_odds': (None, t.get('total_odds')) if b else (t.get('total_odds'), None),
                        'changed': True, 'members': [f"{m.get('key')} {m.get('market')}{m.get('option')}"
                                                     for m in t.get('matches') or []]})
    return out


def _hhad_needs_alt(result, rule):
    """该场在指定规则下是否需要外部变体赔率 (与存储主推不同向)"""
    probs = _hhad_probs(result)
    if not probs:
        return None
    idx, _ = apply_draw_coverage(probs, _argmax(probs), enabled=(rule == 'on'))
    stored = {'让胜': 0, '让平': 1, '让负': 2}.get(
        _hhad_key((result.get('HHAD') or {}).get('dir')))
    return None if idx == stored else idx


def _saved_ts(v):
    try:
        return datetime.strptime(str(v), '%Y-%m-%d %H:%M:%S').timestamp()
    except (TypeError, ValueError):
        return None


def _same_dist(a, b, eps=_EPS):
    if not a or not b or len(a) != len(b):
        return False, None
    if list(a) == list(b):
        return True, 0.0
    dist = max(abs(x - y) for x, y in zip(a, b))
    return (dist <= eps), dist


def _same_handicap(a, b, eps=1e-9):
    if a is None and b is None:
        return True
    try:
        return abs(float(a) - float(b)) <= eps
    except (TypeError, ValueError):
        return False


def build_alt_odds_index(pred_paths, base_data, with_report=False):
    """从落盘快照找"同分布同盘口"的变体赔率, 多候选时择优 (不联网、不估算)

    匹配条件 (全部满足才作为候选):
      1) 同一比赛日+场次编号; 2) HAD/HHAD 三向分布在 1e-6 内一致;
      3) HAD 主推赔率一致; 4) HHAD 盘口一致。
    择优顺序: 分布完全相等 > 仅 eps 相等; 其次 saved_at 距基准批次最近; 再按路径。
    注意: 只存"选中方向"的 HHAD 赔率, HHAD 赔率本身是否刷新不可从文件验证。

    with_report=True 时额外返回诊断:
      {(match_date, match_key): {'same_dist': n, 'same_input': n, 'dirs': {idx: n},
                                 'reject_had_odds': n, 'reject_handicap': n,
                                 'best': {idx: cand}}}
    """
    base = {}
    for key, res in (base_data.get('results') or {}).items():
        md = ((base_data.get('meta') or {}).get(key) or {}).get('match_date')
        hhad = res.get('HHAD') or {}
        base[key] = {'md': md, 'had': _had_probs(res), 'hhad': _hhad_probs(res),
                     'had_odds': (res.get('HAD') or {}).get('odds'),
                     'handicap': hhad.get('handicap')}
    base_ts = _saved_ts(base_data.get('saved_at'))
    cands, diag = {}, {}
    for key, b in base.items():
        diag[(b['md'], key)] = {'same_dist': 0, 'same_input': 0, 'dirs': {},
                                'reject_had_odds': 0, 'reject_handicap': 0}
    for path in pred_paths:
        try:
            data = load_pred(path)
        except (OSError, ValueError):
            continue
        ts = _saved_ts(data.get('saved_at'))
        for key, res in (data.get('results') or {}).items():
            if key not in base:
                continue
            b = base[key]
            md = ((data.get('meta') or {}).get(key) or {}).get('match_date')
            if md != b['md']:
                continue
            d = diag[(b['md'], key)]
            ok_h, dist_h = _same_dist(_had_probs(res), b['had'])
            ok_hh, dist_hh = _same_dist(_hhad_probs(res), b['hhad'])
            if not (ok_h and ok_hh):
                continue
            d['same_dist'] += 1
            if (res.get('HAD') or {}).get('odds') != b['had_odds']:
                d['reject_had_odds'] += 1
                continue
            if not _same_handicap((res.get('HHAD') or {}).get('handicap'), b['handicap']):
                d['reject_handicap'] += 1
                continue
            d['same_input'] += 1
            hhad = res.get('HHAD') or {}
            sidx = {'让胜': 0, '让平': 1, '让负': 2}.get(_hhad_key(hhad.get('dir')))
            odds = hhad.get('odds')
            if sidx is None or odds is None:
                continue
            d['dirs'][sidx] = d['dirs'].get(sidx, 0) + 1
            quality = 'exact' if (list(_had_probs(res)) == list(b['had']) and
                                  list(_hhad_probs(res)) == list(b['hhad'])) else 'eps'
            delta = abs(ts - base_ts) if (ts is not None and base_ts is not None) else None
            cands.setdefault((b['md'], key, sidx), []).append({
                'odds': odds, 'source': path, 'saved_at': data.get('saved_at'),
                'quality': quality, 'max_prob_dist': max(dist_h or 0.0, dist_hh or 0.0),
                'delta_sec': delta})
    idx = {}
    for (md, key, sidx), lst in cands.items():
        best = min(lst, key=lambda c: (0 if c['quality'] == 'exact' else 1,
                                       c['delta_sec'] if c['delta_sec'] is not None else 1e18,
                                       c['source']))
        best = dict(best)
        best['candidates'] = len(lst)
        idx.setdefault((md, key), {})[sidx] = best
        diag[(md, key)]['best'] = idx[(md, key)]
    return (idx, diag) if with_report else idx


def _alt_reason(d, need):
    """变体赔率缺口归因 (用于显式标注, 不估算)"""
    if not d or d['same_dist'] == 0:
        return 'no_same_distribution_snapshot'
    if d['same_input'] == 0:
        if d['reject_had_odds']:
            return 'same_distribution_but_had_odds_changed'
        if d['reject_handicap']:
            return 'same_distribution_but_handicap_changed'
        return 'same_distribution_but_input_rejected'
    return 'same_input_but_direction_odds_not_recorded'


def replay_batch(data, rule='on', alt_index=None, alt_diag=None):
    """整批重放: 每场星级/pick + 两套票单; 缺输入的场次原样跳过并列出缺失项"""
    results = data.get('results') or {}
    meta = data.get('meta') or {}
    per_match, variant_results = {}, {}
    for key, res in results.items():
        m = meta.get(key) or {}
        md = m.get('match_date')
        need = _hhad_needs_alt(res, rule)
        alt, alt_src, cand = None, None, None
        if need is not None:
            cand = ((alt_index or {}).get((md, key)) or {}).get(need)
            if cand:
                alt, alt_src = cand['odds'], cand['source']
        out = replay_match(res, m, rule=rule, alt_odds=alt, alt_source=alt_src)
        if need is None:
            out['alt_reason'] = 'not_needed'
        elif cand:
            out['alt_reason'] = 'matched'
            out['alt_quality'] = cand.get('quality')
            out['alt_candidates'] = cand.get('candidates')
            out['alt_delta_sec'] = cand.get('delta_sec')
            out['alt_saved_at'] = cand.get('saved_at')
        else:
            out['alt_reason'] = _alt_reason((alt_diag or {}).get((md, key)), need)
        out['alt_need_idx'] = need
        per_match[key] = out
        if out['ok']:
            variant_results[key] = variant_result(res, out)
    tickets = build_tickets(variant_results, meta) if variant_results else []
    return {'matches': per_match, 'tickets': tickets}
