"""合并点 1+2 回归测试: domain.textfmt 统一 top3 解析 + result_builder._pool_top 统一池构建

等价性基线: 1798 个生产 top3 字段 (predictions/pred_*.json 的 score/total_goals/half_full)
旧实现 (consistency._top3_sum / verification CRS·TTG 正则) 与新实现零差异 (2027-01-01 扫描)。
"""
import sys

import pytest

sys.path.insert(0, '.')

from domain.textfmt import parse_top3, top3_options, top3_sum
from engine.result_builder import _pool_top


class TestParseTop3:
    """统一解析器: 生产格式 + 历史展示变体 (P2-4)"""

    def test_crs_format(self):
        assert parse_top3('2-1:10.9 2-0:9.6 1-1:8.8') == [
            ('2-1', '10.9'), ('2-0', '9.6'), ('1-1', '8.8')]

    def test_ttg_format_with_pct(self):
        assert parse_top3('3球:23.5% 2球:20.0% 4球:18.7%') == [
            ('3球', '23.5'), ('2球', '20.0'), ('4球', '18.7')]

    def test_hafu_format(self):
        assert parse_top3('胜胜:44.8 平胜:19.6 平平:10.7') == [
            ('胜胜', '44.8'), ('平胜', '19.6'), ('平平', '10.7')]

    def test_paren_variant(self):
        assert parse_top3('2-1(18%)') == [('2-1', '18')]

    def test_fullwidth_colon_variant(self):
        assert parse_top3('2-1：18.5%') == [('2-1', '18.5')]

    def test_ttg_7plus(self):
        assert parse_top3('7+球:5.2%') == [('7+球', '5.2')]

    def test_empty_and_none(self):
        assert parse_top3('') == []
        assert parse_top3(None) == []


class TestTop3Sum:
    """等价旧 presentation.consistency._top3_sum"""

    def test_sum_crs(self):
        assert top3_sum('1-2:8.9 1-1:8.2 2-1:7.5') == 24.6

    def test_sum_ttg_pct(self):
        assert top3_sum('3球:21.6% 2球:19.5% 1球:18.0%') == 59.1

    def test_sum_hafu(self):
        assert top3_sum('胜胜:44.8 平胜:19.6') == 64.4

    def test_empty_returns_none(self):
        assert top3_sum('') is None
        assert top3_sum(None) is None
        assert top3_sum('no match here') is None


class TestTop3Options:
    """等价旧 verification.core 两个正则的选项提取"""

    def test_crs_options(self):
        text = '2-1:10.9 2-0:9.6 1-1:8.8'
        assert top3_options(text, opt_re=r'\d+-\d+') == ['2-1', '2-0', '1-1']

    def test_ttg_options_with_suffix(self):
        text = '3球:23.5% 2球:20.0% 7+球:5.2%'
        opts = top3_options(text, opt_re=r'\d+\+?球')
        assert opts == ['3球', '2球', '7+球']
        # 验证端去尾等价旧正则 (\d+\+?)球 分组结果
        assert [o[:-1] for o in opts] == ['3', '2', '7+']

    def test_hafu_options(self):
        text = '胜胜:44.8 平胜:19.6 平平:10.7'
        assert top3_options(text, opt_re=r'[胜平负]{2}') == ['胜胜', '平胜', '平平']

    def test_filter_shapes(self):
        text = '2-1:10.9 3球:23.5% 胜胜:44.8'
        assert top3_options(text, opt_re=r'\d+-\d+') == ['2-1']
        assert top3_options(text, opt_re=r'\d+\+?球') == ['3球']
        assert top3_options(text, opt_re=r'[胜平负]{2}') == ['胜胜']


class TestPoolTop:
    """合并点 1: TTG/HAFU/CRS 统一池条目构建 (与原三块逐字段一致)"""

    ENTRIES = [('胜胜', 2.15, 44.8), ('平胜', 4.55, 19.6), ('平平', 7.5, 10.7)]

    def test_full_pool(self):
        assert _pool_top(self.ENTRIES, 0.203) == [
            {'option': '胜胜', 'odds': 2.15, 'prob': 44.8, 'margin': 20.3},
            {'option': '平胜', 'odds': 4.55, 'prob': 19.6, 'margin': 20.3},
            {'option': '平平', 'odds': 7.5, 'prob': 10.7, 'margin': 20.3},
        ]

    def test_empty_returns_none(self):
        assert _pool_top([], 0.2) is None

    def test_top_n(self):
        picks = _pool_top(self.ENTRIES, 0.203, top=2)
        assert [p['option'] for p in picks] == ['胜胜', '平胜']

    def test_sorted_desc_regardless_of_input_order(self):
        picks = _pool_top(list(reversed(self.ENTRIES)), 0.203)
        assert [p['option'] for p in picks] == ['胜胜', '平胜', '平平']

    def test_margin_rounded_once(self):
        picks = _pool_top(self.ENTRIES[:1], 0.12345)
        assert picks[0]['margin'] == 12.3

    def test_crs_no_refilter_keeps_raw_prob(self):
        """CRS 概率沿用 top5_raw 原值 (调用方组装时不过滤), 助手不二次舍入"""
        entries = [('2-1', 7.0, 10.86)]
        picks = _pool_top(entries, 0.27)
        assert picks[0]['prob'] == 10.86
