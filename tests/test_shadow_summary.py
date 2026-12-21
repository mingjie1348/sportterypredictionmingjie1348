"""shadow_summary 归一化测试: 注入假报告, 不起子进程。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.shadow_summary as ss


def test_e2e_rows_and_gate_action():
    rows = ss.from_e2e({
        'overall': {'n': 185, 'brier': 0.5637, 'rps': 0.1985, 'ece': 0.059,
                    'reliability': [{}, {'gap': 0.037}]},
        'gate': {'ready': False, 'reason': '只记录: n=185<200'},
    })
    assert len(rows) == 1
    r = rows[0]
    assert r['n'] == 185
    assert '平局偏差 +3.7pp' in r['detail']
    assert r['action'] == '继续积累'


def test_draw_ttg_empty_and_anchor_sample():
    rows = ss.from_draw_ttg({
        'had_draw_calib': {'n': 0, 'verdict': '无可用样本 (等待新字段积累)'},
        'had_market_anchor': {'n': 41, 'dnll': -0.03,
                              'verdict': '样本不足 n=41<1000: 只记录, 不给切换建议'},
        'ttg_with_line': {'n': 0, 'verdict': '无可用样本'},
        'ttg_without_line': {'n': 0, 'verdict': '无可用样本'},
    })
    by = {r['switch']: r for r in rows}
    assert by['HAD平局校准']['action'] == '继续积累'
    assert by['HAD市场锚']['action'] == '继续积累'
    assert by['HAD市场锚']['n'] == 41


def test_rules_use_gate_when_no_ablation_entry():
    rows = ss.from_rules({
        'rules': {'market_anchor': {'n': 41, 'gain': 0.014, 'metric': 'brier'}},
        'gates': {
            'market_anchor': {'enabled': False, 'reason': '样本41<门槛1000',
                              'label': 'HAD 市场锚', 'n': 41, 'gain': 0.014},
            'draw_calib': {'enabled': False, 'reason': '无离线消融统计',
                           'label': '平局校准', 'n': None},
        },
    })
    by = {r['switch']: r for r in rows}
    assert set(by) == {'[门控] HAD 市场锚', '[门控] 平局校准'}
    assert by['[门控] HAD 市场锚']['action'] == '继续积累'
    assert by['[门控] 平局校准']['action'] == '观察'


def test_rules_negative_gain_marks_disable():
    rows = ss.from_rules({
        'rules': {},
        'gates': {'ttg_bias': {'enabled': False, 'label': 'TTG',
                               'reason': '增益 -0.004 <= 0.0 且 CI 不跨0', 'n': 1200}},
    })
    assert rows[0]['action'] == '建议停用(需批准)'
    assert rows[0]['switch'].startswith('[门控] ')


def test_ab_rows_verdict_actions():
    rows = ss.from_shadow_ab({
        'guide_vs_primary': {'n': 186, 'mcnemar_p': 0.4583},
        'guide_verdict': 'discordant 不显著 (p=0.4583): 维持 四档主推',
        'hhad_vs_nopull': {'n': 38, 'mcnemar_p': 0.7266},
        'hhad_nopull_verdict': '样本不足 n=38<50: 只记录, 不上线',
        'hhad_vs_argmax': {'n': 38, 'mcnemar_p': 0.012,
                           'a_rate': 0.42, 'b_rate': 0.55},
    })
    by = {r['switch']: r for r in rows}
    assert by['指南四档主推']['action'] == '维持现状'
    assert by['HHAD可靠性降权']['action'] == '继续积累'
    assert by['HHAD让平覆盖']['action'] == '可提交复核'


def test_selection_and_bayes_rows():
    rows = ss.from_selection({'B': {'n': 109, 'mcnemar_p': 0.63,
                                    'verdict': '不显著: 维持现行星级'}})
    assert rows[0]['n'] == 109 and rows[0]['action'] == '维持现状'
    rows = ss.from_bayes({
        'n': 11510,
        'diffs': {'post_vs_market': {'dbrier': 0.0094,
                                     'dbrier_ci': [0.0075, 0.0112]}},
        'kappa_sweep': {'0.0': {'brier': 0.6237}, '1.0': {'brier': 0.5875}},
        'verdict': {'status': 'market_better', 'text': '市场更优'},
    })
    assert rows[0]['n'] == 11510
    assert '最优κ=1.0' in rows[0]['detail']
    assert rows[0]['action'] == '建议停用(需批准)'


def test_approved_decision_overrides_action_only():
    rows = ss.apply_decisions([
        {'switch': '贝叶斯层级HAD', 'action': '建议停用(需批准)', 'verdict': '市场更优'},
        {'switch': 'HAD市场锚', 'action': '继续积累', 'verdict': '样本不足'},
    ])
    by = {r['switch']: r for r in rows}
    assert by['贝叶斯层级HAD']['action'] == '已停用 (2026-11-22批准)'
    assert by['贝叶斯层级HAD']['verdict'] == '市场更优'
    assert by['HAD市场锚']['action'] == '继续积累'


def test_missing_script_is_reported_not_raised():
    rep, err = ss._run('__no_such_script__.py')
    assert rep is None and '脚本不存在' in err
