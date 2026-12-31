"""engine.lambda_model — λ(进球期望)计算链

从 v215_e2e.py `predict_match` Step 6 迁入，行为完全一致。
拆为两步：
  load_team_context — 球队上下文装配（历史库/外部数据，IO 经 conn_fn/xg_fn 注入）
  compute_lambdas   — 纯计算：xG/实际进球 → λ、PPDA 修正、主场优势、
                      近况修正、市场 O/U 校准

说明: 联赛常量字典由调用方注入，未注入时退化为空字典（走原有默认值分支）。
"""
from engine.bayesian_config import load_bayesian_params
from engine.stats import bayesian_shrinkage, shrink_to_prior
from engine.xg import classify_xg_source, xg_source_label


def _variants(team_variants_fn, name):
    """队名变体查询; 未注入时退化为 [name]"""
    if team_variants_fn is None:
        return [name]
    try:
        return team_variants_fn(name)
    except Exception:
        return [name]


def load_team_context(sp, home_form='', away_form='',
                      home_form_cache=None, away_form_cache=None,
                      conn_fn=None, team_variants_fn=None, xg_fn=None,
                      decay_form_fn=None, mu=None, upgrades=None):
    """装配球队上下文 (历史库统计/Elo/xG/近况)

    参数:
      sp: 单场数据字典
      home_form / away_form: 当前近况串 (历史库补全时可被覆盖)
      home_form_cache / away_form_cache: 上方已算好的指数衰减近况
      conn_fn: 历史库取连接函数 (缺省视为无库)
      team_variants_fn: 队名变体函数
      xg_fn: (team, date, league) -> xG 统计 dict|None
      decay_form_fn: 指数衰减近况函数
      mu / upgrades: 运行时参数

    返回 dict:
      home_stats / away_stats / hist_elo_h / hist_elo_a /
      xg_home / xg_away / xg_data /
      home_form / away_form / home_form_cache / away_form_cache
    """
    shuju = sp.get('shuju') or {}
    home_name = sp.get('home', '')
    away_name = sp.get('away', '')
    home_stats = None
    away_stats = None
    for k, v in shuju.items():
        if k.startswith('stats_'):
            name = k.replace('stats_', '')
            if name in home_name or home_name in name:
                home_stats = v
            elif name in away_name or away_name in name:
                away_stats = v

    # Bug3修复: 无外部数据时, 从历史库获取球队统计
    if not home_stats or not away_stats:
        _conn = conn_fn() if conn_fn else None
        if _conn:
            _c = _conn.cursor()
            try:
                _md = sp.get('match_date', '9999')

                if not home_stats:
                    # Ultra 7.6: 队名别名变体IN查询 (修复队名割裂)
                    # 取"上一场结束之后"的滚动窗口: *_post 含该场赛果, 正好等于本场赛前状态;
                    # 取 *_pre 会漏掉上一场结果。严格 match_date < 本场, 同日多场按场次ID定序。
                    _hv = _variants(team_variants_fn, home_name)
                    _ph = ','.join(['?'] * len(_hv))
                    _c.execute(f'''SELECT avg_gf_overall_post, avg_ga_overall_post, games_total_post,
                                      form_wr_post, form_string_post
                                  FROM team_rolling_stats
                                  WHERE team_name IN ({_ph}) AND match_date < ?
                                    AND avg_gf_overall_post IS NOT NULL
                                  ORDER BY match_date DESC, sporttery_match_id DESC LIMIT 1''', (*_hv, _md))
                    _row = _c.fetchone()
                    if _row and _row[0] is not None:
                        home_stats = {'avg_gf': _row[0], 'avg_ga': _row[1], 'games': _row[2],
                                      'form_wr': _row[3] or 0.5, 'form_string': _row[4] or ''}
                        print(f"  [历史库] {home_name} 统计: 场均进{_row[0]:.1f}/失{_row[1]:.1f} {_row[2]}场 胜率{_row[3]:.2f}")

                if not away_stats:
                    _av = _variants(team_variants_fn, away_name)
                    _ph = ','.join(['?'] * len(_av))
                    _c.execute(f'''SELECT avg_gf_overall_post, avg_ga_overall_post, games_total_post,
                                      form_wr_post, form_string_post
                                  FROM team_rolling_stats
                                  WHERE team_name IN ({_ph}) AND match_date < ?
                                    AND avg_gf_overall_post IS NOT NULL
                                  ORDER BY match_date DESC, sporttery_match_id DESC LIMIT 1''', (*_av, _md))
                    _row = _c.fetchone()
                    if _row and _row[0] is not None:
                        away_stats = {'avg_gf': _row[0], 'avg_ga': _row[1], 'games': _row[2],
                                      'form_wr': _row[3] or 0.5, 'form_string': _row[4] or ''}
                        print(f"  [历史库] {away_name} 统计: 场均进{_row[0]:.1f}/失{_row[1]:.1f} {_row[2]}场 胜率{_row[3]:.2f}")
            except Exception as e:
                print(f"  [历史库] 球队统计查询失败: {e}")

    # Bug3修复: 同时获取Elo评级 (用于第4源概率)
    _hist_elo_h = None
    _hist_elo_a = None
    _conn = conn_fn() if conn_fn else None
    if _conn:
        _c = _conn.cursor()
        try:
            _md = sp.get('match_date', '9999')
            _hv = _variants(team_variants_fn, home_name)
            _av = _variants(team_variants_fn, away_name)
            _phh = ','.join(['?'] * len(_hv))
            _pha = ','.join(['?'] * len(_av))
            # 取"上一场比赛结束后"的 Elo: elo_post 是上一场赛后的状态, 正好等于本场赛前值;
            # 不能用 elo_rating(=该场赛前值), 否则会漏掉上一场赛果。严格 match_date < 本场,
            # 同一天多场不会被取到(整日排除), 跨赛季断档则沿用最近一场的赛后值。
            _c.execute(f'''SELECT elo_post FROM team_elo_history
                          WHERE team_name IN ({_phh}) AND match_date < ? AND elo_post IS NOT NULL
                          ORDER BY match_date DESC, sporttery_match_id DESC LIMIT 1''', (*_hv, _md))
            _row = _c.fetchone()
            if _row:
                _hist_elo_h = _row[0]
            _c.execute(f'''SELECT elo_post FROM team_elo_history
                          WHERE team_name IN ({_pha}) AND match_date < ? AND elo_post IS NOT NULL
                          ORDER BY match_date DESC, sporttery_match_id DESC LIMIT 1''', (*_av, _md))
            _row = _c.fetchone()
            if _row:
                _hist_elo_a = _row[0]
            if _hist_elo_h and _hist_elo_a:
                print(f"  [历史库] Elo: {home_name}={_hist_elo_h:.0f} vs {away_name}={_hist_elo_a:.0f}")
        except Exception as e:
            print(f"  [历史库] Elo查询失败: {e}")

    # Bug3修复: 无外部近况数据时, 从历史库form_string补充
    if not home_form and home_stats and home_stats.get('form_string'):
        home_form = home_stats['form_string']
        home_form_cache = decay_form_fn(home_form, decay_rate=0.15, mu=mu, upgrades=upgrades) if decay_form_fn else None
        print(f"  [历史库] {home_name} 近况: {home_form}")
    if not away_form and away_stats and away_stats.get('form_string'):
        away_form = away_stats['form_string']
        away_form_cache = decay_form_fn(away_form, decay_rate=0.15, mu=mu, upgrades=upgrades) if decay_form_fn else None
        print(f"  [历史库] {away_name} 近况: {away_form}")

    # Ultra 8.0: 获取 xG/xGA 数据 (替代实际进球, 降低运气噪声)
    _md_xg = sp.get('match_date', '9999')
    _lg_xg = sp.get('league', '')
    _xg_home = xg_fn(home_name, _md_xg, _lg_xg) if xg_fn else None
    _xg_away = xg_fn(away_name, _md_xg, _lg_xg) if xg_fn else None
    _xg_data = None
    if _xg_home:
        _home_xg_label = xg_source_label(classify_xg_source(home=_xg_home))
        _ppda_str = f", PPDA={_xg_home.get('avg_ppda', '?')}, 压迫={_xg_home.get('pressure_index', '?')}" if _xg_home.get('avg_ppda') is not None else ""
        print(f"  [xG] {home_name}: {_home_xg_label}进{_xg_home['avg_xg_for']}/失{_xg_home['avg_xg_against']} "
              f"(n={_xg_home['n_games']}, 质量={_xg_home['cv_quality']}, 超额={_xg_home['overperformance']:+.2f}{_ppda_str})")
    if _xg_away:
        _away_xg_label = xg_source_label(classify_xg_source(home=_xg_away))
        _ppda_str = f", PPDA={_xg_away.get('avg_ppda', '?')}, 压迫={_xg_away.get('pressure_index', '?')}" if _xg_away.get('avg_ppda') is not None else ""
        print(f"  [xG] {away_name}: {_away_xg_label}进{_xg_away['avg_xg_for']}/失{_xg_away['avg_xg_against']} "
              f"(n={_xg_away['n_games']}, 质量={_xg_away['cv_quality']}, 超额={_xg_away['overperformance']:+.2f}{_ppda_str})")
    if _xg_home and _xg_away:
        _xg_data = {
            'home': _xg_home,
            'away': _xg_away,
            'cv_quality_avg': round((_xg_home['cv_quality'] + _xg_away['cv_quality']) / 2, 3),
        }

    return {
        'home_stats': home_stats,
        'away_stats': away_stats,
        'hist_elo_h': _hist_elo_h,
        'hist_elo_a': _hist_elo_a,
        'xg_home': _xg_home,
        'xg_away': _xg_away,
        'xg_data': _xg_data,
        'home_form': home_form,
        'away_form': away_form,
        'home_form_cache': home_form_cache,
        'away_form_cache': away_form_cache,
    }


