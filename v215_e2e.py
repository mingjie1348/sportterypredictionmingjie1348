#!/usr/bin/env python3
"""
竞彩足球预测 Ultra 5.0 — 端到端全自动取数脚本
输入: 体彩场次编号 (如 "203","204","205")
输出: JSON 结构化预测结论

流程:
  用户输入场次编号 → sporttery.cn API获取赔率+队名 → 500.com首页自动匹配fixture_id
  → 并行获取500.com数据(ouzhi+shuju) → 七步预测 → JSON输出

Ultra 5.0 升级 (数学算法全面优化, EV不变, 命中率优先):
  1. 负二项分布 (Negative Binomial): 替代Poisson+过离散修正hack, 天然建模进球过离散
  2. Elo评级概率: 第4个概率源, 基于球队统计+近况, 独立于赔率
  3. 自适应校准: 平局目标根据总进球期望动态调整(低分→高平局, 高分→低平局)
  4. 含平局近况分析: 指数衰减权重现在计入平局(半胜半负), 不再忽略~25%比赛信息
  5. 四源集成融合: 市场 + Power + 校准Poisson + Elo (原三源→四源)
  6. 自适应离散参数r: 低分比赛r=8(强过离散), 高分比赛r=12(弱过离散)
  7. 共享DC矩阵函数: 消除compute_cross_market_value中重复计算
  8. Dixon-Coles低分修正保留: 修正0-0/1-0/0-1/1-1的得分依赖性
  9. Logit变换校准: 边界稳定, 对称性好
  10. 对数空间集成融合: 几何加权保持概率锐度
Ultra 11.13/11.14 (让平覆盖双选): 让平概率大时体现在HAD双选兜底, 不单推让平 —
  让平高发窗口触发 → 强制HAD双选=让平侧+平(让球盘→胜平, 受让盘→平负),
  覆盖"让平+平局+让平侧HAD方向"三大类, 让平场双选命中率100%(单选0/20必失)
"""
import io
import logging

import json, re, time, os, sys, random, threading, difflib
from datetime import datetime, timedelta
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import sqlite3

from storage.json_store import atomic_write_json
from storage.sqlite import connect as _db_connect, transaction as _db_transaction

# 架构重构: 星级格式化迁入 engine.formatting
from engine.formatting import format_odds_display, format_stars, stars_to_score
# 架构重构: 比分矩阵迁入 engine.matrix (BP_RHO/LEAGUE_R_PARAM 为单一真源)
from engine.matrix import BP_RHO, LEAGUE_R_PARAM, LEAGUE_HT_RATIO, LEAGUE_R_N as _LEAGUE_R_N, LEAGUE_RHO_PARAM, LEAGUE_BP_WEIGHT
# 架构重构: 概率校准常量迁入 engine.calibration
from engine.calibration import (LEAGUE_DRAW_RATE,
                                SMALL_CUP_LEAGUE_ALIAS, SMALL_CUP_POOL_AVG_GOALS,
                                SMALL_CUP_POOL_DRAW_RATE, SMALL_CUP_POOL_HOME_ADV,
                                resolve_league_alias)
# 架构重构: 历史验证库反馈(SQLite IO)迁入 data.feedback
from data.feedback import query_draw_bias, query_historical_feedback, query_goal_bias
# 取数解析层: 容错 DOM / 软拦截识别 / 失败原因分层记录
from data import fetch_diag
from data.html_dom import child_nodes, find_all, find_first, parse_html, text_of
from data.softblock import classify as classify_response
# 架构重构: predict_match 核心编排 迁入 engine.predict
from engine.predict import predict_match as _engine_predict_match
from engine.cross_market import configure_trap_stats
from engine.xg import SHOT_PROXY_SOURCES, is_known_xg_source


def _load_trap_stats():
    """实测陷阱统计 (scripts/rolling_trap_stats.py --write); 缺失则保持定性提示。"""
    path = os.path.join(
        os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__)),
        'predictions', 'trap_stats.json')
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None



# Windows 控制台 GBK 编码兼容: 脚本输出含 emoji(⚠️/✅/★)与中文,
# 默认 GBK 控制台会 UnicodeEncodeError; 强制 UTF-8 输出 (失败则忽略)
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8')
    except Exception as _e:
        logging.debug('v215_e2e: silent skip: %r', _e)

# 记忆系统 v2.0: 预测前自动召回铁律和相关记忆

# ============================================================
# 版本标识 (写入预测文件 + 运行摘要, 便于回溯某份结论由哪版引擎产出)
# ============================================================
ENGINE_VERSION = 'Ultra 13.16+opt'

# nowscore 辅助数据源 (为体彩预测提供统计增强; 500.com为降级备用)
# 架构: Sporttery(体彩)是核心预测目标, nowscore/500.com均服务于体彩预测

# ============================================================
# 🔒 数据源优先级策略 (锁定 — 禁止修改)
# ============================================================
# 所有者指令 (2026-07-28): 以下层级为系统硬性约束, 任何改动
# (代码/逻辑/配置) 都不得违反, 如需变更必须由所有者明确批准:
#
#   1. sporttery(体彩)实时数据 = 绝对核心, 不可替换不可绕过
#      - 预测范围由体彩在售场次决定, 无体彩开盘不预测
#      - HAD/HHAD赔率 + 固定奖金 = 预测基准, 每次预测/更新必须实时抓取
#   2. nowscore = 主力辅助数据源, 不得随意禁用
#      - 统计增强(三合一盘口/近况/交锋/积分)默认必须尝试 nowscore
#   3. 500.com = 降级备用, 仅在 nowscore 实在抓不到时才允许使用
#      - 每场 500.com 数据必须带有 fallback_reason 降级凭证
#   4. sporttery(保底) = 最终兜底 (nowscore+500双失败时)
#
# 违反此策略的代码改动视为 bug。
DATA_SOURCE_POLICY = {
    'core': 'sporttery',          # 绝对核心, 不可更改
    'primary_aux': 'nowscore',    # 主力辅助, 不得随意禁用
    'fallback': '500.com',        # 仅 nowscore 失败时
    'last_resort': 'sporttery(保底)',
    'locked': True,               # 🔒 锁定标志
}

def _check_data_source_policy(all_data):
    """数据源策略运行时自检 (锁定策略的强制验证)

    规则: 凡 data_source='500.com' 的场次, 必须存在 fallback_reason
    (证明 nowscore 已被尝试过且失败), 否则打印违规警告。
    仅告警不中断 — 预测流程完整性优先。
    """
    violations = []
    n_nowscore = n_500 = n_fallback = 0
    for key, d in all_data.items():
        ds = d.get('data_source', '') if isinstance(d, dict) else ''
        if ds == 'nowscore' or ds.startswith('nowscore'):
            n_nowscore += 1
        elif ds == '500.com':
            n_500 += 1
            if not d.get('fallback_reason'):
                violations.append(key)
        elif '保底' in ds:
            n_fallback += 1
    print(f"  [策略自检🔒] sporttery核心 | nowscore {n_nowscore}场 | "
          f"500.com降级 {n_500}场 | 保底 {n_fallback}场")
    if violations:
        print(f"  [策略自检🔒] ⚠️ 违规: {violations} 使用了500.com但无nowscore失败凭证!")
    return violations


# ============================================================
# Phase 0: 用户输入
# ============================================================
TARGET_DATE = None   # ← 不限日期(避免跨天分类问题)
TARGET_WEEKDAY = None  # ← 指定周几过滤(如"周四"), None=不过滤(当前在售池)
MATCH_NUMBERS = ["001","002","003","004","005","006","007","008","009","010"]  # ← 场次编号(后3位)
TARGET_NUM_DATE = None  # ← Ultra 13.13: 编号/开盘日期(YYMMDD, 如'260816')。单传日期时启用,
                        #   按matchNumDate筛整个销售批次(不限周几/场次), MATCH_NUMBERS=None表示全量

# ===== 工作模式 (Ultra 8.1) =====
# predict: 全新预测 — 所有数据重新拉取, 不读缓存, 完成后写入缓存
# update:  更新预测 — 重新拉取数据, 与上次预测比对, 根据变化调整结果
PRED_MODE = 'predict'

# ===== 编号日期输入 (Ultra 7.3) =====
# 竞彩官网(sporttery.cn/jc/jsq/zqspf)编号日期格式: 260728 = 2026-07-28
# 命令行: python v215_e2e.py 260728 001,002
#     或: python v215_e2e.py 260728001,260728002
# 收到编号日期后自动换算周几并开始预测, 无需手动改配置
_WEEKDAY_CN = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']

def parse_code_date(code):
    """编号日期 '260728' → (date对象, '周二'); 非法输入返回 (None, None)"""
    m = re.match(r'^(\d{2})(\d{2})(\d{2})$', str(code).strip())
    if not m:
        return None, None
    try:
        d = datetime(2000 + int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    except ValueError:
        return None, None
    return d, _WEEKDAY_CN[d.weekday()]

def apply_cli_mode():
    """解析 --mode predict|update 参数, 同时剥离 --mode/--force 等标志 (Ultra 8.1)

    用法: python v215_e2e.py 260731 001,002 --mode update
          python v215_e2e.py 260731 001,002 --mode=predict --force
    """
    global PRED_MODE
    _argv_filtered = []
    _flags_to_strip = {'--force'}  # 这些标志保留在 _flags_seen 中供后续检查, 但不传入 match_input
    _flags_seen = set()
    i = 1
    while i < len(sys.argv):
        arg = sys.argv[i]
        if arg == '--mode':
            if i + 1 >= len(sys.argv):
                print('  [输入] ❌ --mode 缺少 predict/update 参数')
                return False
            mode = sys.argv[i + 1].strip().lower()
            if mode not in ('predict', 'update'):
                print(f'  [输入] ❌ 不支持的模式: {mode} (仅支持 predict/update)')
                return False
            PRED_MODE = mode
            i += 2
            continue
        if arg.startswith('--mode='):
            mode = arg.split('=', 1)[1].strip().lower()
            if mode not in ('predict', 'update'):
                print(f'  [输入] ❌ 不支持的模式: {mode} (仅支持 predict/update)')
                return False
            PRED_MODE = mode
            i += 1
            continue
        if arg in _flags_to_strip:
            _flags_seen.add(arg)
            i += 1
            continue
        _argv_filtered.append(arg)
        i += 1
    # 恢复 --force 等标志到 argv 末尾 (供 inject_memory_context 检查)
    sys.argv = [sys.argv[0]] + _argv_filtered + sorted(_flags_seen)
    return True


def apply_cli_match_input():
    """命令行编号日期输入 → 覆盖 TARGET_WEEKDAY / MATCH_NUMBERS (无参数时用顶部配置)
    
    支持格式:
      260728001,260728002          → 完整编号
      260728 001,002               → 编号日期+场次
      260801周六001-003             → 编号日期+周几+范围 (Ultra 11.1)
      260801周六001,002,003        → 编号日期+周几+场次 (Ultra 11.1)
      260801 周六 001-016           → 编号日期+周几+范围 (带空格, Ultra 11.2)
      260816                       → 单传编号日期=整个销售批次 (Ultra 13.13)
    Ultra 13.13 (2026-08-16): 单传日期语义修正 — 编号日期只定位 sporttery 开盘日
      (API字段matchNumDate/businessDate), 不代表实际比赛日(如'周一005'开盘260817、
      实际8-18凌晨踢, matchDate=2026-08-18)。单日期按开盘日筛出整个销售批次的
      全部场次(不限周几/场次), 不再静默回退顶部配置误跑全部在售(260816事故: 56场跨7天)。
    """
    global TARGET_WEEKDAY, MATCH_NUMBERS, TARGET_NUM_DATE
    # Ultra 12.5.1: 过滤 --force 标志 (apply_cli_mode 会把它加回 argv 末尾,
    # 不过滤会破坏编号/日期解析, 导致回退文件顶部配置跑错比赛)
    args = [a for a in sys.argv[1:] if a.strip() and a != '--force']
    if not args:
        return True
    text = ' '.join(args).replace('，', ',').replace('、', ',').strip()

    # 先尝试去除空格匹配: 260801 周六 001-016 → 260801周六001-016
    text_no_space = text.replace(' ', '')

    # 形式0 (Ultra 13.13): 单传编号日期 260816 → 整个销售批次 (不限周几/场次)
    # 放在最前: 纯6位数字不与其它格式冲突; parse_code_date校验合法日期
    m0 = re.match(r'^(\d{6})$', text_no_space)
    if m0:
        d, wd = parse_code_date(m0.group(1))
        if d:
            TARGET_NUM_DATE = m0.group(1)
            TARGET_WEEKDAY = None   # 批次内可含多个周几组, 不按周几过滤
            MATCH_NUMBERS = None    # None=不限场次, fetch按matchNumDate筛
            print(f"  [输入] 编号日期 {m0.group(1)} → 开盘日批次({d} {wd}开售), "
                  f"不限周几/场次, 按matchNumDate={m0.group(1)}筛全部场次")
            return True
        print(f"  [输入] ⚠️ '{m0.group(1)}' 不是合法编号日期, 忽略单日期模式")

    # 形式3 (Ultra 11.1): 编号日期+周几+范围 260801周六001-003
    m3 = re.match(r'^(\d{6})(周[一二三四五六日])(\d{3})-(\d{3})$', text_no_space)
    if m3:
        d, wd = parse_code_date(m3.group(1))
        if wd and wd == m3.group(2):
            start, end = int(m3.group(3)), int(m3.group(4))
            if start > end:
                print('  [输入] ❌ 场次范围起始编号不能大于结束编号')
                return False
            TARGET_WEEKDAY = wd
            TARGET_NUM_DATE = m3.group(1)  # Ultra-Opt: 保留批次日期, 防回退跨7天抓错批次
            MATCH_NUMBERS = [f"{i:03d}" for i in range(start, end + 1)]
            print(f"  [输入] {m3.group(1)}{wd} {MATCH_NUMBERS[0]}-{MATCH_NUMBERS[-1]} → {wd}, 场次 {MATCH_NUMBERS}")
            return True
    m3b = re.match(r'^(\d{6})(周[一二三四五六日])([0-9,]+)$', text_no_space)
    if m3b:
        d, wd = parse_code_date(m3b.group(1))
        if wd and wd == m3b.group(2):
            nums = sorted(set([x.strip()[-3:] for x in m3b.group(3).split(',') if x.strip()]))
            if not nums:
                print('  [输入] ❌ 场次列表不能为空')
                return False
            TARGET_WEEKDAY = wd
            TARGET_NUM_DATE = m3b.group(1)  # Ultra-Opt: 保留批次日期, 防回退跨7天抓错批次
            MATCH_NUMBERS = nums
            print(f"  [输入] {m3b.group(1)}{wd} {nums} → {wd}, 场次 {MATCH_NUMBERS}")
            return True

    # 形式1: 完整编号 260728001,260728002 (同日多场)
    full = re.findall(r'(\d{6})(\d{3})', text_no_space)
    if full and len(full) >= 1 and len({f[0] for f in full}) == 1 and \
       ''.join(f[0] + f[1] for f in full) == text_no_space.replace(',', ''):
        d, wd = parse_code_date(full[0][0])
        if wd:
            TARGET_WEEKDAY = wd
            TARGET_NUM_DATE = full[0][0]
            MATCH_NUMBERS = [f[1] for f in full]
            print(f"  [输入] 编号日期 {full[0][0]} → {wd}, 场次 {MATCH_NUMBERS}")
            return True
    # 形式2: 编号日期+场次 260728 001,002 或 260728 001-010
    m = re.match(r'^(\d{6})\s+([0-9,\s\-]+)$', text)
    if m:
        d, wd = parse_code_date(m.group(1))
        raw = m.group(2).strip()
        nums = []
        # 处理范围: 001-010
        for part in re.split(r'[,\s]+', raw):
            part = part.strip()
            if '-' in part:
                rng = part.split('-')
                if len(rng) == 2 and rng[0].isdigit() and rng[1].isdigit():
                    nums.extend(str(i).zfill(3) for i in range(int(rng[0]), int(rng[1]) + 1))
            elif part.isdigit():
                nums.append(part.zfill(3))
        if wd and nums:
            TARGET_WEEKDAY = wd
            TARGET_NUM_DATE = m.group(1)
            MATCH_NUMBERS = nums
            print(f"  [输入] 编号日期 {m.group(1)} → {wd}, 场次 {MATCH_NUMBERS}")
            return True
    print(f"  [输入] ❌ 无法解析 '{text}', 已中止 (exit 1)")
    print("  [输入] 支持: 260816=开盘日整批次 | 260728 001,002 | "
          "260728001,260728002 | 260801周六001-003")
    return False


def inject_memory_context():
    """记忆系统 v2.0: 预测前自动召回铁律 + 相关记忆 + 编号验证

    在 main() 中 apply_cli_match_input() 之后调用,
    根据 MATCH_NUMBERS 和 TARGET_DATE/TARGET_WEEKDAY 构建完整编号,
    注入铁律和相关记忆到预测上下文。
    """
    if _mem is None:
        print("  [记忆] ⚠️ 记忆系统未加载, 跳过自动召回")
        return

    # 构建完整编号列表 (YYMMDD + NNN)
    # Ultra 13.13: 批次模式(MATCH_NUMBERS=None)下编号未知, match_ids留空,
    # 记忆召回仅按关键词(user_input含开盘日期)进行, 逐编号校验跳过
    match_ids = []
    if TARGET_DATE:
        date_prefix = TARGET_DATE.strftime('%y%m%d')
    elif TARGET_NUM_DATE:
        date_prefix = TARGET_NUM_DATE
    elif TARGET_WEEKDAY:
        # 从 TARGET_WEEKDAY 反推日期: 用今天往前找匹配的周几
        today = datetime.now().date()
        wd_map = {'周一': 0, '周二': 1, '周三': 2, '周四': 3, '周五': 4, '周六': 5, '周日': 6}
        target_wd = wd_map.get(TARGET_WEEKDAY)
        if target_wd is not None:
            days_diff = (target_wd - today.weekday()) % 7
            d = today + timedelta(days=days_diff)
            date_prefix = d.strftime('%y%m%d')
        else:
            date_prefix = datetime.now().strftime('%y%m%d')
    else:
        date_prefix = datetime.now().strftime('%y%m%d')

    for num in (MATCH_NUMBERS or []):
        full_id = f"{date_prefix}{num.zfill(3)}"
        match_ids.append(full_id)

    # 用户输入文本 (用于关键词召回)
    user_input = f"预测 {TARGET_WEEKDAY or ''} {TARGET_NUM_DATE or ''} {' '.join(match_ids)}".strip()

    # 获取预测上下文
    context = _mem.get_prediction_context(match_ids=match_ids, user_input=user_input)
    print(context)

    # 检查是否有编号相关的警告 (P2-6/P2-7, Ultra 13.10: 聚合成一行, 不再每编号刷一条)
    # 260816冒烟实测: 82条"⚠️ 编号xxx有历史纠正记录"重复警告全是铁律RULE-003噪音;
    # 现在只报真正与该编号绑定的记录('记忆库已有此编号记录'), 且全批次汇总为1行
    ids_with_history = [mid for mid in match_ids
                        if any('记忆库已有此编号记录' in w
                               for w in _mem.validate_match_id(mid).get('warnings', []))]
    if ids_with_history:
        _show = ', '.join(ids_with_history[:5]) + ('...' if len(ids_with_history) > 5 else '')
        print(f"  [记忆] ⚠️ {len(ids_with_history)}个编号在记忆库有历史记录({_show}), 请确认编号正确!")

    # Ultra 7.6: 纠错记录硬中止 — 编号曾被用户纠正(importance>=0.8)时中止预测
    hard = _mem.get_correction_records(match_ids)
    if hard:
        print("\n  [记忆] ❌ 检测到历史纠错记录, 中止预测:")
        for mid, texts in hard.items():
            for t in texts:
                print(f"    - {mid}: {t}")
        print("  [记忆] 请确认编号无误后在命令行追加 --force 强制继续")
        if '--force' not in sys.argv:
            return 'ABORT'
        print("  [记忆] --force 已指定, 继续预测")

    return context

# ===== 推荐模式配置 =====
# 唯一支持模式: 命中率优先、纯概率排序; 期望值/投注收益体系已彻底退役。
RECOMMEND_MODE = 'prob'

# ===== SWOT 自动获取开关 (Ultra 6.5) =====
# True: 预测完成后自动发现leisu情报卡片→获取SWOT→融合回预测文件
#       leisu无覆盖的场次用500/nowscore统计数据型情报兜底
# False: 跳过 (保留手动 swot_fast_v3.py + swot_fusion_v3.py 流程)
AUTO_SWOT = True

# ===== Ultra 12.0: 十项模型升级开关 (model_upgrades.py) =====
# 全部为增量安全升级: 数据/参数缺失时自动回退原逻辑, 控制台标注 [升级] 状态
UPGRADES = {
    'robust_goal_line':   True,   # 1 盘口加权中位数 + 初终盘Kalman混合
    'odds_calibration':   False,  # 2 [2026-12-31 停用] 赔率→概率 isotonic 校准: 阶段级/整链回放均无显著收益(点估计略劣), 见 analysis/odds_calib_disable_eval.json
    'glicko2_form':       True,   # 3 Glicko-2 近况评分 (含不确定性降权)
    'h2h_shrink':         True,   # 4 对赛小样本贝塔收缩
    'dc_lambda':          True,   # 5 DC攻防强度λ (与市场λ混合)
    'bivariate_poisson':  True,   # 6 二元泊松比分矩阵 (共同冲击λ3)
    'learned_fusion':     False,  # 7 [P1-3 停用] 静态权重 OOS 劣于动态自适应，恒用 compute_fuse_weights
    'hhad_same_source':   True,   # 8 HHAD与比分矩阵同源 (随升级6自动生效)
    'draw_window_model':  True,   # 9 平局窗口 logistic 概率化
    'conf_ece':           True,   # 10 置信度 ECE 校准
}
DC_LAMBDA_BLEND = 0.35 # DCλ 与市场λ 的混合权重 (DC占35%)

# ===== Ultra 12.1: 双选达标池阈值 (用户铁律: 命中率达标后兼顾盈利) =====
# 双选概率≥此值即满足"命中率第一"底线, 达标池内按赔率最高选。
# 用户确认: 让胜让平76%已足够稳, 此时应选赔率更优组合而非盲目追求最高概率。

# ===== Ultra 7.4: 杯赛首回合大比分惩罚 (仅限欧冠/欧罗巴/欧协联等两回合制杯赛) =====
from cup_leg_penalty import get_cup_leg_penalty, clear_cache as clear_leg_cache, is_cup_competition as _is_cup_league

# ============================================================
# Pro 3.1: 5星制置信度系统 (含半星)
# ============================================================
def _env_num(name, default, cast=float):
    try:
        return cast(os.environ.get(name, default))
    except (TypeError, ValueError):
        return cast(default)


_500_HOST_MARK = '500.com'   # 500.com 系列域名标记 (odds.500.com / live.500.com)
HEADERS_500 = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Referer': 'https://odds.500.com/',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'zh-CN,zh;q=0.9',
}
_500_MAX_CONCURRENCY = max(1, _env_num('FIVEHUNDRED_MAX_CONCURRENCY', 4, int))
_500_MIN_INTERVAL = max(0.0, _env_num('FIVEHUNDRED_MIN_INTERVAL', 0.5, float))
_500_SEM = threading.Semaphore(_500_MAX_CONCURRENCY)
_500_PACE_LOCK = threading.Lock()
_500_LAST_REQ_TS = 0.0
_500_STATS = {'requests': 0, 'throttled_429': 0, 'retries': 0}
_500_STATS_LOCK = threading.Lock()


def _is_500_url(url):
    return _500_HOST_MARK in (url or '')


def _pace_500_request():
    """保证 500.com 相邻请求间隔 >= _500_MIN_INTERVAL (需在闸门内调用)"""
    global _500_LAST_REQ_TS
    if _500_MIN_INTERVAL <= 0:
        return
    with _500_PACE_LOCK:
        now = time.time()
        wait = _500_LAST_REQ_TS + _500_MIN_INTERVAL - now
        if wait > 0:
            time.sleep(wait)
            now = time.time()
        _500_LAST_REQ_TS = now


def _retry_after_seconds(r, default):
    """解析 Retry-After 响应头 (秒数或 HTTP 日期), 解析失败返回 default"""
    try:
        val = (r.headers or {}).get('Retry-After', '').strip()
        if not val:
            return default
        return float(val)
    except (TypeError, ValueError, AttributeError):
        pass
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(val)
        return max(0.0, (dt - datetime.now(dt.tzinfo)).total_seconds())
    except Exception:
        return default


def fetch_500_stats():
    """返回 500.com 抓取统计 (供运行摘要使用)"""
    with _500_STATS_LOCK:
        return dict(_500_STATS)

def _diag_url_type(url):
    """URL 类型标签 (仅用于诊断记录)"""
    u = url or ''
    if 'json/ouzhi' in u:
        return '500_ouzhi_json'
    if '/fenxi/shuju-' in u:
        return '500_shuju'
    if '/fenxi/daxiao-' in u:
        return '500_daxiao'
    if '/fenxi1/ouzhi' in u:
        return '500_init_ouzhi'
    if '/fenxi1/yazhi' in u:
        return '500_init_yazhi'
    if '/fenxi1/daxiao' in u:
        return '500_init_daxiao'
    if 'live.500.com' in u:
        return '500_live'
    if 'odds.500.com' in u:
        return '500_odds'
    if 'sporttery.cn' in u:
        return 'sporttery_api'
    if 'nowscore' in u:
        return 'nowscore'
    return 'other'


def fetch_with_retry(url, headers, timeout=10, max_retries=2, encoding=None, params=None):
    """带指数退避重试的HTTP GET (Ultra-Opt: 降超时10s、重试2次)

    Pro 3.0: 替代直接 requests.get, 提升取数稳定性
    - 429 (Too Many Requests): 优先遵循 Retry-After, 否则指数退避+抖动 (2s/4s/8s)
    - Timeout: 线性退避 1s
    - ConnectionError: 线性退避 2s
    - params: 可选查询参数 (用于sporttery结果API)
    - 诊断: 最终失败/软拦截逐条记录到 fetch_diag (不改变任何返回/抛出行为)
    Ultra-Opt: 500.com 请求受全局并发闸门+最小间隔约束, 尽量不触发 429
    """
    r = None
    is_500 = _is_500_url(url)
    retries = max(max_retries, 3) if is_500 else max_retries
    t0 = time.perf_counter()
    url_type = _diag_url_type(url)
    fetch_diag.mark_request()
    for attempt in range(retries):
        try:
            if is_500:
                with _500_SEM:
                    _pace_500_request()
                    r = requests.get(url, headers=headers, timeout=timeout, params=params)
            else:
                r = requests.get(url, headers=headers, timeout=timeout, params=params)
            if is_500:
                with _500_STATS_LOCK:
                    _500_STATS['requests'] += 1
            if encoding:
                r.encoding = encoding
            if r.status_code == 200:
                if 'json/' in url or 'webapi.sporttery.cn' in url:
                    chk = classify_response(200, r.headers, r.text, url_type=url_type,
                                            expect_json=True)
                    if chk['verdict'] != 'ok':
                        fetch_diag.record(
                            'http', url_type,
                            fetch_diag.SOFT_BLOCK if chk['is_blocked'] else chk['reason'],
                            stage='response', url=url, http_status=200,
                            elapsed_ms=(time.perf_counter() - t0) * 1000,
                            html_len=len(r.text or ''), marker=chk['marker'],
                            verdict=chk['verdict'], detail=chk['detail'],
                            content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
                return r
            if attempt >= retries - 1:
                break  # 最后一次尝试失败不再空等
            if r.status_code == 429:
                with _500_STATS_LOCK:
                    _500_STATS['throttled_429'] += 1
                wait = _retry_after_seconds(r, 2 ** attempt * 2)
                # 抖动避免多线程同时重试再次撞限流; 单次等待上限30s
                wait = min(30.0, wait + random.uniform(0, 0.5))
                with _500_STATS_LOCK:
                    _500_STATS['retries'] += 1
                time.sleep(wait)
                continue
            if r.status_code in (403, 503, 567):
                # Ultra-Opt: WAF拦截 (TencentEdgeOne等), 退避重试而非直接返回错误页
                # 旧版直接返回错误响应, 调用方 r.json() 崩溃且报错信息无意义
                time.sleep(2 ** attempt * 2)
                continue
        except requests.exceptions.Timeout as e:
            if attempt < retries - 1:
                time.sleep(1 * (attempt + 1))
                continue
            fetch_diag.record('http', url_type, fetch_diag.TIMEOUT, stage='http',
                              url=url, elapsed_ms=(time.perf_counter() - t0) * 1000,
                              attempt=attempt + 1, detail=str(e)[:200])
            raise
        except requests.exceptions.ConnectionError as e:
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            fetch_diag.record('http', url_type, fetch_diag.CONNECT_ERROR, stage='http',
                              url=url, elapsed_ms=(time.perf_counter() - t0) * 1000,
                              attempt=attempt + 1, detail=str(e)[:200])
            raise
    if r is not None and r.status_code != 200:
        chk = classify_response(r.status_code, r.headers, getattr(r, 'text', ''),
                                url_type=url_type)
        reason = fetch_diag.SOFT_BLOCK if chk['is_blocked'] else chk['reason']
        fetch_diag.record('http', url_type, reason, stage='response', url=url,
                          http_status=r.status_code,
                          elapsed_ms=(time.perf_counter() - t0) * 1000,
                          attempt=retries, html_len=len(getattr(r, 'text', '') or ''),
                          marker=chk['marker'], verdict=chk['verdict'],
                          detail=f'HTTP {r.status_code} after {retries} retries',
                          content_type=(getattr(r, 'headers', None) or {}).get('Content-Type'))
        raise RuntimeError(f"HTTP {r.status_code} after {retries} retries: {url[:100]}")
    return r

# ============================================================
# 竞彩官方 Calculator API (Ultra 8.2)
# 赛前在售场次 + HAD/HHAD 赔率, 竞彩官网 jsq 页面数据源 (不受 WAF 拦截)
# poolCode 同时取 hhad/had, channel=c 为竞彩足球频道
# ============================================================
SPORTTERY_URL = ("https://webapi.sporttery.cn/gateway/uniform/football/"
                 "getMatchCalculatorV1.qry?poolCode=hhad,had&channel=c")
SPORTTERY_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Referer': 'https://www.sporttery.cn/jc/jsq/zqspf/',
    'Accept': 'application/json',
}

