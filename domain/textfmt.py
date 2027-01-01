"""domain.textfmt — top3 文本统一解析 (合并点 2: CRS/TTG/HAFU 同构格式)

top3 文本由 engine.result_builder / engine.markets 生成, 三玩法同构:
  "选项:百分比" 空格分隔取前三, 如:
    CRS  "2-1:10.9 2-0:9.6 1-1:8.8"
    TTG  "3球:23.5% 2球:20.0% 4球:18.7%"
    HAFU "胜胜:44.8 平胜:19.6 平平:10.7"
兼容历史展示变体 (P2-4): '2-1(18%)' / '2-1：18%' / '2-1:18.5%'。

本模块为纯函数, 无第三方依赖, 供 verification / presentation / engine 共用。
"""
import re

# 选项段: 连续非空白/非分隔字符 ('2-1' / '2球' / '7+球' / '胜胜' / '0-0')
# 百分比段: 分隔符 [:：(] 可选 (兼容 '2-1 18%' 空格写法, 与旧验证端 CRS 正则一致),
#           兼容全角冒号、括号写法、可选 % 号
_RE_ITEM = re.compile(r'([^\s:：()]+)\s*(?:[:：]|\()?\s*([\d.]+)\s*%?\)?')


def parse_top3(text):
    """解析 top3 文本 → [(option_str, pct_float_str), ...]; 空文本/无匹配返回 []。

    与旧实现 (consistency._top3_sum / verification top3 正则) 在生产格式上等价;
    历史变体 '2-1(18%)' / '2-1：18%' 同样支持。
    """
    if not text:
        return []
    return _RE_ITEM.findall(str(text))


def top3_sum(text):
    """前三项覆盖率合计 (1 位小数); 无匹配返回 None。

    替代 presentation.consistency._top3_sum 原实现, 行为一致。
    """
    items = parse_top3(text)
    return round(sum(float(p) for _, p in items), 1) if items else None


def top3_options(text, opt_re=None):
    """提取 top3 选项名列表 (只留选项, 不含百分比)。

    opt_re: 可选正则, 过滤选项形状 —
      CRS  r'\\d+-\\d+'   → ['2-1', '2-0', ...]
      TTG  r'\\d+\\+?球'  → ['2球', '7+球', ...] (注意: 含'球'后缀, 与旧验证端
                          分组提取 '\\d+\\+?' 的无后缀结果相差一字, 调用方需
                          自行去尾 '球' 以保持历史行为)
      HAFU r'[胜平负]{2}' → ['胜胜', '平胜', ...]
    无匹配返回 []。
    """
    return [opt for opt, _ in parse_top3(text)
            if opt_re is None or re.fullmatch(opt_re, opt)]