def _ratio_shrink(value, base, n, k):
    """把 value/base 的比率向 1 收缩; value 缺失、base 非法或 n<=0 时返回 1.0。

    B-P1-2: 与 bayesian_shrinkage 共用 shrink_to_prior (同一"向先验收缩"工具)。
    """
    if value is None or not base or base <= 0 or n <= 0:
        return 1.0
    return shrink_to_prior(value / base, 1.0, n, k)


def opponent_adjusted_lambdas(xg_home, xg_away, league_avg_gf=1.3,
                              k=None, small_sample_k=None):
    """对手强度调整的 λ 估计 (攻防指数乘法模型)

    旧口径: λ_h = (本队xG进 + 对手xG失)/2 —— 对强弱对手同权, 且把"攻"与
    "对手防"简单平均, 强弱信号被互相稀释。

    新口径: λ_h = base × 攻击_h × 防守_a
        base    = 联赛单队场均进球 (league_avg_gf)
        攻击_h  = avg_xg_for_h / base, 向 1 收缩 (k=8)
        防守_a  = avg_xg_against_a / base, 向 1 收缩 (k=8)
    小样本 (n<3) 收缩强度 k 放大到 30, 沿用 Ultra 13.11 的降权口径。

    回测 (5,876 场 / 11,752 队次, 2025-01-01~2026-11-08):
      Poisson NLL 0.9113→0.9065, MAE 0.9628→0.9587, RPS 0.2251→0.2221

    返回 (lam_h, lam_a, detail)
    """
    _shrink_cfg = load_bayesian_params()['lambda_shrink']
    if k is None:
        k = float(_shrink_cfg['ratio_k'])
    if small_sample_k is None:
        small_sample_k = float(_shrink_cfg['ratio_small_sample_k'])
    base = league_avg_gf if league_avg_gf and league_avg_gf > 0 else 1.3
    n_h = int(xg_home.get('n_games') or 0)
    n_a = int(xg_away.get('n_games') or 0)
    k_h = small_sample_k if n_h < 3 else k
    k_a = small_sample_k if n_a < 3 else k

    atk_h = _ratio_shrink(xg_home.get('avg_xg_for'), base, n_h, k_h)
    def_h = _ratio_shrink(xg_home.get('avg_xg_against'), base, n_h, k_h)
    atk_a = _ratio_shrink(xg_away.get('avg_xg_for'), base, n_a, k_a)
    def_a = _ratio_shrink(xg_away.get('avg_xg_against'), base, n_a, k_a)

    lam_h = base * atk_h * def_a
    lam_a = base * atk_a * def_h
    return lam_h, lam_a, {
        'base': round(base, 4),
        'attack_h': round(atk_h, 4), 'defense_h': round(def_h, 4),
        'attack_a': round(atk_a, 4), 'defense_a': round(def_a, 4),
        'k_h': k_h, 'k_a': k_a,
        'n_h': n_h, 'n_a': n_a,
        'small_sample': bool(k_h > k or k_a > k),
    }


