#!/usr/bin/env python3
"""
赛果验证脚本 Ultra 7.11 — 自动化验证预测结果
输入: 体彩日期 + 比赛编号 (如 "周二205,周二206,周二207")
      或日期+编号 (如 "2026-07-22 205,206,207")

流程:
  用户输入 → sporttery比分直播API(zqbfzb,优先) → sporttery赛果API(补充赔率)
  → 500.com(fallback,zqbfzb无比分时) → 加载预测文件 → 自动验证 → PDF报告(手机优化) → 回归分析入库

Ultra 19.0 校准分析升级:
  - 每箱 Wilson 95%CI, 标记偏差是否显著
  - 整体检验: 校准斜率/截距 + Spiegelhalter Z + Hosmer-Lemeshow χ²
  - 三类 one-vs-rest 校准 (暴露平局概率系统性偏差)
  - 置信度分档 / 四档层级 / HHAD 分层校准 + 等频分箱对照
  - Platt 重校准 + 分块交叉验证, 明确是否值得上线
  - 预测端 isotonic 置信度校准器样本外校验
  - 可靠性图(SVG) + 累计校准(含历史) + skill_state 输出

Ultra 7.11 升级:
  - zqbfzb API(getMatchDataPageListV1)作为主数据源: 比赛结束后立即更新比分
  - 500.com降级为末位fallback: 仅当zqbfzb无比分时才调用
  - 三级数据源: zqbfzb(比分) → sporttery赛果API(赔率/goalLine) → 500.com(fallback)

Ultra 6.1 升级:
  - 贝叶斯更新模型 (Beta-Binomial共轭, 小样本收缩, 可信区间)
  - 概率校准分析 (ECE/MCE, 预测概率vs实际命中率对比)
  - 混淆矩阵分析 (3x3预测vs实际, 精确率/召回率/F1)
  - CUSUM模型漂移检测 (监控准确率随时间变化)
  - Bootstrap置信区间 (非参数估计, 小样本更稳健)
  - 逻辑回归因子分析 (识别影响预测成功率的关键因素)
  - 历史规律反馈升级为层次贝叶斯 (全局先验+联赛/方向后验)

Ultra 6.0 保留:
  - RPS (Ranked Probability Score) 替代Brier
  - Log Loss 交叉熵指标
  - 统计显著性检验 (二项检验)
  - 历史规律反馈闭环 (验证→预测)
"""
import json, re, time, os, sys, math, uuid
from datetime import datetime, timedelta
from v215_e2e import ENGINE_VERSION

# Phase 2 (架构重构): 取数逻辑迁入 data/ 包，此处委托导入
from data.sporttery import (
    fetch_match_results, fetch_zqbfzb_results, parse_result,
)
from data.fetch500 import fetch_500_results

# Phase 3 (拆分): 统计/校准/核心验证/结算/报告迁入 verification 包, 行为不变
from verification.db_utils import backup_db, latest_verified_history_filter
from verification.stats import *  # noqa: F401,F403
from verification.core import *  # noqa: F401,F403
from verification.report import *  # noqa: F401,F403
from verification.settlement import *  # noqa: F401,F403
from engine.formatting import stars_to_score
from storage import sqlite as sqlite_store
from storage.json_store import atomic_write_json
from storage.migrations import migrate
from verification.migrations import VERIFICATION_MIGRATIONS

# ============================================================
# Phase 0: 用户输入
# ============================================================
# 方式1: 直接指定matchNumStr (如 "周六001-003" 或 "周六001,周六002,周六003")
# 方式2: 日期+编号 (如 "2026-07-22 001,002,003")
# 方式3: 6位日期码+编号 (如 "260731001-003" 或 "260731001,002,003")
# 支持范围展开: "周六001-003" 自动展开为 "周六001,周六002,周六003"
# 统一格式: 预测用 "260801周六001-003", 验证用 "周六001-003"
INPUT = "周二205,周二206,周二207"

def _cli_input(argv):
    return ' '.join(arg for arg in argv if not arg.startswith('--'))


# 命令行参数覆盖 (过滤 --manual-scores 等开关, 避免被当作输入)
INPUT = _cli_input(sys.argv[1:]) or "周二205,周二206,周二207"

# ★★★ Ultra 7.7: 手动比分覆盖 — 当API未返回比分时, 使用已验证的真实比分 ★★★
# 格式: {"周X编号": "主队比分:客队比分"}
# 数据来源: 必须从可靠来源(懂球帝/flashscore/sporttery官方)确认后填入
# 严禁编造! 仅在API确实未返回数据且比赛已结束时使用
#
# 🔒 Ultra-Opt (数据正确性): 默认关闭。手动比分一旦写库会污染 regression.db
# 训练数据且难以追溯, 因此必须显式开启:
#   环境变量: SPORTTERY_USE_MANUAL_SCORES=1
#   命令行:   python v215_verify.py 周六001-003 --manual-scores
# 开启后仍会打印强警告, 且入库 source 标记为"+手动验证"便于事后筛查。
MANUAL_SCORES = {
    "周三005": "0:0",  # 弗鲁米嫩 0-0 巴伊亚 (来源: flashscore/fichajes 2026-07-30, 平局)
    "周三006": "0:4",  # 维多利亚 0-4 帕梅拉斯 (来源: 懂球帝/flashscore 2026-07-30, 半场0-2)
    "周六025": "1:1",  # 博塔弗戈 1-1 弗鲁米嫩塞 (来源: 懂球帝/球迷屋/唯彩 2026-08-09 巴甲第22轮, 平局; 特莱斯破门+伊格纳西奥救主)
    # 注意: 已删除过期的周三001(旧: 弗鲁米嫩1-3瓦斯科达伽马 2026-08-06巴西杯), 避免污染后续周三001场次验证
}

MANUAL_SCORES_ENABLED = (
    any(a in ('--manual-scores', '--use-manual-scores') for a in sys.argv[1:])
    or os.environ.get('SPORTTERY_USE_MANUAL_SCORES', '').strip().lower() in ('1', 'true', 'yes', 'on')
)
_active_manual = MANUAL_SCORES if MANUAL_SCORES_ENABLED else {}
if MANUAL_SCORES:
    if MANUAL_SCORES_ENABLED:
        print(f"  ⚠️⚠️ [手动比分] 已显式开启, 将应用 {len(MANUAL_SCORES)} 条人工比分: "
              f"{sorted(MANUAL_SCORES.keys())}")
        print("  ⚠️⚠️ 这些记录会写入 regression.db 并参与模型训练, 请确认来源可靠")
    else:
        print(f"  [手动比分] 已禁用 (字典有 {len(MANUAL_SCORES)} 条), "
              f"如需启用加 --manual-scores 或 SPORTTERY_USE_MANUAL_SCORES=1")

# Phase 1: Sporttery 赛果API / zqbfzb 比分直播API
# Phase 2 (架构重构): 常量已迁入 data.sporttery，通过顶部 import 引入

# 星级口径声明 (与 data.pred_log.STARS_CALIBER_* 同词表):
#   验证脚本读取的是预测文件字段, 不是 pred_snapshots.stars:
#     HAD.conf  → post_swot (文件已在 Phase 5 SWOT 融合后写回, 原值在 conf_old)
#     HHAD.conf → pre_swot  (SWOT 融合不调整 HHAD)
#   报表/校准分档使用这些 conf 时必须按此口径解读, 不得与库内 pre_swot 星级混算。

# Ultra-Opt: 通用路径 — 优先 SPORTTERY_WORKSPACE 环境变量, 缺省脚本所在目录
_WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__))
PREDICTIONS_DIR = os.path.join(_WORKSPACE, 'predictions')
# Ultra 12.2: 修复云端路径硬编码 — 云端(GitHub Actions 设 SPORTTERY_WORKSPACE=/workspace)
# 与本地(脚本目录)自适应, 此前固定 '/workspace' 导致本地验证 PDF 生成失败 [Errno 2]
REPORT_DIR = os.environ.get('SPORTTERY_WORKSPACE') or _WORKSPACE
DB_PATH = os.path.join(PREDICTIONS_DIR, 'regression.db')

def _read_pred_keys(filepath, prefix):
    """读取预测文件中以 prefix(如'周五') 开头的 match_key 列表(排序去重)"""
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return []
    keys = set()
    for container in (data.get('results'), data.get('meta')):
        if isinstance(container, dict):
            for k in container.keys():
                if isinstance(k, str) and k.startswith(prefix):
                    keys.add(k)
    return sorted(keys)


def _discover_keys_from_pred_files(prefix, target_date=None):
    """从所有预测文件中收集以 prefix 开头的 match_key (跨文件去重排序)

    target_date: 若提供, 优先匹配文件名日期一致的预测文件 (pred_{yyyymmdd}_{星期}.json),
                 避免跨周收集历史场次 (如验证 260815 时误收 260808 周六的场次)。
    """
    if not os.path.exists(PREDICTIONS_DIR):
        return []
    pred_files = sorted([f for f in os.listdir(PREDICTIONS_DIR)
                         if f.startswith('pred_') and f.endswith('.json')],
                        reverse=True)
    keys = set()
    # 优先: 文件名日期与目标日期一致 (pred_{yyyymmdd}_{星期}.json)
    if target_date:
        try:
            dt = datetime.strptime(target_date, '%Y-%m-%d')
            weekday_cn = ['一', '二', '三', '四', '五', '六', '日']
            code = dt.strftime('%Y%m%d')
            wd = weekday_cn[dt.weekday()]
            for pf in pred_files:
                if pf.startswith(f'pred_{code}') and f'周{wd}' in pf:
                    keys.update(_read_pred_keys(os.path.join(PREDICTIONS_DIR, pf), prefix))
                    break
        except Exception:
            pass
    # 回退: 扫描所有文件
    if not keys:
        for pf in pred_files:
            keys.update(_read_pred_keys(os.path.join(PREDICTIONS_DIR, pf), prefix))
    return sorted(keys)


def find_match_keys_by_date(target_date, target_nums):
    """从预测文件中按开盘日(businessDate)星期查找match_key (跨天修复)

    关键: matchNumStr(如'周五001')的星期 = 体彩开盘日(businessDate)的星期,
    与比赛实际日期(matchDate)无关。比赛常在次日凌晨开赛(matchDate可+1天),
    因此不能按 meta.match_date 匹配(会漏掉凌晨场次、或错配到相邻周几),
    改为按 matchNumStr 的星期前缀精确匹配。

    Args:
        target_date: 体彩开盘日 '2026-08-14'
        target_nums: 场次编号 ['001','002',...]
    Returns:
        [match_key,...] 按 target_nums 顺序, 或 None
    """
    if not os.path.exists(PREDICTIONS_DIR):
        return None
    try:
        dt = datetime.strptime(target_date, '%Y-%m-%d')
        weekday_cn = ['一', '二', '三', '四', '五', '六', '日']
        prefix = f"周{weekday_cn[dt.weekday()]}"
    except Exception:
        return None

    code = dt.strftime('%Y%m%d')
    pred_files = sorted([f for f in os.listdir(PREDICTIONS_DIR)
                         if f.startswith('pred_') and f.endswith('.json')],
                        reverse=True)

    best = []
    # 优先: 文件名日期与开盘日一致 (pred_{yyyymmdd}_{星期}.json)
    for pf in pred_files:
        if pf.startswith(f'pred_{code}') and f'周{weekday_cn[dt.weekday()]}' in pf:
            best = _read_pred_keys(os.path.join(PREDICTIONS_DIR, pf), prefix)
            if best:
                break
    # 次选: 任意预测文件中含该星期前缀的key (按文件名倒序)
    if not best:
        for pf in pred_files:
            best = _read_pred_keys(os.path.join(PREDICTIONS_DIR, pf), prefix)
            if best:
                break
    if not best:
        return None

    by_num = {re.search(r'(\d{3})$', k).group(1): k for k in best
              if re.search(r'(\d{3})$', k)}
    result = [by_num[n] for n in target_nums if n in by_num]
    return result or None


def expand_range(input_str):
    """展开编号范围表示法 (001-003 → 001,002,003)
    支持格式: 周X001-003, 260731001-003, 001-003
    """
    # 周X001-003 → 周四001,周四002,周四003
    m = re.match(r'(周[一二三四五六日])(\d{3})-(\d{3})', input_str)
    if m:
        prefix = m.group(1)
        start, end = int(m.group(2)), int(m.group(3))
        return ','.join(f"{prefix}{i:03d}" for i in range(start, end + 1))
    # 6位日期码+范围 260731001-003
    m = re.match(r'(\d{6})(\d{3})-(\d{3})', input_str)
    if m:
        dc = m.group(1)
        start, end = int(m.group(2)), int(m.group(3))
        return ','.join(f"{dc}{i:03d}" for i in range(start, end + 1))
    # 裸范围 001-003 (配合日期/周X前缀使用, 如 "2026-08-15 001-016")
    m = re.match(r'^(\d{3})-(\d{3})$', input_str)
    if m:
        start, end = int(m.group(1)), int(m.group(2))
        return ','.join(f"{i:03d}" for i in range(start, end + 1))
    return input_str


def parse_input(input_str):
    """解析用户输入, 返回 (match_keys, date_range)
    支持格式:
      '周二205,周二206,周二207'      → match_keys(周X编号), date_range
      '2026-07-22 205,206,207'      → match_keys(自动构造周X), date_range
      '260731001-003'               → 从预测文件反查match_key, date_range
      '260731001,260731002,260731003' → 同上
      '260731 001,002,003'          → 同上

    关键: matchNumStr(如"周三201")基于体彩开盘日期(businessDate)的星期,
    不是比赛实际日期(matchDate)。因此260731(周五)的match_key实际可能是周四001。
    本函数优先从预测文件按比赛日期反查, 确保key正确。
    """
    input_str = input_str.strip()
    # ★ 触发词识别: 剥离 "验证"/"赛果" 前缀 (如 "验证 260814" → "260814", "验证260814" → "260814")
    _trig = re.match(r'^\s*(?:验证|赛果)\s*[:：]?\s*(.*)$', input_str)
    if _trig:
        print("  [触发词] 检测到关键词'验证' → 进入赛果验证流程")
        input_str = _trig.group(1).strip()
    weekdays_map = {'一': 0, '二': 1, '三': 2, '四': 3, '五': 4, '六': 5, '日': 6}
    weekday_cn = ['一', '二', '三', '四', '五', '六', '日']

    # 先展开范围表示法
    input_str = expand_range(input_str)

    # 格式4: 纯日期(无编号) — 验证该开盘日全部场次 (如 '260814'/'20260814'/'2026-08-14')
    bare = re.match(r'^(\d{6})$', input_str) or re.match(r'^(\d{8})$', input_str) \
        or re.match(r'^(\d{4}-\d{2}-\d{2})$', input_str)
    if bare:
        g = bare.group(1)
        try:
            if len(g) == 6:
                dt = datetime.strptime(g, '%y%m%d')
            elif len(g) == 8:
                dt = datetime.strptime(g, '%Y%m%d')
            else:
                dt = datetime.strptime(g, '%Y-%m-%d')
        except Exception:
            dt = None
        if dt:
            full_date = dt.strftime('%Y-%m-%d')
            prefix = f"周{weekday_cn[dt.weekday()]}"
            date_range = ((dt - timedelta(days=3)).strftime('%Y-%m-%d'),
                          (dt + timedelta(days=3)).strftime('%Y-%m-%d'))
            # 1) 从预测文件反查该开盘日全部场次 (优先按文件名日期+星期匹配, 避免跨周误收)
            keys = _discover_keys_from_pred_files(prefix, target_date=full_date)
            # 2) 兜底: 从赛果API反查(比赛实际日期可能+1天, 范围放宽到±3天)
            if not keys:
                try:
                    all_res = fetch_match_results(date_range)
                    keys = sorted(k for k in all_res.keys() if k.startswith(prefix))
                except Exception:
                    keys = []
            if keys:
                print(f"  [日期反查] 开盘日 {full_date}({prefix}) 解析到 {len(keys)} 场")
                return keys, date_range
            print(f"  [日期反查] 开盘日 {full_date}({prefix}) 未找到任何场次")
            return [], date_range

    # 格式2: 日期+编号 (日期=体彩开盘日)
    date_match = re.match(r'(\d{4}-\d{2}-\d{2})\s+(.+)', input_str)
    if date_match:
        business_date_str = date_match.group(1)
        # 先展开编号范围 (如 "001-016" → "001,002,...,016"), 再提取三位编号
        num_part = expand_range(date_match.group(2).strip())
        nums = re.findall(r'\d{3}', num_part)
        bd = datetime.strptime(business_date_str, '%Y-%m-%d')
        wd_cn = weekday_cn[bd.weekday()]
        match_keys = [f"周{wd_cn}{num}" for num in nums]
        date_range = ((bd - timedelta(days=3)).strftime('%Y-%m-%d'),
                      (bd + timedelta(days=3)).strftime('%Y-%m-%d'))
        return match_keys, date_range

    # 格式3: 6位日期码+编号 (如 '260731001-003' 经expand_range展开后)
    # 支持: '260731001,002,003' 或 '260731001,260731002,260731003'
    yymmdd_match = re.match(r'(\d{6})(\d{3}(?:[,，]\s*\d{3})*)$', input_str)
    # 也支持 '260731 001,002,003' (空格分隔)
    if not yymmdd_match:
        yymmdd_match = re.match(r'(\d{6})\s+(\d{3}(?:[,，]\s*\d{3})*)$', input_str)
    # 支持 '260731001,260731002,260731003' (重复日期码)
    if not yymmdd_match:
        parts = [p.strip() for p in re.split(r'[,，]', input_str) if p.strip()]
        if len(parts) >= 2 and all(re.match(r'^\d{6}\d{3}$', p) for p in parts):
            yymmdd_match = [True]
            date_code = parts[0][:6]
            nums = [p[6:9] for p in parts]
    else:
        date_code = yymmdd_match.group(1)
        nums = re.findall(r'\d{3}', yymmdd_match.group(2))

    if yymmdd_match:
        # 转成完整日期
        y, m, d = int(date_code[:2]), int(date_code[2:4]), int(date_code[4:6])
        full_date = f"20{y:02d}-{m:02d}-{d:02d}"

        # 从预测文件反查match_key (优先, 不受星期前缀偏移影响)
        pred_keys = find_match_keys_by_date(full_date, nums)
        if pred_keys:
            print(f"  [日期反查] 从预测文件匹配到 {pred_keys}")
            try:
                bd = datetime.strptime(full_date, '%Y-%m-%d')
                date_range = ((bd - timedelta(days=3)).strftime('%Y-%m-%d'),
                              (bd + timedelta(days=3)).strftime('%Y-%m-%d'))
            except:
                date_range = None
            return pred_keys, date_range

        # 降级: 按实际日期推算星期
        try:
            dt = datetime.strptime(full_date, '%Y-%m-%d')
            wd_cn = weekday_cn[dt.weekday()]
            keys = [f"周{wd_cn}{n}" for n in nums]
            print(f"  [日期推算] 无预测文件, 按星期{wd_cn}构造: {keys}")
            date_range = ((dt - timedelta(days=3)).strftime('%Y-%m-%d'),
                          (dt + timedelta(days=3)).strftime('%Y-%m-%d'))
            return keys, date_range
        except:
            return [f"{date_code}{n}" for n in nums], None

    # 格式1: 周X编号 (直接指定matchNumStr)
    keys = [k.strip() for k in re.split(r'[,，]', input_str) if k.strip()]
    today = datetime.now()
    for k in keys:
        m = re.match(r'周([一二三四五六日])(\d{3})', k)
        if m:
            wd = weekdays_map[m.group(1)]
            diff = (today.weekday() - wd) % 7
            business_date = today - timedelta(days=diff)
            date_range = ((business_date - timedelta(days=3)).strftime('%Y-%m-%d'),
                          (business_date + timedelta(days=3)).strftime('%Y-%m-%d'))
            return keys, date_range

    return keys, None