def _fopt(v):
    """安全转 float; 缺失/非法一律 None (不用 0 兜底)"""
    if v is None or v == '':
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _odds_triplet(raw):
    """赔率三件套 h/d/a → dict; 主胜缺失/非正返回 {}，其余缺失字段保留 None"""
    if not raw:
        return {}
    out = {k: _fopt(raw.get(k)) for k in ('h', 'd', 'a')}
    if out['h'] is None or out['h'] <= 0:
        return {}
    return out


def _fetch_sporttery_official(match_numbers, target_date=None):
    """从 sporttery.cn Calculator API 获取指定场次的赔率和基本信息
    Ultra 8.2: 使用 getMatchCalculatorV1.qry (不受 WAF 拦截)
    返回格式: Key='周X编号' (如 '周四001'), 避免不同天同号覆盖
    
    Calculator API 直接返回:
      had.h/d/a, hhad.h/d/a (含 goalLine), bettingSingle,
      homeRank, awayRank, hadTrend, hhadTrend
    无需二次 enrich_sporttery_extra 请求
    """
    try:
        r = fetch_with_retry(SPORTTERY_URL, SPORTTERY_HEADERS)
        data = r.json()
    except Exception as e:
        print(f"  [错误] sporttery Calculator API 请求/解析失败: {e}")
        return {}
    
    matches = {}
    for g in (data.get('value') or {}).get('matchInfoList', []) or []:
        weekday = g.get('weekday', '')
        for s in g.get('subMatchList', []) or []:
            try:
                # Calculator API: matchNumStr = "周四001", matchNum = "001"
                match_num = str(s.get('matchNum', '') or '')
                if not match_num:
                    continue
                match_num = match_num[-3:]  # 取后3位

                # Ultra 13.13: 单传日期批次模式 — match_numbers=None表示不限场次
                if match_numbers and match_num not in match_numbers:
                    continue

                # Ultra 13.13: 按开盘日批次筛选 — matchNumDate=编号/开盘日(YYMMDD),
                # ≠实际比赛日matchDate(凌晨场会跨天, 如'周一005'开盘260817实际8-18踢)
                if TARGET_NUM_DATE and str(s.get('matchNumDate', '') or '') != TARGET_NUM_DATE:
                    continue

                match_date = s.get('matchDate', '')
                if target_date and match_date != str(target_date):
                    continue
                
                key = f"{weekday}{match_num}"
                if key in matches and matches[key].get('match_date', '') >= match_date:
                    continue
                
                # Calculator API 赔率字段: had/hhad 直接返回 (字符串, 需转float)
                # 缺失字段一律 None (不补 0): 下游遇到缺字段显式跳过该市场
                had_raw = s.get('had') or {}
                hhad_raw = s.get('hhad') or {}
                
                had = _odds_triplet(had_raw)
                if had and any(had.get(k) is None for k in ('h', 'd', 'a')):
                    print(f"  [数据缺失] {weekday}{match_num} HAD 缺字段 "
                          f"{[k for k in ('h','d','a') if had.get(k) is None]} → 保留 None(不补0)")
                
                hhad = _odds_triplet(hhad_raw)
                if hhad:
                    hhad['goalLine'] = _fopt(hhad_raw.get('goalLine'))
                    if any(hhad.get(k) is None for k in ('h', 'd', 'a')):
                        print(f"  [数据缺失] {weekday}{match_num} HHAD 缺字段 "
                              f"{[k for k in ('h','d','a') if hhad.get(k) is None]} → 保留 None(不补0)")
                    if hhad['goalLine'] is None:
                        print(f"  [数据缺失] {weekday}{match_num} HHAD goalLine 缺失 → 保留 None")

                
                # 趋势标志 (涨跌: 1=升 0=平 -1=降)
                def _tr(flag):
                    return {'1': '↑', '0': '→', '-1': '↓'}.get(str(flag or '').strip(), '')
                had_trend = f"{_tr(had_raw.get('hf'))}{_tr(had_raw.get('df'))}{_tr(had_raw.get('af'))}"
                hhad_trend = f"{_tr(hhad_raw.get('hf'))}{_tr(hhad_raw.get('df'))}{_tr(hhad_raw.get('af'))}"
                
                # 单关标识: Calculator API 返回整数 0/1
                betting_single = int(s.get('bettingSingle', 0) or 0) == 1
                
                matches[key] = {
                    'match_num': match_num,
                    'full_num': s.get('matchNumStr', '') or f"{weekday}{match_num}",
                    'num_date': str(s.get('matchNumDate', '') or ''),  # Ultra 13.13: 开盘日批次标识
                    'weekday': weekday,
                    'key': key,
                    'match_id': s.get('matchId'),
                    'league': s.get('leagueAbbName', ''),
                    'home': s.get('homeTeamAbbName', ''),
                    'away': s.get('awayTeamAbbName', ''),
                    'match_date': match_date,
                    'match_time': (s.get('matchTime', '') or '')[:5],  # "00:15:00" → "00:15"
                    'HAD': had,
                    'HHAD': hhad,
                    'had_in_list': bool(had),  # Calculator API 始终有 HAD
                    'data_source': 'sporttery',
                    # 增强字段 (原 enrich_sporttery_extra 的功能)
                    'betting_single': betting_single,
                    'home_rank': s.get('homeRank') or '',
                    'away_rank': s.get('awayRank') or '',
                    'had_trend': had_trend,
                    'hhad_trend': hhad_trend,
                }
            except Exception as _e:
                print(f"  [错误] 解析场次 {s.get('matchNumStr', '?')} 失败, 跳过: {_e}")
                continue
    
    # 周几过滤
    if TARGET_WEEKDAY:
        matches = {k: v for k, v in matches.items() if v.get('weekday', '') == TARGET_WEEKDAY}
        if not matches:
            print(f"  [过滤] Calculator API 中无{TARGET_WEEKDAY}的比赛编号 {match_numbers}")

    # 回退: 如果 Calculator API 没找到, 从结果API获取
    if not matches:
        _target_date_str = None
        _cli_args = [a for a in sys.argv[1:] if a.strip()]
        if _cli_args:
            _text = ' '.join(_cli_args).replace('，', ',').replace('、', ',').strip()
            _full = re.findall(r'(\d{6})(\d{3})', _text)
            if _full:
                _d, _ = parse_code_date(_full[0][0])
                if _d:
                    _target_date_str = _d.strftime('%Y-%m-%d')
            else:
                _m = re.match(r'^(\d{6})\s+', _text)
                if _m:
                    _d, _ = parse_code_date(_m.group(1))
                    if _d:
                        _target_date_str = _d.strftime('%Y-%m-%d')
                else:
                    # Ultra 13.13: 单传日期批次模式 — 回退按开盘日±1天查结果API
                    # (开盘日非实际比赛日, 凌晨场跨天, ±1窗口覆盖)
                    _m0 = re.match(r'^(\d{6})$', _text.replace(' ', ''))
                    if _m0:
                        _d, _ = parse_code_date(_m0.group(1))
                        if _d:
                            _target_date_str = _d.strftime('%Y-%m-%d')
                    else:
                        # Ultra-Opt: 日期+周几+场次(261101周日001) — 同样按该日期±1天回退,
                        # 否则走"最近7天"会把上周各天的同编号场次全抓进来(跨批次错配)
                        _mw = re.match(r'^(\d{6})(周[一二三四五六日])',
                                       _text.replace(' ', ''))
                        if _mw:
                            _d, _ = parse_code_date(_mw.group(1))
                            if _d:
                                _target_date_str = _d.strftime('%Y-%m-%d')
        
        if _target_date_str:
            print(f"  [回退] 从结果API获取 (目标日期: {_target_date_str})...")
            matches = fetch_sporttery_matches_from_results(match_numbers, target_date=_target_date_str)
            if matches:
                _before = len(matches)
                if TARGET_WEEKDAY:
                    _weekday_matches = {k: v for k, v in matches.items()
                                        if v.get('weekday', '') == TARGET_WEEKDAY}
                    if _weekday_matches:
                        matches = _weekday_matches
                        print(f"  [回退] 结果API按周几匹配({TARGET_WEEKDAY}): {len(matches)}场")
                    else:
                        _date_matches = {k: v for k, v in matches.items()
                                   if v.get('match_date', '') == _target_date_str}
                        if _date_matches:
                            matches = _date_matches
                            print(f"  [回退] 结果API精确匹配 {_target_date_str}: {len(matches)}场")
                        else:
                            _wd_list = [v.get('weekday','') for v in matches.values()]
                            _md_list = [v.get('match_date','') for v in matches.values()]
                            print(f"  [回退] ❌ 编号 {match_numbers} 在 {TARGET_WEEKDAY}({_target_date_str}) 不存在, 中止预测!")
                            print(f"         结果API匹配到的实为: 周几={set(_wd_list)}, 比赛日={set(_md_list)}")
                            matches = {}
                else:
                    print(f"  [回退] 结果API匹配: {len(matches)}场")
        else:
            print(f"  [回退] 无法解析目标日期, 从结果API获取最近7天...")
            matches = fetch_sporttery_matches_from_results(match_numbers)
        
        if not matches:
            _available_nums = []
            try:
                _r = fetch_with_retry(SPORTTERY_URL, SPORTTERY_HEADERS)
                _data = _r.json()
                for g in _data['value']['matchInfoList']:
                    if g.get('weekday', '') == TARGET_WEEKDAY:
                        for s in g['subMatchList']:
                            _available_nums.append(str(s.get('matchNum', ''))[-3:])
            except Exception as _e:
                logging.debug('v215_e2e: silent skip: %r', _e)
            if _available_nums:
                print(f"  [错误] 比赛编号 {match_numbers} 在 {TARGET_WEEKDAY} 不存在!")
                print(f"  [提示] {TARGET_WEEKDAY}可用编号: {', '.join(sorted(_available_nums))}")
            else:
                print(f"  [错误] 未找到比赛编号 {match_numbers}, 且{TARGET_WEEKDAY}无可用比赛")

    return matches


def fetch_sporttery_matches(match_numbers, target_date=None):
    """场次+赔率主入口: 体彩 Calculator API → 境外不可达时降级 500.com。

    GitHub Actions 境外 runner 访问 webapi.sporttery.cn 恒返回 HTTP 567
    (EdgeOne WAF 按 IP 拦截); 500.com 竞彩交易页在境外直连可达, 且提供
    同编号场次与同口径竞彩 SP 赔率 (HAD/HHAD) + 官方玩法奖金。
    """
    matches = _fetch_sporttery_official(match_numbers, target_date)
    if matches:
        return matches
    try:
        from data.jc500 import (fetch_matches as fetch_500_matches,
                                enrich_bonus as enrich_500_bonus,
                                enrich_initial_signals as enrich_500_initial)
        matches = fetch_500_matches(
            match_numbers, target_date=target_date,
            target_num_date=TARGET_NUM_DATE, target_weekday=TARGET_WEEKDAY)
        if matches:
            print(f"  [500.com 兜底] 体彩 API 无数据, 已从 500.com 获取 {len(matches)} 场")
            n_bonus = enrich_500_bonus(matches)
            print(f"  [500.com 兜底] 固定奖金 TTG/HAFU/CRS 补齐 {n_bonus}/{len(matches)} 场")
            n_init = enrich_500_initial(matches)
            print(f"  [500.com 兜底] 初赔信号补齐: 竞彩SP初赔 {n_init['sp']}/{len(matches)} 场, "
                  f"欧赔/亚盘/大小初盘 {n_init['odds']}/{len(matches)} 场")
            return matches
    except Exception as exc:  # noqa: BLE001 - 兜底失败保留原空结果
        print(f"  [500.com 兜底] 失败: {type(exc).__name__}: {exc}")
    return {}


# 竞彩官方计算器API — Ultra 8.2: 已合并到主 API (SPORTTERY_URL)
# enrich_sporttery_extra 不再需要单独请求, Calculator API 已直接返回
# bettingSingle / homeRank / awayRank / hadTrend / hhadTrend
def enrich_sporttery_extra(matches):
    """Ultra 8.2: 无需额外请求 (Calculator API 已含增强字段)
    
    保留此函数以兼容旧调用链, 不执行任何操作。
    增强字段已由 fetch_sporttery_matches 直接注入:
      betting_single, home_rank, away_rank, had_trend, hhad_trend
    """
    if not matches:
        return
    # 增强字段已在 fetch_sporttery_matches 中注入, 此处仅打印确认
    n = sum(1 for m in matches.values() if m.get('had_trend'))
    if n:
        print(f"  [增强] 单关标识/排名/赔率趋势: {n}场 (Calculator API 自带)")


def fetch_sporttery_matches_from_results(match_numbers, target_date=None):
    """从sporttery结果API获取已完场比赛的赔率数据(回退方案)
    当getMatchListV1不再返回已完场比赛时使用

    target_date: 若指定 (如 '2026-07-29'), 仅查询该日期±1天的结果
                 避免7天窗口内取到错误日期的同编号比赛
    """
    RESULT_URL = "https://webapi.sporttery.cn/gateway/uniform/football/getUniformMatchResultV1.qry"
    RESULT_HEADERS = {
        'User-Agent': 'Mozilla/5.0',
        'Referer': 'https://www.lottery.gov.cn/jc/zqsgkj/',
        'Accept': 'application/json',
    }

    # 查询范围: 有目标日期时仅查±1天, 否则查最近7天
    if target_date:
        try:
            td = datetime.strptime(target_date, '%Y-%m-%d')
            date_begin = (td - timedelta(days=1)).strftime('%Y-%m-%d')
            date_end = (td + timedelta(days=1)).strftime('%Y-%m-%d')
            print(f"  [结果API] 按目标日期查询: {date_begin} ~ {date_end}")
        except ValueError:
            today = datetime.now()
            date_begin = (today - timedelta(days=7)).strftime('%Y-%m-%d')
            date_end = today.strftime('%Y-%m-%d')
    else:
        today = datetime.now()
        date_begin = (today - timedelta(days=7)).strftime('%Y-%m-%d')
        date_end = today.strftime('%Y-%m-%d')
    
    all_results = {}
    page = 1
    while True:
        params = {
            'matchBeginDate': date_begin,
            'matchEndDate': date_end,
            'leagueId': '',
            'pageSize': '30',
            'pageNo': str(page),
            'isFix': '0',
            'matchPage': '1',
            'pcOrWap': '1',
        }
        r = fetch_with_retry(RESULT_URL, RESULT_HEADERS, params=params)
        data = r.json()
        val = data.get('value', {})
        results = val.get('matchResult', [])
        if not results:
            break
        for m in results:
            key = m.get('matchNumStr', '')
            if key:
                # Ultra 6.5: 同一编号(如"周日201")在7天窗口内可能出现两次(上周日+本周日),
                # 必须保留 matchDate 最新的一条 (旧版直接覆盖, 后翻页的旧数据会顶掉新数据,
                # 导致停售回退拿到上周的同编号比赛)
                old = all_results.get(key)
                if old is None or str(m.get('matchDate', '')) >= str(old.get('matchDate', '')):
                    all_results[key] = m
        total_pages = val.get('pages', 1)
        if page >= total_pages:
            break
        page += 1
    
    # 筛选目标比赛
    matches = {}
    for key, m in all_results.items():
        # 从matchNumStr提取编号 (如 "周四201" → "201")
        match_num = key[-3:] if len(key) >= 3 else ''
        # Ultra 13.13: 批次模式 match_numbers=None 表示不限场次
        if match_numbers and match_num not in match_numbers:
            continue
        
        weekday = key[:-3] if len(key) > 3 else ''
        full_num = str(m.get('matchNum', ''))
        
        had = {}
        hhad = {}
        # 缺失字段一律 None (不补 0); 无让球数时 goalLine 保持 None, 不写 0
        had = _odds_triplet(m)
        _hhad_h = _fopt(m.get('hhadH'))
        _hhad_d = _fopt(m.get('hhadD'))
        _hhad_a = _fopt(m.get('hhadA'))
        _gl = _fopt(m.get('goalLine'))
        if _hhad_h is not None and _hhad_h > 0:
            hhad = {'h': _hhad_h, 'd': _hhad_d, 'a': _hhad_a, 'goalLine': _gl}
        elif _gl is not None:
            hhad = {'goalLine': _gl}  # 仅有让球数, 赔率由getFixedBonusV1补充

        
        matches[key] = {
            'match_num': match_num,
            'full_num': full_num,
            'weekday': weekday,
            'key': key,
            'match_id': m.get('matchId'),
            'league': m.get('leagueNameAbbr', ''),
            'home': m.get('homeTeam', ''),
            'away': m.get('awayTeam', ''),
            'match_date': m.get('matchDate', ''),
            'match_time': '',
            'HAD': had,
            'HHAD': hhad,
        }
        print(f"    结果API: {key} {matches[key]['home']} vs {matches[key]['away']} | HAD={had.get('h','')}/{had.get('d','')}/{had.get('a','')}")
    
    return matches


def fetch_sporttery_fixed_bonus(match_id):
    """获取竞彩官方固定奖金 (Ultra 6.5) — 比分/总进球/半全场赔率

    端点: getFixedBonusV1.qry (纯requests, 通用, 无需登录)
    用途: 竞彩 CRS(比分)/TTG(总进球)/HAFU(半全场) 官方赔率,
          与模型概率做 EV 价值分析 — 这才是实际投注时的赔率。

    返回: {'ttg': {0..7: odds}, 'hafu': {'胜胜'..'负负': odds},
           'crs': {'1-0': odds, ...}, 'crs_other': {'胜其他': odds,...}} 或 None
    """
    if not match_id:
        return None
    url = "https://webapi.sporttery.cn/gateway/uniform/football/getFixedBonusV1.qry"
    try:
        r = fetch_with_retry(url, SPORTTERY_HEADERS, params={'clientCode': '3001', 'matchId': str(match_id)}, timeout=10)
        v = r.json().get('value', {}).get('oddsHistory') or {}
        if not v:
            return None

        out = {}

        # HAD 胜平负终赔+初赔 (从hadList提取)
        # 初赔=第一条(seq=0), 终赔=最新一条(最后)
        had_list = v.get('hadList') or []
        if had_list:
            # 终赔 (缺失字段保留 None, 不补 0)
            had_latest = had_list[-1]
            had_h = _fopt(had_latest.get('h'))
            had_d = _fopt(had_latest.get('d'))
            had_a = _fopt(had_latest.get('a'))
            if had_h is not None and had_h > 0:
                out['had'] = {'h': had_h, 'd': had_d, 'a': had_a}
            # 初赔 (第一条)
            had_first = had_list[0]
            had_init_h = _fopt(had_first.get('h'))
            had_init_d = _fopt(had_first.get('d'))
            had_init_a = _fopt(had_first.get('a'))
            if had_init_h is not None and had_init_h > 0:
                out['had_init'] = {'h': had_init_h, 'd': had_init_d, 'a': had_init_a}

        # HHAD 让球胜平负终赔+初赔 (从hhadList提取)
        hhad_list = v.get('hhadList') or []
        if hhad_list:
            # 终赔 (goalLine 缺失保持 None, 不写 0)
            hhad_latest = hhad_list[-1]
            hhad_h = _fopt(hhad_latest.get('h'))
            hhad_d = _fopt(hhad_latest.get('d'))
            hhad_a = _fopt(hhad_latest.get('a'))
            gl = _fopt(hhad_latest.get('goalLine'))
            if hhad_h is not None and hhad_h > 0:
                out['hhad'] = {'h': hhad_h, 'd': hhad_d, 'a': hhad_a, 'goalLine': gl}
            # 初赔 (第一条)
            hhad_first = hhad_list[0]
            hhad_init_h = _fopt(hhad_first.get('h'))
            hhad_init_d = _fopt(hhad_first.get('d'))
            hhad_init_a = _fopt(hhad_first.get('a'))
            gl_init = _fopt(hhad_first.get('goalLine'))
            if gl_init is None:
                gl_init = gl
            if hhad_init_h is not None and hhad_init_h > 0:
                out['hhad_init'] = {'h': hhad_init_h, 'd': hhad_init_d,
                                    'a': hhad_init_a, 'goalLine': gl_init}


        # TTG 总进球: s0..s7 (7=7+球), f后缀为停售标记
        ttg_raw = (v.get('ttgList') or [{}])[0]
        ttg = {}
        for k in range(8):
            val = ttg_raw.get(f's{k}')
            if val and float(val) > 1:
                ttg[k] = float(val)
        if ttg:
            out['ttg'] = ttg

        # HAFU 半全场: hh/hd/ha/dh/dd/da/ah/ad/aa (前=半场结果, 后=全场结果; h主胜 d平 a客胜)
        hafu_raw = (v.get('hafuList') or [{}])[0]
        hafu_map = {'hh': '胜胜', 'hd': '胜平', 'ha': '胜负',
                    'dh': '平胜', 'dd': '平平', 'da': '平负',
                    'ah': '负胜', 'ad': '负平', 'aa': '负负'}
        hafu = {}
        for code, name in hafu_map.items():
            val = hafu_raw.get(code)
            if val and float(val) > 1:
                hafu[name] = float(val)
        if hafu:
            out['hafu'] = hafu

        # CRS 比分: s{主}sa{客}格式为 s01s00=1-0 (两位数字), s-1sh/s-1sd/s-1sa=胜/平/负其他
        crs_raw = (v.get('crsList') or [{}])[0]
        crs, crs_other = {}, {}
        other_map = {'s-1sh': '胜其他', 's-1sd': '平其他', 's-1sa': '负其他'}
        for code, val in crs_raw.items():
            if code.endswith('f') or not val:
                continue
            try:
                fval = float(val)
            except (ValueError, TypeError):
                continue
            if fval <= 1:
                continue
            if code in other_map:
                crs_other[other_map[code]] = fval
            else:
                m = re.match(r's(\d{2})s(\d{2})$', code)
                if m:
                    crs[f"{int(m.group(1))}-{int(m.group(2))}"] = fval
        if crs:
            out['crs'] = crs
        if crs_other:
            out['crs_other'] = crs_other

        return out if out else None
    except Exception:
        return None


# ============================================================
# Phase 2: 500.com 首页 — 自动匹配 fixture_id
# ============================================================
def fetch_500_fixture_ids():
    """从500.com赔率首页提取 场次编号→fixture_id 映射
    Key格式: '周X编号' (如 '周四201')，与sporttery的key一致
    匹配逻辑: 每个fid链接前最近的'周X编号'即为对应场次
    
    若赔率首页无已完场比赛, 回退到直播页面提取
    """
    fixture_map = fetch_500_fixture_ids_from_odds()
    if not fixture_map:
        print("  [回退] 赔率首页无数据, 从直播页面获取fixture_id...")
        fixture_map = fetch_500_fixture_ids_from_live()
    return fixture_map


def fetch_500_fixture_ids_from_odds():
    """从500.com赔率首页提取fixture_id映射 (行级 DOM)

    每行 <tr data-fid="..."> 内同时含场次编号(周X编号)与 fid, 不再靠
    「编号位置 → 下一个 fid 位置」的文本排序推断 (旧实现跨行时会错位)。
    """
    r = fetch_with_retry('https://odds.500.com/', HEADERS_500, encoding='gb2312')
    html = r.text
    root = parse_html(html)
    fixture_map = {}
    if root is not None:
        for row in find_all(root, 'tr'):
            fid = row.get('data-fid')
            if not fid:
                inp = find_first(row, 'input', attrs={'name': 'check_id[]'})
                fid = inp.get('value') if inp is not None else None
            if not fid:
                continue
            key_match = re.search(r'周[一二三四五六日]\d{3}', text_of(row))
            if not key_match:
                continue
            fixture_map.setdefault(key_match.group(0), int(fid))
        if not fixture_map:
            fetch_diag.record('500', '500_odds_home', fetch_diag.STRUCTURE_CHANGED,
                              stage='dom', url='https://odds.500.com/',
                              http_status=r.status_code, html_len=len(html),
                              detail='anchor_missing: tr[data-fid]+周X编号')
    else:
        fetch_diag.record('500', '500_odds_home', fetch_diag.STRUCTURE_CHANGED,
                          stage='dom', url='https://odds.500.com/',
                          http_status=r.status_code, html_len=len(html),
                          detail='html_unparsable')

    if fixture_map:
        return fixture_map

    # 行级定位整体失败 → 旧文本排序逻辑兜底 (记 legacy_fallback)
    events = []
    for m in re.finditer(r'周[一二三四五六日]\d{3}', html):
        events.append((m.start(), 'num', m.group()))
    for m in re.finditer(r'shuju-(\d+)\.shtml', html):
        events.append((m.start(), 'fid', m.group(1)))
    events.sort()
    last_num = None
    for pos, typ, val in events:
        if typ == 'num':
            last_num = val
        elif typ == 'fid' and last_num:
            fixture_map[last_num] = int(val)
    if fixture_map:
        fetch_diag.record('500', '500_odds_home', fetch_diag.LEGACY_FALLBACK,
                          stage='parse', url='https://odds.500.com/',
                          http_status=r.status_code, detail='row_dom_failed')
    return fixture_map


def fetch_500_fixture_ids_from_live():
    """从500.com直播页面提取fixture_id映射(已完场比赛回退方案)

    直播页每场是一个 <tr ... fid="...">, 编号在该行第一个单元格。
    旧正则 `(周X编号).*?fid="(\\d+)"` 依赖两段文本的相对顺序, 实测整列错位一位。
    """
    try:
        r = fetch_with_retry('https://live.500.com/', HEADERS_500, encoding='gb2312')
        html = r.text
    except Exception as e:
        print(f"  直播页面请求失败: {e}")
        reason, detail = fetch_diag.classify_exception(e)
        fetch_diag.record('500', '500_live', reason, stage='http',
                          url='https://live.500.com/', detail=detail)
        return {}

    root = parse_html(html)
    fixture_map = {}
    if root is not None:
        for row in find_all(root, 'tr'):
            fid = row.get('fid')
            if not fid:
                continue
            key_match = re.search(r'周[一二三四五六日]\d{3}', text_of(row))
            if not key_match:
                continue
            fixture_map.setdefault(key_match.group(0), int(fid))
        if not fixture_map:
            fetch_diag.record('500', '500_live', fetch_diag.STRUCTURE_CHANGED,
                              stage='dom', url='https://live.500.com/',
                              http_status=r.status_code, html_len=len(html),
                              detail='anchor_missing: tr[fid]+周X编号')
            # 结构异常 → 旧正则兜底 (记录来源)
            for m in re.finditer(r'(周[一二三四五六日]\d{3}).*?fid="(\d+)"', html, re.DOTALL):
                fixture_map.setdefault(m.group(1), int(m.group(2)))
            if fixture_map:
                fetch_diag.record('500', '500_live', fetch_diag.LEGACY_FALLBACK,
                                  stage='parse', url='https://live.500.com/',
                                  http_status=r.status_code, detail='row_dom_failed')
    else:
        fetch_diag.record('500', '500_live', fetch_diag.STRUCTURE_CHANGED,
                          stage='dom', url='https://live.500.com/',
                          http_status=r.status_code, html_len=len(html),
                          detail='html_unparsable')

    return fixture_map