def compute_lambdas(sp, home_stats, away_stats, xg_home=None, xg_away=None,
                    home_form_cache=None, away_form_cache=None,
                    p1_w=0.0, p1_l=0.0, had_min_idx=1, market_goal_line=None,
                    league_avg_gf_map=None, league_home_adv=None,
                    league_avg_goals_map=None):
    """λ 计算 (Step 6)

    返回: (lam_h, lam_a, ppda_stab_factor, notes, flags)
      notes: 需追加到 v611_notes 的文案
      flags: 需合并到 v611_flags 的标记
    """
    _LGF = league_avg_gf_map or {}
    _LHA = league_home_adv or {}
    _LAG = league_avg_goals_map or {}
    notes = []
    flags = {}
    ppda_stab_factor = 0.0
    lam_h = lam_a = 0.0

    if home_stats and away_stats:
        if xg_home and xg_away:
            # Ultra 8.0: 使用 xG/xGA 替代实际进球 (降低运气噪声)
            # xG 过滤了折射、乌龙等运气成分, 更稳定地反映球队真实实力
            # Ultra 20.0: 改为对手强度调整的攻防乘法模型
            #   旧: (本队xG进 + 对手xG失)/2 —— 强弱对手同权, 信号被平均稀释
            #   新: base × 攻击_本队 × 防守_对手 (比率向1收缩)
            #   回测 5,876 场: NLL 0.9113→0.9065, RPS 0.2251→0.2221
            league = sp.get('league', '')
            LEAGUE_AVG_GF = _LGF.get(league, 1.3)
            lam_h, lam_a, _xg_detail = opponent_adjusted_lambdas(
                xg_home, xg_away, LEAGUE_AVG_GF)
            flags['xg_opponent_adjusted'] = True
            # 优化① (Ultra 13.11): xG小样本(n<3)收缩强度k放大 8→30
            # n=1时比率权重从 1/9≈11% 压到 1/31≈3%, 单场漂亮数据不再能拉动λ
            # 260816实证: 026客队n=1(xG1.47/失0球), 旧k下λ_a仍被拉高, 模型偏客胜
            # 与市场主胜51%反向; k=30后向联赛均值(1.3)充分回归, 以市场信号为主
            if _xg_detail['small_sample']:
                flags['xg_small_sample'] = True
                _ss_parts = []
                if _xg_detail['k_h'] > 8:
                    _ss_parts.append(f"主队n={_xg_detail['n_h']}")
                if _xg_detail['k_a'] > 8:
                    _ss_parts.append(f"客队n={_xg_detail['n_a']}")
                notes.append(f"xG小样本降权({'+'.join(_ss_parts)}): 收缩k=30+cv_quality按n/3打折, λ向联赛均值回归")
                print(f"  [xG] ⚠️ 小样本降权: {'/'.join(_ss_parts)} <3场, 收缩k=8→30, cv_quality按n/3打折")
            # xG超额修正: 超额表现(实际>xG)不可持续, 适度回调
            # Ultra 7.7: 超额>+0.5 视为强回归信号, 加大回调力度
            if xg_home['overperformance'] > 0.3:
                _adj = min(0.10, xg_home['overperformance'] * 0.05)
                # 超额>+0.5: 回归风险高, 额外增加5%回调
                if xg_home['overperformance'] > 0.5:
                    _adj += 0.05
                lam_h *= (1 - _adj)
            if xg_away['overperformance'] > 0.3:
                _adj = min(0.10, xg_away['overperformance'] * 0.05)
                # 超额>+0.5: 回归风险高, 额外增加5%回调
                if xg_away['overperformance'] > 0.5:
                    _adj += 0.05
                lam_a *= (1 - _adj)

            # Ultra 9.0: PPDA压迫强度修正
            # 数据分析: 高压球队(PPDA<7)场均xG=1.90, 低压球队(PPDA>14)场均xG=1.47
            # 压迫强度差越大, 强队xG提升越多, 弱队xG下降
            # 调整公式: adj = ppda_diff * sensitivity * stability_factor
            #   - ppda_diff > 0: 主队压迫更强 → 主队xG↑, 客队xG↓
            #   - 有界调整 ±8%, 避免过度修正
            _ppda_h = xg_home.get('avg_ppda')
            _ppda_a = xg_away.get('avg_ppda')
            _ppda_stab_h = xg_home.get('ppda_stability', 0.5)
            _ppda_stab_a = xg_away.get('ppda_stability', 0.5)
            if _ppda_h is not None and _ppda_a is not None:
                # PPDA差: 正值=主队压迫更强(PPDA更低)
                _ppda_diff = _ppda_a - _ppda_h
                # 灵敏度系数: 每单位PPDA差调整0.4% (经验值)
                _ppda_sensitivity = 0.004
                # 稳定性因子: 两队PPDA稳定性的几何平均 (0.3~1.0)
                _stab_factor = (_ppda_stab_h * _ppda_stab_a) ** 0.5
                _stab_factor = max(0.3, min(1.0, _stab_factor))
                ppda_stab_factor = _stab_factor  # Ultra 7.6: 供融合权重使用
                # 计算调整比例 (有界 ±8%)
                _ppda_adj = _ppda_diff * _ppda_sensitivity * _stab_factor
                _ppda_adj = max(-0.08, min(0.08, _ppda_adj))
                if abs(_ppda_adj) > 0.005:
                    lam_h *= (1 + _ppda_adj)
                    lam_a *= (1 - _ppda_adj)
                    _p_label = "高压" if _ppda_diff > 0 else "低压"
                    print(f"  [PPDA] 压迫修正: {_p_label} 主队PPDA={_ppda_h:.1f} vs 客队PPDA={_ppda_a:.1f} "
                          f"→ λ_h{'×' if _ppda_adj > 0 else '÷'}{1+abs(_ppda_adj):.3f} "
                          f"λ_a{'×' if _ppda_adj < 0 else '÷'}{1+abs(_ppda_adj):.3f} "
                          f"(稳定度={_stab_factor:.2f})")
        else:
            # 回退: 基于实际进球数据
            # B-P1-2: 用两队真实统计场次 (games) 的调和平均作为有效样本量;
            # 旧口径把 sample_size 硬编码为 10 (恒定 50% 收缩、系统性压低总进球)。
            # k 由 scripts/backtest_rolling.py OOS 网格 (4/8/12/20) 选定, 配置在
            # predictions/bayesian_params.json → lambda_shrink.fallback_k。
            lam_h = (home_stats['avg_gf'] + away_stats['avg_ga']) / 2
            lam_a = (away_stats['avg_gf'] + home_stats['avg_ga']) / 2
            league = sp.get('league', '')
            LEAGUE_AVG_GF = _LGF.get(league, 1.3)
            _ls_cfg = load_bayesian_params()['lambda_shrink']
            _n_h = home_stats.get('games') or home_stats.get('n_games') or 0
            _n_a = away_stats.get('games') or away_stats.get('n_games') or 0
            if _n_h > 0 and _n_a > 0:
                _n_eff = 2.0 * _n_h * _n_a / (_n_h + _n_a)
            else:
                _n_eff = float(_ls_cfg.get('fallback_default_n', 10.0))
            _k_fb = float(_ls_cfg.get('fallback_k', 10.0))
            lam_h = bayesian_shrinkage(lam_h, _n_eff, LEAGUE_AVG_GF, k=_k_fb)
            lam_a = bayesian_shrinkage(lam_a, _n_eff, LEAGUE_AVG_GF, k=_k_fb)
            flags['lambda_fallback_shrink'] = True
            notes.append(f"λ回退收缩: n_eff={_n_eff:.1f} k={_k_fb:g}")
        # Ultra 1.0: 主场优势用乘除法
        league = sp.get('league', '')
        home_adv = _LHA.get(league, 1.15)
        lam_h *= home_adv
        lam_a /= home_adv
    else:
        # 降级: 从赔率隐含概率推算; 总进球基数优先用联赛场均标定, 其次才用真实市场盘口。
        # 两者都缺失时不再用 2.5 占位 → 显式抛错, 由上层单场隔离记为"跳过"。
        total_goals_base = _LAG.get(sp.get('league', ''))
        if total_goals_base is None:
            total_goals_base = market_goal_line
        if total_goals_base is None:
            raise ValueError(
                f"λ总基数缺失(缺球队统计+缺盘口+联赛无场均标定): league={sp.get('league', '')}"
            )
        if had_min_idx == 0:
            lam_h = total_goals_base * p1_w / (p1_w + p1_l) * 1.1
            lam_a = total_goals_base * p1_l / (p1_w + p1_l) * 0.9
        elif had_min_idx == 2:
            lam_h = total_goals_base * p1_w / (p1_w + p1_l) * 0.9
            lam_a = total_goals_base * p1_l / (p1_w + p1_l) * 1.1
        else:
            lam_h = total_goals_base * 0.45
            lam_a = total_goals_base * 0.45

    # 近况修正 — Ultra 3.0: 复用缓存的form结果
    if home_form_cache:
        h_wr = home_form_cache[0]
        lam_h *= (0.90 + h_wr * 0.25)
    if away_form_cache:
        a_wr = away_form_cache[0]
        lam_a *= (0.90 + a_wr * 0.25)

    # Ultra 6.4: 市场大小球盘口校准总λ (修复总进球系统性偏低)
    # 贝叶斯收缩(k=10→向1.3收缩50%)系统性压低总进球;
    # 市场O/U盘口线是总进球期望的直接定价信号, 此前仅用于大小标签未参与λ。
    # 混合: target = 65%模型 + 35%市场, 等比缩放进而保持主客强弱比例不变
    if market_goal_line and 1.5 <= market_goal_line <= 4.0:
        lam_total_model = lam_h + lam_a
        # O/U盘口≈总进球中位数, 期望≈中位数+0.1 (右偏分布)
        lam_total_market = market_goal_line + 0.1
        lam_total_target = 0.65 * lam_total_model + 0.35 * lam_total_market
        if lam_total_model > 0.3:
            scale = lam_total_target / lam_total_model
            scale = max(0.80, min(1.25, scale))  # 有界缩放, 防止极端
            if abs(scale - 1.0) > 0.02:  # 偏差>2%才调整
                lam_h *= scale
                lam_a *= scale

    return lam_h, lam_a, ppda_stab_factor, notes, flags
