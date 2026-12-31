"""engine.prob_state — 统一概率状态对象 (P1, 生产预测主链实际契约之一)

生产链路的状态契约由本模块与 engine.runtime_config.RuntimeConfig 承载；
domain.models 为不参与生产读写的历史领域参考契约。

设计原则 (硬约束):
  1. 只写不读: 任何概率/赔率/方向计算都不得读取本对象; 它只记录决策当时的状态快照。
     因此本模块不对应任何数值逻辑, 接入点一律为"纯写入", 结构性保证零数值影响。
  2. 缺失一律 None, 不用均值/估算/固定值填充。
  3. 写入时做浅拷贝, 后续对原 list 的原地修改不会回溯污染已记录的快照。
  4. to_dict() 输出 JSON 安全 (仅 str/int/float/bool/None/list/dict)。

消费方 (五玩法/规则/展示派生) 属下一阶段 P1b, 本阶段不切换, 只记录。
"""
import copy
import json
import math
import re

from domain.directions import HAD_DIRS, HHAD_DIRS
from engine.formatting import normalize_pct_triple

_DIRS = HAD_DIRS
_HHAD_DIRS = HHAD_DIRS

_STAGE_MODEL = 'model_pre_anchor'
_STAGE_ANCHOR = 'market_anchor'
_STAGE_FINAL = 'final'


def _r(x, nd=6):
    """浮点收敛为 JSON 友好的定长小数; 非法/非有限值返回 None。"""
    if x is None or isinstance(x, bool):
        return None
    try:
        value = float(x)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(value, nd) if math.isfinite(value) else None


def _vec(v, nd=6):
    if not v:
        return None
    return [_r(x, nd) for x in v]


def _argmax(v):
    if not v:
        return None
    return max(range(len(v)), key=lambda i: v[i])


def _dir_of(dirs, idx):
    if idx is None or not dirs or idx < 0 or idx >= len(dirs):
        return None
    return dirs[idx]


def _sum_pct(vec):
    return round(sum(vec) * 100, 2) if vec else None


def _probs_map(raw, top_n=None):
    """比分/总进球概率 dict -> JSON 安全的定长小数 dict; top_n 只留概率最高的前 N 项。"""
    if not isinstance(raw, dict) or not raw:
        return None
    items = []
    for k, v in raw.items():
        if isinstance(v, bool):
            continue
        try:
            value = float(v)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(value):
            items.append((str(k), round(value, 6)))
    if not items:
        return None
    if top_n:
        items.sort(key=lambda kv: kv[1], reverse=True)
        items = items[:top_n]
    return dict(items)