# Phase 2 (架构重构): 以下取数函数已迁入 data/ 包，通过顶部 import 引入
#   fetch_match_results, fetch_zqbfzb_results, _fetch_live_score, parse_result -> data.sporttery
#   fetch_500_results -> data.fetch500


def _pred_teams_match(results_data, key, pred_meta):
    """Ultra 13.5: 跨周场次污染防护 — 校验预测与赛果为同一场比赛

    背景: load_predictions 按 match_key(周五003) 跨文件合并, 不同周的同编号
    场次会错位配对 (260814 验证曾用 0807 周五文件的塞伊奈vs赫尔火花 配对
    本周的基尔vs圣保利, had_hit 全错)。用队名相似度拦截:
    同场比赛的不同译名 (埃夫斯堡/埃尔夫斯堡 ≈0.89) 远高于跨场次 (<0.25)。
    """
    try:
        from difflib import SequenceMatcher
        rd = (results_data or {}).get(key) or {}
        # 修复: 赛果字典字段为 homeTeam/awayTeam (zqbfzb/500.com/体彩API), 预测meta为 home/away
        rh = str(rd.get('homeTeam', '') or rd.get('home', '') or '')
        ra = str(rd.get('awayTeam', '') or rd.get('away', '') or '')
        ph = str((pred_meta or {}).get('home', '') or (pred_meta or {}).get('homeTeam', '') or '')
        pa = str((pred_meta or {}).get('away', '') or (pred_meta or {}).get('awayTeam', '') or '')
        if not (rh and ra and ph and pa):
            return True   # 任一侧队名缺失时不拦截 (保持旧行为)
        sim = min(SequenceMatcher(None, rh, ph).ratio(),
                  SequenceMatcher(None, ra, pa).ratio())
        if sim < 0.4:
            print(f"  [跨周防护] {key} 队名不匹配, 跳过 {ph}vs{pa} (赛果: {rh}vs{ra}, sim={sim:.2f})")
            return False
        return True
    except Exception:
        return True


def load_predictions(match_keys, results_data):
    """加载预测文件, 匹配场次
    返回 {match_key: prediction_data}

    Ultra 11.20: 版本完整性锚定 — 若主文件(最新写入)覆盖的场次不足目标场次集
    (说明是部分场次重跑覆盖), 则回退到 version_archive 的"最后一个完整版",
    避免用被部分覆盖的文件做回归, 保证"验证只对最后完整版进行"。
    """
    if not os.path.exists(PREDICTIONS_DIR):
        return {}

    # 收集所有预测文件
    pred_files = sorted([f for f in os.listdir(PREDICTIONS_DIR) if f.startswith('pred_') and f.endswith('.json')],
                        reverse=True)

    predictions = {}
    # 记录每个match_key对应的 (update_count, file) 用于选取最后一次更新
    key_updates = {}

    # ===== Ultra 11.20: 先尝试"最后一个完整版"锚定 =====
    # 目标场次集合 (match_keys 可能是 周日001; 用后3位+前缀宽松匹配)
    _target_last3 = set(k[-3:] for k in match_keys)
    _query_base = None
    _complete_loaded = False

    # 从主文件集合中, 找出最匹配本次验证目标日期的基名
    for pf in pred_files:
        if not pf.startswith('pred_'):
            continue
        # base = pred_20260809_周日 (去掉.json)
        _base = pf.replace('.json', '')
        # 用 results 场次前缀(周X)与目标match_key前缀对齐
        try:
            with open(os.path.join(PREDICTIONS_DIR, pf), 'r', encoding='utf-8') as f:
                _probe = json.load(f)
            _probe_keys = [k for k in (_probe.get('results', {}) or {}).keys() if k.startswith('周')]
        except Exception:
            continue
        if not _probe_keys:
            continue
        # 目标前缀: 取 match_keys 第一个的星期前缀(如前2字符)
        _target_prefix = match_keys[0][:2] if match_keys and len(match_keys[0]) >= 3 else ''
        if _target_prefix:
            _probe_keys = [k for k in _probe_keys if k.startswith(_target_prefix)]
        if not _probe_keys:
            continue
        # 检查该文件是否覆盖目标场次(编号后3位)
        _covered = [k for k in _probe_keys if k[-3:] in _target_last3]
        if not _covered:
            continue
        _query_base = _base
        break

    # 若找到匹配基名, 到归档中取"最后一个完整版"
    if _query_base:
        # ★ Ultra 13.6: 主文件完整覆盖时优先用主文件(最新版), 仅部分覆盖才回退归档
        # (此前无条件用归档旧版, 导致验证基于 v1 首次预测而非最新 update 版)
        _main_file = os.path.join(PREDICTIONS_DIR, _query_base + '.json')
        _main_covered = 0
        try:
            with open(_main_file, 'r', encoding='utf-8') as f:
                _main_data = json.load(f)
            _main_results = _main_data.get('results', {}) or {}
            _main_covered = sum(1 for k in match_keys
                                if k in _main_results or k[-3:] in [kk[-3:] for kk in _main_results])
        except Exception:
            pass
        if _main_covered >= len(match_keys):
            print(f"  [版本锚定] 主文件完整覆盖 {_main_covered}/{len(match_keys)} 场, 用主文件(最新版): {os.path.basename(_main_file)}")
        else:
            try:
                from version_archive import find_last_complete
                _v, _vfile = find_last_complete(PREDICTIONS_DIR, _query_base, expected_keys=sorted(_target_last3))
                if _v and _v.get('snapshot'):
                    _snap = _v['snapshot']
                    _snap_results = _snap.get('results', {}) or {}
                    _snap_meta = _snap.get('meta', {}) or {}
                    _covered_all = [k for k in match_keys if k in _snap_results or k[-3:] in [kk[-3:] for kk in _snap_results]]
                    if len(_covered_all) >= len(match_keys):
                        for key in match_keys:
                            _sk = next((k for k in _snap_results if k == key or k[-3:] == key[-3:]), None)
                            if _sk:
                                # Ultra 13.5: 跨周污染防护 (归档快照同样可能来自其他周)
                                if not _pred_teams_match(results_data, key, _snap_meta.get(_sk, {})):
                                    continue
                                predictions[key] = {
                                    'prediction': _snap_results[_sk],
                                    'meta': _snap_meta.get(_sk, {}),
                                    'file': os.path.basename(_vfile),
                                    'update_count': _v.get('update_count', 0),
                                    'version_seq': _v.get('seq'),
                                    'is_version_snapshot': True,
                                }
                                key_updates[key] = (_v.get('update_count', 0), os.path.basename(_vfile))
                        _complete_loaded = True
                        print(f"  [版本锚定] 用最后完整版 v{_v.get('seq')}({len(_snap_results)}场) 作为验证基准: {os.path.basename(_vfile)}")
            except Exception as _ve:
                print(f"  [版本锚定] ⚠️ 归档读取失败, 回退主文件: {_ve}")

    # 若完整版已锚定全部目标场次, 直接返回 (不再被部分覆盖的最新文件污染)
    if _complete_loaded and len(predictions) >= len(match_keys):
        return predictions

    # ===== 原有逻辑: 主文件(目标日期一致)优先, 其余按 update_count 取最大 =====
    # ★ Ultra 13.6: 跨文件 update_count 无比较意义(各文件独立计数), 历史文件(如
    # pred_20260808_周六 uc=3)会覆盖主文件(uc=1), 导致验证用错周预测。改为:
    #   主文件(_query_base 匹配)的场次一旦加载, 其他文件不得覆盖;
    #   非主文件之间仍按 update_count 取最大(作为主文件缺失场次的回退)。
    for pf in pred_files:
        filepath = os.path.join(PREDICTIONS_DIR, pf)
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except:
            continue

        meta = data.get('meta', {})
        results = data.get('results', {})
        # 该文件的更新次数 (predict=0, 每次update+1)
        uc = data.get('update_count', 0 if data.get('mode') == 'predict' else 1)
        # 是否为主文件(文件名基名与目标日期一致)
        is_main = bool(_query_base) and pf.replace('.json', '') == _query_base

        for key in match_keys:
            if key not in results:
                continue
            # Ultra 13.5: 跨周污染防护 — 队名不匹配的场次禁止配对
            if not _pred_teams_match(results_data, key, meta.get(key, {})):
                continue
            # 主文件优先: 主文件场次一旦加载, 其他文件不覆盖
            if key in predictions and not is_main:
                continue
            # 非主文件之间按 update_count 取最大
            if key not in key_updates or is_main or uc > key_updates[key][0]:
                key_updates[key] = (uc, pf)
                predictions[key] = {
                    'prediction': results[key],
                    'meta': meta.get(key, {}),
                    'file': pf,
                    'update_count': uc,
                }

    return predictions








def write_skill_state(payload):
    """写出预测端可读的技能状态快照 (运行时产物, 不入库、不提交)"""
    try:
        path = os.path.join(PREDICTIONS_DIR, 'skill_state.json')
        os.makedirs(PREDICTIONS_DIR, exist_ok=True)
        atomic_write_json(path, payload, ensure_ascii=False, indent=2)
        return path
    except Exception as e:
        print(f"  [skill_state] 写入失败: {e}")
        return None






# ============================================================
# Phase 6: 回归分析数据库
# ============================================================
def safe_alter(conn, table, column, definition):
    """安全添加列(如果已存在则跳过)"""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    except:
        pass  # 列已存在