# ============================================================
# Phase 3: 500.com 并行数据获取 (ouzhi + shuju)
# ============================================================
def fetch_ouzhi_json(fid, match_num=None):
    """HTTP获取500.com百家欧指JSON
    注意: 临近开赛时API可能返回返还率(0.xx)而非赔率(>1.0)
    此时从shuju页面的"平均"欧指获取实际赔率

    解析: 结构化 JSON 数组 ([[w,d,l,"时间"], ...]), 不再用字面量正则拆字段。
    结构变更/软拦截分别记录, 解析为空但页面正常也会显式标记。
    """
    url = f"https://odds.500.com/fenxi/json/ouzhi.php?fid={fid}&cid=&type=0"
    r = fetch_with_retry(url, HEADERS_500)
    text = (r.text or '').strip()

    check = classify_response(r.status_code, r.headers, text,
                              url_type='500_ouzhi_json', expect_json=True)
    if check['verdict'] != 'ok':
        fetch_diag.record('500', '500_ouzhi_json',
                          fetch_diag.SOFT_BLOCK if check['is_blocked'] else check['reason'],
                          stage='response', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code, html_len=len(text),
                          marker=check['marker'], verdict=check['verdict'],
                          detail=check['detail'])
        return None

    try:
        data = json.loads(text)
    except (ValueError, TypeError) as e:
        # JSON 主体损坏 → 旧字面量正则兜底 (保持与改造前一致的可解析能力)
        arrays = re.findall(r'\[([0-9.]+),([0-9.]+),([0-9.]+),"([0-9:\-\s]+)"\]', text)
        if arrays:
            fetch_diag.record('500', '500_ouzhi_json', fetch_diag.LEGACY_FALLBACK,
                              stage='parse', match_num=match_num, fixture_id=fid,
                              url=url, http_status=r.status_code, detail=str(e)[:200])
            return _ouzhi_from_arrays([[float(a), float(b), float(c), arrays[0][3]]
                                       for a, b, c, _ in arrays])
        fetch_diag.record('500', '500_ouzhi_json', fetch_diag.INVALID_JSON,
                          stage='parse', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code, html_len=len(text),
                          detail=str(e)[:200])
        return None

    entries = []
    bad = 0
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, (list, tuple)) or len(item) < 4:
                bad += 1
                continue
            try:
                w, d, l = float(item[0]), float(item[1]), float(item[2])
            except (TypeError, ValueError):
                bad += 1
                continue
            if not re.fullmatch(r'[0-9:\-\s]+', str(item[3])):
                bad += 1
                continue
            entries.append((w, d, l))
    else:
        bad += 1

    if bad:
        fetch_diag.record('500', '500_ouzhi_json', fetch_diag.FIELD_MISSING,
                          stage='parse', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code,
                          detail=f'entries_skipped={bad}')
    if not entries:
        fetch_diag.record('500', '500_ouzhi_json', fetch_diag.EMPTY_BUT_HEALTHY,
                          stage='parse', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code, html_len=len(text),
                          detail='json_array_empty_or_no_valid_entry')
        return None

    latest = entries[0]
    initial = entries[-1]
    latest_w, latest_d, latest_l = latest
    init_w, init_d, init_l = initial

    # 检测是否为返还率（值<1.0）而非赔率（值>1.0）
    is_return_rate = latest_w < 1.0 or latest_d < 1.0 or latest_l < 1.0

    return {
        'latest_w': latest_w, 'latest_d': latest_d, 'latest_l': latest_l,
        'init_w': init_w, 'init_d': init_d, 'init_l': init_l,
        'count': len(entries),
        'change_w': latest_w - init_w,
        'is_return_rate': is_return_rate,  # 标记是否为返还率格式
    }


def _ouzhi_from_arrays(arrays):
    """旧正则兜底路径的组装 (与改造前逻辑一致)"""
    latest = arrays[0]
    initial = arrays[-1]
    latest_w, latest_d, latest_l = latest[0], latest[1], latest[2]
    init_w, init_d, init_l = initial[0], initial[1], initial[2]
    is_return_rate = latest_w < 1.0 or latest_d < 1.0 or latest_l < 1.0
    return {
        'latest_w': latest_w, 'latest_d': latest_d, 'latest_l': latest_l,
        'init_w': init_w, 'init_d': init_d, 'init_l': init_l,
        'count': len(arrays),
        'change_w': latest_w - init_w,
        'is_return_rate': is_return_rate,
    }

def fetch_shuju_page(fid):
    """HTTP获取500.com数据页面并解析关键信息"""
    url = f"https://odds.500.com/fenxi/shuju-{fid}.shtml"
    r = fetch_with_retry(url, HEADERS_500, encoding='gb2312')
    html = r.text
    html_clean = re.sub(r'<[^>]+>', '', html)
    info = {}
    
    # 近况走势
    form = re.findall(r'近况走势\s*-\s*([WLD]{4,12})', html_clean)
    if form:
        info['form_home'] = form[0]
        info['form_away'] = form[1] if len(form) > 1 else ''
    
    # 推介
    rec = re.findall(r'推介\s*-\s*([^\s]+)\s+([赢贏输])', html_clean)
    if rec:
        info['recommendation'] = f"{rec[0][0]} {rec[0][1]}"
    else:
        rec2 = re.findall(r'推介\s*-\s*(\S+)', html_clean)
        if rec2:
            info['recommendation'] = rec2[0]
    
    # 近10场战绩
    stats = re.findall(r'([\u4e00-\u9fa5A-Za-z·]{2,15})近10场战绩(\d+)胜(\d+)平(\d+)负进(\d+)球失(\d+)球', html_clean)
    if stats:
        for s in stats:
            name = s[0].strip()
            if name and len(name) < 15:
                info[f'stats_{name}'] = {'W': int(s[1]), 'D': int(s[2]), 'L': int(s[3]),
                                          'gf': int(s[4]), 'ga': int(s[5]),
                                          'avg_gf': round(int(s[4])/10, 1), 'avg_ga': round(int(s[5])/10, 1)}
    
    # 对赛成绩
    h2h = re.findall(r'对赛成绩\s*-\s*\S+\s*(\d+)胜(\d+)和(\d+)负', html_clean)
    if h2h:
        info['h2h'] = f"{h2h[0][0]}胜{h2h[0][1]}和{h2h[0][2]}负"
    
    # 评语
    comment_patterns = [
        r'([\u4e00-\u9fa5，。、]{15,80}(?:取胜|获胜|赢球|不败|大胜|失利|输球|失分))',
        r'((?:坐镇|此番|此行|有力)[^<]{10,60}(?:取胜|获胜|赢|不败))',
    ]
    for pattern in comment_patterns:
        comment = re.findall(pattern, html_clean)
        if comment:
            info['comment'] = comment[0].strip()
            break
    
    # 平均欧指 (从shuju页面提取，作为ouzhi API的备用)
    # 格式: "平均 1.85 3.40 3.57" 或类似
    avg_odds = re.findall(r'平均\s*([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)', html_clean)
    if avg_odds:
        # 取最后一组（通常是最终平均欧指）
        last = avg_odds[-1]
        w, d, l = float(last[0]), float(last[1]), float(last[2])
        if w > 1.0 and d > 1.0 and l > 1.0:  # 确保是赔率格式(>1.0)
            info['avg_odds'] = {'w': w, 'd': d, 'l': l}
    
    return info

def _parse_goal_line_str(gl_str):
    """解析盘口字符串: 2.5→2.5, 2/2.5→2.25, 2.5/3→2.75; 非法返回 None"""
    s = str(gl_str or '').strip()
    if not s:
        return None
    try:
        if '/' in s:
            parts = s.split('/')
            if len(parts) != 2:
                return None
            return (float(parts[0]) + float(parts[1])) / 2
        return float(s)
    except (TypeError, ValueError):
        return None


def _odds_num_from_text(t):
    """从单元格文本提取赔率数字 (去掉 ↑↓ 等升降标记); 无数字返回 None"""
    m = re.match(r'(\d+(?:\.\d+)?)', str(t or '').replace('\xa0', ' ').strip())
    return float(m.group(1)) if m else None


def _parse_ou_table(table_node):
    """解析一张大小球盘口表的第一行 → (大赔率, 盘口, 小赔率) 或 None"""
    if table_node is None:
        return None
    rows = find_all(table_node, 'tr')
    if not rows:
        return None
    cells = child_nodes(rows[0], 'td')
    if len(cells) < 3:
        return None
    over = _odds_num_from_text(text_of(cells[0]))
    goal = _parse_goal_line_str(text_of(cells[1]))
    if goal is None:
        ref = cells[1].get('ref')
        if ref:
            try:
                goal = abs(float(ref))
            except (TypeError, ValueError):
                goal = None
    under = _odds_num_from_text(text_of(cells[2]))
    if over is None or goal is None or under is None:
        return None
    return over, goal, under


def _daxiao_missing():
    return {
        'goal_line': None,
        'initial_goal_line': None,
        'avg_goal_line': None,
        'source': '缺失(无盘口数据)',
        'all_goal_lines': [],
        'num_bookmakers': 0,
    }


def _legacy_daxiao(html):
    """旧「去标签 + 空白分隔正则」实现, 仅在 DOM 行级定位失败时兜底"""
    html_clean = re.sub(r'<[^>]+>', ' ', html)
    html_clean = re.sub(r'\s+', ' ', html_clean)

    all_goal_lines = []
    all_over_odds = []
    all_under_odds = []
    all_initial_lines = []

    instant_pattern = re.compile(
        r'([0-9]\.?[0-9]*)[↑↓]?\s+'
        r'([0-9](?:\.5)?(?:/[0-9](?:\.5)?)?)\s+'
        r'([0-9]\.?[0-9]*)[↑↓]?\s+'
        r'\d{2}-\d{2}\s+\d{2}:\d{2}'
    )
    for m in instant_pattern.finditer(html_clean):
        over_odds = float(m.group(1))
        goal_line = _parse_goal_line_str(m.group(2))
        if goal_line is None:
            continue
        if 0.5 <= goal_line <= 6.0:
            all_goal_lines.append(goal_line)
            all_over_odds.append(over_odds)
            all_under_odds.append(float(m.group(3)))

    init_section = html_clean.split('初始大小')
    if len(init_section) > 1:
        init_pattern = re.compile(
            r'([0-9]\.?[0-9]*)\s+'
            r'([0-9](?:\.5)?(?:/[0-9](?:\.5)?)?)\s+'
            r'([0-9]\.?[0-9]*)\s+'
            r'\d{2}-\d{2}\s+\d{2}:\d{2}'
        )
        for m in init_pattern.finditer(init_section[1][:5000]):
            goal_line = _parse_goal_line_str(m.group(2))
            if goal_line is not None and 0.5 <= goal_line <= 6.0:
                all_initial_lines.append(goal_line)

    avg_match = re.search(
        r'平均值\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)',
        html_clean
    )
    avg_goal_line = float(avg_match.group(2)) if avg_match else None
    return all_goal_lines, all_over_odds, all_under_odds, all_initial_lines, avg_goal_line


def fetch_daxiao_goal_line(fid, match_num=None):
    """从500.com大小球页面提取即时盘口（goal line）

    结构化解析: 按「公司行」(<tr xls="row">, 内含 span.quancheng) 定位,
    行内两张 table.pl_table_data 依次为即时盘/初始盘; 逐单元格读赔率与盘口。
    不再用「去标签 + 空白分隔正则」(旧实现把公司序号/初盘行混进即时列)。

    返回:
        {
            'goal_line': float,        # 即时盘口（众数）
            'initial_goal_line': float, # 初始盘口（众数）
            'avg_goal_line': float,     # 平均值盘口
            'over_odds': float,         # 即时大球赔率均值
            'under_odds': float,        # 即时小球赔率均值
            'source': str,              # 数据来源描述
            'all_goal_lines': list,     # 各盘口值及出现次数
            'num_bookmakers': int,      # 博彩公司数量
        }
    """
    url = f'https://odds.500.com/fenxi/daxiao-{fid}.shtml'
    r = fetch_with_retry(url, HEADERS_500, encoding='gb2312')
    html = r.text

    check = classify_response(r.status_code, r.headers, html, url_type='500_daxiao')
    if check['verdict'] != 'ok':
        fetch_diag.record('500', '500_daxiao',
                          fetch_diag.SOFT_BLOCK if check['is_blocked'] else check['reason'],
                          stage='response', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code, html_len=len(html),
                          marker=check['marker'], verdict=check['verdict'],
                          detail=check['detail'])
        return _daxiao_missing()

    all_goal_lines = []
    all_over_odds = []
    all_under_odds = []
    all_initial_lines = []
    avg_goal_line = None

    root = parse_html(html)
    rows = []
    if root is not None:
        rows = find_all(root, 'tr', attrs={'xls': 'row'})
        if not rows:
            # 兼容 xls 属性被移除但仍保留公司 span 的页面
            rows = [tr for tr in find_all(root, 'tr')
                    if find_first(tr, 'span', cls='quancheng') is not None]
        if not rows:
            fetch_diag.record('500', '500_daxiao', fetch_diag.STRUCTURE_CHANGED,
                              stage='dom', match_num=match_num, fixture_id=fid,
                              url=url, http_status=r.status_code, html_len=len(html),
                              detail='anchor_missing: tr[xls=row]/span.quancheng')
    else:
        fetch_diag.record('500', '500_daxiao', fetch_diag.STRUCTURE_CHANGED,
                          stage='dom', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code, html_len=len(html),
                          detail='html_unparsable')

    if rows:
        bad_rows = 0
        for row in rows:
            tables = find_all(row, 'table', cls='pl_table_data')
            if len(tables) < 2:
                bad_rows += 1
                continue
            instant = _parse_ou_table(tables[0])
            initial = _parse_ou_table(tables[1])
            if instant is None and initial is None:
                bad_rows += 1
                continue
            if instant:
                over, goal, under = instant
                if 0.5 <= goal <= 6.0:
                    all_goal_lines.append(goal)
                    all_over_odds.append(over)
                    all_under_odds.append(under)
            if initial:
                goal = initial[1]
                if 0.5 <= goal <= 6.0:
                    all_initial_lines.append(goal)
        if bad_rows:
            fetch_diag.record('500', '500_daxiao', fetch_diag.NODE_MISSING,
                              stage='parse', match_num=match_num, fixture_id=fid,
                              url=url, http_status=r.status_code,
                              detail=f'rows_without_two_pl_table_data={bad_rows}')

        # ===== 平均值行: <tr xls="footer"> 内 td 文本含「平均值」=====
        for row in find_all(root, 'tr'):
            cells = child_nodes(row, 'td')
            if not any(text_of(c) == '平均值' for c in cells):
                continue
            tables = find_all(row, 'table', cls='pl_table_data')
            if tables:
                parsed = _parse_ou_table(tables[0])
                if parsed:
                    avg_goal_line = parsed[1]
            break

    if not rows:
        # 行级结构不可用 → 旧正则兜底 (保持已成功场次不退化)
        (all_goal_lines, all_over_odds, all_under_odds,
         all_initial_lines, avg_goal_line) = _legacy_daxiao(html)
        if all_goal_lines or avg_goal_line:
            fetch_diag.record('500', '500_daxiao', fetch_diag.LEGACY_FALLBACK,
                              stage='parse', match_num=match_num, fixture_id=fid,
                              url=url, http_status=r.status_code,
                              detail='row_dom_failed')

    # ===== 选择最终盘口 =====
    if all_goal_lines:
        counter = Counter(all_goal_lines)
        mode_goal_line = counter.most_common(1)[0][0]
        avg_over = sum(all_over_odds) / len(all_over_odds)
        avg_under = sum(all_under_odds) / len(all_under_odds)
        init_mode = Counter(all_initial_lines).most_common(1)[0][0] if all_initial_lines else mode_goal_line

        # 升级1: 加权中位数盘口 + 初终盘Kalman混合 (对离群盘口稳健)
        # 众数易被单家异常盘口带偏; 中位数稳健, Kalman按临场信息量加权初/终盘
        if _MU and UPGRADES.get('robust_goal_line'):
            try:
                _robust_gl = _MU.robust_goal_line(all_goal_lines)
                if _robust_gl:
                    mode_goal_line = _robust_gl
                if all_initial_lines:
                    _robust_init = _MU.robust_goal_line(all_initial_lines)
                    if _robust_init:
                        init_mode = _robust_init
                # Kalman混合后吸附到0.25标准盘口 (下游over_prob仅识别.0/.25/.5/.75)
                _blended = _MU.kalman_blend_goal_line(init_mode, mode_goal_line)
                mode_goal_line = round(_blended * 4) / 4
            except Exception as _e:
                logging.debug('v215_e2e: silent skip: %r', _e)

        return {
            'goal_line': mode_goal_line,
            'initial_goal_line': init_mode,
            'avg_goal_line': avg_goal_line or round(sum(all_goal_lines)/len(all_goal_lines), 2),
            'over_odds': round(avg_over, 2),
            'under_odds': round(avg_under, 2),
            'source': f'500.com大小球({len(all_goal_lines)}家)',
            'all_goal_lines': sorted(counter.items()),
            'num_bookmakers': len(all_goal_lines),
        }
    elif avg_goal_line:
        return {
            'goal_line': round(avg_goal_line, 2),
            'initial_goal_line': round(avg_goal_line, 2),
            'avg_goal_line': round(avg_goal_line, 2),
            'source': '500.com平均值',
            'all_goal_lines': [],
            'num_bookmakers': 0,
        }
    else:
        # 盘口缺失: 返回 None + 显式来源标记 (禁止写入 2.5 伪造盘口)
        fetch_diag.record('500', '500_daxiao', fetch_diag.EMPTY_BUT_HEALTHY,
                          stage='parse', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code,
                          detail='no_goal_line_in_healthy_page')
        return _daxiao_missing()

# ============================================================
# Phase 3b: 500.com 初赔数据提取 (AJAX HTML端点)
# 通过 /fenxi1/ 端点获取各博彩公司的即时+初盘数据
# ============================================================
def _parse_handicap_table(t_node):
    """解析亚指/大小球数据表格, 返回 {handicap, over, under, handicap_text} 或 None

    t_node 可以是 html_dom.Node (行内 table), 也可以是表格内层 HTML 字符串 (兜底路径)。
    盘口值取 <td ref="..."> 的属性 (结构化), 不再从 td 标签文本里正则抠 ref。
    """
    if isinstance(t_node, str):
        root = parse_html('<table>' + t_node + '</table>')
        table = find_first(root, 'table') if root is not None else None
    else:
        table = t_node
    if table is None:
        return None
    trs = find_all(table, 'tr')
    if not trs:
        return None
    cells = child_nodes(trs[0], 'td')
    if len(cells) < 3:
        return None
    # 上水/大球 (水位可能是2-3位小数)
    over_text = text_of(cells[0])
    over_val = re.match(r'(\d+\.\d{2,3})', over_text)
    if not over_val:
        return None  # 表头行
    # 盘口: ref 属性在 td 节点上
    ref = cells[1].get('ref')
    if ref is None:
        return None
    try:
        handicap = float(ref)
    except (TypeError, ValueError):
        return None
    # 下水/小球
    under_text = text_of(cells[2])
    under_val = re.match(r'(\d+\.\d{2,3})', under_text)
    if not under_val:
        return None
    return {
        'handicap': handicap,
        'handicap_text': text_of(cells[1]),
        'over': float(over_val.group(1)),
        'under': float(under_val.group(1)),
    }


def _company_rows(html, url_type, match_num=None, fid=None, url=None, status=None, source='500'):
    """按公司行定位 (<tr xls="row"> / 含 span.quancheng)。失败返回 None 并记录原因。"""
    root = parse_html(html)
    if root is None:
        fetch_diag.record(source, url_type, fetch_diag.STRUCTURE_CHANGED,
                          stage='dom', match_num=match_num, fixture_id=fid, url=url,
                          http_status=status, html_len=len(html),
                          detail='html_unparsable')
        return None
    rows = find_all(root, 'tr', attrs={'xls': 'row'})
    if not rows:
        rows = [tr for tr in find_all(root, 'tr')
                if find_first(tr, 'span', cls='quancheng') is not None]
    if not rows:
        fetch_diag.record(source, url_type, fetch_diag.STRUCTURE_CHANGED,
                          stage='dom', match_num=match_num, fixture_id=fid, url=url,
                          http_status=status, html_len=len(html),
                          detail='anchor_missing: tr[xls=row]/span.quancheng')
        return None
    return rows


def _pl_tables(row):
    return find_all(row, 'table', cls='pl_table_data')


def _two_decimal_cells(tr):
    """一行中「纯两位小数」单元格 → float 列表 (与旧实现的取值范围一致)"""
    vals = []
    for cell in child_nodes(tr, 'td'):
        t = text_of(cell)
        if re.fullmatch(r'\d+\.\d{2}', t):
            vals.append(float(t))
    return vals


def _legacy_initial_companies(html, kind):
    """旧「公司位置区间 + 表格位置」实现 (仅作兜底)"""
    company_positions = [(m.start(), m.group(1)) for m in
                         re.finditer(r'<span class="quancheng"[^>]*>([^<]+)</span>', html)]
    table_positions = [(m.start(), m.group(1)) for m in
                       re.finditer(r'<table[^>]*class="pl_table_data"[^>]*>(.*?)</table>',
                                   html, re.DOTALL)]
    companies = []
    for i, (comp_pos, comp_name) in enumerate(company_positions):
        next_pos = company_positions[i + 1][0] if i + 1 < len(company_positions) else len(html)
        if kind == 'ouzhi':
            for t_pos, t_html in table_positions:
                if t_pos > comp_pos and t_pos < next_pos:
                    trs = re.findall(r'<tr[^>]*>(.*?)</tr>', t_html, re.DOTALL)
                    if len(trs) >= 2:
                        inst = re.findall(r'<td[^>]*>(\s*\d+\.\d{2}\s*)</td>', trs[0])
                        init = re.findall(r'<td[^>]*>(\s*\d+\.\d{2}\s*)</td>', trs[1])
                        if len(inst) == 3 and len(init) == 3:
                            inst_t = tuple(float(v) for v in inst)
                            init_t = tuple(float(v) for v in init)
                            if all(v > 1.0 for v in inst_t + init_t):
                                companies.append({'company': comp_name,
                                                  'instant': inst_t, 'initial': init_t})
                            break
        else:
            parsed_tables = []
            for t_pos, t_html in table_positions:
                if t_pos > comp_pos and t_pos < next_pos:
                    parsed = _parse_handicap_table(t_html)
                    if parsed:
                        parsed_tables.append(parsed)
            if len(parsed_tables) >= 2:
                companies.append({'company': comp_name,
                                  'instant': parsed_tables[0],
                                  'initial': parsed_tables[1]})
    return companies

def fetch_initial_ouzhi(fid, match_num=None):
    """从500.com AJAX端点提取百家欧指即时+初盘 (胜/平/负)

    使用 /fenxi1/ouzhi.php?chupan=1 端点，HTML表格中:
    第一行=即时欧指, 第二行=初盘欧指
    过滤交易所(赔率<1.0), 只保留传统博彩公司

    解析: 按公司行 (<tr xls="row">, 含 span.quancheng) 定位, 行内表格结构化取数。
    返回: {
        'avg_instant': (w,d,l), 'avg_initial': (w,d,l),
        'change_w', 'change_d', 'change_l',  # 即时-初盘的变化
        'num_valid': int, 'companies': [...]
    } 或 None
    """
    url = f'https://odds.500.com/fenxi1/ouzhi.php?id={fid}&chupan=1&ctype=0&start=0&r=1&style=0&guojia=0&currentIndex=0'
    r = fetch_with_retry(url, HEADERS_500, encoding='gb2312')
    html = r.text

    check = classify_response(r.status_code, r.headers, html, url_type='500_init_ouzhi')
    if check['verdict'] != 'ok':
        fetch_diag.record('500', '500_init_ouzhi',
                          fetch_diag.SOFT_BLOCK if check['is_blocked'] else check['reason'],
                          stage='response', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code, html_len=len(html),
                          marker=check['marker'], verdict=check['verdict'],
                          detail=check['detail'])
        return None

    rows = _company_rows(html, '500_init_ouzhi', match_num, fid, url, r.status_code)
    companies = []
    if rows is not None:
        for row in rows:
            name = text_of(find_first(row, 'span', cls='quancheng'))
            for t in _pl_tables(row):
                trs = find_all(t, 'tr')
                if len(trs) < 2:
                    continue
                inst = _two_decimal_cells(trs[0])
                init = _two_decimal_cells(trs[1])
                if len(inst) == 3 and len(init) == 3:
                    if all(v > 1.0 for v in inst + init):
                        companies.append({
                            'company': name,
                            'instant': tuple(inst), 'initial': tuple(init)
                        })
                    break
    else:
        companies = _legacy_initial_companies(html, 'ouzhi')
        if companies:
            fetch_diag.record('500', '500_init_ouzhi', fetch_diag.LEGACY_FALLBACK,
                              stage='parse', match_num=match_num, fixture_id=fid,
                              url=url, http_status=r.status_code, detail='row_dom_failed')

    n = len(companies)
    if n == 0:
        fetch_diag.record('500', '500_init_ouzhi', fetch_diag.EMPTY_BUT_HEALTHY,
                          stage='parse', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code, html_len=len(html),
                          detail='no_valid_company_row')
        return None

    avg_inst = tuple(sum(c['instant'][i] for c in companies)/n for i in range(3))
    avg_init = tuple(sum(c['initial'][i] for c in companies)/n for i in range(3))

    return {
        'avg_instant': avg_inst,
        'avg_initial': avg_init,
        'change_w': round(avg_inst[0] - avg_init[0], 3),
        'change_d': round(avg_inst[1] - avg_init[1], 3),
        'change_l': round(avg_inst[2] - avg_init[2], 3),
        'num_valid': n,
    }

def fetch_initial_yazhi(fid, match_num=None):
    """从500.com AJAX端点提取亚指(让球)即时+初盘

    解析: 按公司行定位, 行内 table.pl_table_data 依次为即时/初盘, 盘口取 td[ref]。
    返回: {
        'instant': {handicap_mode, over_avg, under_avg},
        'initial': {handicap_mode, over_avg, under_avg},
        'num_valid': int, 'companies': [...]
    } 或 None
    """
    url = f'https://odds.500.com/fenxi1/yazhi.php?id={fid}&chupan=1&ctype=0&start=0&r=1&style=0&guojia=0&currentIndex=0'
    r = fetch_with_retry(url, HEADERS_500, encoding='gb2312')
    html = r.text

    check = classify_response(r.status_code, r.headers, html, url_type='500_init_yazhi')
    if check['verdict'] != 'ok':
        fetch_diag.record('500', '500_init_yazhi',
                          fetch_diag.SOFT_BLOCK if check['is_blocked'] else check['reason'],
                          stage='response', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code, html_len=len(html),
                          marker=check['marker'], verdict=check['verdict'],
                          detail=check['detail'])
        return None

    companies = []
    rows = _company_rows(html, '500_init_yazhi', match_num, fid, url, r.status_code)
    if rows is not None:
        for row in rows:
            name = text_of(find_first(row, 'span', cls='quancheng'))
            parsed = [p for p in (_parse_handicap_table(t) for t in _pl_tables(row)) if p]
            if len(parsed) >= 2:
                companies.append({
                    'company': name,
                    'instant': parsed[0], 'initial': parsed[1]
                })
    else:
        companies = _legacy_initial_companies(html, 'handicap')
        if companies:
            fetch_diag.record('500', '500_init_yazhi', fetch_diag.LEGACY_FALLBACK,
                              stage='parse', match_num=match_num, fixture_id=fid,
                              url=url, http_status=r.status_code, detail='row_dom_failed')

    n = len(companies)
    if n == 0:
        fetch_diag.record('500', '500_init_yazhi', fetch_diag.EMPTY_BUT_HEALTHY,
                          stage='parse', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code, html_len=len(html),
                          detail='no_valid_company_row')
        return None

    inst_h = [c['instant']['handicap'] for c in companies]
    init_h = [c['initial']['handicap'] for c in companies]

    return {
        'instant': {
            'handicap_mode': Counter(inst_h).most_common(1)[0][0],
            'over_avg': round(sum(c['instant']['over'] for c in companies)/n, 3),
            'under_avg': round(sum(c['instant']['under'] for c in companies)/n, 3),
        },
        'initial': {
            'handicap_mode': Counter(init_h).most_common(1)[0][0],
            'over_avg': round(sum(c['initial']['over'] for c in companies)/n, 3),
            'under_avg': round(sum(c['initial']['under'] for c in companies)/n, 3),
        },
        'num_valid': n,
    }