class ProbState:
    """单场比赛的统一概率状态容器 (只写不读)。"""

    VERSION = 'p1'  # 概率状态契约版本（非引擎版本 ENGINE_VERSION）

    def __init__(self, match_num=None):
        self._d = {
            'version': self.VERSION,
            'match_num': match_num,
            'had': {
                # 市场锚之前的模型融合态
                'model_pre_anchor': None,
                # 市场锚态 (Shin 隐含概率) 与锚的模型权重 λ
                'market_anchor': None,
                'anchor_lambda_model': None,
                'anchor_fav_dir': None,
                # 规则应用后的最终概率态 (规则只改方向, 不改概率)
                'final': None,
                'final_argmax_dir': None,
                'decided_dir': None,
                # A/B 影子: 融合后平局校准前后 (纯写入, 不参与任何计算)
                #   用于前向验证"源级校准 + 融合后校准"是否重复叠加
                'draw_calib_in': None,
                'draw_calib_out': None,
                # E 方案: 四源概率快照 (纯写入, 从今天起每场开始积累逐源数据)
                #   sources: {market, power, poisson, elo} → [p_w, p_d, p_l]
                #   weights: 融合前四源原始权重 (compute_fuse_weights 输出, 未归一化)
                'sources': None,
                'weights_raw': None,
                # E 方案: Dirichlet 后验 95% 可信区间 [w_lo, w_hi] × [d_lo, d_hi] × [l_lo, l_hi]
                #   以及有效样本数 n_eff (从四源间离散度估算)
                # B-P0-1: posterior_ci 与最终概率对齐 (final ∈ ci_95 恒成立);
                #   posterior_ci_at_fusion 保留融合时点口径仅供溯源。
                'posterior_ci': None,
                'posterior_ci_at_fusion': None,
            },
            'rules': [],
            'hhad': {
                'matrix_probs': None,
                'matrix_argmax_dir': None,
                'post_draw_calib_probs': None,
                'final_probs': None,
                'final_argmax_dir': None,
                # A/B 影子: 未做"HHAD可靠性降权"的同口径概率 (纯写入, 不参与生产输出)
                #   仅当可靠性降权触发时与 final_probs 不同; 未触发时两者相同
                'final_probs_no_pull': None,
                'final_argmax_dir_no_pull': None,
                # E 方案: HHAD 三源快照 (shin/power/poisson_cal, 纯写入)
                'matrix_sources': None,
            },
            'plays': {
                'score': None,
                'total_goals': None,
                'half_full': None,
                'goals': None,
                # A/B 影子: λ 在 TTG 修正前/后/在线偏差后的取值 (纯写入)
                'lambda_stages': None,
            },
        }

    # ---------- HAD ----------
    def set_had_probs(self, stage, probs):
        """记录 HAD 三向概率快照: model_pre_anchor / market_anchor / final。"""
        if stage not in (_STAGE_MODEL, _STAGE_ANCHOR, _STAGE_FINAL):
            return
        vec = _vec(probs)
        self._d['had'][stage] = vec
        if stage == _STAGE_FINAL:
            self._d['had']['final_argmax_dir'] = _dir_of(_DIRS, _argmax(vec))

    def set_had_anchor(self, lambda_model=None, fav_dir=None):
        """记录市场锚参数 (λ 与锚的热门方向)。"""
        self._d['had']['anchor_lambda_model'] = _r(lambda_model)
        self._d['had']['anchor_fav_dir'] = fav_dir

    def set_had_draw_calib(self, pre, post):
        """纯写入: 融合后平局校准的输入/输出概率 (A/B 影子, 不参与计算)。"""
        self._d['had']['draw_calib_in'] = _vec(pre)
        self._d['had']['draw_calib_out'] = _vec(post)

    def set_had_decided(self, idx, dirs=_DIRS):
        """记录最终主推方向 (规则应用后的结论)。"""
        self._d['had']['decided_dir'] = _dir_of(dirs, idx)

    # ---------- E 方案: 四源快照 + 后验不确定性 ----------
    def set_had_sources(self, sources_dict, weights_raw=None):
        """纯写入 HAD 四源概率快照。

        sources_dict: {'market':[w,d,l], 'power':[w,d,l], 'poisson':[w,d,l], 'elo':[w,d,l]}
        weights_raw:  compute_fuse_weights 原始输出 (未归一化), 保留作后续分析
        """
        if not sources_dict:
            return
        out = {}
        for k in ('market', 'power', 'poisson', 'elo'):
            if k in sources_dict:
                out[k] = _vec(sources_dict[k])
        if out:
            self._d['had']['sources'] = out
        if weights_raw is not None:
            self._d['had']['weights_raw'] = _vec(weights_raw, nd=4)

    def set_had_posterior_ci(self, ci_dict, at_fusion=False):
        """纯写入 Dirichlet 后验 95% 可信区间。

        ci_dict: {
          'ci': [[w_lo,w_hi], [d_lo,d_hi], [l_lo,l_hi]],  # 95% CI (三向)
          'n_eff': float,                                  # 有效样本数 (四源间离散度估算)
          'method': str,                                   # 生成方法描述
        }
        at_fusion: True=融合时点口径 (posterior_ci_at_fusion, 仅溯源);
                   False=与最终概率对齐口径 (posterior_ci)。
        """
        if not ci_dict:
            return
        ci = ci_dict.get('ci')
        key = 'posterior_ci_at_fusion' if at_fusion else 'posterior_ci'
        if ci and len(ci) == 3:
            cleaned = [[_r(lo), _r(hi)] for lo, hi in ci]
            self._d['had'][key] = {
                'ci_95': cleaned,
                'n_eff': _r(ci_dict.get('n_eff'), 2),
                'method': ci_dict.get('method') or 'dirichlet_from_sources',
            }

    # ---------- 规则 ----------
    def record_rule(self, name, before_idx, after_idx, reason=None,
                    stage='had', dirs=_DIRS, extra=None):
        """记录一次规则覆盖: 覆盖前方向 / 覆盖后方向 / 原因。"""
        self._d['rules'].append({
            'name': name,
            'stage': stage,
            'before_idx': before_idx,
            'after_idx': after_idx,
            'before_dir': _dir_of(dirs, before_idx),
            'after_dir': _dir_of(dirs, after_idx),
            'reason': reason,
            'extra': extra if isinstance(extra, dict) else None,
        })

    # ---------- HHAD ----------
    def set_hhad_matrix(self, probs):
        """记录让球矩阵原始概率 (三源融合前)。"""
        vec = _vec(probs)
        self._d['hhad']['matrix_probs'] = vec
        self._d['hhad']['matrix_argmax_dir'] = _dir_of(_HHAD_DIRS, _argmax(vec))

    def set_hhad_matrix_sources(self, sources_dict):
        """纯写入 HHAD 源概率快照 (shin/power/poisson_cal/elo/line_prior)。

        B-P0-2: 白名单补齐 elo 与 line_prior, 避免管线已算出的第 4 源与
        让球线历史先验被静默丢弃 (纯记录, 不影响任何计算)。
        """
        if not sources_dict:
            return
        out = {}
        for k in ('shin', 'power', 'poisson', 'elo', 'line_prior'):
            if k in sources_dict:
                out[k] = _vec(sources_dict[k])
        if out:
            self._d['hhad']['matrix_sources'] = out

    def set_hhad_post_draw_calib(self, probs):
        """记录融合后让球平局校准的概率。"""
        self._d['hhad']['post_draw_calib_probs'] = _vec(probs)

    def set_hhad_final(self, probs, idx=None):
        """记录 HHAD 最终概率与主推方向。"""
        vec = _vec(probs)
        self._d['hhad']['final_probs'] = vec
        self._d['hhad']['final_argmax_dir'] = _dir_of(
            _HHAD_DIRS, idx if idx is not None else _argmax(vec))

    def set_hhad_final_no_pull(self, probs, idx=None):
        """A/B 影子: 记录"未做可靠性降权"的 HHAD 概率与方向 (只写, 不影响生产输出)。"""
        vec = _vec(probs)
        self._d['hhad']['final_probs_no_pull'] = vec
        self._d['hhad']['final_argmax_dir_no_pull'] = _dir_of(
            _HHAD_DIRS, idx if idx is not None else _argmax(vec))

    # ---------- 其余四玩法 ----------
    def set_score(self, scores):
        """记录比分玩法状态 (概率口径 wdl / 方向 / 盘口线)。"""
        if not scores:
            return
        top3 = scores.get('top3_filtered') or []
        wdl_pct = scores.get('poisson_wdl')
        wdl = [x / 100.0 for x in wdl_pct] if wdl_pct else None
        self._d['plays']['score'] = {
            'wdl': _vec(wdl),
            'wdl_argmax_dir': _dir_of(_DIRS, _argmax(wdl)),
            'main_dir': scores.get('main_dir'),
            'high_dir': scores.get('high_dir'),
            'judge_basis': 'probability_gt_50',
            'judge_line': _r(scores.get('market_gl'), 3),
            'over_main_pct': _r(scores.get('over_main'), 1),
            'top3': [[str(a), _r(b, 1)] for a, b in top3][:3],
            # P2: 比分矩阵前 20 个比分概率 (只写, 供预测快照/回测落库)
            'probs': _probs_map(scores.get('all_probs'), 20),
        }

    def set_total_goals(self, total_goals_pred):
        """记录总进球玩法状态。"""
        if not total_goals_pred:
            return
        probs = total_goals_pred.get('probs') or {}
        self._d['plays']['total_goals'] = {
            'main': total_goals_pred.get('main'),
            'top3': total_goals_pred.get('top3'),
            'probs_sum_pct': round(sum(probs.values()) * 100, 2) if probs else None,
            'fusion_weight': _r(total_goals_pred.get('fusion_weight'), 3),
            # P2: 总进球完整档位概率 (只写, 供预测快照/回测落库)
            'probs': _probs_map(probs),
            # 改进3: 尾部门控标记 (只写审计快照)
            'tail_gate_applied': bool(total_goals_pred.get('tail_gate_applied', False)),
        }

    def set_half_full(self, half_full):
        """记录半全场玩法状态 (含全场方向)。"""
        if not half_full:
            return
        probs = half_full.get('probs') or {}
        main = str(half_full.get('main') or '')
        main_key = main.split('(')[0]
        ft_dir = main_key[1] if len(main_key) >= 2 else None
        self._d['plays']['half_full'] = {
            'main': half_full.get('main'),
            'top3': half_full.get('top3'),
            'ft_dir': ft_dir,
            'probs_sum_pct': round(sum(probs.values()) * 100, 2) if probs else None,
            # P2: 半全场九格完整概率 (只写, 供预测快照/回测落库; 之前只留 main/top3)
            'probs': _probs_map(probs),
        }

    def set_goals(self, goals):
        """记录进球预期玩法状态 (期望口径)。"""
        if not goals:
            return
        self._d['plays']['goals'] = {
            'over_under': goals.get('over_under'),
            'over_under_basis': goals.get('over_under_basis'),
            'over_under_line': _r(goals.get('over_under_line'), 3),
            'over_under_expected': _r(goals.get('over_under_expected'), 2),
            'over_under_by_expected': goals.get('over_under_by_expected'),
            'xg_source': goals.get('xg_source'),
            'using_xg': goals.get('using_xg'),
        }

    def set_lambda_stages(self, pre_ttg, post_ttg, after_bias, market_goal_line=None):
        """纯写入: λ 链关键节点 (TTG 修正前/后/在线偏差后) 与盘口线。

        用于前向 A/B: 检验总进球 +0.35 加性修正在有/无 O/U 线时是否仍必要。
        pre_ttg/post_ttg/after_bias 均为 (lam_h, lam_a)。
        """
        def _pair(p):
            if not p or len(p) != 2:
                return None
            return [_r(p[0], 4), _r(p[1], 4)]
        self._d['plays']['lambda_stages'] = {
            'pre_ttg': _pair(pre_ttg),
            'post_ttg': _pair(post_ttg),
            'after_bias': _pair(after_bias),
            'market_goal_line': _r(market_goal_line, 3),
        }

    # ---------- 自检 ----------
    def check_state(self):
        """只读自检: 概率和 / argmax / 跨玩法口径冲突。不参与任何计算。"""
        had = self._d['had']
        hhad = self._d['hhad']
        plays = self._d['plays']
        score = plays.get('score') or {}
        goals = plays.get('goals') or {}
        hf = plays.get('half_full') or {}
        tg = plays.get('total_goals') or {}

        had_vec = had.get('final')
        had_idx = _argmax(had_vec)
        score_wdl_idx = _argmax(score.get('wdl'))
        hhad_vec = hhad.get('final_probs')
        hhad_idx = _argmax(hhad_vec)
        hhad_matrix_idx = _argmax(hhad.get('matrix_probs'))

        prob_sum = {
            'HAD': _sum_pct(had_vec),
            'HHAD': _sum_pct(hhad_vec),
            'HHAD_matrix': _sum_pct(hhad.get('matrix_probs')),
            'score_wdl': _sum_pct(score.get('wdl')),
            'total_goals': tg.get('probs_sum_pct'),
            'half_full': hf.get('probs_sum_pct'),
        }

        argmax = {
            'HAD': _dir_of(_DIRS, had_idx),
            'HAD_decided': had.get('decided_dir'),
            'score_wdl': _dir_of(_DIRS, score_wdl_idx),
            'HHAD': _dir_of(_HHAD_DIRS, hhad_idx),
            'HHAD_matrix': _dir_of(_HHAD_DIRS, hhad_matrix_idx),
            'half_full_FT': hf.get('ft_dir'),
        }

        conflicts = []
        if had_idx is not None and score_wdl_idx is not None and had_idx != score_wdl_idx:
            conflicts.append({
                'type': 'HAD_vs_score_wdl_dir',
                'detail': f"HAD主推基于融合概率{argmax['HAD']}, 比分矩阵wdl为{argmax['score_wdl']}",
            })
        # 让球盘口不同(HHAD vs HAD)方向不必一致, 不记为冲突;
        # 但同一让球盘口下"矩阵原始"与"最终"方向不同, 属阶段口径差异, 需显式记录
        if hhad_idx is not None and hhad_matrix_idx is not None and hhad_idx != hhad_matrix_idx:
            conflicts.append({
                'type': 'HHAD_final_vs_matrix',
                'detail': (f"让球矩阵原始{argmax['HHAD_matrix']} → "
                           f"校准/融合后{argmax['HHAD']}"),
            })
        if hf.get('ft_dir') and had.get('decided_dir') and hf['ft_dir'] != had['decided_dir']:
            conflicts.append({
                'type': 'half_full_FT_vs_HAD_dir',
                'detail': f"半全场全场方向{hf['ft_dir']} vs HAD主推{had['decided_dir']}",
            })
        if score.get('main_dir') and goals.get('over_under') \
                and score['main_dir'] != goals['over_under']:
            conflicts.append({
                'type': 'score_OU_vs_goals_OU',
                'detail': (f"比分口径(概率判断){score['main_dir']} vs "
                           f"总进球口径(期望判断){goals['over_under']}"),
            })
        if had.get('final_argmax_dir') and had.get('decided_dir') \
                and had['final_argmax_dir'] != had['decided_dir']:
            conflicts.append({
                'type': 'HAD_dir_vs_prob_argmax',
                'detail': f"主推{had['decided_dir']} vs 概率argmax{had['final_argmax_dir']} (规则覆盖)",
            })

        recorded = [k for k, v in plays.items() if v]
        return {
            'prob_sum_pct': prob_sum,
            'argmax': argmax,
            'conflicts': conflicts,
            'rules_applied': len(self._d['rules']),
            'plays_recorded': sorted(recorded),
            'complete': len(recorded) == len(plays),
        }

    def to_dict(self, with_self_check=True):
        out = copy.deepcopy(self._d)
        if with_self_check:
            out['self_check'] = self.check_state()
        # 硬约束: 输出必须是合法标准 JSON (禁止 NaN/Infinity 静默流出)
        json.dumps(out, allow_nan=False, ensure_ascii=False)
        return out