def _init_verification_schema(conn):
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS verify_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        verify_date TEXT,
        match_key TEXT,
        match_date TEXT,
        home TEXT, away TEXT, league TEXT,
        home_score INTEGER, away_score INTEGER,
        half_home INTEGER, half_away INTEGER,
        had_result TEXT, hhad_result TEXT,
        goal_line REAL, total_goals INTEGER,
        pred_had_dir TEXT, pred_had_odds REAL,
        pred_hhad_dir TEXT, pred_hhad_odds REAL,
        pred_top3 TEXT, pred_score_main TEXT,
        had_hit INTEGER, hhad_hit INTEGER, score_hit INTEGER,
        pred_file TEXT, data_source TEXT,
        created_at TEXT,
        UNIQUE(verify_date, match_key)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS verify_stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        verify_date TEXT UNIQUE,
        total INTEGER, has_pred INTEGER,
        had_hits INTEGER, hhad_hits INTEGER, score_hits INTEGER,
        had_rate REAL, hhad_rate REAL, score_rate REAL,
        avg_goals REAL, over25 INTEGER, under25 INTEGER,
        lessons TEXT,
        created_at TEXT
    )''')
    # Pro 3.0: 兼容已有数据库, 安全添加新列
    safe_alter(conn, 'verify_history', 'roi_return', 'REAL')
    safe_alter(conn, 'verify_history', 'brier_score', 'REAL')
    safe_alter(conn, 'verify_stats', 'avg_roi', 'REAL')
    safe_alter(conn, 'verify_stats', 'brier_score', 'REAL')
    # Pro 3.2: 半全场验证列
    safe_alter(conn, 'verify_history', 'hf_hit', 'INTEGER')
    safe_alter(conn, 'verify_history', 'pred_hf_combo', 'TEXT')
    safe_alter(conn, 'verify_history', 'actual_hf', 'TEXT')
    safe_alter(conn, 'verify_stats', 'hf_hits', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'hf_rate', 'REAL')
    # Pro 3.2: 总进球数验证列
    safe_alter(conn, 'verify_history', 'tg_hit', 'INTEGER')
    safe_alter(conn, 'verify_history', 'pred_tg_main', 'TEXT')
    safe_alter(conn, 'verify_history', 'actual_tg', 'TEXT')
    safe_alter(conn, 'verify_stats', 'tg_hits', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'tg_rate', 'REAL')
    # Ultra 6.0: 扩展验证数据列
    safe_alter(conn, 'verify_history', 'pred_had_probs', 'TEXT')  # "55%/28%/17%"
    safe_alter(conn, 'verify_history', 'pred_difficulty', 'REAL')
    safe_alter(conn, 'verify_history', 'pred_model_agreement', 'REAL')
    safe_alter(conn, 'verify_history', 'rps_score', 'REAL')
    safe_alter(conn, 'verify_history', 'log_loss', 'REAL')
    # Ultra 11.0: HHAD (让球胜平负) 评分补齐
    safe_alter(conn, 'verify_history', 'hhad_rps_score', 'REAL')
    safe_alter(conn, 'verify_history', 'hhad_log_loss', 'REAL')
    safe_alter(conn, 'verify_history', 'pb_hit', 'INTEGER')
    safe_alter(conn, 'verify_history', 'pb_option', 'TEXT')
    safe_alter(conn, 'verify_history', 'pb_odds', 'REAL')
    safe_alter(conn, 'verify_stats', 'avg_rps', 'REAL')
    safe_alter(conn, 'verify_stats', 'avg_log_loss', 'REAL')
    # Ultra 11.0: HHAD (让球胜平负) 汇总评分
    safe_alter(conn, 'verify_stats', 'avg_hhad_rps', 'REAL')
    safe_alter(conn, 'verify_stats', 'avg_hhad_log_loss', 'REAL')
    safe_alter(conn, 'verify_stats', 'pb_hits', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'pb_rate', 'REAL')
    # Ultra 6.1: 修复缺失列 + 新增校准/混淆矩阵列
    safe_alter(conn, 'verify_history', 'pred_had_conf', 'TEXT')
    safe_alter(conn, 'verify_history', 'pred_hhad_conf', 'TEXT')
    safe_alter(conn, 'verify_history', 'pred_had_p', 'TEXT')
    safe_alter(conn, 'verify_history', 'pred_hhad_p', 'TEXT')
    safe_alter(conn, 'verify_history', 'actual_had', 'TEXT')
    safe_alter(conn, 'verify_history', 'actual_hhad', 'TEXT')
    safe_alter(conn, 'verify_history', 'difficulty', 'REAL')
    safe_alter(conn, 'verify_history', 'model_agreement', 'REAL')
    safe_alter(conn, 'verify_stats', 'avg_ece', 'REAL')
    safe_alter(conn, 'verify_stats', 'calibration_reliable', 'INTEGER')
    # Ultra 12.0: 混淆矩阵落库 (跨批次追踪混淆结构漂移)
    safe_alter(conn, 'verify_stats', 'macro_f1', 'REAL')
    safe_alter(conn, 'verify_stats', 'weighted_f1', 'REAL')
    safe_alter(conn, 'verify_stats', 'confusion_json', 'TEXT')
    safe_alter(conn, 'verify_stats', 'zero_pred_class', 'TEXT')
    # Ultra 14.0: 统计显著性落库 (跨批次追踪显著性变化)
    safe_alter(conn, 'verify_stats', 'sig_p_value', 'REAL')
    safe_alter(conn, 'verify_stats', 'sig_exact_p', 'REAL')
    safe_alter(conn, 'verify_stats', 'sig_wilson_lo', 'REAL')
    safe_alter(conn, 'verify_stats', 'sig_wilson_hi', 'REAL')
    safe_alter(conn, 'verify_stats', 'sig_cohens_h', 'REAL')
    safe_alter(conn, 'verify_stats', 'sig_power_mde_pp', 'REAL')
    safe_alter(conn, 'verify_stats', 'sig_market_p', 'REAL')
    safe_alter(conn, 'verify_stats', 'sig_mcnemar_p', 'REAL')
    safe_alter(conn, 'verify_stats', 'sig_hhad_p_value', 'REAL')
    safe_alter(conn, 'verify_stats', 'sig_hhad_hit_rate', 'REAL')
    safe_alter(conn, 'verify_stats', 'sig_json', 'TEXT')
    # Ultra 15.0: Bootstrap CI 落库 (跨批次追踪估计精度)
    safe_alter(conn, 'verify_stats', 'boot_hit_lo', 'REAL')
    safe_alter(conn, 'verify_stats', 'boot_hit_hi', 'REAL')
    safe_alter(conn, 'verify_stats', 'boot_pct_lo', 'REAL')
    safe_alter(conn, 'verify_stats', 'boot_pct_hi', 'REAL')
    safe_alter(conn, 'verify_stats', 'boot_rps_lo', 'REAL')
    safe_alter(conn, 'verify_stats', 'boot_rps_hi', 'REAL')
    safe_alter(conn, 'verify_stats', 'boot_ll_lo', 'REAL')
    safe_alter(conn, 'verify_stats', 'boot_ll_hi', 'REAL')
    safe_alter(conn, 'verify_stats', 'boot_hhad_lo', 'REAL')
    safe_alter(conn, 'verify_stats', 'boot_hhad_hi', 'REAL')
    safe_alter(conn, 'verify_stats', 'boot_json', 'TEXT')
    # Ultra 16.0: Brier 多分类口径 + BSS + Murphy 分解落库
    safe_alter(conn, 'verify_stats', 'brier_multi', 'REAL')
    safe_alter(conn, 'verify_stats', 'brier_binary', 'REAL')
    safe_alter(conn, 'verify_stats', 'brier_bss', 'REAL')
    safe_alter(conn, 'verify_stats', 'brier_rel', 'REAL')
    safe_alter(conn, 'verify_stats', 'brier_res', 'REAL')
    safe_alter(conn, 'verify_stats', 'brier_unc', 'REAL')
    safe_alter(conn, 'verify_stats', 'brier_hhad', 'REAL')
    safe_alter(conn, 'verify_stats', 'brier_hhad_bss', 'REAL')
    safe_alter(conn, 'verify_stats', 'brier_json', 'TEXT')
    # Ultra 17.0: 四指标技能分 + 趋势落库
    safe_alter(conn, 'verify_stats', 'ms_had_delta_majority', 'REAL')
    safe_alter(conn, 'verify_stats', 'ms_had_delta_market', 'REAL')
    safe_alter(conn, 'verify_stats', 'ms_hhad_coverage', 'REAL')
    safe_alter(conn, 'verify_stats', 'ms_hhad_delta_majority', 'REAL')
    safe_alter(conn, 'verify_stats', 'ms_rpss_clim', 'REAL')
    safe_alter(conn, 'verify_stats', 'ms_rpss_uniform', 'REAL')
    safe_alter(conn, 'verify_stats', 'ms_macro_f1_baseline', 'REAL')
    safe_alter(conn, 'verify_stats', 'ms_macro_f1_ceiling', 'REAL')
    safe_alter(conn, 'verify_stats', 'ms_json', 'TEXT')
    # Ultra 18.0: 市场配对RPS / 本批ROI / 主推方向 / 因子显著性
    safe_alter(conn, 'verify_stats', 'ms_market_rps', 'REAL')
    safe_alter(conn, 'verify_stats', 'ms_market_rpss', 'REAL')
    safe_alter(conn, 'verify_stats', 'ms_market_n', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'roi_cum_net', 'REAL')
    safe_alter(conn, 'verify_stats', 'roi_cum_roi', 'REAL')
    safe_alter(conn, 'verify_stats', 'roi_max_dd', 'REAL')
    safe_alter(conn, 'verify_stats', 'roi_ci_low', 'REAL')
    safe_alter(conn, 'verify_stats', 'roi_ci_high', 'REAL')
    safe_alter(conn, 'verify_stats', 'roi_json', 'TEXT')
    safe_alter(conn, 'verify_stats', 'pd_primary_rate', 'REAL')
    safe_alter(conn, 'verify_stats', 'pd_guide_rate', 'REAL')
    safe_alter(conn, 'verify_stats', 'pd_json', 'TEXT')
    safe_alter(conn, 'verify_stats', 'fc_json', 'TEXT')
    # Ultra 19.0: 校准分析显著性 / 分层 / 重校准落库
    safe_alter(conn, 'verify_stats', 'cal_json', 'TEXT')
    safe_alter(conn, 'verify_stats', 'cal_slope', 'REAL')
    safe_alter(conn, 'verify_stats', 'cal_z', 'REAL')
    safe_alter(conn, 'verify_stats', 'cal_hl_p', 'REAL')
    safe_alter(conn, 'verify_stats', 'cal_tier_ece', 'REAL')
    safe_alter(conn, 'verify_stats', 'cal_high_gap', 'REAL')
    safe_alter(conn, 'verify_stats', 'cal_draw_gap', 'REAL')
    safe_alter(conn, 'verify_stats', 'cal_ece_adaptive', 'REAL')
    # Ultra 20.0: xG/λ 质量落库
    safe_alter(conn, 'verify_stats', 'xg_n', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'xg_nll', 'REAL')
    safe_alter(conn, 'verify_stats', 'xg_mae', 'REAL')
    safe_alter(conn, 'verify_stats', 'xg_bias', 'REAL')
    safe_alter(conn, 'verify_stats', 'xg_rps', 'REAL')
    safe_alter(conn, 'verify_stats', 'xg_real_n', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'xg_json', 'TEXT')
    # Ultra 12.x: 投注指南验证列
    safe_alter(conn, 'verify_history', 'guide_level', 'TEXT')
    safe_alter(conn, 'verify_history', 'guide_market', 'TEXT')
    safe_alter(conn, 'verify_history', 'guide_bet', 'TEXT')
    safe_alter(conn, 'verify_history', 'guide_hit', 'INTEGER')
    safe_alter(conn, 'verify_history', 'primary_market', 'TEXT')
    safe_alter(conn, 'verify_history', 'primary_bet', 'TEXT')
    safe_alter(conn, 'verify_history', 'primary_hit', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'guide_bets', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'guide_hits', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'guide_rate', 'REAL')
    safe_alter(conn, 'verify_stats', 'primary_bets', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'primary_hits', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'primary_rate', 'REAL')
    # 分母统一: 各玩法有效预测数 (未开盘/无方向不计入)
    safe_alter(conn, 'verify_stats', 'pred_den', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'had_denom', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'hhad_denom', 'INTEGER')
    safe_alter(conn, 'verify_stats', 'unopened', 'INTEGER')
    # 一次性回填旧批次分母 (只补空值): 由该 run 的 hits/rate 反推,
    # 保持与 had_rate/hhad_rate 同一 run 口径; 反推失败回退 has_pred。
    try:
        conn.execute('''UPDATE verify_stats SET
            pred_den = COALESCE(has_pred, total),
            had_denom = CASE WHEN had_rate > 0 AND had_hits IS NOT NULL
                             THEN CAST(ROUND(had_hits * 100.0 / had_rate) AS INTEGER)
                             ELSE COALESCE(has_pred, total) END,
            hhad_denom = CASE WHEN hhad_rate > 0 AND hhad_hits IS NOT NULL
                              THEN CAST(ROUND(hhad_hits * 100.0 / hhad_rate) AS INTEGER)
                              ELSE COALESCE(has_pred, total) END
            WHERE had_denom IS NULL''')
        conn.execute('''UPDATE verify_stats SET
            unopened = MAX(COALESCE(pred_den, total) - COALESCE(had_denom, 0), 0)
            WHERE unopened IS NULL''')
    except Exception:
        pass

    # ===== 记录层 (run 可追溯) =====
    # 设计: verify_history/verify_stats 继续保存「最新 run」, 现有读取代码零改动;
    #       旧 run 追加进 *_archive (只增不覆盖), 按 run_id/verified_at 可追溯。
    safe_alter(conn, 'verify_history', 'run_id', 'TEXT')
    safe_alter(conn, 'verify_history', 'engine_version', 'TEXT')
    safe_alter(conn, 'verify_history', 'verified_at', 'TEXT')
    safe_alter(conn, 'verify_stats', 'run_id', 'TEXT')
    safe_alter(conn, 'verify_stats', 'engine_version', 'TEXT')
    safe_alter(conn, 'verify_stats', 'verified_at', 'TEXT')
    # ===== 归因字段拆分 (方案B) =====
    # data_origin  = 赛果来源 (承接原 data_source 的内容, 原列保留以向后兼容)
    # pred_degraded= 预测降级来源 (真正对应 degraded 语义; 旧行留 NULL, 不填默认值)
    safe_alter(conn, 'verify_history', 'data_origin', 'TEXT')
    safe_alter(conn, 'verify_history', 'pred_degraded', 'TEXT')
    # 归档表: 结构与主表完全一致(含上面新增列), 仅 INSERT
    conn.execute('''CREATE TABLE IF NOT EXISTS verify_history_archive AS
                    SELECT * FROM verify_history WHERE 0''')
    conn.execute('''CREATE TABLE IF NOT EXISTS verify_stats_archive AS
                    SELECT * FROM verify_stats WHERE 0''')
    # 已存在的归档表需同步所有缺失列(含后续指标新增列), 否则归档时会因列数不一致失败
    for main_table, archive_table in (('verify_history', 'verify_history_archive'),
                                      ('verify_stats', 'verify_stats_archive')):
        archive_cols = {row[1] for row in conn.execute(f'PRAGMA table_info({archive_table})')}
        for row in conn.execute(f'PRAGMA table_info({main_table})').fetchall():
            if row[1] not in archive_cols:
                safe_alter(conn, archive_table, row[1], row[2] or 'TEXT')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_vh_archive_run '
                 'ON verify_history_archive(run_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_vh_archive_date '
                 'ON verify_history_archive(verify_date)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_vs_archive_run '
                 'ON verify_stats_archive(run_id)')


def init_db():
    """初始化SQLite回归数据库"""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite_store.connect(DB_PATH)
    try:
        with sqlite_store.transaction(conn, immediate=True):
            _init_verification_schema(conn)
            migrate(conn, VERIFICATION_MIGRATIONS, domain='verification')
    finally:
        conn.close()


def _odds_or_none(val):
    """赔率入库统一口径: 缺失/0/非法 → NULL (0 不是有效赔率, 不得写成有效值)"""
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if f > 0 and math.isfinite(f) else None


def _int_or_none(val):
    """整数入库统一口径: 缺失/空/非数字/N/A → NULL (禁止 0 占位)"""
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.upper() == 'N/A':
        return None
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return None


def _archive_previous_run(c, run_id, verify_date, match_keys):
    """把本次 run 将覆盖的历史行追加到 *_archive (只增不覆盖)。

    主表 verify_history/verify_stats 保持原有 UNIQUE 约束与「最新 run」语义,
    现有读取代码(SELECT ... FROM verify_history/verify_stats)无需改动;
    归档表按 run_id/verified_at 追溯多次验证。
    仅归档会被本次写入覆盖的 match_key; 未覆盖场次仍留在主表, 维持原有按日累积行为。
    """
    # 显式按列名映射: 旧归档表后补列的物理顺序可能与主表不同, 不能用 SELECT *
    history_cols = ','.join(f'"{row[1]}"' for row in c.execute('PRAGMA table_info(verify_history)'))
    stats_cols = ','.join(f'"{row[1]}"' for row in c.execute('PRAGMA table_info(verify_stats)'))
    for key in match_keys:
        c.execute(f'''INSERT INTO verify_history_archive ({history_cols})
                     SELECT {history_cols} FROM verify_history
                     WHERE verify_date=? AND match_key=? AND (run_id IS NULL OR run_id<>?)''',
                  (verify_date, key, run_id))
    c.execute(f'''INSERT INTO verify_stats_archive ({stats_cols})
                 SELECT {stats_cols} FROM verify_stats
                 WHERE verify_date=? AND (run_id IS NULL OR run_id<>?)''',
              (verify_date, run_id))


def _save_to_db(conn, verified_matches, stats, date_str, lessons_text, brier_result=None,
                sig_result=None, boot_result=None, skill_result=None,
                roi_result=None, primary_result=None, factor_result=None,
                calibration_result=None, xg_result=None):
    """将验证结果保存到回归数据库
    brier_result 可由调用方(main)预先计算后传入, 避免与终端输出/HTML报告重复计算;
    未传入时回退到本地计算(向后兼容)。
    """
    c = conn.cursor()
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    # 记录层: 本次 verify 批次唯一标识 + 引擎版本 + 入库时间 (支持多 run 追溯)
    run_id = f"{date_str}-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    engine_version = ENGINE_VERSION
    # 归档本次将被覆盖的旧行 (在 upsert 之前)
    _run_keys = [v['key'] for v in verified_matches
                 if v.get('data_available', True) and v.get('actual_score') != '数据未获取']
    _archive_previous_run(c, run_id, date_str, _run_keys)

    # 保存逐场记录 (INSERT OR REPLACE: 重复则替换, 依赖 UNIQUE(verify_date, match_key))
    for v in verified_matches:
        # M13: 赛果未获取(占位值)的记录跳过入库 —
        # 否则 actual_score='数据未获取' 被split成['0','0']伪造0-0, total_goals=-1计入均值
        if not v.get('data_available', True) or v.get('actual_score') == '数据未获取':
            continue
        # 比分/半场解析失败一律 NULL (禁止 0 占位, 与真实 0:0 区分)
        score_parts = str(v.get('actual_score') or '').split('-')
        half_parts = str(v.get('half_score') or '').split('-')
        roi_info = v.get('roi') or {}
        roi_return = roi_info.get('return') if (roi_info.get('bet') or 0) > 0 else None
        c.execute('''INSERT OR REPLACE INTO verify_history
            (verify_date, match_key, match_date, home, away, league,
             home_score, away_score, half_home, half_away,
             had_result, hhad_result, goal_line, total_goals,
             pred_had_dir, pred_had_odds, pred_hhad_dir, pred_hhad_odds,
             pred_top3, pred_score_main,
             had_hit, hhad_hit, score_hit,
             pred_file, data_source, created_at, roi_return,
             run_id, engine_version, verified_at, data_origin, pred_degraded)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (date_str, v['key'], v.get('match_date'),
             v.get('home', ''), v.get('away', ''), v.get('league', ''),
             _int_or_none(score_parts[0] if len(score_parts) > 0 else None),
             _int_or_none(score_parts[1] if len(score_parts) > 1 else None),
             _int_or_none(half_parts[0] if len(half_parts) > 0 else None),
             _int_or_none(half_parts[1] if len(half_parts) > 1 else None),
             v.get('actual_had', '') or '', v.get('actual_hhad', '') or '',
             v.get('goal_line'), v.get('total_goals'),
             v.get('pred_had_dir', ''),
             _odds_or_none(v.get('pred_had_odds')),
             v.get('pred_hhad_dir', ''),
             _odds_or_none(v.get('pred_hhad_odds')),
             v.get('pred_top3', ''), v.get('pred_score_main', ''),
             # Ultra 13.5: 无预测场次 had_hit=None → 入库NULL (不参与命中率统计)
             None if v.get('had_hit') is None else (1 if v.get('had_hit') else 0),
             None if v.get('hhad_hit') is None else (1 if v.get('hhad_hit') else 0),
             None if v.get('score_hit') is None else (1 if v.get('score_hit') else 0),
             v.get('pred_file', ''), v.get('source', '500.com'), now, roi_return,
             run_id, engine_version, now,
             v.get('source'), v.get('pred_degraded')))
        # Ultra 6.0: 扩展数据 (概率向量/难度/一致性/RPS/主推)
        pred = v.get('prediction', {})
        had_p = v.get('pred_had_p', '')
        difficulty = pred.get('difficulty') if isinstance(pred, dict) else None
        model_agree = pred.get('model_agreement') if isinstance(pred, dict) else None
        # 计算单场 RPS (三分类口径, r=3):
        #   RPS = 1/(r-1) * Σ_{i=1..r-1} (Σ_{j<=i} p_j - Σ_{j<=i} a_j)^2, r-1=2
        #   与 calculate_rps 批次口径一致 (按实际结果的 one-hot 向量累积)
        single_rps = None
        single_ll = None
        if had_p and had_p != 'N/A':
            try:
                probs = [float(x.strip().rstrip('%')) / 100 for x in had_p.split('/')]
                if len(probs) == 3 and sum(probs) > 0:
                    # 与 calculate_rps / metric_skill_analysis 一致: 先归一化概率向量
                    probs = [x / sum(probs) for x in probs]
                    actual_had = v.get('actual_had', '')
                    if actual_had in ['胜', '平', '负']:
                        actual_idx = ['胜', '平', '负'].index(actual_had)
                        actual = [0, 0, 0]
                        actual[actual_idx] = 1
                        rps_val = 0.0
                        for i in range(2):
                            cum_p = sum(probs[:i+1])
                            cum_a = sum(actual[:i+1])
                            rps_val += (cum_p - cum_a) ** 2
                        rps_val /= 2.0
                        single_rps = round(rps_val, 4)
                        ll_val = -math.log(max(probs[actual_idx], 1e-10))
                        single_ll = round(ll_val, 4)
            except:
                pass
        # Ultra 11.0: HHAD (让球胜平负) 单场 RPS + Log Loss
        # actual_hhad 值域: ['让胜', '让平', '让负'] (与 HAD 顺序一致, RPS 可用同一公式)
        single_hhad_rps = None
        single_hhad_ll = None
        hhad_p = v.get('pred_hhad_p', '')
        if hhad_p and hhad_p != 'N/A':
            try:
                hhad_probs = [float(x.strip().rstrip('%')) / 100 for x in hhad_p.split('/')]
                if len(hhad_probs) == 3 and sum(hhad_probs) > 0:
                    hhad_probs = [x / sum(hhad_probs) for x in hhad_probs]
                    actual_hhad = v.get('actual_hhad', '')
                    hhad_dirs = ['让胜', '让平', '让负']
                    if actual_hhad in hhad_dirs:
                        actual_idx_h = hhad_dirs.index(actual_hhad)
                        actual_h = [0, 0, 0]
                        actual_h[actual_idx_h] = 1
                        hhad_rps = 0.0
                        for i in range(2):
                            cum_p = sum(hhad_probs[:i+1])
                            cum_a = sum(actual_h[:i+1])
                            hhad_rps += (cum_p - cum_a) ** 2
                        hhad_rps /= 2.0
                        single_hhad_rps = round(hhad_rps, 4)
                        hhad_ll = -math.log(max(hhad_probs[actual_idx_h], 1e-10))
                        single_hhad_ll = round(hhad_ll, 4)
            except (TypeError, ValueError):
                pass
        # 计算单场 Brier (Ultra 16.0: 3分类口径):
        #   brier = Σ_k (p_k - o_k)^2, k∈{胜,平,负}, o_k 为实际结果 one-hot
        #   与 calculate_brier_score 批次口径完全一致, 保证逐场均值 == verify_stats.brier_score
        #   旧口径(预测方向二分类)已废弃, 它忽略概率在其余方向的错误分配
        single_brier = None
        if had_p and had_p != 'N/A':
            try:
                probs_b = [float(x.strip().rstrip('%')) / 100 for x in had_p.split('/')]
                _dirs = ['胜', '平', '负']
                _actual = v.get('actual_had', '')
                if len(probs_b) == 3 and max(probs_b) > 0 and _actual in _dirs:
                    _s = sum(probs_b)
                    probs_b = [x / _s for x in probs_b]
                    _ai = _dirs.index(_actual)
                    single_brier = round(sum((probs_b[k] - (1.0 if k == _ai else 0.0)) ** 2
                                             for k in range(3)), 4)
            except (TypeError, ValueError):
                pass
        _pb_odds = _odds_or_none(v.get('pb_odds'))
        c.execute('''UPDATE verify_history SET
                     pred_had_probs=?, pred_difficulty=?, pred_model_agreement=?,
                     brier_score=?, rps_score=?, log_loss=?,
                     hhad_rps_score=?, hhad_log_loss=?,
                     pb_hit=?, pb_option=?, pb_odds=?,
                     pred_had_conf=?, pred_hhad_conf=?, pred_had_p=?, pred_hhad_p=?,
                     actual_had=?, actual_hhad=?, difficulty=?, model_agreement=?
                     WHERE verify_date=? AND match_key=?''',
                  (had_p, difficulty, model_agree,
                   single_brier, single_rps, single_ll,
                   single_hhad_rps, single_hhad_ll,
                   None if v.get('pb_hit') is None else int(bool(v['pb_hit'])),
                   v.get('pb_option', ''), _pb_odds,
                   v.get('pred_had_conf'), v.get('pred_hhad_conf'),
                   v.get('pred_had_p'), v.get('pred_hhad_p'),
                   v.get('actual_had', ''), v.get('actual_hhad', ''),
                   v.get('difficulty'), v.get('model_agreement'),
                   date_str, v['key']))
        # Pro 3.2: 半全场数据 (单独UPDATE, 兼容旧库)
        c.execute('''UPDATE verify_history SET pred_hf_combo=?, actual_hf=?, hf_hit=?
                     WHERE verify_date=? AND match_key=?''',
                  (v.get('pred_hf_combo', ''), v.get('actual_hf', ''),
                   None if v.get('hf_hit') is None else (1 if v.get('hf_hit') else 0), date_str, v['key']))
        # Pro 3.2: 总进球数数据 (单独UPDATE, 兼容旧库)
        c.execute('''UPDATE verify_history SET pred_tg_main=?, actual_tg=?, tg_hit=?
                     WHERE verify_date=? AND match_key=?''',
                  (v.get('pred_tg_main', ''), v.get('actual_tg', ''),
                   None if v.get('tg_hit') is None else (1 if v.get('tg_hit') else 0), date_str, v['key']))
        # Ultra 12.x: 投注指南验证数据 (四档主推 + 首推补充; hit 可为 NULL)
        _gh = v.get('guide_hit')
        _ph = recompute_primary_hit(v)
        c.execute('''UPDATE verify_history SET guide_level=?, guide_market=?, guide_bet=?, guide_hit=?,
                     primary_market=?, primary_bet=?, primary_hit=?
                     WHERE verify_date=? AND match_key=?''',
                  (v.get('guide_level', ''), v.get('guide_market', ''),
                   v.get('guide_bet', ''),
                   None if _gh is None else (1 if _gh else 0),
                   v.get('primary_market', ''), v.get('primary_bet', ''),
                   None if _ph is None else (1 if _ph else 0),
                   date_str, v['key']))

    # 保存汇总统计
    total = stats.get('total', 0)
    has_pred = stats.get('has_pred', 0)
    had_hits = stats.get('had_hits', 0)
    hhad_hits = stats.get('hhad_hits', 0)
    score_hits = stats.get('score_hits', 0)
    # Ultra 13.5: 命中率分母用有效预测数 (未开盘/无方向场次不计入)
    had_denom = stats.get('had_denom', has_pred)
    hhad_denom = stats.get('hhad_denom', has_pred)
    had_rate = had_hits / had_denom * 100 if had_denom else None
    hhad_rate = hhad_hits / hhad_denom * 100 if hhad_denom else None
    score_rate = score_hits / stats.get('score_denom', has_pred) * 100 \
        if stats.get('score_denom', has_pred) else None
    # M13: 计算均值时同样排除赛果未获取的记录(total_goals=-1)
    valid_stats = [v for v in verified_matches
                   if v.get('data_available', True) and v.get('actual_score') != '数据未获取']
    # 缺失(None)不参与均值, 禁止按 0 计入
    total_goals_list = [v.get('total_goals') for v in valid_stats
                        if v.get('total_goals') is not None]
    avg_goals = sum(total_goals_list) / len(total_goals_list) if total_goals_list else None
    over25 = sum(1 for g in total_goals_list if g >= 3)
    under25 = sum(1 for g in total_goals_list if g <= 2)

    # Pro 3.0: 本批ROI与Brier分数
    bet_matches = [v for v in verified_matches if ((v.get('roi') or {}).get('bet') or 0) > 0]
    total_bet = sum((v.get('roi') or {}).get('bet', 0) for v in bet_matches)
    total_ret = sum((v.get('roi') or {}).get('return', 0) for v in bet_matches)
    avg_roi = (total_ret / total_bet * 100) if total_bet > 0 else None
    if brier_result is None:
        brier_result = calculate_brier_score(verified_matches)
    brier_score = brier_result.get('brier')

    c.execute('''INSERT OR REPLACE INTO verify_stats
        (verify_date, total, has_pred, had_hits, hhad_hits, score_hits,
         had_rate, hhad_rate, score_rate, avg_goals, over25, under25,
         lessons, created_at, avg_roi, brier_score,
         run_id, engine_version, verified_at,
         pred_den, had_denom, hhad_denom, unopened)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (date_str, total, has_pred, had_hits, hhad_hits, score_hits,
         had_rate, hhad_rate, score_rate, avg_goals, over25, under25,
         lessons_text, now, avg_roi, brier_score,
         run_id, engine_version, now,
         has_pred, had_denom, hhad_denom, max(has_pred - had_denom, 0)))
    # Pro 3.2: 半全场统计 (单独UPDATE, 兼容旧库)
    hf_hits_val = sum(1 for v in verified_matches if v.get('hf_hit'))
    hf_denom_val = stats.get('hf_denom', 0)
    hf_rate_val = hf_hits_val / hf_denom_val * 100 if hf_denom_val else None
    c.execute('''UPDATE verify_stats SET hf_hits=?, hf_rate=?
                 WHERE verify_date=?''',
              (hf_hits_val, hf_rate_val, date_str))
    # Pro 3.2: 总进球数统计 (单独UPDATE, 兼容旧库)
    tg_hits_val = sum(1 for v in verified_matches if v.get('tg_hit'))
    tg_denom_val = stats.get('tg_denom', 0)
    tg_rate_val = tg_hits_val / tg_denom_val * 100 if tg_denom_val else None
    c.execute('''UPDATE verify_stats SET tg_hits=?, tg_rate=?
                 WHERE verify_date=?''',
              (tg_hits_val, tg_rate_val, date_str))
    # Ultra 6.0: RPS和主推统计
    rps_result = calculate_rps(verified_matches)
    avg_rps = rps_result.get('rps')
    avg_ll = rps_result.get('log_loss')
    pb_hits_flags = [recompute_primary_hit(v) for v in verified_matches]
    pb_hits_flags = [hit for hit in pb_hits_flags if hit is not None]
    pb_hits_val = sum(1 for hit in pb_hits_flags if hit)
    pb_rate_val = pb_hits_val / len(pb_hits_flags) * 100 if pb_hits_flags else None
    c.execute('''UPDATE verify_stats SET avg_rps=?, avg_log_loss=?, pb_hits=?, pb_rate=?
                 WHERE verify_date=?''',
              (avg_rps, avg_ll, pb_hits_val, pb_rate_val, date_str))
    # Ultra 11.0: HHAD (让球胜平负) 汇总评分
    # 逐场 hhad_rps_score 本轮已写入 verify_history, 直接从库聚合,
    # 避免内存 dict 缺键导致 avg_hhad_rps 恒为 NULL。
    c.execute('''SELECT AVG(hhad_rps_score), AVG(hhad_log_loss)
                 FROM verify_history
                 WHERE verify_date=? AND run_id=? AND hhad_rps_score IS NOT NULL''',
              (date_str, run_id))
    _row = c.fetchone() or (None, None)
    _avg_hhad_rps = round(_row[0], 4) if _row[0] is not None else None
    _avg_hhad_ll = round(_row[1], 4) if _row[1] is not None else None
    c.execute('''UPDATE verify_stats SET avg_hhad_rps=?, avg_hhad_log_loss=?
                 WHERE verify_date=?''',
              (_avg_hhad_rps, _avg_hhad_ll, date_str))
    # Ultra 6.1 / Ultra 19.0: 校准分析数据 (显著性 + 分层 + 重校准)
    cal_data = calibration_result if calibration_result is not None \
        else calibration_analysis(verified_matches)
    ece_val = cal_data.get('ece', 0)
    cal_reliable = 1 if cal_data.get('reliable', False) else 0
    _cal_json = json.dumps({
        'n': cal_data.get('n'),
        'ece': cal_data.get('ece'), 'mce': cal_data.get('mce'),
        'ece_adaptive': cal_data.get('ece_adaptive'),
        'bins': cal_data.get('bins'),
        'adaptive_bins': cal_data.get('adaptive_bins'),
        'slope': cal_data.get('slope'),
        'spiegelhalter_z': cal_data.get('spiegelhalter_z'),
        'hl': cal_data.get('hl'),
        'tiers': cal_data.get('tiers'),
        'tier_ece': cal_data.get('tier_ece'),
        'by_level': cal_data.get('by_level'),
        'per_class': cal_data.get('per_class'),
        'hhad': cal_data.get('hhad'),
        'draw': cal_data.get('draw'),
        'recalibration': cal_data.get('recalibration'),
        'conf_calibrator': cal_data.get('conf_calibrator'),
        'alerts': cal_data.get('alerts'),
        'cumulative': cal_data.get('cumulative'),
    }, ensure_ascii=False)
    _cal_slope = cal_data.get('slope') or {}
    _cal_hl = cal_data.get('hl') or {}
    _cal_high = {t['level']: t for t in (cal_data.get('tiers') or [])}.get('高(4.0+)') or {}
    _cal_draw = cal_data.get('draw') or {}
    c.execute('''UPDATE verify_stats SET avg_ece=?, calibration_reliable=?,
                 cal_json=?, cal_slope=?, cal_z=?, cal_hl_p=?, cal_tier_ece=?,
                 cal_high_gap=?, cal_draw_gap=?, cal_ece_adaptive=?
                 WHERE verify_date=?''',
              (ece_val, cal_reliable, _cal_json, _cal_slope.get('slope'),
               cal_data.get('spiegelhalter_z'), _cal_hl.get('p'),
               cal_data.get('tier_ece'), _cal_high.get('gap'),
               _cal_draw.get('gap'), cal_data.get('ece_adaptive'), date_str))
    # Ultra 12.0: 混淆矩阵落库 (macro/weighted F1 + 完整矩阵 JSON + 零预测类)
    _cm = confusion_matrix_analysis(verified_matches)
    _cm_json = json.dumps({
        'matrix': _cm.get('matrix', {}),
        'row_dist': _cm.get('row_dist', {}),
        'confusion_ranking': _cm.get('confusion_ranking', []),
    }, ensure_ascii=False)
    _zero_pred = '/'.join(_cm.get('zero_pred_classes', []))
    c.execute('''UPDATE verify_stats SET macro_f1=?, weighted_f1=?,
                 confusion_json=?, zero_pred_class=?
                 WHERE verify_date=?''',
              (_cm.get('macro_f1'), _cm.get('weighted_f1'),
               _cm_json, _zero_pred, date_str))
    # Ultra 14.0: 统计显著性落库 (支持跨批次追踪显著性/CI/效应量漂移)
    if sig_result:
        _ci = sig_result.get('wilson_ci') or (None, None)
        _pw = sig_result.get('power') or {}
        _mc = sig_result.get('mcnemar') or {}
        _mk_p = _mc.get('p_value') if _mc.get('available') else None
        _hb = (sig_result.get('baselines') or {}).get('市场级') or {}
        _hh = sig_result.get('hhad') or {}
        try:
            _sig_json = json.dumps({
                'had': {k: sig_result.get(k) for k in
                        ('hits', 'total', 'hit_rate', 'p_value', 'exact_p', 'significant',
                         'lift_pp', 'cohens_h', 'conclusion')},
                'baselines': sig_result.get('baselines'),
                'power': _pw,
                'mcnemar': _mc,
                'stratified': sig_result.get('stratified'),
                'hhad': ({k: _hh.get(k) for k in
                          ('hits', 'total', 'hit_rate', 'p_value', 'significant', 'conclusion')}
                         if _hh else None),
            }, ensure_ascii=False)
        except Exception:
            _sig_json = None
        c.execute('''UPDATE verify_stats SET sig_p_value=?, sig_exact_p=?,
                     sig_wilson_lo=?, sig_wilson_hi=?, sig_cohens_h=?,
                     sig_power_mde_pp=?, sig_market_p=?, sig_mcnemar_p=?,
                     sig_hhad_p_value=?, sig_hhad_hit_rate=?, sig_json=?
                     WHERE verify_date=?''',
                  (sig_result.get('p_value'), sig_result.get('exact_p'),
                   _ci[0], _ci[1], sig_result.get('cohens_h'),
                   _pw.get('mde_pp'), _hb.get('p'), _mk_p,
                   _hh.get('p_value'), _hh.get('hit_rate'), _sig_json,
                   date_str))
    # Ultra 15.0: Bootstrap CI 落库
    if boot_result:
        _bm = boot_result.get('metrics') or {}
        _rps = _bm.get('rps', {}).get('bca', (None, None))
        _ll = _bm.get('log_loss', {}).get('bca', (None, None))
        _hhad = _bm.get('hhad_hit_rate', {}).get('bca', (None, None))
        _pct = boot_result.get('percentile') or (None, None)
        try:
            _boot_json = json.dumps({
                'point_estimate': boot_result.get('point_estimate'),
                'percentile': boot_result.get('percentile'),
                'bca': boot_result.get('bca'),
                'wilson': boot_result.get('wilson'),
                'z0': boot_result.get('z0'),
                'acceleration': boot_result.get('acceleration'),
                'n_bootstrap': boot_result.get('n_bootstrap'),
                'seed': boot_result.get('seed'),
                'metrics': _bm,
            }, ensure_ascii=False)
        except Exception:
            _boot_json = None
        c.execute('''UPDATE verify_stats SET boot_hit_lo=?, boot_hit_hi=?,
                     boot_pct_lo=?, boot_pct_hi=?,
                     boot_rps_lo=?, boot_rps_hi=?, boot_ll_lo=?, boot_ll_hi=?,
                     boot_hhad_lo=?, boot_hhad_hi=?, boot_json=?
                     WHERE verify_date=?''',
                  (boot_result.get('ci_lower'), boot_result.get('ci_upper'),
                   _pct[0], _pct[1],
                   _rps[0], _rps[1], _ll[0], _ll[1],
                   _hhad[0], _hhad[1], _boot_json, date_str))
    # Ultra 16.0: Brier 多分类 + BSS + 分解落库
    if brier_result and brier_result.get('brier') is not None:
        _dec = brier_result.get('decomposition') or {}
        try:
            _brier_json = json.dumps({
                'climatology': brier_result.get('climatology'),
                'per_class': brier_result.get('per_class'),
                'bss_uniform': brier_result.get('bss_uniform'),
                'hhad_decomposition': brier_result.get('hhad_decomposition'),
            }, ensure_ascii=False)
        except Exception:
            _brier_json = None
        c.execute('''UPDATE verify_stats SET brier_multi=?, brier_binary=?, brier_bss=?,
                     brier_rel=?, brier_res=?, brier_unc=?, brier_hhad=?, brier_hhad_bss=?,
                     brier_json=? WHERE verify_date=?''',
                  (brier_result.get('brier_multi'), brier_result.get('brier_binary'),
                   brier_result.get('bss_clim'), _dec.get('reliability'),
                   _dec.get('resolution'), _dec.get('uncertainty'),
                   brier_result.get('hhad_brier'), brier_result.get('hhad_bss'),
                   _brier_json, date_str))
    # Ultra 17.0: 四指标技能分 + 趋势落库
    if skill_result and skill_result.get('available'):
        _ov = skill_result.get('overall') or {}
        try:
            _ms_json = json.dumps({'overall': _ov,
                                   'trend': skill_result.get('trend'),
                                   'rolling': skill_result.get('rolling')}, ensure_ascii=False)
        except Exception:
            _ms_json = None
        c.execute('''UPDATE verify_stats SET ms_had_delta_majority=?, ms_had_delta_market=?,
                     ms_hhad_coverage=?, ms_hhad_delta_majority=?, ms_rpss_clim=?, ms_rpss_uniform=?,
                     ms_macro_f1_baseline=?, ms_macro_f1_ceiling=?, ms_json=?
                     WHERE verify_date=?''',
                  (_ov.get('had_delta_majority_pp'), _ov.get('had_delta_market_pp'),
                   _ov.get('hhad_coverage'), _ov.get('hhad_delta_majority_pp'),
                   _ov.get('rpss_clim'), _ov.get('rpss_uniform'),
                   _ov.get('macro_f1_majority_baseline'), _ov.get('macro_f1_ceiling'),
                   _ms_json, date_str))
    # Ultra 18.0: 市场配对RPS / 本批ROI / 主推方向 / 因子显著性落库
    if sig_result and sig_result.get('market'):
        _mk = sig_result.get('market') or {}
        if _mk.get('available'):
            c.execute('''UPDATE verify_stats SET ms_market_rps=?, ms_market_rpss=?,
                         ms_market_n=? WHERE verify_date=?''',
                      (_mk.get('rps_model'), _mk.get('rpss_vs_market'),
                       _mk.get('n_matched'), date_str))
    if roi_result and roi_result.get('available'):
        _rh = roi_result.get('had') or {}
        _rci = _rh.get('roi_ci95') or [None, None]
        try:
            _roi_json = json.dumps({'had': _rh,
                                    'primary': roi_result.get('primary'),
                                    'guide': roi_result.get('guide')},
                                   ensure_ascii=False)
        except Exception:
            _roi_json = None
        # roi_cum_* 保留历史字段名, 当前值明确为本次验证批次口径。
        c.execute('''UPDATE verify_stats SET roi_cum_net=?, roi_cum_roi=?, roi_max_dd=?,
                     roi_ci_low=?, roi_ci_high=?, roi_json=? WHERE verify_date=?''',
                  (_rh.get('net'), _rh.get('roi'), _rh.get('max_drawdown'),
                   _rci[0], _rci[1], _roi_json, date_str))
    if primary_result and primary_result.get('available'):
        try:
            _pd_json = json.dumps(primary_result, ensure_ascii=False)
        except Exception:
            _pd_json = None
        _pp = primary_result.get('primary') or {}
        _pg = primary_result.get('guide') or {}
        c.execute('''UPDATE verify_stats SET pd_primary_rate=?, pd_guide_rate=?,
                     pd_json=? WHERE verify_date=?''',
                  (_pp.get('rate'), _pg.get('rate'), _pd_json, date_str))
    if factor_result:
        try:
            _fc_json = json.dumps({'factor_stats': factor_result.get('factor_stats'),
                                   'lr_test': factor_result.get('lr_test'),
                                   'pseudo_r2': factor_result.get('pseudo_r2'),
                                   'n_significant': factor_result.get('n_significant')},
                                  ensure_ascii=False)
        except Exception:
            _fc_json = None
        c.execute('UPDATE verify_stats SET fc_json=? WHERE verify_date=?',
                  (_fc_json, date_str))
    if xg_result and xg_result.get('available'):
        try:
            _xg_json = json.dumps(xg_result, ensure_ascii=False)
        except Exception:
            _xg_json = None
        c.execute('''UPDATE verify_stats SET xg_n=?, xg_nll=?, xg_mae=?, xg_bias=?,
                     xg_rps=?, xg_real_n=?, xg_json=? WHERE verify_date=?''',
                  (xg_result.get('n'), xg_result.get('nll'), xg_result.get('mae'),
                   xg_result.get('bias'), xg_result.get('rps'),
                   xg_result.get('real_n'), _xg_json, date_str))
    # Ultra 12.x: 投注指南统计
    guide_bets_val = stats.get('guide_bets', 0)
    guide_hits_val = stats.get('guide_hits', 0)
    guide_rate_val = (guide_hits_val / guide_bets_val * 100) if guide_bets_val else None
    c.execute('''UPDATE verify_stats SET guide_bets=?, guide_hits=?, guide_rate=?
                 WHERE verify_date=?''',
              (guide_bets_val, guide_hits_val, guide_rate_val, date_str))
    # Ultra 12.x: 首推补充统计
    primary_bets_val = stats.get('primary_bets', 0)
    primary_hits_val = stats.get('primary_hits', 0)
    primary_rate_val = (primary_hits_val / primary_bets_val * 100) if primary_bets_val else None
    c.execute('''UPDATE verify_stats SET primary_bets=?, primary_hits=?, primary_rate=?
                 WHERE verify_date=?''',
              (primary_bets_val, primary_hits_val, primary_rate_val, date_str))



def save_to_db(verified_matches, stats, date_str, lessons_text, brier_result=None,
               sig_result=None, boot_result=None, skill_result=None,
               roi_result=None, primary_result=None, factor_result=None,
               calibration_result=None, xg_result=None):
    """将验证结果保存到回归数据库"""
    backup_db('保存验证结果')
    conn = sqlite_store.connect(DB_PATH)
    try:
        with sqlite_store.transaction(conn, immediate=True):
            return _save_to_db(conn, verified_matches, stats, date_str, lessons_text,
                               brier_result, sig_result, boot_result, skill_result,
                               roi_result, primary_result, factor_result,
                               calibration_result, xg_result)
    finally:
        conn.close()


def get_historical_stats():
    """从数据库获取历史累计统计"""
    if not os.path.exists(DB_PATH):
        return None
    conn = sqlite_store.connect(DB_PATH, read_only=True)
    c = conn.cursor()
    latest_history = latest_verified_history_filter()

    # 累计统计
    c.execute('''SELECT
        COUNT(*) as total_matches,
        SUM(has_pred) as total_pred,
        SUM(had_hits) as total_had,
        SUM(hhad_hits) as total_hhad,
        SUM(score_hits) as total_score,
        AVG(CASE WHEN avg_goals >= 0 THEN avg_goals END) as avg_goals,
        SUM(over25) as total_over25,
        SUM(under25) as total_under25
        FROM verify_stats''')
    row = c.fetchone()

    # 逐场详细统计(有预测的)
    c.execute('''SELECT
        COUNT(*) as total,
        SUM(had_hit) as had_hits,
        SUM(hhad_hit) as hhad_hits,
        SUM(score_hit) as score_hits,
        SUM(hf_hit) as hf_hits,
        SUM(tg_hit) as tg_hits,
        AVG(CASE WHEN total_goals >= 0 THEN total_goals END) as avg_goals,
        SUM(CASE WHEN had_hit IS NOT NULL THEN 1 ELSE 0 END) as had_denom,
        SUM(CASE WHEN hhad_hit IS NOT NULL THEN 1 ELSE 0 END) as hhad_denom,
        SUM(CASE WHEN score_hit IS NOT NULL THEN 1 ELSE 0 END) as score_denom,
        SUM(CASE WHEN hf_hit IS NOT NULL THEN 1 ELSE 0 END) as hf_denom,
        SUM(CASE WHEN tg_hit IS NOT NULL THEN 1 ELSE 0 END) as tg_denom
        FROM verify_history WHERE pred_file != '无' AND pred_file != '' AND ''' + latest_history)
    detail = c.fetchone()

    # 按HAD方向统计
    c.execute('''SELECT pred_had_dir, COUNT(*), SUM(had_hit)
        FROM verify_history WHERE pred_had_dir != '' AND pred_had_dir != '无预测'
        AND had_hit IS NOT NULL AND ''' + latest_history + ''' GROUP BY pred_had_dir''')
    had_dirs = c.fetchall()

    # 按HHAD方向统计
    c.execute('''SELECT pred_hhad_dir, COUNT(*), SUM(hhad_hit)
        FROM verify_history WHERE pred_hhad_dir != '' AND pred_hhad_dir != '无预测'
        AND hhad_hit IS NOT NULL AND ''' + latest_history + ''' GROUP BY pred_hhad_dir''')
    hhad_dirs = c.fetchall()

    # Ultra 6.0: RPS和Log Loss历史
    c.execute('''SELECT AVG(rps_score), AVG(log_loss) 
        FROM verify_history WHERE rps_score IS NOT NULL AND ''' + latest_history)
    rps_row = c.fetchone()
    
    # Ultra 6.0: 主推命中率按最终选项重算, 不信任旧 pb_hit/primary_hit。
    c.execute('''SELECT primary_market, primary_bet, pb_option, actual_had, actual_hhad
        FROM verify_history WHERE ''' + latest_history)
    pb_cols = ['primary_market', 'primary_bet', 'pb_option', 'actual_had', 'actual_hhad']
    pb_flags = [recompute_primary_hit(dict(zip(pb_cols, row))) for row in c.fetchall()]
    pb_flags = [hit for hit in pb_flags if hit is not None]

    # 最近的验证记录
    c.execute('''SELECT verify_date, total, has_pred, had_hits, hhad_hits, score_hits, had_rate
        FROM verify_stats ORDER BY created_at DESC LIMIT 10''')
    recent_cols = ['verify_date', 'total', 'has_pred', 'had_hits', 'hhad_hits', 'score_hits', 'had_rate']
    recent = [dict(zip(recent_cols, row)) for row in c.fetchall()]
    # 修复: 查询是 created_at DESC(最新在前), 但 CUSUM 漂移检测与连续低命中判断
    # 都要求时间正序(最旧→最新), 需反转; 否则漂移点被记到最新批、连续低命中查的是最旧3批
    recent.reverse()

    conn.close()

    return {
        'total_matches': row[0] or 0,
        'total_pred': detail[0] or 0,
        'total_had': detail[1] or 0,
        'total_hhad': detail[2] or 0,
        'total_score': detail[3] or 0,
        'total_had_denom': detail[7] or 0,
        'total_hhad_denom': detail[8] or 0,
        'total_score_denom': detail[9] or 0,
        'total_hf_denom': detail[10] or 0,
        'total_tg_denom': detail[11] or 0,
        'avg_goals': row[5],
        'total_over25': row[6] or 0,
        'total_under25': row[7] or 0,
        'detail_total': detail[0] or 0,
        'detail_had': detail[1] or 0,
        'detail_hhad': detail[2] or 0,
        'detail_score': detail[3] or 0,
        'detail_hf': detail[4] or 0 if len(detail) > 4 else 0,
        'detail_tg': detail[5] or 0 if len(detail) > 5 else 0,
        'detail_avg_goals': detail[6] if len(detail) > 6 else None,
        'total_hf': detail[4] or 0 if len(detail) > 4 else 0,
        'total_tg': detail[5] or 0 if len(detail) > 5 else 0,
        'had_dirs': had_dirs,
        'hhad_dirs': hhad_dirs,
        'recent': recent,
        'avg_rps': rps_row[0] if rps_row and rps_row[0] is not None else None,
        'avg_log_loss': rps_row[1] if rps_row and rps_row[1] is not None else None,
        'pb_total': len(pb_flags),
        'pb_hits': sum(1 for hit in pb_flags if hit),
    }


def get_prediction_feedback(league=None, had_dir=None, conf_score=None, odds_range=None):
    """历史规律反馈 — 贝叶斯更新版 (Ultra 6.1)

    核心改进: 用Beta-Binomial共轭模型替代频率统计。
    小样本自动收缩向全局均值, 大样本趋近频率估计。
    提供可信区间而非仅点估计。

    层次贝叶斯结构:
        全局先验: Beta(α_global, β_global) — 用全局命中率设定
        联赛级: 用全局先验 + 联赛数据 → 联赛后验
        方向级: 用全局先验 + 方向数据 → 方向后验

    参数:
      league: 联赛名 (如 "韩职"), None=全部
      had_dir: 预测方向 (如 "胜"), None=全部
      conf_score: 置信度分数 (如 4.0), 返回该置信度±0.5的历史命中率
      odds_range: (min_odds, max_odds) 赔率范围, None=全部

    返回: {
      'league_stats': {联赛: {count, hit_rate, bayesian_rate, ci_lower, ci_upper}},
      'direction_stats': {方向: {count, hit_rate, bayesian_rate, ci_lower, ci_upper}},
      'confidence_stats': {置信度档: {count, hit_rate, bayesian_rate, ci_lower, ci_upper}},
      'odds_stats': {赔率区间: {count, hit_rate, bayesian_rate, ci_lower, ci_upper}},
      'overall_rate': float,
      'sample_size': int,
      'bayesian_overall': dict,
      'recommendation': str,
    }
    """
    if not os.path.exists(DB_PATH):
        return None

    conn = sqlite_store.connect(DB_PATH, read_only=True)
    c = conn.cursor()
    latest_history = latest_verified_history_filter()

    result = {'sample_size': 0, 'overall_rate': 0, 'recommendation': ''}

    # 1. 整体命中率 (用于设定层次先验)
    c.execute('''SELECT COUNT(*), SUM(had_hit) FROM verify_history
        WHERE pred_had_dir != '' AND pred_had_dir != '无预测' AND had_hit IS NOT NULL
        AND ''' + latest_history)
    row = c.fetchone()
    total, hits = row[0] or 0, row[1] or 0
    result['sample_size'] = total
    result['overall_rate'] = hits / total if total > 0 else 0

    # 计算层次先验: 用全局命中率设定Beta先验参数
    # 先验强度设为"虚拟样本数"=5 (较弱先验, 数据量大时影响小)
    prior_strength = 5.0
    global_rate = result['overall_rate'] if total > 0 else 0.333
    prior_alpha = global_rate * prior_strength
    prior_beta = (1 - global_rate) * prior_strength

    # 整体贝叶斯估计
    result['bayesian_overall'] = bayesian_hit_rate(
        hits, total, prior_alpha=1.0, prior_beta=1.0)

    # 2. 按联赛统计 (使用层次先验)
    # 修复: 原 f-string 拼接 league 存在 SQL 注入, 改为参数化查询
    if league:
        c.execute('''SELECT league, COUNT(*), SUM(had_hit) FROM verify_history
            WHERE pred_had_dir != '' AND pred_had_dir != '无预测' AND had_hit IS NOT NULL AND league = ?
            AND ''' + latest_history + ''' GROUP BY league ORDER BY COUNT(*) DESC''', (league,))
    else:
        c.execute('''SELECT league, COUNT(*), SUM(had_hit) FROM verify_history
            WHERE pred_had_dir != '' AND pred_had_dir != '无预测' AND had_hit IS NOT NULL
            AND ''' + latest_history + ''' GROUP BY league ORDER BY COUNT(*) DESC''')
    league_stats = {}
    for lg, cnt, ht in c.fetchall():
        freq = ht / cnt if cnt else 0
        bayes = bayesian_hit_rate(ht or 0, cnt, prior_alpha, prior_beta)
        league_stats[lg or '未知'] = {
            'count': cnt, 'hit_rate': freq,
            'bayesian_rate': bayes['posterior_mean'],
            'ci_lower': bayes['ci_lower'],
            'ci_upper': bayes['ci_upper'],
        }
    result['league_stats'] = league_stats

    # 3. 按方向统计
    c.execute('''SELECT pred_had_dir, COUNT(*), SUM(had_hit) FROM verify_history
        WHERE pred_had_dir != '' AND pred_had_dir != '无预测' AND had_hit IS NOT NULL
        AND ''' + latest_history + ''' GROUP BY pred_had_dir''')
    direction_stats = {}
    for d, cnt, ht in c.fetchall():
        freq = ht / cnt if cnt else 0
        bayes = bayesian_hit_rate(ht or 0, cnt, prior_alpha, prior_beta)
        direction_stats[d] = {
            'count': cnt, 'hit_rate': freq,
            'bayesian_rate': bayes['posterior_mean'],
            'ci_lower': bayes['ci_lower'],
            'ci_upper': bayes['ci_upper'],
        }
    result['direction_stats'] = direction_stats

    # 4. 按置信度统计 (5档, 半星归入对应整星档)
    c.execute('''SELECT pred_had_conf, had_hit FROM verify_history
        WHERE pred_had_dir != '' AND pred_had_dir != '无预测' AND had_hit IS NOT NULL
        AND pred_had_conf != '' AND ''' + latest_history)
    confidence_groups = {}
    for conf, hit in c.fetchall():
        score = stars_to_score(conf)
        if score is None:
            continue
        tier = f'{max(1, int(score))}星'
        count, hits = confidence_groups.get(tier, (0, 0))
        confidence_groups[tier] = (count + 1, hits + (hit or 0))
    confidence_stats = {}
    for tier, (cnt, ht) in confidence_groups.items():
        freq = ht / cnt if cnt else 0
        bayes = bayesian_hit_rate(ht, cnt, prior_alpha, prior_beta)
        confidence_stats[tier] = {
            'count': cnt, 'hit_rate': freq,
            'bayesian_rate': bayes['posterior_mean'],
            'ci_lower': bayes['ci_lower'],
            'ci_upper': bayes['ci_upper'],
        }
    result['confidence_stats'] = confidence_stats

    # 5. 按赔率区间统计
    c.execute('''SELECT
        CASE
            WHEN pred_had_odds < 1.5 THEN '1.0-1.5'
            WHEN pred_had_odds < 2.0 THEN '1.5-2.0'
            WHEN pred_had_odds < 2.5 THEN '2.0-2.5'
            WHEN pred_had_odds < 3.0 THEN '2.5-3.0'
            ELSE '3.0+'
        END as odds_range,
        COUNT(*), SUM(had_hit) FROM verify_history
        WHERE pred_had_dir != '' AND pred_had_dir != '无预测' AND had_hit IS NOT NULL
        AND pred_had_odds > 0 AND ''' + latest_history + '''
        GROUP BY odds_range ORDER BY odds_range''')
    odds_stats = {}
    for orange, cnt, ht in c.fetchall():
        freq = ht / cnt if cnt else 0
        bayes = bayesian_hit_rate(ht or 0, cnt, prior_alpha, prior_beta)
        odds_stats[orange] = {
            'count': cnt, 'hit_rate': freq,
            'bayesian_rate': bayes['posterior_mean'],
            'ci_lower': bayes['ci_lower'],
            'ci_upper': bayes['ci_upper'],
        }
    result['odds_stats'] = odds_stats

    # 6. 生成建议 (基于贝叶斯后验, 更稳健)
    recs = []
    if league and league in league_stats:
        ls = league_stats[league]
        if ls['count'] >= 3:  # 贝叶斯允许更小样本
            bayes_rate = ls['bayesian_rate']
            ci_str = f"[{ls['ci_lower']*100:.0f}%-{ls['ci_upper']*100:.0f}%]"
            recs.append(f"{league}贝叶斯命中率{bayes_rate*100:.0f}%{ci_str}({ls['count']}场)")
            if bayes_rate < 0.40 and ls['count'] >= 5:
                recs.append(f"该联赛贝叶斯命中率偏低, 建议降级置信度")

    if had_dir and had_dir in direction_stats:
        ds = direction_stats[had_dir]
        if ds['count'] >= 5:
            bayes_rate = ds['bayesian_rate']
            recs.append(f"{had_dir}方向贝叶斯命中率{bayes_rate*100:.0f}%({ds['count']}场)")
            if bayes_rate < 0.35 and ds['count'] >= 10:
                recs.append(f"{had_dir}方向贝叶斯命中率显著偏低")

    if conf_score and conf_score >= 4.0:
        if '4星' in confidence_stats or '5星' in confidence_stats:
            cs = confidence_stats.get('5星', confidence_stats.get('4星', {}))
            if cs.get('count', 0) >= 3:
                bayes_rate = cs['bayesian_rate']
                if bayes_rate < 0.55:
                    recs.append(f"高置信度贝叶斯命中率仅{bayes_rate*100:.0f}%, 置信度评级可能过拟合")

    if odds_range:
        min_o, max_o = odds_range
        for orange, os_data in odds_stats.items():
            parts = orange.split('-')
            if len(parts) == 2:
                lo = float(parts[0])
                hi = float(parts[1].rstrip('+'))
                if lo >= min_o and hi <= max_o:
                    if os_data['count'] >= 3:
                        bayes_rate = os_data['bayesian_rate']
                        recs.append(f"赔率{orange}区间贝叶斯命中率{bayes_rate*100:.0f}%")

    # 7. 校准信息 (如果有概率数据)
    c.execute('''SELECT COUNT(*) FROM verify_history
        WHERE pred_had_probs IS NOT NULL AND pred_had_probs != '' AND ''' + latest_history)
    has_probs = c.fetchone()[0]
    if has_probs >= 10:
        recs.append(f"有{has_probs}场概率数据可做校准分析")

    result['recommendation'] = '; '.join(recs) if recs else '无特殊历史规律提示'

    conn.close()
    return result


def generate_regression_report(current_stats, hist_stats, date_str):
    """生成回归分析报告(含历史数据对比)"""
    html_parts = []

    if not hist_stats:
        html_parts.append('<div class="callout warning"><strong>首次验证</strong>: 无历史数据对比</div>')
    else:
        total_pred = hist_stats['total_pred']
        total_had = hist_stats['total_had']
        total_hhad = hist_stats['total_hhad']
        total_score = hist_stats['total_score']
        total_hf = hist_stats.get('total_hf', 0) or 0
        total_tg = hist_stats.get('total_tg', 0) or 0
        had_denom = hist_stats.get('total_had_denom', total_pred)
        hhad_denom = hist_stats.get('total_hhad_denom', total_pred)
        score_denom = hist_stats.get('total_score_denom', total_pred)
        hf_denom = hist_stats.get('total_hf_denom', total_pred)
        tg_denom = hist_stats.get('total_tg_denom', total_pred)
        had_rate = total_had / had_denom * 100 if had_denom else None
        hhad_rate = total_hhad / hhad_denom * 100 if hhad_denom else None
        score_rate = total_score / score_denom * 100 if score_denom else None
        hf_rate = total_hf / hf_denom * 100 if hf_denom else None
        tg_rate = total_tg / tg_denom * 100 if tg_denom else None
        had_rate_text = f'{had_rate:.1f}%' if had_rate is not None else 'N/A'
        hhad_rate_text = f'{hhad_rate:.1f}%' if hhad_rate is not None else 'N/A'
        score_rate_text = f'{score_rate:.1f}%' if score_rate is not None else 'N/A'
        hf_rate_text = f'{hf_rate:.1f}%' if hf_rate is not None else 'N/A'
        tg_rate_text = f'{tg_rate:.1f}%' if tg_rate is not None else 'N/A'
        avg_goals = hist_stats.get('avg_goals')
        avg_goals_text = f'{avg_goals:.1f}' if avg_goals is not None else 'N/A'

        html_parts.append(f'''
<div class="callout">
  <strong>历史累计统计 ({hist_stats["total_matches"]}场, 有预测{total_pred}场)</strong><br>
  HAD累计命中率: {total_had}/{had_denom} = {had_rate_text}<br>
  HHAD累计命中率: {total_hhad}/{hhad_denom} = {hhad_rate_text}<br>
  比分Top3累计命中率: {total_score}/{score_denom} = {score_rate_text}<br>
  半全场累计命中率: {total_hf}/{hf_denom} = {hf_rate_text}<br>
  总进球数累计命中率: {total_tg}/{tg_denom} = {tg_rate_text}<br>
  场均进球: {avg_goals_text} | 大2.5球: {hist_stats["total_over25"]}场 | 小2.5球: {hist_stats["total_under25"]}场
</div>''')

        # HAD方向统计
        if hist_stats['had_dirs']:
            html_parts.append('<h3>HAD方向历史统计</h3><table class="detail-table"><tr><th>方向</th><th>场次</th><th>命中</th><th>命中率</th></tr>')
            _skip_unopened = 0
            for dir_name, count, hits in hist_stats['had_dirs']:
                # '未开盘'不是预测方向, 且该组 had_hit 全为 NULL → 单列会显示"0%命中"误导读者;
                # 因此跳过该组, 仅在表格下方注明场次数。hits 为 NULL 时按 0 处理(防聚合并发 NULL)。
                if dir_name not in ('胜', '平', '负'):
                    _skip_unopened += count
                    continue
                rate = (hits or 0) / count * 100 if count else 0
                html_parts.append(f'<tr><td>{dir_name}</td><td>{count}</td><td>{hits or 0}</td><td>{rate:.0f}%</td></tr>')
            html_parts.append('</table>')
            if _skip_unopened:
                html_parts.append(f'<p><em>另有 {_skip_unopened} 场 HAD 未开盘，不计入方向统计。</em></p>')

        # HHAD方向统计
        if hist_stats['hhad_dirs']:
            html_parts.append('<h3>HHAD方向历史统计</h3><table class="detail-table"><tr><th>方向</th><th>场次</th><th>命中</th><th>命中率</th></tr>')
            _skip_hhad = 0
            for dir_name, count, hits in hist_stats['hhad_dirs']:
                # 同上: 只展示真实让球方向(让/受让两种标注), 其余(未开盘等)不计入方向统计
                if dir_name not in ('让胜', '让平', '让负', '受让胜', '受让平', '受让负'):
                    _skip_hhad += count
                    continue
                rate = (hits or 0) / count * 100 if count else 0
                html_parts.append(f'<tr><td>{dir_name}</td><td>{count}</td><td>{hits or 0}</td><td>{rate:.0f}%</td></tr>')
            html_parts.append('</table>')
            if _skip_hhad:
                html_parts.append(f'<p><em>另有 {_skip_hhad} 场 HHAD 未开盘/无效方向，不计入方向统计。</em></p>')

        # 最近验证记录
        if hist_stats['recent']:
            html_parts.append('<h3>最近验证记录</h3><table class="detail-table"><tr><th>日期</th><th>场次</th><th>有预测</th><th>HAD命中</th><th>HHAD命中</th><th>比分命中</th><th>HAD率</th></tr>')
            for r in hist_stats['recent']:
                recent_rate = r.get('had_rate')
                recent_rate_text = f'{recent_rate:.0f}%' if recent_rate is not None else 'N/A'
                html_parts.append(f'<tr><td>{r.get("verify_date","")}</td><td>{r.get("total",0)}</td><td>{r.get("has_pred",0)}</td><td>{r.get("had_hits",0)}</td><td>{r.get("hhad_hits",0)}</td><td>{r.get("score_hits",0)}</td><td>{recent_rate_text}</td></tr>')
            html_parts.append('</table>')

    return ''.join(html_parts)


def _verify_single_match(key, result_raw, predictions, verified_matches):
    """Phase4 单场验证: 解析赛果 + 验证预测/投注指南, 结果追加到 verified_matches。

    单场异常由调用方(main)的 try/except 隔离: 抛出即视为跳过, 不计入验证成功。
    """
    result = parse_result(result_raw)

    # ★★★ Ultra 7.7: 检查数据是否可用, 无比分数据时跳过验证 ★★★
    if not result.get('data_available', True):
        print(f"  {key} {result['home']} vs {result['away']} | ⚠️ 赛果数据未获取(API未返回比分), 跳过验证")
        print(f"    → 请稍后重试; 若比赛已结束, 可填写 MANUAL_SCORES 并用 --manual-scores 重跑验证(仅限可靠来源)")
        verified_matches.append({
            'key': key,
            'home': result['home'],
            'away': result['away'],
            'league': result['league'],
            'actual_score': '数据未获取',
            'half_score': 'N/A',
            'actual_had': '数据未获取',
            'actual_hhad': '数据未获取',
            'actual_hf': '',
            'goal_line': result['goal_line'],
            'total_goals': -1,
            'pred_had_dir': predictions.get(key, {}).get('prediction', {}).get('HAD', {}).get('dir', 'N/A') if key in predictions else '无预测',
            'pred_had_odds': None, 'pred_had_conf': None, 'pred_had_p': None,
            'pred_hhad_dir': '', 'pred_hhad_odds': None, 'pred_hhad_conf': None, 'pred_hhad_p': None,
            'pred_top3': '', 'pred_score_main': '', 'pred_market_gl': '',
            'pred_file': '有' if key in predictions else '无',
            'had_hit': None, 'hhad_hit': None, 'score_hit': None, 'hf_hit': None, 'tg_hit': None,
            'pred_hf_combo': '', 'actual_hf': '', 'pred_tg_main': '',
            'source': result.get('source', 'sporttery'),
            'data_available': False,
            # 预测降级归因: 无预测数据时无从判断 → None (旧行/无证据一律 NULL)
            'pred_degraded': _pred_degraded_from_meta((predictions.get(key) or {}).get('meta') or {}),
        })
        return

    if key in predictions:
        v = verify_prediction(predictions[key], result)
        v['key'] = key
        v['source'] = result.get('source', 'sporttery')
        v['match_date'] = (result.get('match_date')
                           or ((predictions.get(key) or {}).get('meta') or {}).get('match_date')
                           or '')
        # 预测降级归因 (degraded 语义): 仅在有明确降级证据时写入, 否则 NULL
        v['pred_degraded'] = _pred_degraded_from_meta(
            (predictions.get(key) or {}).get('meta') or {})
        # 旧四档参考与 PDF 主推分开验证；旧四档不是当前方案 B 投注指南。
        g = verify_bet_guide(predictions[key], result)
        v['guide_level'] = g['level']
        v['guide_market'] = g['guide_market']
        v['guide_bet'] = g['bet']
        v['guide_hit'] = g['hit']
        v['guide_source'] = g['guide_source']
        v['primary_market'] = g['primary_market']
        v['primary_bet'] = g['primary_bet']
        v['primary_hit'] = g['primary_hit']
        verified_matches.append(v)
        had_str = '✓' if v['had_hit'] else ('✗' if v['had_hit'] is False else '-')
        hhad_str = '✓' if v['hhad_hit'] else ('✗' if v['hhad_hit'] is False else '-')
        if g['hit'] is None:
            guide_str = '🚫不买/无数据'
        else:
            guide_str = ('✓' if g['hit'] else '✗') + f" {g['bet']}"
        if g['primary_hit'] is None:
            prim_str = '无'
        else:
            prim_str = ('✓' if g['primary_hit'] else '✗') + f" {g['primary_bet']}"
        print(f"  {key} {v['home']} {v['actual_score']} {v['away']} | "
              f"HAD:{v['pred_had_dir']}→{v['actual_had']} {had_str} | "
              f"HHAD:{v['pred_hhad_dir']}→{v['actual_hhad']} {hhad_str} | "
              f"旧四档[{g['level']}]{guide_str} | PDF主推[{g['primary_market']}]{prim_str}")
    else:
        print(f"  {key} {result['home']} {result['home_score']}-{result['away_score']} {result['away']} | ⚠️ 无预测数据")
        half_score = (f"{result['half_home']}-{result['half_away']}"
                      if result.get('half_home') is not None and result.get('half_away') is not None
                      else '')
        verified_matches.append({
            'key': key,
            'home': result['home'],
            'away': result['away'],
            'league': result['league'],
            'actual_score': f"{result['home_score']}-{result['away_score']}",
            'half_score': half_score,
            'actual_had': result['had_result'],
            'actual_hhad': result['hhad_result'],
            'actual_hf': '',
            'goal_line': result['goal_line'],
            'total_goals': result['total_goals'],
            'pred_had_dir': '无预测',
            'pred_had_odds': None,
            'pred_had_conf': None,
            'pred_had_p': None,
            'pred_hhad_dir': '无预测',
            'pred_hhad_odds': None,
            'pred_hhad_conf': None,
            'pred_hhad_p': None,
            'pred_top3': '',
            'pred_score_main': '',
            'pred_market_gl': '',
            'pred_file': '无',
            'had_hit': None,
            'hhad_hit': None,
            'score_hit': None,
            'hf_hit': None,
            'tg_hit': None,
            'pred_hf_combo': '',
            'actual_hf': '',
            'pred_tg_main': '',
            'actual_tg': '',
            'had_odds': result['had_odds'],
            'source': result.get('source', 'sporttery'),
            'match_date': result.get('match_date'),
        })


def main():
    print("=" * 60)
    print("【赛果验证脚本 Ultra 7.11】")
    print(f"输入: {INPUT}")
    print("=" * 60)

    # Phase 1: 解析输入
    match_keys, date_range = parse_input(INPUT)
    print(f"\n[Phase1] 解析输入: match_keys={match_keys}, date_range={date_range}")

    # Phase 2: 从sporttery比分直播API获取赛果 (Ultra 7.11: 主数据源)
    # 历史批次(非今日): 直播页与500按"周X编号"索引, 会错配到本周同编号场次;
    # 此类验证只信官方按日期返回的终局赛果, 避免污染回归库。
    _target_day = (datetime.strptime(date_range[0], '%Y-%m-%d') + timedelta(days=3)).strftime('%Y-%m-%d')
    _historical = _target_day < datetime.now().strftime('%Y-%m-%d')
    print("\n[Phase2] 从sporttery比分直播(zqbfzb)获取赛果(优先)...")
    results_zqbfzb = {} if _historical else fetch_zqbfzb_results(match_keys)
    if _historical:
        print("  [历史批次] 跳过直播页匹配, 仅使用官方按日期赛果")
    print(f"  zqbfzb获取到 {len(results_zqbfzb)} 场比赛赛果")

    # 从sporttery赛果API获取补充数据(赔率/goalLine/winFlag)
    print("\n  从sporttery赛果API获取赔率补充...")
    results_sporttery = fetch_match_results(date_range)

    # 500.com fallback: 境外 runner 访问体彩 API 失败时, 用 500.com 同批次日期
    # 完场页兜底; 历史批次也适用 (按开盘日 ?e=YYYY-MM-DD 精确取当日竞彩场次)。
    need_500 = [k for k in match_keys
                if not (results_sporttery.get(k)
                        and ':' in (results_sporttery[k].get('sectionsNo999') or ''))]
    if not _historical:
        need_500 = [k for k in need_500
                    if k not in results_zqbfzb
                    or ':' not in results_zqbfzb[k].get('sectionsNo999', '')]
    results_500 = {}
    if need_500:
        print(f"\n  500.com fallback: {len(need_500)}场待补, 尝试500.com (date={_target_day})...")
        results_500 = fetch_500_results(need_500, date=_target_day)
        print(f"  500.com获取到 {len(results_500)} 场比赛赛果")

    # 合并: zqbfzb比分(优先) + sporttery赔率/goalLine + 500.com fallback
    target_results = {}
    for key in match_keys:
        zq = results_zqbfzb.get(key)
        sport = results_sporttery.get(key)
        r500 = results_500.get(key)

        if _historical:
            if sport and ':' in (sport.get('sectionsNo999') or ''):
                merged = sport.copy()
                merged['source'] = 'sporttery(历史终局)'
                target_results[key] = merged
            elif r500:
                target_results[key] = r500
            continue
        if zq and ':' in zq.get('sectionsNo999', ''):
            # zqbfzb有比分 — 以zqbfzb为主, 补充sporttery的goalLine/赔率
            merged = zq.copy()
            if sport:
                # 补充zqbfzb缺失的字段: goalLine, winFlag, 终赔
                if not merged.get('goalLine') and sport.get('goalLine'):
                    merged['goalLine'] = sport['goalLine']
                if not merged.get('h') and sport.get('h'):
                    merged['h'] = sport['h']
                    merged['d'] = sport.get('d', '')
                    merged['a'] = sport.get('a', '')
            merged['source'] = 'zqbfzb' + ('+sporttery' if sport else '')
            target_results[key] = merged
        elif r500 and sport:
            # zqbfzb无比分, 500.com有 — 合并500.com比分 + sporttery赔率
            merged = sport.copy()
            merged['sectionsNo999'] = f"{r500['home_score']}:{r500['away_score']}"
            # 500 半场缺失时不得拼成 "None:None"; 保留 sporttery 原半场字段(通常为空→NULL)
            if r500.get('half_home') is not None and r500.get('half_away') is not None:
                merged['sectionsNo1'] = f"{r500['half_home']}:{r500['half_away']}"
            merged['winFlag'] = 'H' if r500['home_score'] > r500['away_score'] else ('D' if r500['home_score'] == r500['away_score'] else 'A')
            merged['source'] = '500.com+sporttery'
            target_results[key] = merged
        elif r500:
            target_results[key] = r500
        elif zq and sport:
            # zqbfzb无比分但有比赛信息, 合并sporttery
            merged = sport.copy()
            merged['source'] = 'zqbfzb+sporttery(无比分)'
            target_results[key] = merged
        elif zq:
            target_results[key] = zq
        elif sport:
            target_results[key] = sport

    # ★★★ Ultra 7.7: 应用手动比分覆盖 (仅显式开启, API未返回比分时使用已验证的真实比分) ★★★
    for key, manual_score in _active_manual.items():
        if key in target_results:
            rdata = target_results[key]
            existing_score = rdata.get('sectionsNo999', '')
            if ':' not in existing_score:
                # API未返回比分, 使用手动比分
                rdata['sectionsNo999'] = manual_score
                parts = manual_score.split(':')
                h, a = int(parts[0]), int(parts[1])
                rdata['winFlag'] = 'H' if h > a else ('D' if h == a else 'A')
                rdata['source'] = rdata.get('source', 'sporttery') + '+手动验证'
                print(f"  ⚠️ {key}: API无比分, 使用手动验证比分 {manual_score}")

    print(f"\n  合并完成: {len(target_results)} 场比赛")
    for key, rdata in target_results.items():
        src = rdata.get('source', 'sporttery')
        score = rdata.get('sectionsNo999', '')
        if not score and 'home_score' in rdata:
            score = f"{rdata['home_score']}:{rdata['away_score']}"
        print(f"    {key}: {rdata.get('homeTeam','')} {score} {rdata.get('awayTeam','')} [{src}]")

    if not target_results:
        print("\n  ⚠️ 未获取到任何比赛赛果!")
        return

    # Phase 3: 加载预测文件
    print("\n[Phase3] 加载预测文件...")
    predictions = load_predictions(match_keys, target_results)
    print(f"  加载到 {len(predictions)} 场预测数据")
    if len(predictions) == 0:
        print("  ⚠️ 无预测数据(本次仅获取赛果,不进行验证)")
        print("  预测文件目录:", PREDICTIONS_DIR)
        if os.path.exists(PREDICTIONS_DIR):
            files = [f for f in os.listdir(PREDICTIONS_DIR) if f.startswith('pred_')]
            print("  可用预测文件:", files)

    # Phase 4: 验证预测
    print("\n[Phase4] 验证预测...")
    verified_matches = []
    # 单场异常隔离: 单场失败不中断整批, 记录跳过原因并在批次汇总中可见;
    # 被跳过的场次不计入验证成功(不写入 verified_matches)。
    skipped_errors = []
    for key, result_raw in target_results.items():
        try:
            _verify_single_match(key, result_raw, predictions, verified_matches)
        except Exception as e:
            import traceback as _tb
            summary = str(e)[:120]
            print(f"  [错误] 验证场次 {key} 失败(已跳过): {type(e).__name__}: {summary}")
            print(f"          {_tb.format_exc().splitlines()[-2:]}")
            skipped_errors.append({'key': key, 'error_type': type(e).__name__,
                                   'summary': summary})
    if skipped_errors:
        _skip_detail = '; '.join(
            f"{s['key']}({s['error_type']}: {s['summary']})" for s in skipped_errors)
        print(f"  ⚠️ 本批次因异常跳过 {len(skipped_errors)} 场(未计入验证成功): {_skip_detail}")

    # M13: 赛果未获取的占位记录不参与统计/入库 —
    # 排除后不污染命中率(total=分母), 不将 total_goals=-1 计入均值, 不伪造0-0入库
    valid_matches = [v for v in verified_matches
                     if v.get('data_available', True) and v.get('actual_score') != '数据未获取']
    skipped_no_data = len(verified_matches) - len(valid_matches)
    verified_matches = valid_matches
    if skipped_no_data:
        print(f"  ⚠️ 已排除 {skipped_no_data} 场赛果未获取的占位记录(不参与统计/入库)")

    # 统计
    total = len(verified_matches)
    has_pred = [v for v in verified_matches if v['pred_file'] != '无']
    # Ultra 13.5: 命中率分母按各玩法有效预测数 (had_hit=None 的未开盘/无方向场次不计入)
    had_denom = [v for v in has_pred if v.get('had_hit') is not None]
    hhad_denom = [v for v in has_pred if v.get('hhad_hit') is not None]
    had_hits = sum(1 for v in had_denom if v['had_hit'])
    hhad_hits = sum(1 for v in hhad_denom if v['hhad_hit'])
    score_denom = [v for v in has_pred if v.get('score_hit') is not None]
    hf_denom = [v for v in has_pred if v.get('hf_hit') is not None]
    tg_denom = [v for v in has_pred if v.get('tg_hit') is not None]
    score_hits = sum(1 for v in score_denom if v['score_hit'])
    hf_hits = sum(1 for v in hf_denom if v['hf_hit'])
    tg_hits = sum(1 for v in tg_denom if v['tg_hit'])
    # 旧四档参考与 PDF 主推分别统计，不把旧四档称为当前投注指南。
    guide_bets = [v for v in has_pred if v.get('guide_hit') is not None]
    guide_hits = sum(1 for v in guide_bets if v['guide_hit'])
    guide_by_level = {}
    for v in guide_bets:
        lv = v.get('guide_level', '?')
        d = guide_by_level.setdefault(lv, {'n': 0, 'hit': 0})
        d['n'] += 1
        if v['guide_hit']:
            d['hit'] += 1
    n_avoid = sum(1 for v in has_pred if v.get('guide_hit') is None)
    # PDF 主推统计: 以最终保存的市场/选项/赛果重算, 不可判定不计入分母。
    primary_candidates = [v for v in has_pred
                          if v.get('pb_option') or v.get('primary_bet')]
    for v in primary_candidates:
        v['primary_hit'] = recompute_primary_hit(v)
    primary_bets = [v for v in primary_candidates if v['primary_hit'] is not None]
    primary_hits = sum(1 for v in primary_bets if v['primary_hit'])
    primary_by_market = {}
    for v in primary_bets:
        mk = v.get('primary_market', '?')
        d = primary_by_market.setdefault(mk, {'n': 0, 'hit': 0})
        d['n'] += 1
        if v['primary_hit']:
            d['hit'] += 1
    stats = {
        'total': total,
        'has_pred': len(has_pred),
        'had_denom': len(had_denom),      # Ultra 13.5: HAD有效预测数(分母)
        'hhad_denom': len(hhad_denom),    # Ultra 13.5: HHAD有效预测数(分母)
        'score_denom': len(score_denom),
        'hf_denom': len(hf_denom),
        'tg_denom': len(tg_denom),
        'had_hits': had_hits,
        'hhad_hits': hhad_hits,
        'score_hits': score_hits,
        'hf_hits': hf_hits,
        'tg_hits': tg_hits,
        'guide_bets': len(guide_bets),
        'guide_hits': guide_hits,
        'guide_avoid': n_avoid,
        'guide_by_level': guide_by_level,
        'primary_bets': len(primary_bets),
        'primary_hits': primary_hits,
        'primary_candidates': len(primary_candidates),
        'primary_unresolved': len(primary_candidates) - len(primary_bets),
        'primary_by_market': primary_by_market,
        # 异常隔离汇总 (仅本次运行, 不写入统计口径)
        'skipped_errors': skipped_errors,
        'skipped_count': len(skipped_errors),
    }

    had_pct = had_hits / len(had_denom) * 100 if had_denom else None
    hhad_pct = hhad_hits / len(hhad_denom) * 100 if hhad_denom else None
    had_pct_text = f'{had_pct:.0f}%' if had_pct is not None else 'N/A'
    hhad_pct_text = f'{hhad_pct:.0f}%' if hhad_pct is not None else 'N/A'
    print(f"\n  统计: 有预测{len(has_pred)}/{total}, HAD命中{had_hits}/{len(had_denom)} ({had_pct_text}), "
          f"HHAD命中{hhad_hits}/{len(hhad_denom)} ({hhad_pct_text}), "
          f"比分命中{score_hits}/{len(score_denom)}, 半全场命中{hf_hits}/{len(hf_denom)}, "
          f"总进球命中{tg_hits}/{len(tg_denom)}")
    if guide_bets:
        _lv_zh = {'draw': '🎯平局直击', 'single': '✅单选', 'cover': '⚠️双选兜底', 'avoid': '🚫避开'}
        _lv_parts = []
        for lv in ('draw', 'single', 'cover'):
            d = guide_by_level.get(lv)
            if d:
                _lv_parts.append(f"{_lv_zh.get(lv, lv)}{d['hit']}/{d['n']}")
        print(f"  🗂 旧四档参考(非当前指南): 命中{guide_hits}/{len(guide_bets)} ({guide_hits/len(guide_bets)*100:.1f}%, 另有🚫避开{n_avoid}场) | " + " ".join(_lv_parts))
    else:
        print(f"  🗂 旧四档参考: 无可验证场次(避开{n_avoid}场)")
    if primary_bets:
        _pm_zh = {'HAD': '✅胜平负', 'HHAD': '🎯让球'}
        _pm_parts = []
        for mk in ('HAD', 'HHAD'):
            d = primary_by_market.get(mk)
            if d:
                _pm_parts.append(f"{_pm_zh.get(mk, mk)}{d['hit']}/{d['n']}")
        print(f"  📌 PDF主推: 命中{primary_hits}/{len(primary_bets)} ({primary_hits/len(primary_bets)*100:.1f}%) | " + " ".join(_pm_parts))

    # Pro 3.0: 高级指标 (计算一次, 供终端输出/HTML报告/数据库复用, 避免三重计算)
    brier_out = calculate_brier_score(verified_matches)
    rps_out = calculate_rps(verified_matches)
    # Ultra 14.0: 统计显著性全面升级 (多基线 + CI + 精确检验 + 效应量 + 功效 + 分层FDR + 配对McNemar)
    def _majority_share(items, field):
        cnt = {}
        for x in items:
            k = x.get(field)
            if k in ('胜', '平', '负', '让胜', '让平', '让负'):
                cnt[k] = cnt.get(k, 0) + 1
        if not cnt:
            return 0.0
        return max(cnt.values()) / sum(cnt.values())

    mcnemar_out = mcnemar_vs_market(verified_matches)
    _had_baselines = {'多数类': _majority_share(had_denom, 'actual_had')}
    if mcnemar_out.get('available'):
        _had_baselines['市场级'] = mcnemar_out['market_rate']
    sig_out = calculate_significance(had_hits, len(had_denom),
                                     baselines=_had_baselines, label='HAD')
    sig_out['stratified'] = stratified_significance(verified_matches)
    sig_out['mcnemar'] = mcnemar_out
    # HHAD 显著性
    sig_out['hhad'] = calculate_significance(
        hhad_hits, len(hhad_denom),
        baselines={'多数类': _majority_share(hhad_denom, 'actual_hhad')}, label='HHAD')
    # 终端输出
    print(f"\n  📊 统计显著性 [HAD]: {sig_out['conclusion']}")
    _ci = sig_out.get('wilson_ci')
    _ci_txt = (f"[{_ci[0]*100:.1f}%, {_ci[1]*100:.1f}%]" if _ci
               else "—（无有效样本）")
    print(f"     95%CI={_ci_txt} 效应量h={sig_out.get('cohens_h', 0):.3f} "
          f"可检出最小差={sig_out.get('power', {}).get('mde_pp')}pp")
    for _bn, _bv in (sig_out.get('baselines') or {}).items():
        print(f"     vs {_bn} {_bv['baseline']*100:.1f}%: z={_bv['z']:.2f} p={_bv['p']:.4f} "
              f"{'显著' if _bv['significant'] else '不显著'}")
    if mcnemar_out.get('available'):
        print(f"     🔁 McNemar vs 市场: {mcnemar_out['conclusion']}")
    elif mcnemar_out.get('note'):
        print(f"     🔁 McNemar vs 市场: {mcnemar_out['note']}")
    for _grp in sig_out.get('stratified') or []:
        _sig_raw = sum(1 for x in _grp['items'] if x['significant_raw'])
        _sig_adj = sum(1 for x in _grp['items'] if x['significant_adj'])
        print(f"     分层[{_grp['label']}] {_grp['m']}组: 未校正显著{_sig_raw}组 → FDR校正后{_sig_adj}组 "
              f"(族错误率{_grp['fwer']:.0%})")
    print(f"  📊 统计显著性 [HHAD]: {sig_out['hhad']['conclusion']}")
    # Ultra 17.0: 四指标基准技能分 + 时间趋势
    skill_out = metric_skill_analysis(
        verified_matches,
        market_hit=(mcnemar_out.get('market_rate') if mcnemar_out.get('available') else None),
        market_model_hit=(mcnemar_out.get('model_rate') if mcnemar_out.get('available') else None),
        market_n=(mcnemar_out.get('n_matched') if mcnemar_out.get('available') else None))
    if skill_out.get('available'):
        _ov = skill_out['overall']
        print(f"  [Ultra17.0] HAD技能: {_ov['had_hit_rate']*100:.1f}% "
              f"vs 多数类 {_ov['majority_baseline']*100:.1f}% ({_ov['had_delta_majority_pp']:+.1f}pp)"
              + (f" vs 市场 {_ov['market_hit_rate']*100:.1f}% "
                 f"(配对n={_ov.get('market_n')}, {_ov['had_delta_market_pp']:+.1f}pp)"
                 if _ov.get('market_hit_rate') is not None else ''))
        if _ov.get('hhad_hit_rate') is not None:
            print(f"  [Ultra17.0] HHAD技能: {_ov['hhad_hit_rate']*100:.1f}% "
                  f"vs 多数类 {_ov['hhad_majority']*100:.1f}% ({_ov['hhad_delta_majority_pp']:+.1f}pp) "
                  f"覆盖率={_ov['hhad_coverage']*100:.0f}%")
        print(f"  [Ultra17.0] RPS={_ov['rps']} RPSS: 气候={_ov['rpss_clim']} 均匀={_ov['rpss_uniform']}")
        print(f"  [Ultra17.0] macro-F1={_ov['macro_f1']} vs 多数类基准={_ov['macro_f1_majority_baseline']} "
              f"结构上限={_ov['macro_f1_ceiling']} 达成率={_ov['macro_f1_ceiling_ratio']*100:.0f}% "
              f"零预测类={_ov['zero_pred_classes']}")
        for _k, _dv in (skill_out.get('trend', {}).get('deltas') or {}).items():
            print(f"  [Ultra17.0] 趋势 {_k}: {_dv['first']} → {_dv['second']} "
                  f"({_dv['delta']:+.4f}) {_dv['direction']}")
    bet_ms = [v for v in verified_matches if ((v.get('roi') or {}).get('bet') or 0) > 0]
    t_bet = sum((v.get('roi') or {}).get('bet', 0) for v in bet_ms)
    t_ret = sum((v.get('roi') or {}).get('return', 0) for v in bet_ms)
    cum_roi_out = (t_ret / t_bet * 100) if t_bet > 0 else None
    calib_out = calibrate_confidence(verified_matches)
    # Ultra 6.1 / 19.0: 高级验证模型 (校准含累计口径)
    _cal_exclude = None
    _m_cal = re.match(r'(\d{4}-\d{2}-\d{2})', INPUT)
    if _m_cal:
        _cal_exclude = _m_cal.group(1)
    _cal_hist = load_calibration_history(exclude_date=_cal_exclude)
    cal_analysis = calibration_analysis(verified_matches, history=_cal_hist)
    conf_matrix = confusion_matrix_analysis(verified_matches)
    conf_strat = confusion_matrix_stratified(verified_matches)
    boot_ci = bootstrap_confidence_interval(had_hits, len(had_denom))
    # Ultra 15.0: 指标级 Bootstrap (整场重采样, 保持概率向量完整)
    boot_metrics = bootstrap_metrics(verified_matches)
    if boot_metrics.get('available'):
        boot_ci['metrics'] = boot_metrics['metrics']
    logistic_factors = logistic_factor_analysis(verified_matches)
    bayes_overall = bayesian_hit_rate(had_hits, len(had_denom))
    # 使用输入日期(开盘日)作为报告日期, 而非比赛实际日期。
    # ROI 日期曲线与比赛日聚类必须先取得该字段。
    input_date_match = re.match(r'(\d{4}-\d{2}-\d{2})', INPUT)
    if input_date_match:
        date_str = input_date_match.group(1)
    elif re.fullmatch(r'\d{6}', str(INPUT).strip()):
        # 流水线传入 6 位编号日期 (YYMMDD, 如 261221) 即开盘日;
        # 不能再回退到 date_range[0] (开盘日前 3 天的抓取窗口起点) 造成日期错位。
        try:
            date_str = datetime.strptime(str(INPUT).strip(), '%y%m%d').strftime('%Y-%m-%d')
        except ValueError:
            date_str = None
    else:
        date_str = None
    if not date_str:
        match_dates = sorted(set(r.get('matchDate', '') for r in target_results.values() if r.get('matchDate')))
        date_str = match_dates[0] if match_dates else (date_range[0] if date_range else time.strftime('%Y-%m-%d'))
    for v in verified_matches:
        v.setdefault('verify_date', date_str)

    # Ultra 18.0: 本批ROI + 主推方向校准
    roi_out = betting_roi_analysis(verified_matches)
    primary_out = primary_direction_analysis(verified_matches)
    # Ultra 20.0: xG/λ 质量评估 (赛前滚动统计重算 λ, 与真实进球对比)
    xg_out = xg_lambda_analysis(verified_matches)
    kelly_out = roi_out.get('kelly') or verify_kelly_bets(verified_matches)
    if (roi_out.get('had') or {}).get('available'):
        cum_roi_out = roi_out['had']['roi'] * 100

    print(f"  [Pro3.0] Brier分数: {brier_out.get('brier')} ({brier_out.get('interpretation')})")
    if brier_out.get('decomposition'):
        _bd = brier_out['decomposition']
        print(f"  [Ultra16.0] Brier口径: multiclass={brier_out.get('brier_multi')} "
              f"binary(legacy)={brier_out.get('brier_binary')}")
        print(f"  [Ultra16.0] BSS: 气候基准={brier_out.get('bss_clim')} "
              f"均匀基准={brier_out.get('bss_uniform')} (BS_clim={brier_out.get('bs_clim')})")
        print(f"  [Ultra16.0] Murphy分解: REL={_bd.get('reliability')} "
              f"RES={_bd.get('resolution')} UNC={_bd.get('uncertainty')}")
        if brier_out.get('hhad_brier') is not None:
            print(f"  [Ultra16.0] HHAD Brier={brier_out.get('hhad_brier')} "
                  f"BSS={brier_out.get('hhad_bss')}")
    print(f"  [Ultra6.0] RPS分数: {rps_out.get('rps')} | Log Loss: {rps_out.get('log_loss')} ({rps_out.get('interpretation')})")
    print(f"  [Ultra6.0] 统计显著性: {sig_out.get('conclusion')}")
    print(f"  [Ultra6.1] 校准分析: {cal_analysis.get('interpretation')}")
    print(f"  [Ultra6.1] 混淆矩阵: {conf_matrix.get('interpretation')}")
    # Ultra 12.0: 混淆结构明细 (macro/weighted F1 + 混淆对排名 + 零预测类)
    if conf_matrix.get('zero_pred_classes'):
        print(f"  [Ultra12.0] ⚠零预测类: {'/'.join(conf_matrix['zero_pred_classes'])} (召回率0%)")
    for item in conf_matrix.get('confusion_ranking', []):
        print(f"  [Ultra12.0] 混淆对 预测{item['pred']}→实际{item['actual']}: "
              f"{item['count']}次 ({item['share_of_errors_pct']:.1f}%的错误) — {item['meaning']}")
    print(f"  [Ultra6.1] Bootstrap CI: {boot_ci.get('interpretation')}")
    _bm = (boot_ci.get('metrics') or {})
    if _bm:
        _pct = boot_ci.get('percentile') or (0, 0)
        _wil = boot_ci.get('wilson') or (0, 0)
        print(f"  [Ultra15.0] CI方法对比: percentile[{_pct[0]*100:.1f}%,{_pct[1]*100:.1f}%] "
              f"BCa[{boot_ci.get('ci_lower', 0)*100:.1f}%,{boot_ci.get('ci_upper', 0)*100:.1f}%] "
              f"Wilson[{_wil[0]*100:.1f}%,{_wil[1]*100:.1f}%] (z0={boot_ci.get('z0')}, a={boot_ci.get('acceleration')})")
        _NAMES = {'had_hit_rate': 'HAD命中率', 'hhad_hit_rate': 'HHAD命中率',
                  'rps': 'RPS', 'log_loss': 'LogLoss', 'brier': 'Brier',
                  'macro_f1': 'macroF1', 'roi': 'ROI'}
        for _k, _mv in _bm.items():
            _b = _mv['bca']
            if _k in ('had_hit_rate', 'hhad_hit_rate', 'macro_f1', 'roi'):
                print(f"  [Ultra15.0] {_NAMES.get(_k, _k)}: {_mv['mean']*100:.1f}% "
                      f"BCa95%CI=[{_b[0]*100:.1f}%,{_b[1]*100:.1f}%]")
            else:
                print(f"  [Ultra15.0] {_NAMES.get(_k, _k)}: {_mv['mean']:.4f} "
                      f"BCa95%CI=[{_b[0]:.4f},{_b[1]:.4f}]")
    print(f"  [Ultra6.1] 贝叶斯估计: {bayes_overall.get('interpretation')}")
    print(f"  [Ultra6.1] 因子分析: {logistic_factors.get('interpretation')}")
    _lr = logistic_factors.get('lr_test') or {}
    if _lr:
        print(f"  [Ultra18.0] 因子整体LR: chi2={_lr.get('lr_stat')} df={_lr.get('df')} "
              f"p={_lr.get('p')} → "
              f"{'整体显著' if _lr.get('significant') else '整体不显著'}; "
              f"显著因子={logistic_factors.get('significant_factors') or '无'}")
    if roi_out.get('available'):
        for _label, _key in (('HAD', 'had'), ('PDF主推', 'primary'), ('四档引导', 'guide')):
            _r = roi_out.get(_key) or {}
            if not _r.get('available'):
                continue
            _rc = _r.get('roi_ci95')
            _rc_txt = (f"[{_rc[0]*100:+.1f}%,{_rc[1]*100:+.1f}%]" if _rc
                       else "N/A（有效比赛日不足）")
            print(f"  [Ultra18.0] ROI[{_label}]: {_r['roi']*100:+.2f}% "
                  f"(净{_r['net']:+.2f}注, 最大回撤{_r['max_drawdown']:.2f}, "
                  f"CI{_rc_txt}, n={_r['n']}, 比赛日={_r.get('n_days', 0)})")
    if primary_out.get('available'):
        print(f"  [Ultra18.0] 主推方向: {primary_out.get('interpretation')}")
    if mcnemar_out.get('rps_model') is not None:
        _rci = mcnemar_out['rps_delta_ci95']
        print(f"  [Ultra18.0] 市场配对RPS: 模型={mcnemar_out['rps_model']} "
              f"市场={mcnemar_out['rps_market']} 差={mcnemar_out['rps_delta']:+.6f} "
              f"RPSS={mcnemar_out['rpss_vs_market']} "
              f"CI[{_rci[0]:+.4f},{_rci[1]:+.4f}] "
              f"{'(显著)' if mcnemar_out.get('rps_significant') else '(不显著)'} "
              f"n={mcnemar_out['n_matched']} 日期排除={mcnemar_out.get('date_rejected', 0)}")
    if xg_out.get('available'):
        print(f"  [Ultra20.1] xG/λ质量: NLL={xg_out['nll']:.4f} MAE={xg_out['mae']:.4f} "
              f"bias={xg_out['bias']:+.4f} RPS={xg_out['rps']:.4f} n={xg_out['n']} "
              f"(真实xG {xg_out['real_n']} / "
              f"proxy占位符(非真实Understat) {xg_out['proxy_n']})")
        print(f"  [Ultra20.1] bias 主{xg_out['bias_home']:+.3f} / 客{xg_out['bias_away']:+.3f} | "
              f"水平{xg_out['level_bias']:+.3f} 倾角{xg_out['tilt_bias']:+.3f} | "
              f"HA均值{xg_out['home_adv_mean']:.3f} (中性口径 bias={xg_out['bias_neutral']:+.4f})")
        print(f"  [Ultra20.1] λ均值: 主{xg_out['lam_mean_home']:.2f} vs 实际{xg_out['goals_mean_home']:.2f} | "
              f"客{xg_out['lam_mean_away']:.2f} vs 实际{xg_out['goals_mean_away']:.2f}")
        print(f"  [Ultra20.1] {xg_out.get('note')}")
    else:
        print(f"  [Ultra20.1] xG/λ质量: {xg_out.get('note')}")
    roi_str = f"{cum_roi_out:+.1f}%" if cum_roi_out is not None else "N/A"
    print(f"  [Pro3.0] 本批 HAD ROI(固定1单位): {roi_str} (投注{len(bet_ms)}场)")
    print(f"  [Pro3.0] 置信度校准: {calib_out.get('summary', '无数据')}"
          f" (星级口径 HAD={PRED_HAD_STAR_CALIBER}/HHAD={PRED_HHAD_STAR_CALIBER})")
    # Ultra 19.0: 校准显著性 / 分层 / 重校准
    if cal_analysis.get('available'):
        _csl = cal_analysis.get('slope') or {}
        _chl = cal_analysis.get('hl') or {}
        print(f"  [Ultra19.0] 校准检验: ECE={cal_analysis.get('ece')} "
              f"等频ECE={cal_analysis.get('ece_adaptive')} "
              f"斜率={_csl.get('slope')}(z={_csl.get('slope_z')}) "
              f"SpiegelhalterZ={cal_analysis.get('spiegelhalter_z')} "
              f"HL p={_chl.get('p')} "
              f"{'⚠整体显著偏离' if cal_analysis.get('calibration_significant') else '整体校准良好'}")
        for _t in cal_analysis.get('tiers') or []:
            print(f"  [Ultra19.0] 置信度档 {_t['level']}: 预测{_t['mean_pred']*100:.1f}% "
                  f"实际{_t['actual_rate']*100:.1f}% 偏差{_t['gap']*100:+.1f}pp "
                  f"CI[{_t['ci95'][0]*100:.0f}%,{_t['ci95'][1]*100:.0f}%] "
                  f"n={_t['n']} {'(显著)' if _t.get('significant') else ''}")
        _pc = (cal_analysis.get('per_class') or {}).get('平') or {}
        if _pc:
            print(f"  [Ultra19.0] 平局概率校准: 预测{_pc.get('mean_pred',0)*100:.1f}% "
                  f"实际{_pc.get('actual_rate',0)*100:.1f}% "
                  f"偏差{_pc.get('gap',0)*100:+.1f}pp (类别ECE={_pc.get('ece')})")
        _rec = cal_analysis.get('recalibration') or {}
        if _rec.get('available'):
            print(f"  [Ultra19.0] 重校准: {_rec.get('reason')} "
                  f"(CV ECE {_rec.get('cv_ece_raw')}→{_rec.get('cv_ece_recal')})")
        _cc = cal_analysis.get('conf_calibrator') or {}
        if _cc.get('available'):
            print(f"  [Ultra19.0] 预测端校准器校验: {_cc.get('interpretation')}")
        _cum = cal_analysis.get('cumulative') or {}
        if _cum.get('available'):
            print(f"  [Ultra19.0] 累计校准(含历史): n={_cum.get('n')} "
                  f"ECE={_cum.get('ece')} 分档ECE={_cum.get('tier_ece')}")
        for _a in cal_analysis.get('alerts') or []:
            print(f"  [Ultra19.0] {'⚠' if _a.get('level') == 'warning' else 'ℹ'} {_a.get('message')}")
    if kelly_out:
        print(f"  [Pro3.0] Kelly验证: 投注{kelly_out.get('total_stake')}% 收益{kelly_out.get('total_return')}% ROI={kelly_out.get('roi')}%")
    else:
        print(f"  [Pro3.0] Kelly验证: 无value投注数据")

    # Phase 5: 生成PDF报告 (手机阅读优化, 不再输出HTML)
    print("\n[Phase5] 生成PDF报告 (手机阅读优化版)...")

    # 回归分析文本
    lessons_html = generate_lessons(verified_matches, stats)
    lessons_text = re.sub(r'<[^>]+>', '', lessons_html)
    # 异常跳过必须在报告/日志可见: 同步写入 lessons(verify_stats) 与终端汇总
    if skipped_errors:
        lessons_text += (f"\n⚠️ 本批次因异常跳过 {len(skipped_errors)} 场(未计入验证成功): "
                         f"{_skip_detail}")

    # 先入库, 再获取历史数据(含本次)
    init_db()
    save_to_db(verified_matches, stats, date_str, lessons_text, brier_result=brier_out,
               sig_result=sig_out, boot_result=boot_ci, skill_result=skill_out,
               roi_result=roi_out, primary_result=primary_out,
               factor_result=logistic_factors, calibration_result=cal_analysis,
               xg_result=xg_out)
    hist_stats = get_historical_stats()

    # Ultra 6.1: CUSUM模型漂移检测 (使用历史统计)
    cusum_out = None
    cusum_rps = None
    if hist_stats and hist_stats.get('recent'):
        cusum_out = cusum_drift_detection(hist_stats['recent'])
        print(f"  [Ultra8.0] CUSUM漂移: {cusum_out.get('interpretation')}")
        # Ultra 18.0: RPS(CUSUM) 作为 proper score 主信号
        cusum_rps = cusum_metric_drift(hist_stats['recent'], metric='rps')
        if cusum_rps.get('available'):
            print(f"  [Ultra18.0] {cusum_rps.get('interpretation')}")

    # Ultra 18.0: 输出预测端可读的技能状态快照 (运行时产物, 不提交)
    write_skill_state({
        'generated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'verify_date': date_str,
        'n_verified': len(verified_matches),
        'skill': (skill_out.get('overall') if skill_out.get('available') else None),
        'bayes': bayes_overall,
        'market': (mcnemar_out if mcnemar_out.get('available') else None),
        'roi': {k: roi_out.get(k) for k in ('had', 'primary', 'guide')},
        'primary': primary_out,
        'factors': {'lr_test': logistic_factors.get('lr_test'),
                    'n_significant': logistic_factors.get('n_significant'),
                    'significant_factors': logistic_factors.get('significant_factors')},
        'calibration': {
            'n': cal_analysis.get('n'),
            'ece': cal_analysis.get('ece'),
            'ece_adaptive': cal_analysis.get('ece_adaptive'),
            'reliable': cal_analysis.get('reliable'),
            'signal': cal_analysis.get('calibration_significant'),
            'tier_ece': cal_analysis.get('tier_ece'),
            'high_conf_gap': ({t['level']: t for t in (cal_analysis.get('tiers') or [])}
                              .get('高(4.0+)') or {}).get('gap'),
            'draw_gap': (cal_analysis.get('draw') or {}).get('gap'),
            'slope': (cal_analysis.get('slope') or {}).get('slope'),
            'hl_p': (cal_analysis.get('hl') or {}).get('p'),
            'recal_deploy': (cal_analysis.get('recalibration') or {}).get('deploy'),
            'alerts': cal_analysis.get('alerts'),
        },
        'cusum_hit': cusum_out,
        'cusum_rps': cusum_rps,
        'xg': xg_out,
    })

    # 生成报告HTML字符串 (仅用于PDF解析, 不保存到文件)
    html = generate_html_report(verified_matches, stats, date_str,
                                brier_result=brier_out, calibration=calib_out, kelly_result=kelly_out,
                                cal_analysis=cal_analysis, conf_matrix=conf_matrix,
                                boot_ci=boot_ci, bayes_overall=bayes_overall,
                                logistic_factors=logistic_factors, cusum_out=cusum_out,
                                sig_out=sig_out, rps_out=rps_out, conf_strat=conf_strat,
                                skill_out=skill_out, roi_out=roi_out,
                                primary_out=primary_out, cusum_rps=cusum_rps,
                                xg_out=xg_out)

    # 在报告末尾插入回归分析部分
    regression_html = generate_regression_report(stats, hist_stats, date_str)
    regression_section = f"""
<div class="section">
  <h2><span class="num">06</span> 回归分析与历史数据库</h2>
  {regression_html}
</div>"""
    html = html.replace('</div>\n</body>', regression_section + '\n\n</div>\n</body>')

    # Ultra 8.2: 直接从HTML字符串生成PDF (不保存HTML文件)
    # 验证产物统一输出到 outputs/verify/ (生成物不入库, 见 .gitignore)
    _verify_out_dir = os.path.join(REPORT_DIR, 'outputs', 'verify')
    os.makedirs(_verify_out_dir, exist_ok=True)
    pdf_file = os.path.join(_verify_out_dir, f'verify_{date_str.replace("-","")}.pdf')
    try:
        from gen_verify_pdf import generate_verify_pdf
        generate_verify_pdf(html, pdf_file)
        print(f"  PDF报告已保存: {pdf_file}")
    except Exception as e:
        print(f"  ⚠️ PDF生成异常: {e}")

    # 直观版验证分析报告 (HTML: 命中率圆环+每场对照+命中矩阵+关键洞察)
    # 数据源: verify_history (本场已入库), 与原纯表格PDF并存, 用户指定默认输出
    try:
        from gen_verify_analysis_html import generate as _gen_html_report
        _html_report = _gen_html_report(date_str)
        if _html_report:
            print(f"  直观版报告: {_html_report}")
    except Exception as e:
        print(f"  ⚠️ 直观版报告生成异常: {e}")

    # Phase 6: 回归分析输出
    print("\n[Phase6] 回归分析...")
    print(f"  当次回归分析: HAD {had_hits}/{len(had_denom)}, "
          f"HHAD {hhad_hits}/{len(hhad_denom)}, 比分 {score_hits}/{len(score_denom)}。")

    print(f"\n  ✓ 已入库: {date_str} 共 {total} 场比赛")
    print(f"  回归数据库: {DB_PATH}")

    print("\n" + "=" * 60)
    print("【验证完成】")
    print(f"  PDF报告: {pdf_file}")
    print(f"  数据库: {DB_PATH}")
    print("=" * 60)

    # Phase 7: 模拟投注结算 (Pro 3.4)
    print("\n[Phase7] 模拟投注结算...")
    settle_sim_bets(verified_matches)

    # Phase 8: 预测快照自动结算 (pred_snapshots.db)
    #   验证跑完即结算当前可结算行, 输出结算/跳过/失败摘要; 失败显式打印, 不静默跳过。
    print("\n[Phase8] 预测快照自动结算...")
    try:
        _scripts_dir = os.path.join(_WORKSPACE, 'scripts')
        if _scripts_dir not in sys.path:
            sys.path.insert(0, _scripts_dir)
        from settle_predictions import settle_pending
        _ss = settle_pending(days=14, include_today=True, verbose=True)
        if _ss.get('fetch_error'):
            print(f"  ✗ 自动结算失败: {_ss['fetch_error']}")
        elif _ss.get('failures'):
            print(f"  ✗ 自动结算有 {len(_ss['failures'])} 场失败, 见上方明细")
        else:
            print("  ✓ 自动结算完成")
    except Exception as _e:
        print(f"  ✗ 自动结算未执行: {_e}")




if __name__ == '__main__':
    main()