def fetch_initial_daxiao(fid, match_num=None):
    """从500.com AJAX端点提取大小球即时+初盘

    解析: 按公司行定位, 行内 table.pl_table_data 依次为即时/初盘, 盘口取 td[ref]。
    返回: {
        'instant': {goal_line_mode, over_avg, under_avg},
        'initial': {goal_line_mode, over_avg, under_avg},
        'num_valid': int, 'companies': [...]
    } 或 None
    """
    url = f'https://odds.500.com/fenxi1/daxiao.php?id={fid}&chupan=1&ctype=0&start=0&r=1&style=0&guojia=0&currentIndex=0'
    r = fetch_with_retry(url, HEADERS_500, encoding='gb2312')
    html = r.text

    check = classify_response(r.status_code, r.headers, html, url_type='500_init_daxiao')
    if check['verdict'] != 'ok':
        fetch_diag.record('500', '500_init_daxiao',
                          fetch_diag.SOFT_BLOCK if check['is_blocked'] else check['reason'],
                          stage='response', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code, html_len=len(html),
                          marker=check['marker'], verdict=check['verdict'],
                          detail=check['detail'])
        return None

    companies = []
    rows = _company_rows(html, '500_init_daxiao', match_num, fid, url, r.status_code)
    if rows is not None:
        for row in rows:
            name = text_of(find_first(row, 'span', cls='quancheng'))
            parsed = [p for p in (_parse_handicap_table(t) for t in _pl_tables(row)) if p]
            if len(parsed) >= 2:
                companies.append({
                    'company': name,
                    'instant': parsed[0], 'initial': parsed[1]
                })
    else:
        companies = _legacy_initial_companies(html, 'handicap')
        if companies:
            fetch_diag.record('500', '500_init_daxiao', fetch_diag.LEGACY_FALLBACK,
                              stage='parse', match_num=match_num, fixture_id=fid,
                              url=url, http_status=r.status_code, detail='row_dom_failed')

    n = len(companies)
    if n == 0:
        fetch_diag.record('500', '500_init_daxiao', fetch_diag.EMPTY_BUT_HEALTHY,
                          stage='parse', match_num=match_num, fixture_id=fid,
                          url=url, http_status=r.status_code, html_len=len(html),
                          detail='no_valid_company_row')
        return None

    inst_l = [c['instant']['handicap'] for c in companies]
    init_l = [c['initial']['handicap'] for c in companies]

    return {
        'instant': {
            'goal_line_mode': Counter(inst_l).most_common(1)[0][0],
            'over_avg': round(sum(c['instant']['over'] for c in companies)/n, 3),
            'under_avg': round(sum(c['instant']['under'] for c in companies)/n, 3),
        },
        'initial': {
            'goal_line_mode': Counter(init_l).most_common(1)[0][0],
            'over_avg': round(sum(c['initial']['over'] for c in companies)/n, 3),
            'under_avg': round(sum(c['initial']['under'] for c in companies)/n, 3),
        },
        'num_valid': n,
    }

def _persist_ou_snapshot(result, match_num):
    """大小球(O/U)盘口落库 — 只增不改, 任何异常静默跳过

    此前 O/U 盘口只在内存中用于 λ 锚定, 从未持久化, 导致回测无法复现生产锚定。
    本函数把每次抓到的临场盘口写入 historical_odds.odds_change_history
    (odds_type='ou'): goal_line 存盘口线, h/a 存大/小球赔率。
    match_db_id 记 0 (赛前该场尚未入 historical_matches), 回测按
    (match_date, home_team, away_team) 关联。
    """
    daxiao = result.get('daxiao') or {}
    try:
        gl = float(daxiao.get('goal_line'))
    except (TypeError, ValueError):
        return
    if not (0.5 <= gl <= 6.5):
        return
    home = (result.get('home') or '').strip()
    away = (result.get('away') or '').strip()
    md = (result.get('match_date') or '').strip()
    if not (home and away and md):
        return
    db = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      'predictions', 'historical_odds.db')
    conn = _db_connect(db, timeout=5)
    try:
        # 同场同盘口只记一次; 盘口变动则追加新 seq (保留变动轨迹)
        with _db_transaction(conn, immediate=True):
            _dup = conn.execute(
                """SELECT 1 FROM odds_change_history
                   WHERE odds_type='ou' AND match_date=? AND home_team=? AND away_team=?
                     AND goal_line=? LIMIT 1""", (md, home, away, str(gl))).fetchone()
            if _dup:
                return
            _seq = conn.execute(
                """SELECT COALESCE(MAX(seq), -1) + 1 FROM odds_change_history
                   WHERE odds_type='ou' AND match_date=? AND home_team=? AND away_team=?""",
                (md, home, away)).fetchone()[0]
            conn.execute(
                """INSERT INTO odds_change_history
                   (match_db_id,sporttery_match_id,match_date,league,home_team,away_team,
                    odds_type,update_time,seq,h,d,a,goal_line,created_at)
                   VALUES(0,?,?,?,?,?,'ou',?,?,?,NULL,?,?,?)""",
                (result.get('fixture_id'), md, result.get('league') or '',
                 home, away, datetime.now().strftime('%Y-%m-%d %H:%M:%S'), _seq,
                 daxiao.get('over_odds'), daxiao.get('under_odds'), str(gl),
                 datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
    finally:
        conn.close()


def fetch_one_match(match_num, match_info, fixture_id):
    """获取单场比赛全量500.com数据 (含初赔)
    
    Ultra-Opt: 6个独立HTTP请求并行 (旧版串行 6×10s=60s → 并行 ≈10s)
    """
    result = {**match_info, 'fixture_id': fixture_id}
    
    def _safe(fn):
        """安全调用, 异常返回None"""
        try:
            return fn(fixture_id)
        except Exception:
            return None

    def _safe_init(name, fn):
        """P1-5 (Ultra 13.10, 2026-08-16 冒烟修正): 初赔抓取失败强制重试1次 + 显式日志

        260816 冒烟实测: init_ouzhi/yazhi/daxiao 静默返回 None (页面结构变化/限流/空响应),
        无日志无重试, 初赔缺失直接影响市场锚回退(P0-1)和初终赔变动分析。
        规则: 第1次失败(异常或None) → 等1s重试1次 → 仍失败打印警告并返回None。
        """
        import time as _time
        for attempt in (1, 2):
            try:
                r = fn(fixture_id, match_num=match_num)
                if r is not None:
                    return r
                if attempt == 1:
                    print(f"  [初赔] ⚠️ {match_num} {name} 第1次无数据, 1s后重试")
                    _time.sleep(1)
                    continue
                print(f"  [初赔] ❌ {match_num} {name} 重试后仍无数据 (初赔缺失, 下游自动兜底)")
                return None
            except Exception as e:
                if attempt == 1:
                    print(f"  [初赔] ⚠️ {match_num} {name} 异常({str(e)[:50]}), 1s后重试")
                    _time.sleep(1)
                    continue
                print(f"  [初赔] ❌ {match_num} {name} 重试后仍失败: {str(e)[:60]}")
                return None
        return None
    
    # 6个请求全部并行 (仅依赖fixture_id, 无相互依赖); 初赔三盘走P1-5重试+日志包装
    with ThreadPoolExecutor(max_workers=6) as pool:
        fut_ouzhi = pool.submit(fetch_ouzhi_json, fixture_id, match_num)
        fut_shuju = pool.submit(fetch_shuju_page, fixture_id)
        fut_daxiao = pool.submit(fetch_daxiao_goal_line, fixture_id, match_num)
        fut_init_ouzhi = pool.submit(_safe_init, '欧指', fetch_initial_ouzhi)
        fut_init_yazhi = pool.submit(_safe_init, '亚指', fetch_initial_yazhi)
        fut_init_daxiao = pool.submit(_safe_init, '大小', fetch_initial_daxiao)
        
        try:
            result['ouzhi'] = fut_ouzhi.result()
        except Exception as e:
            result['ouzhi'] = None
            result['ouzhi_error'] = str(e)
        try:
            result['shuju'] = fut_shuju.result()
        except Exception as e:
            result['shuju'] = {}
            result['shuju_error'] = str(e)
        try:
            result['daxiao'] = fut_daxiao.result()
        except Exception as e:
            result['daxiao'] = {'goal_line': None, 'initial_goal_line': None, 'source': '缺失(抓取异常)',
                                'all_goal_lines': [], 'num_bookmakers': 0}
            result['daxiao_error'] = str(e)
        result['init_ouzhi'] = fut_init_ouzhi.result() or result.get('init_ouzhi')
        result['init_yazhi'] = fut_init_yazhi.result() or result.get('init_yazhi')
        result['init_daxiao'] = fut_init_daxiao.result() or result.get('init_daxiao')

    # odds.500.com 现已接入 EdgeOne 人机挑战 (境外及本机均可能返回挑战壳页),
    # 初赔三盘缺失时用 live.500.com 同源赔率 JSON 兜底 (初盘+即时, 免挑战)。
    if any(result.get(_k) is None for _k in ('init_ouzhi', 'init_yazhi', 'init_daxiao')):
        try:
            from data.jc500 import fetch_initial_odds as _fetch_initial_odds
            _io, _iy, _idx = _fetch_initial_odds(fixture_id)
        except Exception:
            _io = _iy = _idx = None
        for _k, _v in (('init_ouzhi', _io), ('init_yazhi', _iy), ('init_daxiao', _idx)):
            if result.get(_k) is None and _v:
                result[_k] = _v
        if _io or _iy or _idx:
            print(f"  [初赔] {match_num} odds.500.com 不可用, 已用 live 赔率初盘兜底")

    try:
        _persist_ou_snapshot(result, match_num)
    except Exception as e:
        print(f"  [O/U] 落库跳过 {match_num}: {str(e)[:60]}")

    return match_num, result

# ============================================================
# Phase 4: 七步预测计算
# ============================================================
# Ultra 13.4 + P2-6: 漂移乘数按文件指纹失效 (自动刷新后无需重启即生效)
_DRIFT_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 'predictions', 'drift_state.json')
_DRIFT_MULT_CACHE = {'key': None, 'data': None}

def _get_drift_multipliers():
    """读取漂移响应乘数; 按 (mtime_ns, size) 失效, 未检出漂移或文件缺失返回 None"""
    _p = _DRIFT_STATE_FILE
    try:
        _st = os.stat(_p)
        _key = (_st.st_mtime_ns, _st.st_size)
    except OSError:
        _DRIFT_MULT_CACHE['key'] = None
        _DRIFT_MULT_CACHE['data'] = None
        return None
    if _DRIFT_MULT_CACHE['key'] == _key:
        return _DRIFT_MULT_CACHE['data']
    _data = None
    try:
        with open(_p, encoding='utf-8') as _f:
            _d = json.load(_f)
        if _d.get('drift_detected'):
            _data = _d.get('weight_multipliers')
    except (OSError, ValueError, TypeError):
        _data = None
    _DRIFT_MULT_CACHE['key'] = _key
    _DRIFT_MULT_CACHE['data'] = _data
    return _data


# ============================================================
# Ultra 7.6: 球队名称归一化 (修复巴甲等联赛队名割裂)
# ============================================================
_TEAM_ALIAS_CACHE = None

def team_name_variants(name):
    """返回队名的所有已知变体 (含自身), 用于数据库IN查询

    从 predictions/team_alias.json 加载映射: 标准名 → [变体列表]
    双向展开: 输入变体也能找到标准名及其他变体
    """
    global _TEAM_ALIAS_CACHE
    if _TEAM_ALIAS_CACHE is None:
        _TEAM_ALIAS_CACHE = {}
        _p = os.path.join(
            os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__)),
            'predictions', 'team_alias.json')
        if os.path.exists(_p):
            try:
                with open(_p, 'r', encoding='utf-8') as _f:
                    raw = json.load(_f)
                # 双向展开: 标准名→变体, 变体→同组所有名
                for std, variants in raw.items():
                    group = {std} | set(variants)
                    for n in group:
                        _TEAM_ALIAS_CACHE[n] = group
            except Exception:
                _TEAM_ALIAS_CACHE = {}
    group = _TEAM_ALIAS_CACHE.get(name)
    return sorted(group) if group else [name]


def _build_initial_summary(init_ouzhi, init_yazhi, init_daxiao):
    """构建初赔摘要 (精简, 节省token)"""
    s = {}
    try:
        if init_ouzhi and init_ouzhi.get('avg_initial') and init_ouzhi.get('avg_instant') \
                and len(init_ouzhi['avg_initial']) >= 3 and len(init_ouzhi['avg_instant']) >= 3:
            ai = init_ouzhi['avg_initial']
            ai0 = init_ouzhi['avg_instant']
            s['ouzhi_init'] = f"{ai[0]:.2f}/{ai[1]:.2f}/{ai[2]:.2f}"
            s['ouzhi_now'] = f"{ai0[0]:.2f}/{ai0[1]:.2f}/{ai0[2]:.2f}"
            s['ouzhi_n'] = init_ouzhi.get('num_valid', 0)
        if init_yazhi and init_yazhi.get('initial') and init_yazhi.get('instant'):
            yi = init_yazhi['initial']
            yn = init_yazhi['instant']
            s['yazhi_init'] = f"{yi.get('handicap_mode', 0):+.2f}"
            s['yazhi_now'] = f"{yn.get('handicap_mode', 0):+.2f}"
        if init_daxiao and init_daxiao.get('initial') and init_daxiao.get('instant'):
            di = init_daxiao['initial']
            dn = init_daxiao['instant']
            s['dx_init'] = f"{di.get('goal_line_mode', 0):+.2f}"
            s['dx_now'] = f"{dn.get('goal_line_mode', 0):+.2f}"
    except Exception:
        return None
    return s if s else None

# ============================================================
# Pro 3.0: 数据质量评分 + 动态主场优势
# ============================================================
# ============================================================
# Ultra 6.6: 联赛标定参数 (从历史数据自动生成, 替代经验值)
# 数据源: predictions/historical_odds.db (680场 2025-2026赛季)
# 自动回退: 无标定数据时使用经验值, 不影响原有逻辑
# ============================================================
# (sqlite3 已在文件顶部导入, 不重复导入)

_CALIBRATION_DB = os.path.join(
    os.environ.get('SPORTTERY_WORKSPACE', os.path.dirname(os.path.abspath(__file__))),
    'predictions', 'historical_odds.db'
)


def _load_league_calibration():
    """从历史数据库加载联赛标定参数
    
    返回: {
        'leagues': {
            '瑞超': {'h_rate': 0.43, 'd_rate': 0.25, 'a_rate': 0.31,
                     'avg_goals': 2.76, 'avg_home_goals': 1.45, 'avg_away_goals': 1.31,
                     'home_adv': 1.15, 'sample_size': 250},
            ...
        },
        'odds_calibration': {  # 赔率→实际概率偏差 (按联赛+赔率区间)
            '瑞超': {'1.0-1.5': {'implied': 0.676, 'actual': 0.725, 'bias': 0.049}, ...},
            ...
        }
    }
    或 None (数据库不存在时)
    """
    if not os.path.exists(_CALIBRATION_DB):
        # 云端 runner 无 181MB 历史赔率库时, 回退到纳入版本控制的轻量标定快照
        snap = os.path.join(os.path.dirname(_CALIBRATION_DB),
                            'league_calibration_snapshot.json')
        if os.path.exists(snap):
            try:
                with open(snap, encoding='utf-8') as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        return None

    conn = None
    try:
        conn = _db_connect(_CALIBRATION_DB, read_only=True)
        c = conn.cursor()
        
        leagues = {}
        # 按联赛汇总 (合并2025+2026赛季, 加权平均)
        c.execute('''SELECT league,
                      COUNT(*) as n,
                      ROUND(SUM(CASE WHEN result='H' THEN 1.0 ELSE 0 END)/COUNT(*), 4) as h_rate,
                      ROUND(SUM(CASE WHEN result='D' THEN 1.0 ELSE 0 END)/COUNT(*), 4) as d_rate,
                      ROUND(SUM(CASE WHEN result='A' THEN 1.0 ELSE 0 END)/COUNT(*), 4) as a_rate,
                      ROUND(AVG(home_score + away_score), 4) as avg_goals,
                      ROUND(AVG(home_score), 4) as avg_home_goals,
                      ROUND(AVG(away_score), 4) as avg_away_goals,
                      ROUND(AVG(home_score - away_score), 4) as avg_gd
                   FROM historical_matches
                   WHERE home_score IS NOT NULL
                   GROUP BY league HAVING COUNT(*) >= 10''')
        
        for row in c.fetchall():
            lg = row[0]
            # 主场优势 = (主队均进球 / 客队均进球) 的平方根 (对称乘数)
            avg_hg = row[6] if row[6] > 0 else 1.3
            avg_ag = row[7] if row[7] > 0 else 1.3
            home_adv = round((avg_hg / avg_ag) ** 0.5, 3) if avg_ag > 0 else 1.15
            # 限制在合理范围 [1.05, 1.35]
            home_adv = max(1.05, min(1.35, home_adv))
            
            leagues[lg] = {
                'h_rate': row[2], 'd_rate': row[3], 'a_rate': row[4],
                'avg_goals': row[5],
                'avg_home_goals': avg_hg, 'avg_away_goals': avg_ag,
                'home_adv': home_adv,
                'avg_gd': row[8],
                'sample_size': row[1],
            }
        
        # 赔率→实际概率标定 (按联赛, 5个赔率区间)
        odds_cal = {}
        bins = [(1.0, 1.5, '1.0-1.5'), (1.5, 2.0, '1.5-2.0'),
                (2.0, 2.5, '2.0-2.5'), (2.5, 3.5, '2.5-3.5'), (3.5, 99, '3.5+')]
        
        c.execute('''SELECT league, sp_had_h, sp_had_d, sp_had_a, result
                     FROM historical_matches
                     WHERE sp_had_h IS NOT NULL AND sp_had_h > 1.0
                       AND sp_had_d IS NOT NULL AND sp_had_d > 1.0
                       AND sp_had_a IS NOT NULL AND sp_had_a > 1.0
                       AND result != '' ''')
        all_odds = c.fetchall()
        
        # 4列版本 (去除league列, 用于全局赔率区间标定)
        all_odds_4 = [(row[1], row[2], row[3], row[4]) for row in all_odds]
        
        # 按联赛分组
        lg_odds = {}
        for row in all_odds:
            lg = row[0]
            if lg not in lg_odds:
                lg_odds[lg] = []
            lg_odds[lg].append((row[1], row[2], row[3], row[4]))
        
        for lg, data in lg_odds.items():
            if len(data) < 20:
                continue
            odds_cal[lg] = {}
            for lo, hi, label in bins:
                bin_data = [(h, d, a, r) for h, d, a, r in data if lo <= h < hi]
                if len(bin_data) < 5:
                    continue
                # 隐含概率 (1/odds normalized)
                implied_h = sum(1/h / (1/h + 1/d + 1/a) for h, d, a, r in bin_data) / len(bin_data)
                actual_h = sum(1 for h, d, a, r in bin_data if r == 'H') / len(bin_data)
                bias = actual_h - implied_h
                # 限制偏差在 ±15pp (防止小样本噪音)
                bias = max(-0.15, min(0.15, bias))
                odds_cal[lg][label] = {
                    'implied': round(implied_h, 4),
                    'actual': round(actual_h, 4),
                    'bias': round(bias, 4),
                    'sample': len(bin_data),
                }
        
        # Ultra 6.8: 按赔率区间的平局率标定 (全局, 用于融合后平局校准)
        # 历史数据发现: 2.5-3.5区间实际平局率33% vs 隐含27% (+6pp)
        # 3.5+区间实际平局率28% vs 隐含21% (+7pp) → 系统性低估
        draw_by_range = {}
        for lo, hi, label in bins:
            bin_data = [(h, d, a, r) for h, d, a, r in all_odds_4 if lo <= h < hi]
            if len(bin_data) < 20:
                continue
            actual_d = sum(1 for h, d, a, r in bin_data if r == 'D') / len(bin_data)
            implied_d = sum(1/d / (1/h + 1/d + 1/a) for h, d, a, r in bin_data) / len(bin_data)
            draw_by_range[label] = {
                'actual_draw_rate': round(actual_d, 4),
                'implied_draw_rate': round(implied_d, 4),
                'draw_bias': round(actual_d - implied_d, 4),
                'sample': len(bin_data),
            }

        # Ultra 6.9: 按平局赔率区间的平局率标定 (最强信号)
        # 数据发现: 平赔2.5-3.0 实际平局率40.9% vs 隐含30.6% (+10.3pp!)
        draw_by_d_odds = {}
        d_bins = [(2.5, 3.0, '2.5-3.0'), (3.0, 3.3, '3.0-3.3'),
                  (3.3, 3.5, '3.3-3.5'), (3.5, 4.0, '3.5-4.0'), (4.0, 99, '4.0+')]
        for lo, hi, label in d_bins:
            bin_data = [(h, d, a, r) for h, d, a, r in all_odds_4 if lo <= d < hi]
            if len(bin_data) < 15:
                continue
            actual_d = sum(1 for h, d, a, r in bin_data if r == 'D') / len(bin_data)
            implied_d = sum(1/d / (1/h + 1/d + 1/a) for h, d, a, r in bin_data) / len(bin_data)
            draw_by_d_odds[label] = {
                'actual_draw_rate': round(actual_d, 4),
                'implied_draw_rate': round(implied_d, 4),
                'draw_bias': round(actual_d - implied_d, 4),
                'sample': len(bin_data),
            }

        # Ultra 6.10: 让球盘口让平率标定 (HHAD专用, 覆盖-1/-2/+2盘口)
        # 历史发现: 低赔区间让平率系统性高于隐含概率4-5pp
        # -1: 839场, 主赔1.0-1.5偏差+4~5pp
        # -2: 52场, 主赔1.0-1.3偏差+5.1pp (与-1同区间一致)
        # +2: 7场 (样本不足, 搭建基础设施待数据积累)
        hcap_bins = [(1.0, 1.3, '1.0-1.3'), (1.3, 1.5, '1.3-1.5'),
                     (1.5, 1.8, '1.5-1.8'), (1.8, 2.0, '1.8-2.0'),
                     (2.0, 2.5, '2.0-2.5'), (2.5, 99, '2.5+')]

        # 各盘口配置: (盘口字符串, 让平时的比分差, 最小样本数)
        # -1球让平: 主队赢1球 (diff=1)
        # -2球让平: 主队赢2球 (diff=2)
        # +1球让平: 主队输1球 (diff=-1)
        # +2球让平: 主队输2球 (diff=-2)
        hcap_configs = [('-1', 1, 15), ('-2', 2, 10), ('+1', -1, 15), ('+2', -2, 5)]

        hcap_calibration = {}
        for gl_str, draw_diff, min_sample in hcap_configs:
            c.execute('''SELECT league, sp_had_h, sp_had_d, sp_had_a, home_score, away_score
                         FROM historical_matches
                         WHERE sp_goal_line = ?
                           AND home_score IS NOT NULL AND away_score IS NOT NULL
                           AND sp_had_h IS NOT NULL AND sp_had_h > 1.0
                           AND sp_had_d IS NOT NULL AND sp_had_d > 1.0
                           AND sp_had_a IS NOT NULL AND sp_had_a > 1.0''', (gl_str,))
            hcap_rows = c.fetchall()

            if not hcap_rows:
                continue

            # 按主赔区间的让平率
            by_range = {}
            for lo, hi, label in hcap_bins:
                bin_data = [r for r in hcap_rows if lo <= r[1] < hi]
                if len(bin_data) < min_sample:
                    continue
                actual_d = sum(1 for r in bin_data if r[4] - r[5] == draw_diff) / len(bin_data)
                implied_d = sum(1/r[2] / (1/r[1] + 1/r[2] + 1/r[3]) for r in bin_data) / len(bin_data)
                by_range[label] = {
                    'actual_draw_rate': round(actual_d, 4),
                    'implied_draw_rate': round(implied_d, 4),
                    'draw_bias': round(actual_d - implied_d, 4),
                    'sample': len(bin_data),
                }

            # 按联赛的让平率
            by_league = {}
            lg_hcap = {}
            for r in hcap_rows:
                lg = r[0]
                if lg not in lg_hcap:
                    lg_hcap[lg] = []
                lg_hcap[lg].append(r)
            for lg, data in lg_hcap.items():
                if len(data) < min_sample:
                    continue
                d_count = sum(1 for r in data if r[4] - r[5] == draw_diff)
                by_league[lg] = {
                    'draw_rate': round(d_count / len(data), 4),
                    'sample': len(data),
                }

            if by_range or by_league:
                hcap_calibration[gl_str] = {'by_range': by_range, 'by_league': by_league}

        # Ultra 7.0: 全局赔率区间偏差标定 (跨联赛, 全量数据)
        # 数据发现: 2.5-3.5区间偏差最大 (-4.2pp), 需大幅下调主胜概率
        global_odds_cal = {}
        for lo, hi, label in bins:
            bin_data = [(h, d, a, r) for h, d, a, r in all_odds_4 if lo <= h < hi]
            if len(bin_data) < 50:
                continue
            implied_h = sum(1/h / (1/h + 1/d + 1/a) for h, d, a, r in bin_data) / len(bin_data)
            actual_h = sum(1 for h, d, a, r in bin_data if r == 'H') / len(bin_data)
            global_odds_cal[label] = {
                'implied': round(implied_h, 4),
                'actual': round(actual_h, 4),
                'bias': round(actual_h - implied_h, 4),
                'sample': len(bin_data),
            }

        # Ultra 7.0: 赔率变动信号标定 (从 odds_change_history)
        # 数据发现: 胜赔下降→主胜率高, 上升→主胜率低; 大幅变动(>0.3)→反向信号
        odds_change_sig = {}
        try:
            c.execute('''SELECT oc.match_db_id,
                         MIN(CASE WHEN oc.seq=0 THEN oc.h END) as init_h,
                         MAX(CASE WHEN oc.seq=(
                             SELECT MAX(seq) FROM odds_change_history o2
                             WHERE o2.match_db_id=oc.match_db_id AND o2.odds_type='had'
                         ) THEN oc.h END) as final_h,
                         hm.result
                         FROM odds_change_history oc
                         JOIN historical_matches hm ON hm.id=oc.match_db_id
                         WHERE oc.odds_type='had' AND oc.match_db_id IS NOT NULL
                           AND hm.result IS NOT NULL AND hm.result != ''
                         GROUP BY oc.match_db_id''')
            change_rows = c.fetchall()

            if change_rows:
                # 按变动方向统计 (行格式: match_db_id, init_h, final_h, result)
                drop_data = [(i, f, r) for _, i, f, r in change_rows if i and f and f < i]
                rise_data = [(i, f, r) for _, i, f, r in change_rows if i and f and f > i]
                unchanged_data = [(i, f, r) for _, i, f, r in change_rows if i and f and abs(f - i) < 0.01]

                odds_change_sig = {
                    'drop': {
                        'sample': len(drop_data),
                        'h_rate': round(sum(1 for _, _, r in drop_data if r == 'H') / len(drop_data), 4) if drop_data else 0,
                    },
                    'rise': {
                        'sample': len(rise_data),
                        'h_rate': round(sum(1 for _, _, r in rise_data if r == 'H') / len(rise_data), 4) if rise_data else 0,
                    },
                    'unchanged': {
                        'sample': len(unchanged_data),
                        'h_rate': round(sum(1 for _, _, r in unchanged_data if r == 'H') / len(unchanged_data), 4) if unchanged_data else 0,
                    },
                    'magnitude': {}
                }

                # 按变动幅度统计
                mag_configs = [
                    ('drop_small', drop_data, lambda i, f: abs(f - i) < 0.1),
                    ('drop_medium', drop_data, lambda i, f: 0.1 <= abs(f - i) < 0.3),
                    ('drop_large', drop_data, lambda i, f: abs(f - i) >= 0.3),
                    ('rise_small', rise_data, lambda i, f: abs(f - i) < 0.1),
                    ('rise_medium', rise_data, lambda i, f: 0.1 <= abs(f - i) < 0.3),
                    ('rise_large', rise_data, lambda i, f: abs(f - i) >= 0.3),
                ]
                for mag_name, mag_data, mag_filter in mag_configs:
                    filtered = [(i, f, r) for i, f, r in mag_data if mag_filter(i, f)]
                    if filtered:
                        odds_change_sig['magnitude'][mag_name] = {
                            'h_rate': round(sum(1 for _, _, r in filtered if r == 'H') / len(filtered), 4),
                            'sample': len(filtered),
                        }
        except Exception as _e:
            logging.debug('v215_e2e: silent skip: %r', _e)  # odds_change_history 表可能不存在

        if not leagues:
            return None

        result = {'leagues': leagues, 'odds_calibration': odds_cal,
                  'draw_by_odds_range': draw_by_range,
                  'draw_by_d_odds_range': draw_by_d_odds,
                  'hcap_calibration': hcap_calibration,
                  'global_odds_calibration': global_odds_cal,
                  'odds_change_signal': odds_change_sig}
        print(f'  [标定] 加载{len(leagues)}个联赛参数 ({sum(l["sample_size"] for l in leagues.values())}场历史数据)')
        if draw_by_range:
            print(f'  [标定] 主赔区间平局率: {len(draw_by_range)}个区间')
        if draw_by_d_odds:
            print(f'  [标定] 平赔区间平局率: {len(draw_by_d_odds)}个区间')
        for gl_str, data in hcap_calibration.items():
            print(f'  [标定] 让{gl_str}球让平率: {len(data["by_range"])}个赔率区间, {len(data["by_league"])}个联赛')
        if global_odds_cal:
            print(f'  [标定] 全局赔率区间偏差: {len(global_odds_cal)}个区间')
        if odds_change_sig and odds_change_sig.get('magnitude'):
            print(f'  [标定] 赔率变动信号: {len(odds_change_sig["magnitude"])}个变动类别')
        return result
        
    except Exception as e:
        print(f'  [标定] 加载失败, 使用经验值: {e}')
        return None
    finally:
        try:
            conn.close()
        except Exception as _e:
            logging.debug('v215_e2e: silent skip: %r', _e)