def _parse_pct_vec(text):
    """'46%/27%/26%' → [0.46,0.27,0.26]; 严格校验, 失败 None。"""
    if not text:
        return None
    nums = re.findall(r'([\d.]+)\s*%', str(text))
    return normalize_pct_triple(nums)


def _parse_wdl_vec(text):
    """'49.4/25.6/25.0' → [0.494,0.256,0.25]; 严格校验, 失败 None。"""
    if not text:
        return None
    try:
        parts = [float(x) for x in str(text).split('/')]
    except (TypeError, ValueError, OverflowError):
        return None
    return normalize_pct_triple(parts)


def _parse_top3(text):
    """'1-1:11.5 1-0:11.1' → [['1-1',11.5],['1-0',11.1]]。"""
    out = []
    for s, p in re.findall(r'(\S+?)\s*:\s*([\d.]+)\s*%?', str(text or '')):
        out.append([s, _r(float(p), 1)])
    return out or None


def reconstruct_from_result(match_num, result):
    """从历史 pred 的 result dict 重建 prob_state (只用于存量文件回看)。

    只填 pred 中实际存过的值; pred 未存储的一律 None (市场锚概率、
    HHAD 平局校准中间态、总进球/半全场完整概率和), 不做任何估算。
    精度说明: HAD.p 为 0 位小数百分比, wdl 为 1 位小数百分比。
    """
    st = ProbState(match_num)
    st._d['source'] = 'reconstructed_from_pred'
    had = result.get('HAD') or {}
    if had.get('had_open'):
        mf = had.get('market_first') or {}
        if mf.get('model_probs_pre'):
            st.set_had_probs('model_pre_anchor', mf['model_probs_pre'])
        lam = None
        for pol in (mf.get('policies') or []):
            m = re.match(r'市场锚λ=(\d+(?:\.\d+)?)', str(pol))
            if m:
                lam = float(m.group(1))
        st.set_had_anchor(lambda_model=lam, fav_dir=mf.get('fav_dir'))
        final = _parse_pct_vec(had.get('p'))
        if final:
            st.set_had_probs('final', final)
        if had.get('dir') in _DIRS:
            st._d['had']['decided_dir'] = had['dir']
        # 规则覆盖 (由 flags + policies 文本还原)
        flags = result.get('v611_flags') or {}
        policies = [str(x) for x in (mf.get('policies') or [])]
        # 存量文件无 prob_argmax_dir 字段时, 回退到最终概率 argmax
        # (规则只改方向不改概率, 覆盖前方向 = final argmax)
        pa_dir = had.get('prob_argmax_dir') or st._d['had'].get('final_argmax_dir')
        di = _DIRS.index(had['dir']) if had.get('dir') in _DIRS else None
        if flags.get('deviation_gated'):
            bi = _DIRS.index(pa_dir) if pa_dir in _DIRS else None
            st.record_rule('had_deviation_gated', bi, di,
                           next((x for x in policies if '偏离不足' in x), None))
        if flags.get('lowconf_fallback'):
            bi = _DIRS.index(pa_dir) if pa_dir in _DIRS else None
            st.record_rule('had_lowconf_fallback', bi, di,
                           next((x for x in policies if '低置信' in x), None))

    hh = result.get('HHAD') or {}
    mat = _parse_wdl_vec(hh.get('poisson'))
    if mat:
        st.set_hhad_matrix(mat)
    fin = _parse_pct_vec(hh.get('p'))
    if fin:
        st.set_hhad_final(fin)

    sc = result.get('score') or {}
    if sc.get('wdl'):
        wdl = _parse_wdl_vec(sc.get('wdl'))
        st._d['plays']['score'] = {
            'wdl': wdl,
            'wdl_argmax_dir': _dir_of(_DIRS, _argmax(wdl)),
            'main_dir': sc.get('main_dir'),
            'high_dir': sc.get('high_dir'),
            'judge_basis': sc.get('judge_basis') or 'probability_gt_50',
            'judge_line': _r(sc.get('judge_line'), 3),
            'over_main_pct': _r(sc.get('over_main'), 1),
            'top3': _parse_top3(sc.get('top3')),
        }
    tg = result.get('total_goals') or {}
    if tg.get('main'):
        st._d['plays']['total_goals'] = {
            'main': tg.get('main'), 'top3': tg.get('top3'),
            'probs_sum_pct': None, 'fusion_weight': None,
        }
    hf = result.get('half_full') or {}
    if hf.get('main'):
        main_key = str(hf['main']).split('(')[0]
        st._d['plays']['half_full'] = {
            'main': hf.get('main'), 'top3': hf.get('top3'),
            'ft_dir': main_key[1] if len(main_key) >= 2 else None,
            'probs_sum_pct': None,
            # 展示层 result['half_full'] 不含九格概率, 重建时保持 None (缺失不估算)
            'probs': None,
        }
    st.set_goals(result.get('goals') or {})
    return st


def check_state(payload):
    """对 to_dict() 的结果做同样的只读自检 (供看板/报告复用)。

    入参为 result['prob_state'] 这类纯数据 dict, 不涉及任何计算路径。
    """
    if not payload:
        return None
    st = ProbState(payload.get('match_num'))
    d = st._d
    for k in ('had', 'hhad'):
        if isinstance(payload.get(k), dict):
            d[k].update(copy.deepcopy(payload[k]))
    for k in d['plays']:
        if (payload.get('plays') or {}).get(k) is not None:
            d['plays'][k] = copy.deepcopy(payload['plays'][k])
    d['rules'] = copy.deepcopy(payload.get('rules') or [])
    return st.check_state()