# 启动时加载 (失败则使用经验值, 不影响原有逻辑)


def get_league_param(league, param, default):
    """获取联赛标定参数, 无数据时回退默认值 (P5: 小杯赛按母联赛取值)"""
    if not _CALIBRATION or not league:
        return default
    lg_data = _CALIBRATION['leagues'].get(league)
    if not lg_data:
        _alias = resolve_league_alias(league)
        if _alias:
            lg_data = _CALIBRATION['leagues'].get(_alias)
    if not lg_data:
        return default
    return lg_data.get(param, default)


# 动态主场优势: 不同联赛主场优势不同
# Ultra 6.6: 优先使用历史标定值, 回退经验值
LEAGUE_HOME_ADV = {
    # Ultra 7.1: 回退值按 3099 场全量库重算 (仅数据库不可用时生效)
    '韩职': 1.05, '韩K': 1.05,
    '日职': 1.21, '日乙': 1.15,
    '英超': 1.11, '西甲': 1.20, '德甲': 1.05,
    '意甲': 1.05, '法甲': 1.06, '英冠': 1.09,
    '瑞超': 1.10, '挪超': 1.18, '芬超': 1.12,
    '美职': 1.09, '美职联': 1.09, '巴甲': 1.23,
    '中超': 1.20, '亚冠': 1.15,
}

# Ultra 6.6: 用历史标定值覆盖 (如果可用)

# Ultra 6.6: 用历史标定值覆盖平局率 (LEAGUE_DRAW_RATE 为 engine.calibration 共享对象)

# Ultra 6.6: 联赛特定场均进球 (替代硬编码 LEAGUE_AVG_GF=1.3)
# 语义区分 (Ultra 7.1 修复): 标定库 avg_goals 是"全场总进球"(主+客, 约2.4~3.3),
# 而贝叶斯收缩先验需要"单队场均进球"(约1.2~1.65, 与原硬编码1.3同语义) → 必须减半;
# 降级路径 total_goals_base 才是全场总进球语义 → 用 LEAGUE_AVG_GOALS_MAP。
LEAGUE_AVG_GF_MAP = {}     # 单队场均进球 — bayesian_shrinkage 先验
LEAGUE_AVG_GOALS_MAP = {}  # 全场总进球 — 降级路径总λ基数

# P5 (2026-11-11): 小杯赛联赛映射 — 把母联赛标定值复制到杯赛 key 下, 使
# league_avg_goals_map / league_home_adv_map / LEAGUE_DRAW_RATE 对其可查,
# Elo λ 映射与 HHAD 第4源不再因缺基准而整条失效 (消费方 fusion_pipeline/lambda_model 零改动)。
# setdefault: 杯赛自身样本达标 (n>=20) 时以实测值为准, 不被别名覆盖。

# Ultra 9.3: 联赛特定负二项离散参数r (贝叶斯收缩)
# 从历史数据估计: r = μ² / (σ² - μ), 其中μ=avg_goals, σ²=进球方差
# 负二项方差 = μ + μ²/r, 当r→∞时退化为泊松(方差=均值)
# 足球典型值: r=8~15 (低分联赛r小=过离散强, 高分联赛r大=接近泊松)
#
# Ultra 9.3 贝叶斯收缩改进:
#   小样本联赛的r估计有高方差, 极端值会降低预测稳定性和精度。
#   方法: 计算全局加权平均r_global, 然后对每个联赛做:
#     r_shrunk = (n / (n + C)) * r_ml + (C / (n + C)) * r_global
#   其中C=50为收缩强度常数, 样本<50时显著向全局均值收缩。
#   效果: 保持大样本联赛的精确r, 小样本联赛获得稳定先验。
_DB_R = os.path.join(
    os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__)),
    'predictions', 'historical_odds.db')

# Ultra 9.3: 联赛特定半场进球比例 (从 historical_matches 数据驱动)
# 替代固定 0.45/0.55 分拆, 用于 compute_half_full 半全场预测
# 足球半场进球比例因联赛风格而异: 挪超(0.457) > 荷甲(0.484) > 英超(0.435)
# 联赛特定比例可提升半全场联合分布精度, 特别影响含平组合(胜平/平胜/平平)
_DB_HT = os.path.join(
    os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__)),
    'predictions', 'historical_odds.db')


# P-B: 联赛特定 Dixon-Coles ρ — 从 historical_matches 低比分格(0-0/1-0/0-1/1-1)
# 经验频率做网格 MLE 拟合, 贝叶斯收缩(C=150)到全局值, 填充 LEAGUE_RHO_PARAM。
# 空 dict 时 dynamic_dc_rho 走原启发式 (零变化); 只读 DB, 启动一次性计算。
_DB_RHO = os.path.join(
    os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__)),
    'predictions', 'historical_odds.db')


# P-C: BP混合权重 w 联赛化 — 在联赛ρ(P-B)已固定的DC矩阵与BP矩阵之间,
# 对每联赛完整比分分布做 w 网格 MLE 拟合, 贝叶斯收缩(C=150)到全局w。
# 空 dict 时 matrix.py 保持 0.5 固定混合 (零变化); 只读 DB, 启动一次性计算。


# ============================================================
# Ultra 6.7: 高级标定 (6大模块)
# 1. 半场→全场转移概率矩阵 (静态, per league)
# 2. 赛程密度/休息天数效应 (动态, 查询DB)
# 3. 球队×赔率区间偏差 (静态, per team)
# 4. 跨市场一致性信号 (静态阈值, 动态判断)
# 5. 近期状态序列效应 (动态, 查询DB)
# 6. H2H历史交锋模式 (动态, 查询DB)
# 数据源: predictions/advanced_calibration.json + historical_odds.db
# 自动回退: 无数据时跳过, 不影响原有逻辑
# ============================================================

_ADV_CALIB_PATH = os.path.join(
    os.environ.get('SPORTTERY_WORKSPACE', os.path.dirname(os.path.abspath(__file__))),
    'predictions', 'advanced_calibration.json'
)


def _load_advanced_calibration():
    """加载高级标定参数 (6大模块)"""
    if not os.path.exists(_ADV_CALIB_PATH):
        return None
    try:
        with open(_ADV_CALIB_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        from engine.calibration_ttl import static_calibration_stale, STATIC_CALIB_MAX_AGE_DAYS
        _stale, _age = static_calibration_stale(data, _ADV_CALIB_PATH)
        if _stale:
            print(f'  [高级标定] 超龄({_age}天>{STATIC_CALIB_MAX_AGE_DAYS}天), 降级诊断模式(不应用)')
            return None
        n_modules = sum(1 for k in ['ht_ft_transition','rest_days','team_odds_bias',
                                     'cross_market','form_effect','h2h'] if data.get(k))
        print(f'  [高级标定] 加载{n_modules}大模块 ({data.get("total_matches",0)}场数据)')
        return data
    except Exception as e:
        print(f'  [高级标定] 加载失败, 跳过: {e}')
        return None


# Ultra 10.1: 赔率变动方向与幅度预测价值量化校准因子
# 数据源: predictions/odds_movement_calibration.json (3274场, 31个联赛, 5个赔率区间, 4个幅度分层)
_ODDS_MOVEMENT_CALIB_PATH = os.path.join(
    os.environ.get('SPORTTERY_WORKSPACE', os.path.dirname(os.path.abspath(__file__))),
    'predictions', 'odds_movement_calibration.json'
)

def _load_odds_movement_calibration():
    """加载赔率变动校准因子 (Ultra 10.1)
    
    包含:
    - 整体方向信号 (全局 -11.3pp)
    - 按联赛分层 (30个联赛, 含挪超-34.3pp等强信号)
    - 按赔率区间分层 (5个区间, 2.0-3.0信号最强-7.4pp)
    - 按变动幅度分层 (4个幅度)
    """
    if not os.path.exists(_ODDS_MOVEMENT_CALIB_PATH):
        print('  [赔率变动] 校准文件不存在, 跳过')
        return None
    try:
        with open(_ODDS_MOVEMENT_CALIB_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        from engine.calibration_ttl import static_calibration_stale, STATIC_CALIB_MAX_AGE_DAYS
        _stale, _age = static_calibration_stale(data, _ODDS_MOVEMENT_CALIB_PATH)
        if _stale:
            print(f'  [赔率变动] 超龄({_age}天>{STATIC_CALIB_MAX_AGE_DAYS}天), 降级诊断模式(不应用)')
            return None
        n_leagues = len(data.get('by_league', {}))
        n_matches = data.get('total_matches_analyzed', 0)
        print(f'  [赔率变动] 加载校准因子 ({n_matches}场, {n_leagues}个联赛)')
        return data
    except Exception as e:
        print(f'  [赔率变动] 加载失败, 跳过: {e}')
        return None


# Ultra 10.3: 模型校准偏差修正因子 (3290场数据分析)
# 数据源: predictions/model_calibration.json
_MODEL_CALIB_PATH = os.path.join(
    os.environ.get('SPORTTERY_WORKSPACE', os.path.dirname(os.path.abspath(__file__))),
    'predictions', 'model_calibration.json'
)

def _load_model_calibration():
    """加载模型校准偏差修正因子 (Ultra 10.3)
    
    包含:
    - 概率校准曲线 (6个置信度区间偏差)
    - 方向校准 (主/平/客偏差)
    - 联赛命中率对比 (vs整体)
    """
    if not os.path.exists(_MODEL_CALIB_PATH):
        print('  [模型校准] 校准文件不存在, 跳过')
        return None
    try:
        with open(_MODEL_CALIB_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        print(f'  [模型校准] 加载偏差修正因子 (基于{data.get("overall",{}).get("model_hit_rate","?")}%命中率)')
        return data
    except Exception as e:
        print(f'  [模型校准] 加载失败, 跳过: {e}')
        return None


# Ultra 10.3: 体彩各玩法赔率偏差校准因子
# 数据源: predictions/sporttery_pools_calibration.json
_POOLS_CALIB_PATH = os.path.join(
    os.environ.get('SPORTTERY_WORKSPACE', os.path.dirname(os.path.abspath(__file__))),
    'predictions', 'sporttery_pools_calibration.json'
)

def _load_pools_calibration():
    """加载体彩池赔率偏差校准因子 (Ultra 10.3)
    
    包含 TTG/HAFU/CRS 三个玩法的偏差分析
    """
    if not os.path.exists(_POOLS_CALIB_PATH):
        print('  [体彩池] 校准文件不存在, 跳过')
        return None
    try:
        with open(_POOLS_CALIB_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        from engine.calibration_ttl import static_calibration_stale, STATIC_CALIB_MAX_AGE_DAYS
        _stale, _age = static_calibration_stale(data, _POOLS_CALIB_PATH)
        if _stale:
            print(f'  [体彩池] 超龄({_age}天>{STATIC_CALIB_MAX_AGE_DAYS}天), 降级诊断模式(不应用)')
            return None
        print(f'  [体彩池] 加载赔率偏差校准 (TTG/HAFU/CRS)')
        return data
    except Exception as e:
        print(f'  [体彩池] 加载失败, 跳过: {e}')
        return None


# Ultra 10.4: 联赛模式校准因子 (4449场, 42个联赛)
# 数据源: predictions/league_patterns_analysis.json
_LEAGUE_PATTERNS_CALIB_PATH = os.path.join(
    os.environ.get('SPORTTERY_WORKSPACE', os.path.dirname(os.path.abspath(__file__))),
    'predictions', 'league_patterns_analysis.json'
)

def _load_league_patterns_calibration():
    """加载联赛模式校准因子 (Ultra 10.4)
    
    包含: 进球分布/主场优势/比分分布
    """
    if not os.path.exists(_LEAGUE_PATTERNS_CALIB_PATH):
        print('  [联赛模式] 校准文件不存在, 跳过')
        return None
    try:
        with open(_LEAGUE_PATTERNS_CALIB_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        from engine.calibration_ttl import static_calibration_stale, STATIC_CALIB_MAX_AGE_DAYS
        _stale, _age = static_calibration_stale(data, _LEAGUE_PATTERNS_CALIB_PATH)
        if _stale:
            print(f'  [联赛模式] 超龄({_age}天>{STATIC_CALIB_MAX_AGE_DAYS}天), 降级诊断模式(不应用)')
            return None
        n_leagues = data.get('analysis_meta', {}).get('total_leagues', 0)
        print(f'  [联赛模式] 加载 ({n_leagues}个联赛, {data["analysis_meta"]["total_matches"]}场)')
        return data
    except Exception as e:
        print(f'  [联赛模式] 加载失败, 跳过: {e}')
        return None


# Ultra 10.6: 体彩赔率变动特征 + 玩法矛盾信号校准因子 (3274场)
# 数据源: predictions/odds_change_analysis_calibration.json
_ODDS_CHANGE_ANALYSIS_CALIB_PATH = os.path.join(
    os.environ.get('SPORTTERY_WORKSPACE', os.path.dirname(os.path.abspath(__file__))),
    'predictions', 'odds_change_analysis_calibration.json'
)

def _load_odds_change_analysis_calibration():
    """加载赔率变动特征分析校准因子 (Ultra 10.6 → 11.0)
    
    包含:
    - draw_change: 平局赔率变动信号 (平赔下降→主胜44.1%)
    - conflict_signal: HAD/HHAD/亚盘矛盾信号 (三方向一致55.9%)
    - had_hhad_linkage: HAD-HHAD联动信号 (同时上升→主胜45.9%)
    - had_change_detail: HAD赔率变动幅度分层信号
    - odds_movement: 体彩初赔→终赔变动方向校准 (Ultra 11.0)
    """
    if not os.path.exists(_ODDS_CHANGE_ANALYSIS_CALIB_PATH):
        print('  [赔率变动分析] 校准文件不存在, 跳过')
        return None
    try:
        with open(_ODDS_CHANGE_ANALYSIS_CALIB_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        from engine.calibration_ttl import static_calibration_stale, STATIC_CALIB_MAX_AGE_DAYS
        _stale, _age = static_calibration_stale(data, _ODDS_CHANGE_ANALYSIS_CALIB_PATH)
        if _stale:
            print(f'  [赔率变动分析] 超龄({_age}天>{STATIC_CALIB_MAX_AGE_DAYS}天), 降级诊断模式(不应用)')
            return None
        print(f'  [赔率变动分析] 加载 ({data["total_had_sample"]}场HAD, {data["total_conflict_sample"]}场矛盾信号)')
        return data
    except Exception as e:
        print(f'  [赔率变动分析] 加载失败, 跳过: {e}')
        return None


# --- 历史数据库连接 (单例, 懒加载, 进程级缓存) ---
# Ultra 10.0: 统一连接管理, 所有DB查询均通过此函数获取连接
_ADV_DB_CONN = None
# Ultra-Opt: 「DB 文件不存在」负结果缓存。
# 每场预测会调用本函数 8 次, 原实现每次都要 os.path.exists 一次
# (本机单次 stat 约 0.7-1.1ms, 约占每场纯计算耗时 24%)。缓存后同一进程内不再重复探测。
# 为兼顾「运行期才生成的 DB」, 负结果只保留 _ADV_DB_MISSING_TTL 秒: 到期后重新探测一次,
# 命中缓存期间行为与「文件不存在」完全一致(仍返回 None), 有库时行为不受影响。
_ADV_DB_MISSING_SINCE = None
_ADV_DB_MISSING_TTL = 30.0

def _get_adv_db():
    """获取历史数据库单例连接 (Ultra 10.0: 统一单例)
    
    所有历史数据库查询统一通过此函数获取连接, 避免重复 connect/close。
    使用 WAL 模式 + 默认 Row 工厂, 性能与一致性兼顾。
    
    注意: DB 文件暂时不存在时返回 None, 且该负结果会被缓存(默认 30 秒),
    期间直接返回 None 不再逐次探测文件; 缓存到期后自动重新探测,
    因此运行期新建的 DB 最多 30 秒后即可用。
    若连接建立后文件被删除/损坏, 关闭连接并清空缓存以便重建。
    """
    global _ADV_DB_CONN, _ADV_DB_MISSING_SINCE
    if _ADV_DB_CONN is not None:
        try:
            _ADV_DB_CONN.execute("SELECT 1")
            return _ADV_DB_CONN
        except Exception:
            # 连接已失效(文件被删/损坏), 关闭并重建
            try:
                _ADV_DB_CONN.close()
            except Exception as _e:
                logging.debug('v215_e2e: silent skip: %r', _e)
            _ADV_DB_CONN = None
    if _ADV_DB_MISSING_SINCE is not None:
        # 负结果缓存命中: 直接返回 None, 免去重复 os.path.exists
        if time.monotonic() - _ADV_DB_MISSING_SINCE < _ADV_DB_MISSING_TTL:
            return None
        _ADV_DB_MISSING_SINCE = None  # 到期, 重新探测
    if not os.path.exists(_CALIBRATION_DB):
        _ADV_DB_MISSING_SINCE = time.monotonic()
        return None
    try:
        _ADV_DB_CONN = _db_connect(_CALIBRATION_DB, row_factory=sqlite3.Row)
        _ADV_DB_MISSING_SINCE = None
        return _ADV_DB_CONN
    except Exception:
        return None


# ============================================================
# xG/xGA 特征集成 — 当前生产为 proxy 占位符, 不是真实 Understat xG
# team_xg 使用射门回归代理; 无记录时回退实际进球占位
# ============================================================

# 中文→英文球队名映射 (五大联赛)
# 唯一数据源为 domain/team_name_mapping.TEAM_NAME_MAP (P3-7 清理后为生产队名映射唯一入口),
# 下方 _XG_TEAM_MAP_LOCAL 仅作导入失败时的兜底及本地覆盖
_XG_TEAM_MAP_LOCAL = {
    # 英超
    "阿森纳": "Arsenal", "维拉": "Aston Villa", "伯恩茅斯": "Bournemouth",
    "布伦特": "Brentford", "布赖顿": "Brighton", "切尔西": "Chelsea",
    "水晶宫": "Crystal Palace", "埃弗顿": "Everton", "富勒姆": "Fulham",
    "伊普斯": "Ipswich", "莱切斯特": "Leicester", "利物浦": "Liverpool",
    "曼城": "Manchester City", "曼联": "Manchester United",
    "纽卡斯尔": "Newcastle United", "诺丁汉": "Nottingham Forest",
    "南安普敦": "Southampton", "热刺": "Tottenham", "西汉姆联": "West Ham",
    "狼队": "Wolverhampton Wanderers", "伯恩利": "Burnley", "利兹联": "Leeds United",
    # 西甲
    "阿拉维斯": "Alaves", "毕尔巴鄂": "Athletic Club", "马竞": "Atletico Madrid",
    "巴萨": "Barcelona", "塞尔塔": "Celta Vigo", "西班牙人": "Espanyol",
    "赫塔费": "Getafe", "赫罗纳": "Girona", "拉帕马斯": "Las Palmas",
    "莱加内斯": "Leganes", "马洛卡": "Mallorca", "奥萨苏纳": "Osasuna",
    "巴列卡诺": "Rayo Vallecano", "贝蒂斯": "Real Betis", "皇马": "Real Madrid",
    "皇家社会": "Real Sociedad", "巴利亚多": "Real Valladolid",
    "塞维利亚": "Sevilla", "巴伦西亚": "Valencia", "比利亚雷": "Villarreal",
    # 德甲
    "奥格斯堡": "Augsburg", "勒沃库森": "Bayer Leverkusen", "拜仁": "Bayern Munich",
    "波鸿": "Bochum", "多特蒙德": "Borussia Dortmund", "门兴": "Borussia M.Gladbach",
    "法兰克福": "Eintracht Frankfurt", "海登海姆": "FC Heidenheim",
    "弗赖堡": "Freiburg", "霍芬海姆": "Hoffenheim", "基尔": "Holstein Kiel",
    "美因茨": "Mainz 05", "莱红牛": "RasenBallsport Leipzig", "圣保利": "St. Pauli",
    "柏林联合": "Union Berlin", "斯图加特": "VfB Stuttgart",
    "不来梅": "Werder Bremen", "沃夫斯堡": "Wolfsburg", "科隆": "FC Koln",
    # 意甲
    "AC米兰": "AC Milan", "亚特兰大": "Atalanta", "博洛尼亚": "Bologna",
    "卡利亚里": "Cagliari", "科莫": "Como", "恩波利": "Empoli",
    "佛罗伦萨": "Fiorentina", "热那亚": "Genoa", "国际米兰": "Inter",
    "尤文图斯": "Juventus", "拉齐奥": "Lazio", "莱切": "Lecce",
    "蒙扎": "Monza", "那不勒斯": "Napoli", "帕尔马": "Parma Calcio 1913",
    "罗马": "Roma", "都灵": "Torino", "乌迪内斯": "Udinese",
    "威尼斯": "Venezia", "维罗纳": "Verona",
    # 法甲
    "昂热": "Angers", "欧塞尔": "Auxerre", "布雷斯特": "Brest",
    "勒阿弗尔": "Le Havre", "朗斯": "Lens", "里尔": "Lille",
    "里昂": "Lyon", "马赛": "Marseille", "摩纳哥": "Monaco",
    "蒙彼利埃": "Montpellier", "南特": "Nantes", "尼斯": "Nice",
    "巴黎圣曼": "Paris Saint Germain", "兰斯": "Reims", "雷恩": "Rennes",
    "圣埃蒂安": "Saint-Etienne", "斯特拉斯": "Strasbourg", "图卢兹": "Toulouse",
}

# 合并: domain/team_name_mapping 为唯一源, 本地表覆盖差异项 (如 利兹联→Leeds United)
try:
    from domain.team_name_mapping import TEAM_NAME_MAP as _CFG_TEAM_MAP
    _XG_TEAM_MAP = {**_CFG_TEAM_MAP, **_XG_TEAM_MAP_LOCAL}
except Exception:
    _XG_TEAM_MAP = _XG_TEAM_MAP_LOCAL

# 支持xG代理特征的联赛集合 (含大五联赛 + 数据库中有代理特征的联赛)
_BIG5_LEAGUES = {"英超", "西甲", "德甲", "意甲", "法甲"}
# Ultra 12.5: 扩展xG联赛覆盖 — 从team_xg实际数据反向推导
# 原则: 有数据就查询, 不预判。仅排除明显无xG的联赛(杯赛/国家队等)
_XG_SUPPORTED_LEAGUES = _BIG5_LEAGUES | {
    "瑞超", "挪超", "美职", "美职联", "芬超", "日职", "韩职", "韩K",
    "葡超", "澳超", "荷甲", "英冠", "欧冠", "欧罗巴",
    "欧协联", "欧国联", "解放者杯", "巴甲", "日乙", "荷乙", "德乙", "法乙",
    "英甲", "沙职", "沙超", "亚冠精英", "亚冠乙", "世预赛",
    "世界杯", "俱世界杯", "英足总杯", "英联赛杯", "意大利杯", "德国杯",
    "西国王杯", "法国杯", "荷兰杯", "韩国杯", "日联赛杯", "日天皇杯",
}

# P3 射门代理xG (team_xg.source='fd_shot') 的下游口径见 _build_result:
# 射门代理xG 与实际进球天然接近, cv_quality 虚高(实测中位0.84), 会误触"质量≥0.45加星"
# 与总进球模型权重加成。本次生产接入按"代理"口径处理(cv_quality 封顶0.30 + is_proxy=True,
# 星级封顶4★), λ 仍照常使用该 xG (P3 混合值)。


# Ultra 20.0: 队名别名 — 体彩简称 → historical_matches 全称
# 体彩用简称(拜仁/曼城/巴萨/热刺), historical_matches 存全称(拜仁慕尼黑/
# 曼彻斯特城/巴塞罗那/托特纳姆热刺), 两边不统一导致 xG/λ 统计缺 42/114 场。
# 以下仅收录实测确认过的一对一映射; 同城/同名前缀(曼城/曼联, 哥德堡/哥德堡盖斯)
# 必须显式列出, 不能靠模糊匹配猜。
_TEAM_ALIAS_OVERRIDE = {
    '拜仁': '拜仁慕尼黑', '不来梅': '云达不来梅', '莱红牛': '莱比锡红牛',
    '埃沃斯堡': '埃尔沃斯堡', '曼城': '曼彻斯特城', '曼联': '曼彻斯特联',
    '热刺': '托特纳姆热刺', '纽卡斯尔': '纽卡斯尔联', '诺丁汉': '诺丁汉森林',
    '伊普斯': '伊普斯维奇', '维拉': '阿斯顿维拉', '巴萨': '巴塞罗那',
    '马竞': '马德里竞技', '贝蒂斯': '皇家贝蒂斯', '塞尔塔': '维戈塞尔塔',
    '毕尔巴鄂': '毕尔巴鄂竞技', '比利亚雷': '比利亚雷亚尔',
    '桑坦德': '桑坦德竞技', '拉科': '拉科鲁尼亚', '弗洛西诺': '弗洛西诺内',
    '米竞技': '米内罗竞技', '达伽马': '瓦斯科达伽马',
    '国际图尔': '国际图尔库', '赫尔火花': '赫尔辛基火花',
    '迈国际': '迈阿密国际', '洛城银河': '洛杉矶银河', '费城': '费城联合',
    '新英格兰': '新英格兰革命', '盐湖城': '皇家盐湖城',
    '纽喷气机': '纽卡斯尔喷气机', '珀斯': '珀斯光荣',
    '鹿斯巴达': '鹿特丹斯巴达', '阿尔克马': '阿尔克马尔',
    '福图纳': '福图纳锡塔德', '索尔纳': 'AIK索尔纳',
    '哥德堡': 'IFK哥德堡', '盖斯': '哥德堡盖斯',
    '布鲁马波': '布鲁马波卡纳', '厄格里特': '厄尔格里特',
    '萨普斯堡': '萨尔普斯堡', '桑纳菲': '桑纳菲尤尔',
    '腓特烈': '腓特烈斯塔', '克里斯蒂': '克里斯蒂安松',
    '葡国民': '葡萄牙国民', '谢周三': '谢菲尔德星期三',
    '阿尔巴尼': '阿尔巴尼亚', '神户胜利': '神户胜利船',
    '町田泽维': '町田泽维亚',
}

_HIST_TEAM_INDEX = None


def _hist_team_index(conn):
    """historical_matches 队名索引: (全名集合, 联赛→队名集合), 进程内只建一次"""
    global _HIST_TEAM_INDEX
    if _HIST_TEAM_INDEX is not None:
        return _HIST_TEAM_INDEX
    all_names, by_league = set(), {}
    try:
        cur = conn.cursor()
        for sql in ('SELECT home_team, league FROM historical_matches',
                    'SELECT away_team, league FROM historical_matches'):
            for t, lg in cur.execute(sql):
                if not t:
                    continue
                all_names.add(t)
                by_league.setdefault(lg, set()).add(t)
    except Exception as _e:
        logging.debug('v215_e2e: silent skip: %r', _e)
    _HIST_TEAM_INDEX = (all_names, by_league)
    return _HIST_TEAM_INDEX


def resolve_hist_team_name(name, league='', conn=None):
    """把体彩队名对齐到 historical_matches 全称

    顺序: 精确 → 别名表 → 同联赛唯一子串 → 同联赛模糊匹配(唯一最优)。
    歧义(多个等距候选/模糊分差过小)一律返回 None —— 宁可缺数据,
    也不能把 A 队的历史战绩算到 B 队头上。
    """
    n = (name or '').strip()
    if not n:
        return None
    conn = conn or _get_adv_db()
    if not conn:
        return n
    all_names, by_league = _hist_team_index(conn)
    if not all_names:
        return n
    if n in all_names:
        return n
    alias = _TEAM_ALIAS_OVERRIDE.get(n)
    if alias:
        return alias if alias in all_names else None
    pool = by_league.get(league) or all_names
    subs = [c for c in pool if n in c or c in n]
    if subs:
        subs.sort(key=lambda c: (abs(len(c) - len(n)), len(c)))
        if len(subs) == 1 or abs(len(subs[0]) - len(n)) < abs(len(subs[1]) - len(n)):
            return subs[0]
        return None
    cm = difflib.get_close_matches(n, list(pool), n=2, cutoff=0.7)
    if len(cm) == 1:
        return cm[0]
    if len(cm) >= 2:
        r0 = difflib.SequenceMatcher(None, n, cm[0]).ratio()
        r1 = difflib.SequenceMatcher(None, n, cm[1]).ratio()
        if r0 - r1 >= 0.08:
            return cm[0]
    return None


def fetch_xg_rolling_stats(team_cn, match_date, league_cn='', window=40):
    """获取球队滚动 xG 特征；当前生产为 proxy 占位符，非真实 Understat。

    team_xg 中 fd_shot/ns_shot 为射门回归代理；无球队记录时用实际进球占位。
    代理统一标记 has_xg=False、is_proxy=True，并将 cv_quality 封顶 0.30。

    window=40 (2026-11-17 标定): 原 10 场等权。scripts/backtest_xg.py 在 25/26
    样本外 4,371 场上对比 —— 窗口 10→20→30→40 的胜平负 NLL 单调下降
    (1.0362→1.0282→1.0239→1.0215), RPS 0.2170→0.2119, 总进球 LogLoss 持平;
    40 场之后增益趋平(50 场 1.0198, 80 场 1.0190), 取 40 ≈ 一个赛季,
    既拿满窗口收益又避免跨赛季均值钝化。同口径下指数时间衰减全部劣于等权
    (半衰期 3/5/7/10 → NLL 1.0449/1.0401/1.0385/1.0375), 故保持等权。

    特征1: 用 proxy 占位的 xG/xGA 特征补充实际进球, 不冒充真实 Understat
    特征2: 计算代理特征 vs 实际进球的交叉验证差异作为质量指标
    特征3: 提取PPDA压迫强度特征 (防守压迫指标)

    PPDA (Passes Per Defensive Action) 说明:
        - 衡量球队无球时的压迫强度, 值越低越激进
        - 低PPDA (<8): 高位逼抢, 在对方半场夺回球权, 创造更多机会
        - 高PPDA (>14): 被动防守, 允许对手更多传球, 防守深度退守

    Args:
        team_cn: 中文球队名
        match_date: 比赛日期 (YYYY-MM-DD)
        league_cn: 中文联赛名
        window: 滚动窗口 (默认40场, 见函数顶部标定说明)

    Returns:
        dict with:
            avg_xg_for:        场均代理预期进球 (非真实Understat)
            avg_xg_against:    场均代理预期失球 (非真实Understat)
            avg_ppda:          场均PPDA (自身压迫强度, 越低越激进)
            avg_opp_ppda:      对手场均PPDA (对方压迫强度, 越低越被压制)
            pressure_index:    压迫强度指数 0-1 (1=最激进, 基于PPDA归一化)
            ppda_diff_vs_opp:  PPDA优势 (= 对手PPDA - 自身PPDA, 正=自身压迫更强)
            ppda_stability:    PPDA稳定性 (0-1, 1=非常稳定, 基于标准差)
            overperformance:   xG超额 (实际-xG, 正=运气好)
            cv_quality:        交叉验证质量 0-1 (xG与实际进球一致性)
            n_games:           样本量
            has_xg:            是否有真实xG (proxy占位符为False)
            is_proxy:          是否为proxy占位符 (非真实Understat)
            xg_kind:           real / shots_proxy / proxy
        或 None (无数据)
    """
    if league_cn and league_cn not in _XG_SUPPORTED_LEAGUES:
        # Ultra 12.5: 不在支持列表的联赛, 跳过xG但后续用实际进球代理
        # 不再直接return None, 让historical_matches提供基础数据
        pass

    # 队名解析: 优先用映射表转英文, 映射不到则直接用中文
    en_team = _XG_TEAM_MAP.get(team_cn)
    team_names = [en_team] if en_team else []
    if team_cn not in team_names:
        team_names.append(team_cn)
    for v in team_name_variants(team_cn):
        if v not in team_names:
            team_names.append(v)

    # Ultra 10.0: 使用统一单例连接 + 统一 team_xg 表
    conn = _get_adv_db()
    if not conn:
        return None
    c = conn.cursor()

    # Ultra 20.0: 队名对齐 — 体彩简称(拜仁/曼城/巴萨)与 historical_matches
    # 全称(拜仁慕尼黑/曼彻斯特城/巴塞罗那)不一致, 曾导致 42/114 场拿不到统计。
    # 解析结果追加进 team_names, 后面的 IN 查询即可命中全称记录。
    _resolved_team = resolve_hist_team_name(team_cn, league_cn, conn)
    if _resolved_team and _resolved_team not in team_names:
        team_names.append(_resolved_team)

    def _build_result(rows, is_proxy=False):
        """从查询结果构建返回值"""
        xg_for_list = []
        xg_against_list = []
        ppda_list = []
        opp_ppda_list = []
        actual_for_list = []
        cv_errors = []
        for row in rows:
            home_team, away_team, home_xg, away_xg, home_goals, away_goals = row[:6]
            home_ppda = row[6] if len(row) > 6 else None
            away_ppda = row[7] if len(row) > 7 else None
            if home_team in team_names:
                xg_for_list.append(home_xg)
                xg_against_list.append(away_xg)
                ppda_list.append(home_ppda)
                opp_ppda_list.append(away_ppda)
                actual_for_list.append(home_goals)
                cv_errors.append(abs(home_goals - home_xg))
            else:
                xg_for_list.append(away_xg)
                xg_against_list.append(home_xg)
                ppda_list.append(away_ppda if away_ppda is not None else None)
                opp_ppda_list.append(home_ppda if home_ppda is not None else None)
                actual_for_list.append(away_goals)
                cv_errors.append(abs(away_goals - away_xg))

        n = len(xg_for_list)
        avg_xg_for = sum(xg_for_list) / n
        avg_xg_against = sum(xg_against_list) / n

        valid_ppda = [p for p in ppda_list if p is not None]
        avg_ppda = sum(valid_ppda) / len(valid_ppda) if valid_ppda else None
        valid_opp_ppda = [p for p in opp_ppda_list if p is not None]
        avg_opp_ppda = sum(valid_opp_ppda) / len(valid_opp_ppda) if valid_opp_ppda else None

        if len(valid_ppda) >= 3:
            ppda_mean = sum(valid_ppda) / len(valid_ppda)
            ppda_var = sum((p - ppda_mean) ** 2 for p in valid_ppda) / len(valid_ppda)
            ppda_std = ppda_var ** 0.5
            cv = ppda_std / ppda_mean if ppda_mean > 0 else 1.0
            ppda_stability = 1.0 / (1.0 + cv)
        else:
            ppda_stability = 0.5

        avg_actual = sum(actual_for_list) / n
        mae = sum(cv_errors) / n
        cv_quality = 1.0 / (1.0 + mae)
        overperformance = avg_actual - avg_xg_for

        # 优化① (Ultra 13.11, 2026-08-16): xG小样本降权 — n<3时cv_quality按样本量打折
        # 260816实证: 026马里迪莫 xG样本仅1场(n=1), cv_quality却高达0.62(n=1时MAE只有
        # 1个样本点, 几乎恒好看), 触发"质量≥0.45加星"逻辑, 用1场数据给置信度+0.5★。
        # 规则: n<3 → cv_quality *= n/3 (n=1打3.3折, n=2打6.7折), 原始值存cv_quality_raw
        XG_MIN_SAMPLE_N = 3
        small_sample = n < XG_MIN_SAMPLE_N
        cv_quality_raw = round(cv_quality, 3)
        if small_sample:
            cv_quality = cv_quality * (n / XG_MIN_SAMPLE_N)

        # P2: 代理xG(实际进球占位)的cv_quality虚高 — 占位xG=实际进球 → MAE≈0 → 恒≈1.0,
        # 比真实xG(典型0.4~0.7)还高, 会误导置信度加星(门槛0.45)与总进球boost。
        # 真实性打折: proxy上限0.30 (低于0.45门槛, 与"中等"定位一致), 虚高值保留在cv_quality_raw
        if is_proxy:
            cv_quality = min(cv_quality, 0.30)

        # P3 射门代理xG 的下游口径 (2026-11-14 生产接入):
        # team_xg 中 source='fd_shot' 的行是射门数回归出的代理xG, 与实际进球天然接近
        # → cv_quality 虚高(实测中位0.84)。它会同时触发 confidence 的"质量≥0.45加0.5★"
        # 与 markets 的总进球模型权重加成(f_model 0.70→0.80), 这两条连锁反馈未经标定,
        # 本次不放开: cv_quality 与 is_proxy 均按"代理"口径处理(封顶0.30 + ☆封顶4★),
        # 保证星级分布与总进球/市场配比与接入前逐场一致。λ 仍照常使用该 xG (P3 混合值)。
        _source_unknown = any(
            len(r) <= 9 or not is_known_xg_source(r[9]) for r in rows)
        shot_share = 0.0
        if not (is_proxy or _source_unknown) and rows:
            # 列序: home_team, away_team, home_xg, away_xg, home_goals, away_goals,
            #       home_ppda, away_ppda, match_date, source
            # ns_shot 与 fd_shot 同属射门代理(nowscore 技术统计换算), 下游口径一致
            _shot_rows = sum(1 for r in rows
                             if len(r) > 9 and r[9] in SHOT_PROXY_SOURCES)
            shot_share = _shot_rows / len(rows)
        _shots_proxy = shot_share > 0
        if _shots_proxy or _source_unknown:
            cv_quality = min(cv_quality, 0.30)

        if avg_ppda is not None:
            pressure_index = 1.0 / (1.0 + pow(2.71828, (avg_ppda - 11.0) / 3.0))
            pressure_index = round(pressure_index, 3)
        else:
            pressure_index = None

        if avg_ppda is not None and avg_opp_ppda is not None:
            ppda_diff_vs_opp = round(avg_opp_ppda - avg_ppda, 2)
        else:
            ppda_diff_vs_opp = None

        return {
            'avg_xg_for': round(avg_xg_for, 2),
            'avg_xg_against': round(avg_xg_against, 2),
            'avg_ppda': round(avg_ppda, 2) if avg_ppda is not None else None,
            'avg_opp_ppda': round(avg_opp_ppda, 2) if avg_opp_ppda is not None else None,
            'pressure_index': pressure_index,
            'ppda_diff_vs_opp': ppda_diff_vs_opp,
            'ppda_stability': round(ppda_stability, 3),
            'overperformance': round(overperformance, 2),
            'cv_quality': round(cv_quality, 3),
            'cv_quality_raw': cv_quality_raw,  # 优化①: 打折前原始值(n<3时≠cv_quality)
            'shot_share': round(shot_share, 3),  # P3: 窗口内射门代理xG占比(1.0=全代理)
            'n_games': n,
            'small_sample': small_sample,  # 优化①: n<3小样本标记, 供SWOT标注/展示层使用
            # xg_kind: real=真实xG / shots_proxy=team_xg 射门代理混合xG / proxy=进球代理
            'xg_kind': ('proxy' if (is_proxy or _source_unknown)
                        else ('shots_proxy' if _shots_proxy else 'real')),
            # shots_proxy 与 proxy 同权对待: 无真实xG, 下游按代理口径(封顶4★/cv≤0.30)
            'has_xg': not (is_proxy or _shots_proxy or _source_unknown),
            'is_proxy': (is_proxy or _shots_proxy or _source_unknown),
        }

    try:
        # 动态检测 is_result 列 (旧库/不同版本表结构可能无此列,
        # 直接引用会 no such column 被 except 吞掉 → xG/代理永不生效)
        _isr_where = ''
        try:
            c.execute('PRAGMA table_info(historical_matches)')
            if any(r[1] == 'is_result' for r in c.fetchall()):
                _isr_where = 'is_result = 1 AND '
        except Exception:
            _isr_where = ''

        # 优先读取 team_xg；当前 fd_shot/ns_shot 均为 proxy 占位符, 非真实 Understat。
        # Ultra 12.5.1: 表不存在(旧库/本地未构建)时跳过, 直接走实际进球代理,
        # 不再被 except 吞掉导致代理永不执行 (修复: xg_data 全 None)
        _has_team_xg = False
        _txg_isr_where = ''
        _league_col = False
        _src_sel = ', NULL'
        try:
            c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='team_xg'")
            _has_team_xg = c.fetchone() is not None
            if _has_team_xg:
                c.execute('PRAGMA table_info(team_xg)')
                _txg_cols = [r[1] for r in c.fetchall()]
                _league_col = 'league' in _txg_cols
                # source 缺失或未知时保守按 proxy，并封顶 cv_quality。
                if 'source' in _txg_cols:
                    _src_sel = ', source'
                if 'is_result' in _txg_cols:
                    _txg_isr_where = 'is_result = 1 AND '
        except Exception:
            _has_team_xg = False

        if _has_team_xg:
            placeholders = ','.join(['?'] * len(team_names))
            # Ultra 20.0: 同联赛过滤 — 旧口径把杯赛/欧战/友谊赛混入近10场,
            # 跨赛事强度差异大, 污染球队攻击/防守估计。先查同联赛, 样本不足
            # (n<3) 才回退全赛事, 并在结果中标记 league_filtered 供展示层区分。
            _sql_txg = f'''
                SELECT home_team, away_team, home_xg, away_xg, home_goals, away_goals,
                       home_ppda, away_ppda, match_date{_src_sel}
                FROM team_xg
                WHERE match_date < ? AND {_txg_isr_where}
                  (home_team IN ({placeholders}) OR away_team IN ({placeholders}))
                  AND home_xg IS NOT NULL AND away_xg IS NOT NULL
                  AND home_xg >= 0 AND away_xg >= 0
                  AND home_goals IS NOT NULL AND away_goals IS NOT NULL
                ORDER BY match_date DESC
                LIMIT ?
            '''
            if _league_col and league_cn:
                _sql_txg_lg = _sql_txg.replace(
                    'AND home_goals IS NOT NULL AND away_goals IS NOT NULL',
                    'AND home_goals IS NOT NULL AND away_goals IS NOT NULL AND league = ?')
                c.execute(_sql_txg_lg, (match_date, *team_names, *team_names,
                                        league_cn, window))
                rows = c.fetchall()
                if len(rows) >= 3:
                    _res = _build_result(rows, is_proxy=False)
                    _res['league_filtered'] = True
                    return _res
            c.execute(_sql_txg, (match_date, *team_names, *team_names, window))

            rows = c.fetchall()
            if rows:
                _res = _build_result(rows, is_proxy=False)
                _res['league_filtered'] = False
                return _res

        # team_xg无数据(或表不存在)时, 用historical_matches实际进球作proxy占位符。
        # 实际进球不是真实Understat xG；代理模式不获取PPDA, cv_quality封顶0.30。
        # Ultra 12.5.1: historical_matches 列名是 home_score/away_score
        # (team_xg 表才是 home_goals/away_goals), 修复代理查询列名
        placeholders = ','.join(['?'] * len(team_names))
        _sql_hm = f'''
            SELECT home_team, away_team,
                   CAST(home_score AS REAL) as home_xg,
                   CAST(away_score AS REAL) as away_xg,
                   home_score, away_score,
                   NULL as home_ppda, NULL as away_ppda, match_date
            FROM historical_matches
            WHERE match_date < ? AND {_isr_where}
              (home_team IN ({placeholders}) OR away_team IN ({placeholders}))
            AND home_score IS NOT NULL AND away_score IS NOT NULL
            ORDER BY match_date DESC
            LIMIT ?
        '''
        if league_cn:
            _sql_hm_lg = _sql_hm.replace(
                'AND home_score IS NOT NULL AND away_score IS NOT NULL',
                'AND home_score IS NOT NULL AND away_score IS NOT NULL AND league = ?')
            c.execute(_sql_hm_lg, (match_date, *team_names, *team_names, league_cn, window))
            rows = c.fetchall()
            if len(rows) >= 3:
                _res = _build_result(rows, is_proxy=True)
                _res['league_filtered'] = True
                return _res
        c.execute(_sql_hm, (match_date, *team_names, *team_names, window))

        rows = c.fetchall()
        if rows:
            _res = _build_result(rows, is_proxy=True)
            _res['league_filtered'] = False
            return _res

        return None
    except Exception:
        return None






def predict_match(match_num, data):
    bootstrap(verbose=False)
    """七步预测 — 内部计算，仅输出结论 (编排逻辑在 engine.predict)"""
    runtime = {
        '_get_adv_db': _get_adv_db,
        'team_name_variants': team_name_variants,
        'fetch_xg_rolling_stats': fetch_xg_rolling_stats,
        '_build_initial_summary': _build_initial_summary,
        'get_cup_leg_penalty': get_cup_leg_penalty,
        'get_league_param': get_league_param,
        '_is_cup_league': _is_cup_league,
        '_get_drift_multipliers': _get_drift_multipliers,
        'query_draw_bias': query_draw_bias,
        'query_goal_bias': query_goal_bias,
        'query_historical_feedback': query_historical_feedback,
        '_MU': _MU, 'UPGRADES': UPGRADES, '_UPG_PARAMS': _UPG_PARAMS,
        '_CALIBRATION': _CALIBRATION,
        '_ODDS_MOVEMENT_CALIB': _ODDS_MOVEMENT_CALIB,
        'LEAGUE_AVG_GF_MAP': LEAGUE_AVG_GF_MAP,
        'LEAGUE_HOME_ADV': LEAGUE_HOME_ADV,
        'LEAGUE_AVG_GOALS_MAP': LEAGUE_AVG_GOALS_MAP,
        'DC_LAMBDA_BLEND': DC_LAMBDA_BLEND,
        '_ADV_CALIB': _ADV_CALIB,
        '_ODDS_CHANGE_ANALYSIS_CALIB': _ODDS_CHANGE_ANALYSIS_CALIB,
        '_MODEL_CALIB': _MODEL_CALIB,
        '_POOLS_CALIB': _POOLS_CALIB,
        '_LEAGUE_PATTERNS_CALIB': _LEAGUE_PATTERNS_CALIB,
        'RECOMMEND_MODE': RECOMMEND_MODE,
    }
    return _engine_predict_match(match_num, data, runtime=runtime)

def estimate_tokens(text):
    """粗略估算token数: 中文≈1.5字符/token, 英文≈4字符/token"""
    if isinstance(text, (dict, list)):
        text = json.dumps(text, ensure_ascii=False)
    cn_chars = len(re.findall(r'[\u4e00-\u9fa5]', str(text)))
    en_chars = len(str(text)) - cn_chars
    return int(cn_chars / 1.5 + en_chars / 4)

def fmt_size(s):
    return f"{len(s)}B/{estimate_tokens(s)}T"

# ============================================================
# Phase 1.5: nowscore 辅助数据源 — 为体彩预测提供统计增强 (盘口+近况+交锋+积分)
# ============================================================
# P1-3 (Ultra 13.10, 2026-08-16 冒烟修正): nowscore 网络熔断器
# 260816 冒烟实测: nowscore 全线超时(主机不可达), 28场×每场内部2次重试×10s超时,
# 线程池里同URL反复重试刷168条警告, 全流程8分钟里~5分钟耗在注定失败的请求上。
# 熔断规则: 连续3场网络型失败(超时/连接错误, 区别于'no_data') → 断开, 队列剩余场次立即降级500.com
_NOWSCORE_BREAKER = {'consec_net_fails': 0, 'open': False}
_NOWSCORE_BREAKER_THRESHOLD = 3


def _fetch_one_nowscore(key, mi):
    """单场nowscore获取 (供线程池并行调用)"""
    if _NOWSCORE_BREAKER['open']:
        return key, None, 'circuit_open'
    try:
        ns = fetch_nowscore_match_data(mi['home'], mi['away'], match_num=key)
        if ns:
            _NOWSCORE_BREAKER['consec_net_fails'] = 0  # 成功重置连续失败计数
            for k, v in mi.items():
                if k not in ns:
                    ns[k] = v
            # 修复: nowscore 成功时统计增强源应标为 nowscore。原实现先 merge 复制了
            # mi 的 data_source='sporttery', 再判断 'data_source' not in ns 恒为 False,
            # 导致策略自检永远数到 nowscore 0 场。改为显式覆盖。
            ns['data_source'] = 'nowscore'
            return key, ns, None
        else:
            # no_data = 网络通了但没匹配到比赛, 不计入网络熔断
            return key, None, 'no_data'
    except Exception as e:
        err = str(e)
        _is_net_err = any(t in err.lower() for t in ('timeout', 'timed out', 'connection', 'connect', 'reach', 'reset', 'refused'))
        if _is_net_err:
            _NOWSCORE_BREAKER['consec_net_fails'] += 1
            if _NOWSCORE_BREAKER['consec_net_fails'] >= _NOWSCORE_BREAKER_THRESHOLD \
                    and not _NOWSCORE_BREAKER['open']:
                _NOWSCORE_BREAKER['open'] = True
                print(f"  [nowscore] 🔌 熔断: 连续{_NOWSCORE_BREAKER['consec_net_fails']}场网络失败({err[:60]}...), "
                      f"本轮剩余场次直接降级500.com")
        return key, None, err

def fetch_nowscore_for_matches(matches):
    """用nowscore为体彩比赛获取统计数据增强 (辅助数据源)

    参数:
        matches: sporttery API返回的 {key: match_info} 字典

    返回: (nowscore_data, failed_keys)
        - nowscore_data: {key: merged_data} 成功获取的比赛
        - failed_keys: 需要降级到500.com的比赛key列表
    
    Ultra-Opt: ThreadPoolExecutor 并行获取多场 (旧版串行for循环, 9场×20s=180s+)
    """
    nowscore_data = {}
    failed_keys = []
    
    if not NOWSCORE_AVAILABLE:
        print("  [nowscore] 模块未加载, 全部降级500.com")
        return nowscore_data, list(matches.keys())
    
    # 分离历史比赛 (跳过) 和可获取的比赛
    fetchable = {}
    for key, mi in matches.items():
        try:
            md = mi.get('match_date', '')
            if md:
                from datetime import date as _date
                md_date = datetime.strptime(md, '%Y-%m-%d').date()
                if (_date.today() - md_date).days > 1:
                    failed_keys.append(key)
                    # P1-4: 记录降级原因
                    matches[key]['fallback_reason'] = f'历史比赛({md}), nowscore跳过'
                    print(f"  [nowscore] ⏭ {key} 历史比赛({md}), 直接降级500.com")
                    continue
        except Exception as _e:
            logging.debug('v215_e2e: silent skip: %r', _e)
        fetchable[key] = mi
    
    if not fetchable:
        return nowscore_data, failed_keys
    
    # 并行获取 (max_workers=5: 平衡并发与服务器友好度)
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = {pool.submit(_fetch_one_nowscore, key, mi): key
                   for key, mi in fetchable.items()}
        for fut in as_completed(futures):
            key = futures[fut]
            mi = fetchable[key]
            _, ns, err = fut.result()
            if ns:
                nowscore_data[key] = ns
                print(f"  [nowscore] ✅ {key} {mi['home']} vs {mi['away']}")
            else:
                failed_keys.append(key)
                # P1-2/P1-4: 标记降级原因
                reason = f'nowscore失败({err})' if err and err != 'no_data' else 'nowscore无数据'
                matches[key]['fallback_reason'] = reason
                if err and err != 'no_data':
                    print(f"  [nowscore] ❌ {key} {mi['home']} vs {mi['away']} 异常: {err} → 降级500.com")
                else:
                    print(f"  [nowscore] ❌ {key} {mi['home']} vs {mi['away']} → 降级500.com")
    
    return nowscore_data, failed_keys


# ============================================================
# Ultra 8.1: 更新模式 — 数据比对与预测调整
# ============================================================
def compare_and_adjust_for_update(prev_results, new_results):
    """更新模式: 比对上次预测与新数据, 记录赔率/方向变化 (不改写星级)

    比对维度:
      1. HAD/HHAD 赔率变化 (>5% 视为显著)
      2. 预测方向是否反转

    星级口径 (P0-3): 本次重算场次的星级一律由 engine.confidence.compute_confidence
    统一产出 (pre_swot), 融合后由 swot_fusion_v3 调整 (post_swot)。更新模式不再
    叠加「方向反转封顶★★★ / 预测方向降赔+0.5★」等第二套规则, 只输出变化日志,
    避免与低赔热度惩罚、顶档护栏及 SWOT 融合冲突。

    Returns:
        (new_results, change_log)
    """
    change_log = []

    for key in new_results:
        new_r = new_results[key]
        if key not in prev_results:
            change_log.append(f"  {key}: 新增场次 (上次无预测)")
            continue

        prev_r = prev_results[key]
        changes_for_key = []

        # --- 比对 HAD ---
        prev_had = prev_r.get('HAD', {})
        new_had = new_r.get('HAD', {})
        prev_had_dir = prev_had.get('dir', '')
        new_had_dir = new_had.get('dir', '')

        had_odds_changed = False
        had_odds_shift = 0.0  # 正=赔率上升(概率下降), 负=赔率下降(概率上升)
        for ok in ('h', 'd', 'a'):
            po = prev_had.get(ok)
            no = new_had.get(ok)
            # 缺失赔率保留 None: 不拿 0 参与比较, 显式跳过该字段的变动计算
            if po is None or no is None:
                if po != no:
                    changes_for_key.append(
                        f"HAD.{ok}: {po if po is not None else '缺失'}→"
                        f"{no if no is not None else '缺失'} (不参与变动比较)")
                continue
            if po > 0 and no > 0:
                pct = (no - po) / po
                if abs(pct) > 0.05:
                    had_odds_changed = True
                    had_odds_shift += pct
                    changes_for_key.append(f"HAD.{ok}: {po}→{no} ({pct*100:+.1f}%)")

        # 方向是否反转 (修复: 排除"未开盘"→"胜/平/负"这类开盘事件, 它不该被当反转降级)
        had_dir_reversed = (prev_had_dir and new_had_dir and prev_had_dir != new_had_dir
                            and '未开' not in prev_had_dir and '未开' not in new_had_dir)
        if had_dir_reversed:
            changes_for_key.append(f"HAD方向反转: {prev_had_dir}→{new_had_dir}")

        # --- 比对 HHAD ---
        prev_hhad = prev_r.get('HHAD', {})
        new_hhad = new_r.get('HHAD', {})
        prev_hhad_dir = prev_hhad.get('dir', '')
        new_hhad_dir = new_hhad.get('dir', '')

        hhad_dir_reversed = (prev_hhad_dir and new_hhad_dir and prev_hhad_dir != new_hhad_dir
                             and '未开' not in prev_hhad_dir and '未开' not in new_hhad_dir)
        if hhad_dir_reversed:
            changes_for_key.append(f"HHAD方向反转: {prev_hhad_dir}→{new_hhad_dir}")

        # --- 变化标注 (不改写星级, 星级仅由生产引擎/SWOT 融合决定) ---
        if had_dir_reversed and new_had_dir:
            changes_for_key.append("HAD方向反转(信号矛盾, 星级由生产引擎重算)")
        if hhad_dir_reversed and new_hhad_dir:
            changes_for_key.append("HHAD方向反转(信号矛盾, 星级由生产引擎重算)")

        # 只看预测方向的赔率变化 (而非三个赔率之和)
        if had_odds_changed and not had_dir_reversed and new_had_dir:
            _dir_odds_key = {'胜': 'h', '平': 'd', '负': 'a'}.get(new_had_dir, '')
            if _dir_odds_key:
                _po = prev_had.get(_dir_odds_key)
                _no = new_had.get(_dir_odds_key)
                if _po is not None and _no is not None and _po > 0 and _no > 0:
                    _pred_pct = (_no - _po) / _po
                    if _pred_pct < -0.05:
                        changes_for_key.append(f"HAD预测方向赔率下降(市场确认, {_pred_pct*100:+.1f}%)")
                    elif _pred_pct > 0.05:
                        changes_for_key.append(f"HAD预测方向赔率上升(市场分歧, {_pred_pct*100:+.1f}%)")

        if changes_for_key:
            change_log.append(f"  {key}: " + " | ".join(changes_for_key))

    return new_results, change_log


def pre_swot_snapshot_view(pred_data, recomputed_keys=None):
    """构造 pre_swot 快照视图 (P0-3)

    update 模式合并后的 results 包含上次未重算场次, 其星级是上次的 post_swot,
    不能与本次重算的 pre_swot 混标落库。仅保留本次重算场次可防止旧行被
    错误口径覆盖; predict 模式 recomputed_keys=None, 直接返回原对象。
    """
    if recomputed_keys is None:
        return pred_data
    view = dict(pred_data)
    view['results'] = {k: v for k, v in (pred_data.get('results') or {}).items()
                       if k in recomputed_keys}
    return view


# ============================================================
# Main: 端到端执行 + 全程监测
# ============================================================
def main():
    bootstrap(verbose=True)
    t0 = time.time()
    monitor = []  # [(phase, elapsed, data_size, detail)]

    # Ultra 8.1: 工作模式解析 (必须在 match_input 之前, 过滤 --mode 参数)
    if not apply_cli_mode():
        print('\n[失败] 命令行模式参数不合法, 已中止 (exit 1)')
        return 1
    print(f"  [引擎] {ENGINE_VERSION} | Python {sys.version.split()[0]}")
    print(f"  [模式] {PRED_MODE}" + (" (全新预测, 不读缓存)" if PRED_MODE == 'predict' else " (更新预测, 比对上次)"))

    # Ultra 7.3: 命令行编号日期输入 (如 260728 001,002) 优先于顶部配置
    if not apply_cli_match_input():
        print('\n[失败] 命令行比赛参数不合法, 已中止 (exit 1)')
        return 1

    # 记忆系统 v2.0: 预测前自动召回铁律 + 相关记忆 + 编号验证
    if inject_memory_context() == 'ABORT':
        print("\n[中止] 因历史纠错记录终止本次预测 (exit 1)")
        return 1
    
    # ===== Phase 1: Sporttery API (核心 — 体彩场次+赔率基准+固定奖金) =====
    t1 = time.time()
    matches = fetch_sporttery_matches(MATCH_NUMBERS, TARGET_DATE)
    # ===== P1-2: 空批次 / 请求场次缺失 — 显式失败或显式标注, 不静默产出空批次 =====
    batch_status = {
        'mode': PRED_MODE,
        'requested': list(MATCH_NUMBERS) if MATCH_NUMBERS else None,
        'fetched': len(matches),
        'predicted': 0,
        'missing': [],
        'prediction_failed': [],
        'prediction_errors': {},
        'complete': True,
        'note': None,
    }
    if not matches:
        _msg = "核心接口(Calculator + 结果API回退)返回空批次, 本批未取到任何比赛数据"
        print(f"\n[失败] {_msg}")
        if PRED_MODE == 'predict':
            print("  [失败] pred 模式禁止产出 0 场次批次文件, 已中止 (exit 1)")
            return 1
        print("  [失败] update 模式未取到数据, 不覆盖既有预测文件 (exit 1)")
        return 1
    if MATCH_NUMBERS:
        _req = {str(n).zfill(3) for n in MATCH_NUMBERS}
        _got = {str(v.get('match_num') or '').zfill(3) for v in matches.values()}
        _missing = sorted(_req - _got)
        batch_status['missing'] = _missing
        batch_status['complete'] = not _missing
        if _missing:
            batch_status['note'] = f"缺失{len(_missing)}场: {','.join(_missing)}"
            print(f"  [批次] 请求{len(_req)}场, 实际返回{len(_req & _got)}场, "
                  f"缺失{len(_missing)}场: {','.join(_missing)} (接口未返回, 不计入本批结果)")
        else:
            print(f"  [批次] 请求{len(_req)}场, 实际返回{len(_req & _got)}场, 场次完整")
    # Ultra 7.7: 官方单关标识/联赛排名/赔率趋势增强 (借鉴 SportteryAPI 字段)
    enrich_sporttery_extra(matches)
    # Ultra 6.5: 并行获取竞彩官方固定奖金 (比分/总进球/半全场赔率, 供EV价值分析)
    if matches:
        with ThreadPoolExecutor(max_workers=4) as pool:
            bonus_futures = {pool.submit(fetch_sporttery_fixed_bonus, mi.get('match_id')): key
                             for key, mi in matches.items() if mi.get('match_id')}
            for fut in as_completed(bonus_futures):
                key = bonus_futures[fut]
                try:
                    bonus = fut.result()
                    if bonus:
                        matches[key]['sporttery_bonus'] = bonus
                        # 从固定奖金中回填HAD/HHAD赔率 (结果API回退时体彩终赔可能缺失)
                        # Ultra 7.10: HAD未在体彩开盘列表时禁止从历史赔率回填 (停售/未开HAD盘)
                        if bonus.get('had') and not matches[key].get('HAD') and matches[key].get('had_in_list', True):
                            matches[key]['HAD'] = bonus['had']
                        if bonus.get('hhad'):
                            _old_hhad = matches[key].get('HHAD', {})
                            # 优先使用getFixedBonusV1的HHAD (有独立赔率, 非HAD复制)
                            # 旧HHAD无赔率(h缺失/None)也视为待补, 不用 0 参与比较
                            if (not _old_hhad or not _old_hhad.get('h')
                                    or _old_hhad.get('h') == matches[key].get('HAD', {}).get('h', -1)):
                                matches[key]['HHAD'] = bonus['hhad']
                except Exception as _e:
                    logging.debug('v215_e2e: silent skip: %r', _e)
        n_bonus = sum(1 for mi in matches.values() if mi.get('sporttery_bonus'))
        if n_bonus:
            print(f"  [固定奖金] {n_bonus}/{len(matches)}场获取成功 (比分/总进球/半全场/HAD/HHAD赔率)")
    dt1 = time.time() - t1
    raw_sporttery = json.dumps(matches, ensure_ascii=False)
    monitor.append(('Phase1-sporttery', dt1, len(raw_sporttery), 
                     f"匹配{len(matches)}场, 原始{fmt_size(raw_sporttery)}"))
    
    # ===== Phase 1.3: qiumiwu (球迷屋 — 前瞻数据增强: 近况/交战/伤停/排名) =====
    t13 = time.time()
    qiumiwu_data = {}  # {match_key: {preview, stats}}
    if os.environ.get('SKIP_QIUMIWU'):
        # 联调开关: 强制走 football-data 备用赛程源 (与 SKIP_NOWSCORE 同理)
        print("  [qiumiwu] SKIP_QIUMIWU=1, 跳过前瞻抓取")
    else:
        try:
            from qiumiwu_fetch import match_and_fetch, parse_preview_to_stats
            from qiumiwu_fetch import load_schedule_cache, fetch_schedule_from_game_page
            # 优先读缓存, 缓存为空则自动从 game 页面获取
            schedule = load_schedule_cache()
            if not schedule:
                print("  [qiumiwu] 赛程缓存为空, 自动从 game 页面获取...")
                schedule = fetch_schedule_from_game_page()
            if schedule:
                qiumiwu_data = match_and_fetch(matches, force_refresh=False)
            else:
                print("  [qiumiwu] 无法获取赛程数据, 跳过")
        except ImportError:
            print("  [qiumiwu] 模块未安装, 跳过")
        except Exception as e:
            print(f"  [qiumiwu] 错误: {e}")
    dt13 = time.time() - t13
    n_qiumiwu = len(qiumiwu_data)
    monitor.append(('Phase1.3-qiumiwu', dt13, 0,
                     f"qiumiwu {n_qiumiwu}场前瞻增强"))
    
    # ===== Phase 1.5: nowscore (辅助 — 为体彩预测提供统计增强) =====
    t15 = time.time()
    nowscore_data, failed_keys = fetch_nowscore_for_matches(matches)
    dt15 = time.time() - t15
    monitor.append(('Phase1.5-nowscore', dt15, len(json.dumps(nowscore_data, ensure_ascii=False, default=str)),
                     f"nowscore {len(nowscore_data)}场成功, {len(failed_keys)}场降级500.com"))
    
    # ===== Phase 2: 500.com (降级 — 仅nowscore失败的场次) =====
    t2 = time.time()
    needs_500 = {k: matches[k] for k in failed_keys}
    matched = {}
    if needs_500:
        _need_map = not all(mi.get('fixture_id') for mi in needs_500.values())
        fixture_map = fetch_500_fixture_ids() if _need_map else {}
        for key, mi in needs_500.items():
            if key in fixture_map:
                mi['fixture_id'] = fixture_map[key]
                # P1-2: 标记数据源为500.com (nowscore降级)
                mi['data_source'] = '500.com'
                matched[key] = mi
            elif mi.get('fixture_id'):
                # 场次本就来自 500.com 兜底 (自带 fixture_id), 无需再映射
                mi['data_source'] = '500.com'
                mi.setdefault('fallback_reason', 'nowscore不可用, 500.com同口径兜底')
                matched[key] = mi
        unmatched_500 = [k for k in needs_500 if k not in matched]
        if unmatched_500:
            monitor.append(('Phase2-warn', 0, 0, f"⚠️500.com未匹配场次: {unmatched_500}"))
    else:
        fixture_map = {}
    dt2 = time.time() - t2
    monitor.append(('Phase2-fixture_id', dt2, len(str(fixture_map)),
                     f"500.com仅{len(needs_500)}场需取(已跳过{len(nowscore_data)}场nowscore)"))
    
    # ===== Phase 3: 500.com 并行数据获取 (仅对needs_500) =====
    t3 = time.time()
    all_data = dict(nowscore_data)  # 以nowscore数据为基础
    failed_500 = []
    if matched:
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = {pool.submit(fetch_one_match, key, mi, mi['fixture_id']): key
                        for key, mi in matched.items()}
            for future in as_completed(futures):
                key = futures[future]
                try:
                    _, all_data[key] = future.result()
                except Exception as e:
                    all_data[key] = matched[key]
                    all_data[key]['fetch_error'] = str(e)
                    failed_500.append(key)
                    print(f"  [500.com] ❌ {key} 抓取失败: {str(e)[:70]} (降级sporttery保底)")
    dt3 = time.time() - t3
    _st500 = fetch_500_stats()
    if needs_500:
        print(f"  [500.com] 请求{_st500['requests']}次 | 429限流{_st500['throttled_429']}次 | "
              f"重试{_st500['retries']}次 | 失败场次{len(failed_500)} | 耗时{dt3:.1f}s")
    
    raw_all = json.dumps(all_data, ensure_ascii=False, default=str)
    monitor.append(('Phase3-total', dt3, len(raw_all), 
                     f"nowscore {len(nowscore_data)} + 500.com {len(matched)} = {len(all_data)}场, 原始{fmt_size(raw_all)}"))
    
    # Ultra 6.5: sporttery 保底 — nowscore/500 双失败的场次不再静默丢弃
    # (旧版: 外部源全失败时该场从输出中消失, 用户误以为sporttery数据没获取)
    # predict_match 对 ouzhi/shuju/daxiao 缺失有 .get 兜底, 可用纯sporttery赔率做基准预测
    dropped = [k for k in matches if k not in all_data]
    if dropped:
        for k in dropped:
            matches[k]['data_source'] = 'sporttery(保底)'
            # P1-4: 记录降级原因
            matches[k]['fallback_reason'] = 'nowscore+500.com均失败, 用sporttery赔率基准预测'
            all_data[k] = matches[k]
        print(f"  [保底] {len(dropped)}场无外部数据, 用sporttery赔率基准预测: {dropped}")
        monitor.append(('Phase3-fallback', 0, 0, f"sporttery保底{len(dropped)}场: {dropped}"))

    # 🔒 数据源策略自检 (锁定策略: sporttery核心/nowscore主力/500仅降级)
    policy_violations = _check_data_source_policy(all_data)
    results = {}  # 必须先初始化, 供下方 predict_match 写入
    # 修复: policy_violations 不再作为伪场次键混入 results (原实现会污染
    # 下游遍历/更新逻辑, 被当成"新增场次"), 改为顶层字段 pred_data['policy_violations'] 输出。
    
    # ===== Phase 4: 七步预测 =====
    # Ultra 7.4: 清除杯赛首回合惩罚缓存 (每次运行使用最新SWOT数据)
    try:
        clear_leg_cache()
    except Exception as _e:
        logging.debug('v215_e2e: silent skip: %r', _e)

    t4 = time.time()
    # 合并 qiumiwu 前瞻数据到 match_info
    if qiumiwu_data:
        for key, qd in qiumiwu_data.items():
            if key in all_data:
                all_data[key]['qiumiwu'] = qd
                # 增量合并 stats 到直接字段 (方便 predict_match 消费)
                preview = qd.get('preview', {})
                if preview:
                    stats = parse_preview_to_stats(preview)
                    all_data[key]['qiumiwu_stats'] = stats
                    # 近况/交锋/伤停/排名写入顶层
                    if stats.get('home_recent_form'):
                        all_data[key]['home_recent_form'] = stats['home_recent_form']
                    if stats.get('away_recent_form'):
                        all_data[key]['away_recent_form'] = stats['away_recent_form']
                    if stats.get('home_rank'):
                        all_data[key]['home_rank_qm'] = stats['home_rank']
                    if stats.get('away_rank'):
                        all_data[key]['away_rank_qm'] = stats['away_rank']
                    if stats.get('h2h_matches', 0) > 0:
                        all_data[key]['h2h_qm'] = stats
            # 同时写入 meta (matches dict) 以便输出 JSON 包含 qiumiwu 数据
            if key in matches:
                matches[key]['qiumiwu_stats'] = all_data[key].get('qiumiwu_stats', {})
                matches[key]['qiumiwu_game_id'] = qd.get('game_id', '')

    # ===== Ultra 6.12: qiumiwu 增强因子计算 (排名差/加权状态/H2H衰减/伤停/PPG) =====
    if qiumiwu_data:
        try:
            from qiumiwu_fetch import apply_qiumiwu_enhancements
            for key, qd in qiumiwu_data.items():
                if key in all_data:
                    preview = qd.get('preview', {})
                    stats = all_data[key].get('qiumiwu_stats', {})
                    # 传入 match_date 用于 H2H 时间衰减
                    if not stats.get('_match_date'):
                        stats['_match_date'] = all_data[key].get('match_date', '')
                    enhancements = apply_qiumiwu_enhancements(stats, preview)
                    all_data[key]['qiumiwu_enhancements'] = enhancements
                    if enhancements.get('notes'):
                        for note in enhancements['notes']:
                            print(f"  [qiumiwu增强] {key}: {note}")
        except ImportError:
            pass
        except Exception as e:
            print(f"  [qiumiwu增强] 错误: {e}")

    # ===== football-data.org 备用赛程源 (qiumiwu 前瞻缺失时) =====
    # 只补 休息天数/近14天密度, 供 λ 的赛程密度因子降级使用; 不改变数据源优先级链。
    missing = [k for k in all_data if not all_data[k].get('qiumiwu_enhancements')]
    if missing and (os.environ.get('FOOTBALL_DATA_TOKEN') or os.environ.get('FOOTBALL_DATA_API_KEY')):
        try:
            from football_data_fetch import backup_schedule_batch
            infos = [{'home': all_data[k].get('home', ''),
                      'away': all_data[k].get('away', ''),
                      'match_date': all_data[k].get('match_date', ''),
                      'league': all_data[k].get('league', '')} for k in missing]
            for k, sched in zip(missing, backup_schedule_batch(infos)):
                if sched:
                    all_data[k]['football_data_schedule'] = sched
                    print(f"  [football-data] {k}: {sched['note']}")
                else:
                    print(f"  [football-data] {k}: 无覆盖(赛事不在免费档/队名未映射), 不补数据")
        except ImportError:
            pass
        except Exception as e:
            print(f"  [football-data] 跳过: {e}")

    prediction_errors = {}
    for key in all_data:
        try:
            result = predict_match(key, all_data[key])
            if result is None:
                prediction_errors[key] = '预测函数未返回结果'
                print(f"  [错误] 预测场次 {key} 未返回结果")
            else:
                results[key] = result
        except Exception as e:
            # 单场预测失败不中断整批, 但必须进入批次状态并以非零码结束。
            import traceback as _tb
            print(f"  [错误] 预测场次 {key} 失败: {e}")
            print(f"          {_tb.format_exc().splitlines()[-2:]}")
            prediction_errors[key] = str(e)
    # 过滤预测失败场次
    results = {k: v for k, v in results.items() if v is not None and not k.startswith('_')}
    batch_status['predicted'] = len(results)
    batch_status['prediction_failed'] = sorted(prediction_errors)
    batch_status['prediction_errors'] = prediction_errors
    if prediction_errors:
        batch_status['complete'] = False
        detail = f"预测失败{len(prediction_errors)}场: {','.join(sorted(prediction_errors))}"
        batch_status['note'] = '; '.join(
            part for part in (batch_status.get('note'), detail) if part)
        print(f"  [批次] {detail}")
    dt4 = time.time() - t4
    monitor.append(('Phase4-predict', dt4, 0, f"预测{len(results)}场"))
    
    total = time.time() - t0
    
    # ===== 输出: 结果 + 监测报告 =====
    meta = {key: {'home': m.get('home', ''), 'away': m.get('away', ''), 'match_date': m.get('match_date', ''), 
                  'match_time': m.get('match_time', ''), 'weekday': m.get('weekday', ''),
                  'league': m.get('league', ''), 'fid': m.get('fixture_id', 0),
                  'data_source': m.get('data_source', '500.com'),
                  'fallback_reason': m.get('fallback_reason', ''),
                  # 记录层: 主源(nowscore)是否可用 — 便于事后区分正常取数与降级取数
                  'primary_source': 'nowscore',
                  'primary_source_available': m.get('data_source', '500.com') == 'nowscore',
                  'betting_single': m.get('betting_single', False),
                  'home_rank': m.get('home_rank', ''), 'away_rank': m.get('away_rank', ''),
                  'had_trend': m.get('had_trend', '')}
            for key, m in all_data.items()}
    
    output_json = json.dumps({
        'meta': meta,
        'results': results,
    }, ensure_ascii=False, indent=1)
    output_size = len(output_json)
    output_tokens = estimate_tokens(output_json)
    
    # 构建缓存 (供更新模块复用, 节约token)
    cache = {}
    for key in all_data:
        d = all_data.get(key, {})
        cache[key] = {'shuju': d.get('shuju', {})}
    
    # 摘要行
    summary_lines = []
    for key in all_data:
        if key in results:
            r = results[key]
            m = meta[key]
            had_info = r['HAD']
            hhad_info = r['HHAD']
            sc = r['score']
            gl_str = sc.get('market_gl_str')
            ds = m.get('data_source', '500.com')
            fr = m.get('fallback_reason', '')
            ds_display = f"{ds} ⚠️{fr}" if fr else ds
            summary_lines.append(f"  {key} {m['home']} vs {m['away']} [{ds_display}]")
            if had_info.get('had_open', True):
                _had_conf_text = format_stars(stars_to_score(had_info.get('conf'))) or '星级缺失'
                _hr = had_info.get('conf_hit_rate')
                _hr_s = f" 校准命中≈{_hr:.0f}%" if _hr is not None else ""
                # P1-4: odds=None/0 → 显示"以盘口为准", 不再出现"胜@0"
                _od = had_info.get('odds')
                _od_s = f"@{_od}" if _od else "(赔率以盘口为准)"
                summary_lines.append(f"    HAD:  {had_info['dir']}{_od_s} {_had_conf_text}{_hr_s} P={had_info['p']}")
            else:
                summary_lines.append(f"    HAD:  未开盘 (仅参考HHAD)")
            _hhr = hhad_info.get('conf_hit_rate')
            # HHAD 跳过(盘口缺失)时显示缺失语义, 不打印 0/None 价值
            if hhad_info.get('dir') == '未开盘':
                summary_lines.append("    HHAD: 未开盘 (盘口缺失, 已跳过让球市场)")
            else:
                _hhr_s = f" 校准命中≈{_hhr:.0f}%" if _hhr is not None else ""
                # 记录层: HHAD 赔率缺失(None)时显示"以盘口为准", 避免 @None
                _hho = hhad_info.get('odds')
                _hho_s = f"@{_hho}" if _hho else "(赔率以盘口为准)"
                _hhad_conf_text = format_stars(stars_to_score(hhad_info.get('conf'))) or '星级缺失'
                summary_lines.append(f"    HHAD: {hhad_info['dir']}{_hho_s} {_hhad_conf_text}{_hhr_s} P={hhad_info['p']}")
            if gl_str:
                summary_lines.append(f"    盘口({r.get('market_gl_source','')}): {gl_str} (市场盘口)")
            else:
                summary_lines.append(f"    盘口({r.get('market_gl_source','')}): 未知(大小球维度不参与)")
            # 初赔对比
            init = r.get('initial')
            if init:
                init_parts = []
                if 'ouzhi_init' in init:
                    init_parts.append(f"欧指:{init.get('ouzhi_init','')}→{init.get('ouzhi_now','')}")
                if 'dx_init' in init:
                    init_parts.append(f"大小:{init.get('dx_init','')}→{init.get('dx_now','')}")
                if 'yazhi_init' in init:
                    init_parts.append(f"亚指:{init.get('yazhi_init','')}→{init.get('yazhi_now','')}")
                if init_parts:
                    summary_lines.append(f"    初赔: {' | '.join(init_parts)}")
            summary_lines.append(f"    比分: {sc['top3']}")
            # Ultra 3.0: 精简盘口概率行, 仅显示主盘口; 盘口未知时不显示大小方向
            if sc.get('over_main') is not None:
                summary_lines.append(f"    盘口({gl_str}): 大{sc['over_main']}% 小{100-sc['over_main']:.1f}%")
            # 半全场 (Pro 3.2)
            hf = r.get('half_full', {})
            if hf:
                summary_lines.append(f"    半全场: {hf.get('main','')} | Top3: {hf.get('top3','')}")
            # 总进球数 (Pro 3.2)
            tg = r.get('total_goals', {})
            if tg:
                summary_lines.append(f"    总进球: {tg.get('main','')} | Top3: {tg.get('top3','')}")
            # Ultra 3.0: 可预测性评分
            diff = r.get('difficulty', 0)
            agree = r.get('model_agreement', 0)
            summary_lines.append(f"    可预测性: {diff}/100 | 模型一致性: {agree:.0%}")
            # 跨玩法价值分析 (Ultra 3.0: 精简输出)
            cm = r.get('cross_market', {})
            if cm:
                mode_label = '命中率优先' if cm.get('primary_mode') == 'prob' else ''
                pb = cm.get('primary_bet', {})
                if pb:
                    summary_lines.append(f"    主推[{mode_label}]: {pb.get('option','')}{format_odds_display(pb.get('odds'))} P={pb.get('prob','')}%")
                hpb = cm.get('hhad_primary_bet', {})
                if hpb:
                    summary_lines.append(f"    HHAD主推: {hpb.get('option','')}{format_odds_display(hpb.get('odds'))} P={hpb.get('prob','')}%")
                pdb = cm.get('pure_direction_bet', {})
                if pdb and pdb.get('option','') != (pb.get('option','') if pb else ''):
                    summary_lines.append(f"    纯方向: {pdb.get('option','')}{format_odds_display(pdb.get('odds'))} P={pdb.get('prob','')}%")
                dr = cm.get('double_recommend', {})
                if dr:
                    _dr_label = '双选并列主推' if (dr.get('parallel') or cm.get('double_parallel_output')) else '双选保险'
                    summary_lines.append(f"    {_dr_label}: {dr.get('option','')}{format_odds_display(dr.get('odds'))} P={dr.get('prob','')}%")
                pr = cm.get('pass_risk', {})
                if pr.get('level', '低') in ('高', '中'):
                    summary_lines.append(f"    穿盘风险: {pr.get('level','')} | {pr.get('desc','')}")
                insight = cm.get('insight', '')
                if insight:
                    summary_lines.append(f"    跨玩法: {insight}")
            # 竞彩固定奖金玩法: 仅展示概率与赔率
            sp_pools = r.get('sporttery_pools')
            if sp_pools:
                for pool_name, label in (('ttg', '总进球'), ('hafu', '半全场'), ('crs', '比分')):
                    picks = sp_pools.get(pool_name)
                    if picks:
                        best_p = picks[0]['prob']
                        flag = '✅' if best_p >= 20 else '⚠️'
                        txt = ' | '.join(f"{p['option']}@{p['odds']} P={p['prob']}%" for p in picks[:2])
                        summary_lines.append(f"    竞彩{label}{flag}: {txt}")
            if sc.get('high_top3'):
                summary_lines.append(f"    副盘口比分: {sc['high_top3']}")
    
    print("=" * 60)
    print("【预测结果摘要】")
    print('\n'.join(summary_lines))
    print("=" * 60)
    # 精简监测: 仅输出关键阶段耗时+数据量
    keep_phases = {'Phase1-sporttery', 'Phase1.5-nowscore', 'Phase3-total', 'Phase4-predict', 'Phase2-warn'}
    key_info = {p: (dt, sz, d) for p, dt, sz, d in monitor if p in keep_phases}
    p1 = key_info.get('Phase1-sporttery', (0,0,''))
    p15 = key_info.get('Phase1.5-nowscore', (0,0,''))
    p3 = key_info.get('Phase3-total', (0,0,''))
    print(f"  耗时: sporttery {p1[0]:.1f}s | nowscore {p15[0]:.1f}s | 500.com {p3[0]:.1f}s | 预测 {dt4:.1f}s | 总计 {total:.1f}s")
    print(f"  数据: API {fmt_size(raw_all)} | 输出 {output_size}B/{output_tokens}T | 含缓存 {len(cache)}场")
    
    # ===== 保存预测结果到文件 (供赛果验证使用) =====
    # Ultra-Opt: 通用路径 — 优先 SPORTTERY_WORKSPACE 环境变量, 缺省脚本所在目录
    # (旧版硬编码 '/workspace/predictions' 为Linux路径)
    predictions_dir = os.path.join(os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__)), 'predictions')
    os.makedirs(predictions_dir, exist_ok=True)

    # 获取日期+周几作为文件名(避免不同周几同号比赛冲突)
    pred_dates = sorted(set(m['match_date'] for m in meta.values()))
    date_tag = pred_dates[0].replace('-', '') if pred_dates else time.strftime('%Y%m%d')
    # 提取周几前缀(如"周六"), 加入文件名避免跨周几冲突
    weekday_prefixes = set(k[:2] for k in results.keys() if k.startswith('周'))
    wd_tag = '_'.join(sorted(weekday_prefixes)) if weekday_prefixes else ''
    pred_file = os.path.join(predictions_dir, f'pred_{date_tag}_{wd_tag}.json' if wd_tag else f'pred_{date_tag}.json')

    # ===== 保存预测结果到文件 (Ultra 8.1: 按模式区分) =====
    existing_history = []
    update_changes = []  # 更新模式的数据变化记录

    if PRED_MODE == 'predict':
        # ---- predict 模式: 全新预测, 不读取已有结果做增量合并 ----
        # 保留旧文件的版本历史 (不丢失版本追踪), 但不合并旧结果
        if os.path.exists(pred_file):
            try:
                with open(pred_file, 'r', encoding='utf-8') as f:
                    old_data = json.load(f)
                existing_history = old_data.get('history', [])
                old_count = len(old_data.get('results', {}))
                # 记录版本历史
                existing_history.append({
                    'saved_at': old_data.get('saved_at', ''),
                    'mode': old_data.get('mode', 'unknown'),
                    'match_count': old_count,
                    'archived_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                })
                print(f"  [预测] 已有文件({old_count}场)归档到历史, 创建全新预测文件")
            except Exception as e:
                print(f"  [预测] 读取旧文件历史失败({e}), 创建全新文件")

        pred_data = {
            'saved_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'mode': 'predict',
            'update_count': 0,  # 全新预测: 更新次数从0开始
            'meta': meta,
            'results': results,
            'engine_version': ENGINE_VERSION,
            'policy_violations': policy_violations,
            'cache': cache,
            'history': existing_history,
            'batch_status': batch_status,
        }

    else:
        # ---- update 模式: 加载上次预测, 比对数据变化, 调整后合并 ----
        prev_results = {}
        prev_meta = {}
        prev_cache = {}
        prev_data = None
        if os.path.exists(pred_file):
            try:
                with open(pred_file, 'r', encoding='utf-8') as f:
                    prev_data = json.load(f)
                prev_results = prev_data.get('results', {})
                prev_meta = prev_data.get('meta', {})
                prev_cache = prev_data.get('cache', {})
                existing_history = prev_data.get('history', [])
                print(f"  [更新] 加载上次预测: {len(prev_results)}场 (保存于{prev_data.get('saved_at','')})")
            except Exception as e:
                print(f"  [更新] 读取上次预测失败({e}), 降级为全新预测")
        else:
            print(f"  [更新] 未找到上次预测文件, 降级为全新预测")

        # 比对数据变化并调整预测
        # P0-3: 记录本次实际重算的场次 key; 这些场次星级才是 pre_swot,
        # 合并保留的旧场次星级是上次预测的 post_swot, 不得混标为 pre_swot。
        recomputed_keys = set(results)
        if prev_results:
            results, update_changes = compare_and_adjust_for_update(prev_results, results)
            if update_changes:
                print(f"  [更新] 检测到 {len(update_changes)} 处数据变化:")
                for line in update_changes:
                    print(line)
            else:
                print(f"  [更新] 无显著数据变化 (赔率变动均<5%)")

        # 合并: 保留上次未更新的场次 + 本次新结果
        merged_results = prev_results.copy()
        merged_results.update(results)
        merged_meta = prev_meta.copy()
        merged_meta.update(meta)
        merged_cache = prev_cache.copy()
        merged_cache.update(cache)

        # 记录版本历史
        existing_history.append({
            'saved_at': prev_data.get('saved_at', '') if prev_data else '',
            'mode': 'update',
            'match_count': len(prev_results),
            'changes': len(update_changes),
            'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        })

        # 更新计数器: 从上次文件读取, 无则首次更新记为1
        prev_update_count = prev_data.get('update_count', 0) if prev_data else 0
        update_count = prev_update_count + 1

        results = merged_results
        meta = merged_meta
        cache = merged_cache

        pred_data = {
            'saved_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'mode': 'update',
            'update_count': update_count,  # 第N次更新
            'meta': meta,
            'results': results,
            'engine_version': ENGINE_VERSION,
            'policy_violations': policy_violations,
            'cache': cache,
            'history': existing_history,
            'update_changes': update_changes,
            'batch_status': batch_status,
        }

    # P1-2: 0 场次批次保护 — 任何模式都不产出空批次文件
    if not results:
        print("  [失败] 本批预测结果为 0 场, 不生成批次文件 (既有文件保持不变)")
        return 1

    # Ultra 11.20: 版本全量归档 — 覆盖前把当前文件完整快照归档, 防止历史版本丢失
    try:
        from version_archive import archive_before_save
        archive_before_save(pred_file, pred_data, expected_keys=MATCH_NUMBERS)
    except Exception as _ve:
        print(f"  [版本归档] ⚠️ 归档失败(不影响保存): {_ve}")
        try:
            from version_archive import record_archive_failure
            if record_archive_failure(pred_file, 'version', _ve,
                                      expected_keys=MATCH_NUMBERS,
                                      match_keys=list(results.keys())):
                print("  [版本归档] 已登记失败台账: "
                      + os.path.join(os.path.dirname(pred_file) or '.', 'archive',
                                     'archive_failures.jsonl'))
        except Exception as _e:
            logging.debug('v215_e2e: silent skip: %r', _e)

    atomic_write_json(pred_file, pred_data, ensure_ascii=False, indent=1)
    # B 方案: HHAD 多源概率持久化 (数据层失败不影响预测保存)
    try:
        from data.hhad_log import log_pred_snapshots
        _n_snap = log_pred_snapshots(pred_data)
        if _n_snap:
            print(f"  [HHAD快照] 已记录 {_n_snap} 场多源概率 → predictions/hhad_backtest.db")
    except Exception as _he:
        print(f"  [HHAD快照] ⚠️ 记录失败(不影响保存): {_he}")
    # P2: 多市场预测快照持久化 (HAD/HHAD/TTG/CRS, 数据层失败不影响预测保存)
    # 口径: 此处位于 Phase 5 SWOT 融合之前, 落库星级/概率明确为 SWOT 前 (pre_swot)。
    # P0-3: update 模式只落本次重算场次; 合并保留的旧场次星级为上次 post_swot,
    # 不得整批标 pre_swot 覆盖其真实口径。
    _snap_view = pre_swot_snapshot_view(
        pred_data, recomputed_keys if PRED_MODE == 'update' else None)
    try:
        from data.pred_log import (log_pred_snapshots, STARS_CALIBER_PRE_SWOT)
        _mkt = log_pred_snapshots(_snap_view, stars_caliber=STARS_CALIBER_PRE_SWOT,
                                  probs_caliber=STARS_CALIBER_PRE_SWOT)
        if isinstance(_mkt, dict):
            _failed = _mkt.get('failed') or []
            if _mkt.get('written'):
                print(f"  [快照] 已记录 {_mkt['written']} 行市场概率 "
                      f"({_mkt.get('ok_matches', 0)}/{_mkt.get('total_matches', 0)} 场)"
                      f" → predictions/pred_snapshots.db")
            if _failed:
                _tag = '部分失败' if _mkt.get('written') else '全部失败'
                print(f"  [快照] ⚠️ {_tag} {len(_failed)} 场: " + '; '.join(
                    f"{f.get('match_key')}({f.get('error')})" for f in _failed[:10]))
        elif _mkt:
            print(f"  [快照] 已记录 {_mkt} 行市场概率 → predictions/pred_snapshots.db")
    except Exception as _pe:
        print(f"  [快照] ⚠️ 记录失败(不影响保存): {_pe}")
    # P3: 星级快照归档 (只新增归档表, 失败不影响预测)
    # 口径: 仍在 Phase 5 SWOT 融合前 → 归档星级标 pre_swot
    try:
        from data.snapshot_archive import archive_pred_data
        from data.pred_log import STARS_CALIBER_PRE_SWOT
        # 内存阶段不绑定文件路径, 以便 Phase 5 后的 post_swot 文件归档保留为独立运行
        _ar = archive_pred_data(_snap_view, stars_caliber=STARS_CALIBER_PRE_SWOT)
        if _ar.get('reused'):
            print(f"  [星级归档] 已存在 {_ar['run_id']}")
        else:
            print(f"  [星级归档] {_ar['run_id']}: 星级 {_ar['star_rows']} 行")
    except Exception as _ae:
        print(f"  [星级归档] ⚠️ 归档失败(不影响预测): {_ae}")
        try:
            from version_archive import record_archive_failure
            if record_archive_failure(pred_file, 'snapshot', _ae,
                                      expected_keys=MATCH_NUMBERS,
                                      match_keys=list(results.keys())):
                print("  [星级归档] 已登记失败台账: "
                      + os.path.join(os.path.dirname(pred_file) or '.', 'archive',
                                     'archive_failures.jsonl'))
        except Exception as _e:
            logging.debug('v215_e2e: silent skip: %r', _e)
    _uc = pred_data.get('update_count', 0)
    print(f"  已保存: {pred_file} (共{len(results)}场, 含{len(cache)}场缓存, 模式={PRED_MODE}, 第{_uc}次更新)")

    # ===== Phase 5: SWOT 全自动获取+融合 (Ultra 6.5) =====
    # leisu情报为主, 500/nowscore统计数据型情报为备用兜底
    # 获取后自动调用 swot_fusion_v3 融合回预测文件, 全程无需人工提供URL
    if AUTO_SWOT:
        try:
            from swot_auto import fetch_swot_auto
            print("\n  ===== Phase 5: SWOT 自动获取 =====")
            swot_results = fetch_swot_auto(matches, all_data)
            if swot_results:
                from swot_fusion_v3 import fuse_swot_into_predictions
                fuse_swot_into_predictions(pred_file)
        except Exception as ex:
            print(f"  [SWOT] 自动获取/融合失败 (不影响预测结果): {ex}")

    # ===== 运行摘要 (全数据模式: 仅结构化 JSON 产物) =====
    _elapsed = time.time() - t0
    _ds_cnt = Counter(m.get('data_source', '未知') for m in meta.values())
    _stat500_end = fetch_500_stats()
    _arts = [os.path.basename(pred_file)]
    print("=" * 60)
    _batch_txt = ''
    if batch_status.get('requested'):
        _batch_txt = f" | 批次 {batch_status['fetched']}/{len(batch_status['requested'])}"
        if batch_status.get('missing'):
            _batch_txt += f" 缺{','.join(batch_status['missing'])}"
    print(f"【运行摘要】引擎 {ENGINE_VERSION} | 模式 {PRED_MODE} | "
          f"场次 {len(results)}/{len(meta)} | 端到端 {_elapsed:.1f}s" + _batch_txt)
    print("  数据源: " + ' | '.join(f'{k} {v}场' for k, v in _ds_cnt.most_common()))
    if policy_violations:
        print(f"  ⚠️ 策略违规: {len(policy_violations)}场缺少降级凭证 {policy_violations}")
    if _stat500_end['requests']:
        print(f"  500.com: 请求{_stat500_end['requests']}次 | 429限流{_stat500_end['throttled_429']}次 | "
              f"重试{_stat500_end['retries']}次 | 失败{len(failed_500)}场"
              + (f" {failed_500}" if failed_500 else ''))
    print(f"  产物: {' | '.join(_arts)}")
    print("=" * 60)
    if batch_status['complete']:
        return 0
    print(f"  [失败] 批次未完整完成: {batch_status.get('note') or '存在失败场次'} (exit 1)")
    return 1


# ============================================================
# 显式初始化 (import 阶段零 IO / 零 stdout)
# ============================================================
_BOOTSTRAPPED = False

def bootstrap(*, verbose=True):
    """加载升级开关、联赛标定与校准因子; main/首次属性访问时显式触发。"""
    global _BOOTSTRAPPED, MemoryStore, NOWSCORE_AVAILABLE, _ADV_CALIB, _BPW_MG, _CALIBRATION, _LEAGUE_PATTERNS_CALIB, _MODEL_CALIB, _MU, _ODDS_CHANGE_ANALYSIS_CALIB, _ODDS_MOVEMENT_CALIB, _POOLS_CALIB, _SHRINK_C, _UPG_OK, _UPG_PARAMS, _all_r_estimates, _bp_matrix_fn, _bpw_grid_fit, _c_ht, _c_r, _conn_bp, _conn_ht, _conn_r, _conn_rho, _dc_mat_fit, _dc_rho_grid_fit, _g, _g2, _gg, _league_dist, _math_rho, _mem, _name, _p, _pois, _r, _r_clamped, _r_est, _r_global, _r_shrunk, _rho_global, _rho_l, _rho_mle, _rows_all, _rows_lg, _shrink_weight, _sys, _total_n, _w, _w_global, _w_mle, base, bp, dc, fetch_nowscore_match_data, ll, m, obs, s, taus
    if _BOOTSTRAPPED:
        return
    import contextlib
    with contextlib.redirect_stdout(sys.stdout if verbose else io.StringIO()):
        configure_trap_stats(_load_trap_stats())
        try:
            from memory import MemoryStore
            _mem = MemoryStore(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'predictions', 'memory_store.json'))
        except Exception:
            _mem = None
        try:
            from nowscore_fetch import fetch_nowscore_match_data
            # Ultra 13.5.2: 沙箱环境 nowscore 网络不可达, 通过环境变量跳过
            NOWSCORE_AVAILABLE = True and not os.environ.get('SKIP_NOWSCORE')
            if os.environ.get('SKIP_NOWSCORE'):
                print("  [nowscore] SKIP_NOWSCORE=1, 跳过 nowscore 数据源")
        except ImportError:
            # 🔒 策略要求 nowscore 不得随意禁用: 导入失败时按策略重试一次
            # (可能是工作目录/sys.path 问题), 仍失败才降级并显著告警
            try:
                import sys as _sys
                _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
                from nowscore_fetch import fetch_nowscore_match_data
                NOWSCORE_AVAILABLE = True
            except ImportError:
                NOWSCORE_AVAILABLE = False
                print("  ⚠️⚠️ [策略告警] nowscore_fetch 模块导入失败, 主力辅助数据源不可用!")
                print("  ⚠️⚠️ 按锁定策略这将全部降级500.com, 请立即检查 nowscore_fetch.py 是否存在/可导入")
        try:
            import model_upgrades as _MU
            _UPG_PARAMS = _MU.load_upgrades()
            _UPG_OK = [k for k, v in UPGRADES.items() if v]
            print(f"  [升级] Ultra 12.0 已加载: {len(_UPG_OK)}项开关, 已训参数: {list(_UPG_PARAMS.keys())}")
        except Exception as _e:
            _MU, _UPG_PARAMS = None, {}
            print(f"  [升级] model_upgrades 未加载, 全部回退原逻辑: {_e}")
        _CALIBRATION = _load_league_calibration()
        if _CALIBRATION:
            for _lg, _data in _CALIBRATION['leagues'].items():
                if _data['sample_size'] >= 20:
                    LEAGUE_HOME_ADV[_lg] = _data['home_adv']
        if _CALIBRATION:
            for _lg, _data in _CALIBRATION['leagues'].items():
                if _data['sample_size'] >= 20:
                    LEAGUE_DRAW_RATE[_lg] = _data['d_rate']
        if _CALIBRATION:
            for _lg, _data in _CALIBRATION['leagues'].items():
                if _data['sample_size'] >= 20:
                    LEAGUE_AVG_GF_MAP[_lg] = round(_data['avg_goals'] / 2, 4)
                    LEAGUE_AVG_GOALS_MAP[_lg] = _data['avg_goals']
        if _CALIBRATION:
            for _cup, _parent in SMALL_CUP_LEAGUE_ALIAS.items():
                _p = _CALIBRATION['leagues'].get(_parent) if _parent else None
                if _p and _p['sample_size'] >= 20:
                    _adv, _dr, _ag = _p['home_adv'], _p['d_rate'], _p['avg_goals']
                else:
                    _adv, _dr, _ag = (SMALL_CUP_POOL_HOME_ADV, SMALL_CUP_POOL_DRAW_RATE,
                                      SMALL_CUP_POOL_AVG_GOALS)
                LEAGUE_HOME_ADV.setdefault(_cup, _adv)
                LEAGUE_DRAW_RATE.setdefault(_cup, _dr)
                LEAGUE_AVG_GOALS_MAP.setdefault(_cup, _ag)
                LEAGUE_AVG_GF_MAP.setdefault(_cup, round(_ag / 2, 4))
        if os.path.exists(_DB_R):
            _conn_r = None
            try:
                _conn_r = _db_connect(_DB_R, read_only=True)
                _c_r = _conn_r.cursor()
                # 收集所有联赛的原始MLE估计 + 样本量
                _all_r_estimates = {}  # league -> (r_ml, n)
                # 从主表(五大联赛)获取
                _c_r.execute('''
                    SELECT league_cn, AVG(1.0*home_goals+away_goals) as mu,
                           AVG(1.0*(home_goals+away_goals)*(home_goals+away_goals)) - AVG(1.0*home_goals+away_goals)*AVG(1.0*home_goals+away_goals) as var,
                           COUNT(*) as n
                    FROM understat_matches
                    WHERE is_result=1 AND home_goals IS NOT NULL AND away_goals IS NOT NULL
                    GROUP BY league_cn
                    HAVING n >= 30
                ''')
                for _row_r in _c_r.fetchall():
                    _lg_r, _mu_r, _var_r, _n_r = _row_r
                    if _mu_r and _var_r and _var_r > _mu_r * 0.01:
                        _r_est = (_mu_r * _mu_r) / max(0.01, _var_r - _mu_r)
                        _r_clamped = max(4.0, min(20.0, _r_est))
                        _all_r_estimates[_lg_r] = (_r_clamped, _n_r)
                # 从proxy表获取非五大联赛的r
                _c_r.execute('''
                    SELECT league_cn, AVG(1.0*home_goals+away_goals) as mu,
                           AVG(1.0*(home_goals+away_goals)*(home_goals+away_goals)) - AVG(1.0*home_goals+away_goals)*AVG(1.0*home_goals+away_goals) as var,
                           COUNT(*) as n
                    FROM understat_proxy
                    WHERE is_result=1 AND home_goals IS NOT NULL AND away_goals IS NOT NULL
                    GROUP BY league_cn
                    HAVING n >= 20
                ''')
                for _row_r in _c_r.fetchall():
                    _lg_r, _mu_r, _var_r, _n_r = _row_r
                    if _mu_r and _var_r and _var_r > _mu_r * 0.01 and _lg_r not in _all_r_estimates:
                        _r_est = (_mu_r * _mu_r) / max(0.01, _var_r - _mu_r)
                        _r_clamped = max(4.0, min(20.0, _r_est))
                        _all_r_estimates[_lg_r] = (_r_clamped, _n_r)

                if _all_r_estimates:
                    # 计算全局加权平均r (用样本量加权)
                    _total_n = sum(n for _, n in _all_r_estimates.values())
                    _r_global = sum(r * n for r, n in _all_r_estimates.values()) / _total_n if _total_n > 0 else 10.0
                    # 贝叶斯收缩: 向全局均值收缩
                    _SHRINK_C = 50.0  # 收缩强度常数
                    for _lg_r, (_r_ml, _n_r) in _all_r_estimates.items():
                        _shrink_weight = _n_r / (_n_r + _SHRINK_C)
                        _r_shrunk = _shrink_weight * _r_ml + (1.0 - _shrink_weight) * _r_global
                        LEAGUE_R_PARAM[_lg_r] = max(4.0, min(20.0, _r_shrunk))
                        _LEAGUE_R_N[_lg_r] = _n_r
            except Exception as _e:
                logging.debug('v215_e2e: silent skip: %r', _e)
            finally:
                # 修复: 异常时也关闭连接, 避免句柄泄漏
                if _conn_r is not None:
                    try:
                        _conn_r.close()
                    except Exception as _e:
                        logging.debug('v215_e2e: silent skip: %r', _e)
        if os.path.exists(_DB_HT):
            _conn_ht = None
            try:
                _conn_ht = _db_connect(_DB_HT, read_only=True)
                _c_ht = _conn_ht.cursor()
                # 从 historical_matches 表计算每联赛半场进球比例
                # 半场比例 = 半场总进球 / 全场总进球
                _c_ht.execute('''
                    SELECT league, COUNT(*) as n,
                           AVG(1.0*half_home_score+half_away_score) / NULLIF(AVG(1.0*home_score+away_score), 0) as ht_ratio
                    FROM historical_matches
                    WHERE half_home_score IS NOT NULL AND home_score IS NOT NULL
                      AND (home_score+away_score) > 0
                      AND league IS NOT NULL AND league != ''
                    GROUP BY league
                    HAVING n >= 30
                ''')
                for _row_ht in _c_ht.fetchall():
                    _lg_ht, _n_ht, _ratio_ht = _row_ht
                    if _ratio_ht and 0.2 < _ratio_ht < 0.6:
                        LEAGUE_HT_RATIO[_lg_ht] = round(_ratio_ht, 3)
            except Exception as _e:
                logging.debug('v215_e2e: silent skip: %r', _e)
            finally:
                # 修复: 异常时也关闭连接, 避免句柄泄漏
                if _conn_ht is not None:
                    try:
                        _conn_ht.close()
                    except Exception as _e:
                        logging.debug('v215_e2e: silent skip: %r', _e)
        if os.path.exists(_DB_RHO):
            _conn_rho = None
            try:
                import math as _math_rho

                def _dc_rho_grid_fit(lh, la, p00, p10, p01, p11):
                    """固定联赛场均 λ, 对 4 个低比分格经验频率做 ρ 网格 MLE"""
                    def _pois(k, l):
                        return _math_rho.exp(-l) * l ** k / _math_rho.factorial(k)
                    base = [_pois(0, lh) * _pois(0, la), _pois(1, lh) * _pois(0, la),
                            _pois(0, lh) * _pois(1, la), _pois(1, lh) * _pois(1, la)]
                    obs = (p00, p10, p01, p11)
                    best_rho, best_ll = -0.05, -1e30
                    _r = -0.20
                    while _r <= 0.0001:
                        taus = (1 - lh * la * _r, 1 + la * _r, 1 + lh * _r, 1 - _r)
                        if min(taus) > 0:
                            ll = sum(o * _math_rho.log(max(b * t, 1e-12))
                                     for o, b, t in zip(obs, base, taus))
                            if ll > best_ll:
                                best_ll, best_rho = ll, _r
                        _r += 0.005
                    return best_rho

                _conn_rho = _db_connect(_DB_RHO, read_only=True)
                _g = _conn_rho.execute('''
                    SELECT AVG(1.0*home_score), AVG(1.0*away_score),
                           AVG(CASE WHEN home_score=0 AND away_score=0 THEN 1.0 ELSE 0 END),
                           AVG(CASE WHEN home_score=1 AND away_score=0 THEN 1.0 ELSE 0 END),
                           AVG(CASE WHEN home_score=0 AND away_score=1 THEN 1.0 ELSE 0 END),
                           AVG(CASE WHEN home_score=1 AND away_score=1 THEN 1.0 ELSE 0 END)
                    FROM historical_matches
                    WHERE home_score IS NOT NULL AND away_score IS NOT NULL''').fetchone()
                _rho_global = _dc_rho_grid_fit(*_g) if _g and _g[0] else -0.05
                for _row in _conn_rho.execute('''
                    SELECT league, COUNT(*) n,
                           AVG(1.0*home_score), AVG(1.0*away_score),
                           AVG(CASE WHEN home_score=0 AND away_score=0 THEN 1.0 ELSE 0 END),
                           AVG(CASE WHEN home_score=1 AND away_score=0 THEN 1.0 ELSE 0 END),
                           AVG(CASE WHEN home_score=0 AND away_score=1 THEN 1.0 ELSE 0 END),
                           AVG(CASE WHEN home_score=1 AND away_score=1 THEN 1.0 ELSE 0 END)
                    FROM historical_matches
                    WHERE home_score IS NOT NULL AND away_score IS NOT NULL
                      AND league IS NOT NULL AND league != ''
                    GROUP BY league HAVING n >= 60'''):
                    _rho_mle = _dc_rho_grid_fit(_row[2], _row[3], _row[4], _row[5], _row[6], _row[7])
                    # 贝叶斯收缩 (C=150): 小样本联赛向全局 ρ 收缩
                    LEAGUE_RHO_PARAM[_row[0]] = round((_row[1] * _rho_mle + 150 * _rho_global) / (_row[1] + 150), 4)
                if LEAGUE_RHO_PARAM:
                    print(f"  [P-B] 联赛DC-ρ标定: {len(LEAGUE_RHO_PARAM)}个联赛 "
                          f"(全局ρ={_rho_global:.3f}, 范围[{min(LEAGUE_RHO_PARAM.values()):.3f},{max(LEAGUE_RHO_PARAM.values()):.3f}])")
            except Exception as _e_rho:
                print(f"  [P-B] 联赛ρ拟合失败, 保持启发式: {_e_rho}")
            finally:
                if _conn_rho is not None:
                    try:
                        _conn_rho.close()
                    except Exception as _e:
                        logging.debug('v215_e2e: silent skip: %r', _e)
        if os.path.exists(_DB_RHO):
            _conn_bp = None
            try:
                from model_upgrades import bp_matrix as _bp_matrix_fn

                _BPW_MG = 8  # 拟合矩阵 0~8 球 (尾部忽略, 各自归一化)

                def _dc_mat_fit(lh, la, rho_l):
                    """纯Poisson + DC-ρ低比分修正 + 归一化 (与P-B拟合同精度的近似)"""
                    def _pois(k, l):
                        return _math_rho.exp(-l) * l ** k / _math_rho.factorial(k)
                    m = {(i, j): _pois(i, lh) * _pois(j, la)
                         for i in range(_BPW_MG + 1) for j in range(_BPW_MG + 1)}
                    m[(0, 0)] *= (1 - lh * la * rho_l)
                    m[(1, 0)] *= (1 + la * rho_l)
                    m[(0, 1)] *= (1 + lh * rho_l)
                    m[(1, 1)] *= (1 - rho_l)
                    s = sum(m.values())
                    return {k: v / s for k, v in m.items()} if s > 0 else m

                def _bpw_grid_fit(lh, la, rho_l, dist):
                    """dist: {(h,a): 频次} → w 网格 MLE; DC用联赛ρ, BP用全局BP_RHO"""
                    dc = _dc_mat_fit(lh, la, rho_l)
                    bp = _bp_matrix_fn(lh, la, rho=BP_RHO, max_goals=_BPW_MG)
                    obs = {(h, a): c for (h, a), c in dist.items() if h <= _BPW_MG and a <= _BPW_MG}
                    if not obs:
                        return 0.5
                    best_w, best_ll = 0.5, -1e30
                    _w = 0.0
                    while _w <= 0.5001:
                        ll = sum(c * _math_rho.log(max((1 - _w) * dc.get((h, a), 0.0)
                                                       + _w * bp.get((h, a), 0.0), 1e-12))
                                 for (h, a), c in obs.items())
                        if ll > best_ll:
                            best_ll, best_w = ll, _w
                        _w += 0.05
                    return best_w

                def _league_dist(rows):
                    return {(r[0], r[1]): r[2] for r in rows}

                _conn_bp = _db_connect(_DB_RHO, read_only=True)
                # 全局: 场均 λ + 完整比分分布
                _g2 = _conn_bp.execute('''
                    SELECT AVG(1.0*home_score), AVG(1.0*away_score)
                    FROM historical_matches
                    WHERE home_score IS NOT NULL AND away_score IS NOT NULL''').fetchone()
                _rows_all = _conn_bp.execute('''
                    SELECT home_score, away_score, COUNT(*)
                    FROM historical_matches
                    WHERE home_score IS NOT NULL AND away_score IS NOT NULL
                    GROUP BY home_score, away_score''').fetchall()
                _w_global = 0.5
                if _g2 and _g2[0]:
                    _w_global = _bpw_grid_fit(_g2[0], _g2[1], -0.05, _league_dist(_rows_all))
                # 联赛级 (样本>=60, 与P-B同门槛)
                for _lg in _conn_bp.execute('''
                    SELECT league FROM historical_matches
                    WHERE home_score IS NOT NULL AND away_score IS NOT NULL
                      AND league IS NOT NULL AND league != ''
                    GROUP BY league HAVING COUNT(*) >= 60'''):
                    _name = _lg[0]
                    _gg = _conn_bp.execute('''
                        SELECT AVG(1.0*home_score), AVG(1.0*away_score), COUNT(*)
                        FROM historical_matches
                        WHERE league = ? AND home_score IS NOT NULL AND away_score IS NOT NULL''',
                                           (_name,)).fetchone()
                    _rows_lg = _conn_bp.execute('''
                        SELECT home_score, away_score, COUNT(*)
                        FROM historical_matches
                        WHERE league = ? AND home_score IS NOT NULL AND away_score IS NOT NULL
                        GROUP BY home_score, away_score''', (_name,)).fetchall()
                    if not _gg or not _gg[0]:
                        continue
                    _rho_l = LEAGUE_RHO_PARAM.get(_name, -0.05)
                    _w_mle = _bpw_grid_fit(_gg[0], _gg[1], _rho_l, _league_dist(_rows_lg))
                    # 贝叶斯收缩 (C=150): 小样本联赛向全局 w 收缩
                    LEAGUE_BP_WEIGHT[_name] = round((_gg[2] * _w_mle + 150 * _w_global) / (_gg[2] + 150), 3)
                if LEAGUE_BP_WEIGHT:
                    print(f"  [P-C] BP混合权重标定: {len(LEAGUE_BP_WEIGHT)}个联赛 "
                          f"(全局w={_w_global:.2f}, 范围[{min(LEAGUE_BP_WEIGHT.values()):.2f},{max(LEAGUE_BP_WEIGHT.values()):.2f}])")
            except Exception as _e_bp:
                print(f"  [P-C] BP混合权重拟合失败, 保持0.5固定: {_e_bp}")
            finally:
                if _conn_bp is not None:
                    try:
                        _conn_bp.close()
                    except Exception as _e:
                        logging.debug('v215_e2e: silent skip: %r', _e)
        _ADV_CALIB = _load_advanced_calibration()
        _ODDS_MOVEMENT_CALIB = _load_odds_movement_calibration()
        _MODEL_CALIB = _load_model_calibration()
        _POOLS_CALIB = _load_pools_calibration()
        _LEAGUE_PATTERNS_CALIB = _load_league_patterns_calibration()
        _ODDS_CHANGE_ANALYSIS_CALIB = _load_odds_change_analysis_calibration()
    _BOOTSTRAPPED = True


_BOOTSTRAP_NAMES = frozenset(('MemoryStore', 'NOWSCORE_AVAILABLE', '_ADV_CALIB', '_BPW_MG', '_CALIBRATION', '_LEAGUE_PATTERNS_CALIB', '_MODEL_CALIB', '_MU', '_ODDS_CHANGE_ANALYSIS_CALIB', '_ODDS_MOVEMENT_CALIB', '_POOLS_CALIB', '_SHRINK_C', '_UPG_OK', '_UPG_PARAMS', '_all_r_estimates', '_bp_matrix_fn', '_bpw_grid_fit', '_c_ht', '_c_r', '_conn_bp', '_conn_ht', '_conn_r', '_conn_rho', '_dc_mat_fit', '_dc_rho_grid_fit', '_g', '_g2', '_gg', '_league_dist', '_math_rho', '_mem', '_name', '_p', '_pois', '_r', '_r_clamped', '_r_est', '_r_global', '_r_shrunk', '_rho_global', '_rho_l', '_rho_mle', '_rows_all', '_rows_lg', '_shrink_weight', '_sys', '_total_n', '_w', '_w_global', '_w_mle', 'base', 'bp', 'dc', 'fetch_nowscore_match_data', 'll', 'm', 'obs', 's', 'taus'))


def __getattr__(name):
    if name in _BOOTSTRAP_NAMES and not _BOOTSTRAPPED:
        bootstrap(verbose=False)
        if name in globals():
            return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == '__main__':
    sys.exit(main())
