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
import json, re, time, os, sys, sqlite3, math, html, uuid
from datetime import datetime, timedelta
import requests
from v215_e2e import stars_to_score, ENGINE_VERSION
from engine.four_tier import classify, _parse_probs

# Phase 2 (架构重构): 取数逻辑迁入 data/ 包，此处委托导入
from data.sporttery import (
    SPORTTERY_RESULT_URL, SPORTTERY_HEADERS,
    ZQBFZB_API_URL, ZQBFZB_LIVE_API_URL, ZQBFZB_HEADERS,
    fetch_match_results, fetch_zqbfzb_results, _fetch_live_score, parse_result,
)
from data.fetch500 import fetch_500_results

# ============================================================
# Phase 0: 用户输入
# ============================================================
# 方式1: 直接指定matchNumStr (如 "周六001-003" 或 "周六001,周六002,周六003")
# 方式2: 日期+编号 (如 "2026-07-22 001,002,003")
# 方式3: 6位日期码+编号 (如 "260731001-003" 或 "260731001,002,003")
# 支持范围展开: "周六001-003" 自动展开为 "周六001,周六002,周六003"
# 统一格式: 预测用 "260801周六001-003", 验证用 "周六001-003"
INPUT = "周二205,周二206,周二207"

# 命令行参数覆盖 (过滤 --manual-scores 等开关, 避免被当作输入)
_CLI_ARGS = [a for a in sys.argv[1:] if not a.startswith('--')]
if _CLI_ARGS:
    INPUT = _CLI_ARGS[0]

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
PRED_HAD_STAR_CALIBER = 'post_swot'
PRED_HHAD_STAR_CALIBER = 'pre_swot'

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


# ============================================================
# 方向标签归一化 (模块级, 供命中判定统一使用)
# ============================================================
# 只做方向末字对齐: 受让胜/让胜→胜, 受让平/让平→平, 受让负/让负→负。
# 仅接受白名单标签; None / 空串 / 非标准标签一律返回 None(不可判定),
# 不做前缀推断、不做模糊匹配, 避免把未知标签猜成某个方向。
_DIR_ALIASES = {
    '胜': '胜', '平': '平', '负': '负',
    '让胜': '胜', '让平': '平', '让负': '负',
    '受让胜': '胜', '受让平': '平', '受让负': '负',
}


def _norm_dir(label):
    """方向标签 → 胜/平/负; 无法归一返回 None(不可判定)。"""
    if not isinstance(label, str):
        return None
    return _DIR_ALIASES.get(label.strip().replace(' ', ''))


def _cmp_dir(pred_label, actual_label):
    """方向命中判定(三态): True 命中 / False 未命中 / None 不可判定。"""
    p = _norm_dir(pred_label)
    a = _norm_dir(actual_label)
    if p is None or a is None:
        return None
    return p == a


def _pred_degraded_from_meta(meta):
    """从预测 meta 提取降级来源标记; 无降级证据时返回 None(不猜测、不填默认值)。"""
    if not isinstance(meta, dict):
        return None
    if meta.get('primary_source_available') is False:
        ps = (meta.get('primary_source') or '').strip()
        return f'primary_source_unavailable:{ps}' if ps else 'primary_source_unavailable'
    return None


def verify_prediction(pred_data, result_data):
    """验证单场预测
    返回验证结果字典
    """
    pred = pred_data['prediction']
    meta = pred_data['meta']

    # 预测的HAD方向
    # 星级口径: HAD.conf 取预测文件 (已过 Phase 5 SWOT 融合, 原值在 conf_old)
    #           → post_swot; HHAD 不受 SWOT 调整 → pre_swot。两者不可互换。
    pred_had = pred.get('HAD', {})
    pred_had_dir = pred_had.get('dir', '')  # 胜/平/负

    # 预测的HHAD方向 (conf 口径 pre_swot, 见上)
    pred_hhad = pred.get('HHAD', {})
    pred_hhad_dir = pred_hhad.get('dir', '')  # 让胜/让平/让负

    # 实际结果
    actual_had = result_data['had_result']
    actual_hhad = result_data['hhad_result']

    # 验证
    # Ultra 13.5: HAD未开盘/无方向时 had_hit=None (不参与命中率统计, 避免误判为未命中)
    _had_valid = pred_had_dir in ('胜', '平', '负')
    if not _had_valid or not actual_had:
        # 无有效预测方向, 或赛果方向缺失 → 不判定 (None), 不写成未命中
        had_hit = None
    else:
        had_hit = pred_had_dir == actual_had
    # Ultra 13.5: HHAD方向归一化 — 受让胜/让胜→胜, 受让平/让平→平, 受让负/让负→负
    # (受让盘(+1)与让盘(-1)的末字才是方向, 直接字符串比较会误判 007 受让胜=让胜)
    # 归一化统一走模块级 _norm_dir; 无法归一的标签返回 None → 判为不可判定(不写成未中)
    _hhad_valid = _norm_dir(pred_hhad_dir) in ('胜', '平', '负')
    if not _hhad_valid or not actual_hhad:
        # 无有效让球方向, 或让球盘/让球赛果缺失 → 不判定 (None), 不写成未命中
        hhad_hit = None
    else:
        hhad_hit = _cmp_dir(pred_hhad_dir, actual_hhad)

    # 比分预测验证 (top3)
    score_pred = pred.get('score', {})
    top3_str = score_pred.get('top3', '')
    _hs = result_data.get('home_score')
    _as = result_data.get('away_score')
    # 比分缺失 → '数据未获取' + score_hit=None (禁止 "None-None"/0 占位)
    actual_score = f"{_hs}-{_as}" if _hs is not None and _as is not None else '数据未获取'

    # 解析top3比分
    top3_scores = re.findall(r'(\d+-\d+):\d+\.\d', top3_str)
    if _hs is None or _as is None:
        score_hit = None
    else:
        score_hit = actual_score in top3_scores if top3_scores else False

    # 总进球验证
    pred_total = score_pred.get('main_dir', '')
    actual_total = result_data['total_goals']
    total_goals_str = str(actual_total)

    # 半全场验证 (Pro 3.2)
    pred_hf = pred.get('half_full') or {}
    pred_hf_main = pred_hf.get('main', '')  # 如 "胜胜(35.2%)"
    # 提取预测组合 (前两个字)
    pred_hf_combo = pred_hf_main[:2] if len(pred_hf_main) >= 2 else ''

    # 计算实际半全场结果 (半场缺失 → 不判定, hf_hit=None, 禁止按 0:0 处理)
    half_home = result_data.get('half_home')
    half_away = result_data.get('half_away')
    actual_hf_combo = ''
    hf_hit = None
    if half_home is not None and half_away is not None and actual_had:
        if half_home > half_away:
            actual_ht = '胜'
        elif half_home == half_away:
            actual_ht = '平'
        else:
            actual_ht = '负'
        actual_ft = actual_had  # 全场结果 = HAD结果
        actual_hf_combo = f"{actual_ht}{actual_ft}"
        hf_hit = pred_hf_combo == actual_hf_combo if pred_hf_combo else False

    # 总进球数验证 (Pro 3.2: 体彩第三种玩法)
    pred_tg = pred.get('total_goals', {})
    pred_tg_main = pred_tg.get('main', '')  # 如 "3球(23.5%)"
    # 提取预测总进球数 (如 "3球" → "3", "7+球" → "7+")
    pred_tg_combo = ''
    if pred_tg_main:
        m = re.match(r'(\d+\+?)球', pred_tg_main)
        if m:
            pred_tg_combo = m.group(1)

    # 计算实际总进球数类别 (总进球缺失 → 不判定, tg_hit=None)
    actual_tg_label = ''
    if actual_total is not None:
        actual_tg_label = '7+' if actual_total >= 7 else str(actual_total)

    tg_hit = (pred_tg_combo == actual_tg_label
              if pred_tg_combo and actual_tg_label else (None if actual_total is None else False))

    # 检查实际总进球数是否在预测Top3中
    pred_tg_top3_str = pred_tg.get('top3', '')
    pred_tg_top3_labels = []
    if pred_tg_top3_str:
        pred_tg_top3_labels = re.findall(r'(\d+\+?)球', pred_tg_top3_str)
    tg_top3_hit = actual_tg_label in pred_tg_top3_labels if pred_tg_top3_labels and actual_tg_label else False

    # Ultra 6.0: 验证cross_market主推方向
    cross_market = pred.get('cross_market', {})
    primary_bet = cross_market.get('primary_bet') if cross_market else None
    if primary_bet:
        pb_option = primary_bet.get('option', '')
        pb_market = primary_bet.get('market', '')
        # 判断主推方向是否命中
        if pb_market == 'HAD':
            pb_dir = pb_option.replace('HAD', '')
            pb_hit = (pb_dir == actual_had) if pb_dir and actual_had else False
        elif pb_market == 'HHAD':
            pb_dir = pb_option.replace('HHAD', '')
            # Ultra 18.0 修复: 让球方向必须归一化 — 预测写"受让胜", 实际可能记"让胜",
            # 二者同为"主队赢盘"; 旧实现用字符串全等, 会把这类命中误判为未中
            # (实测 108 场中 6 场受影响, 主推命中率被低估 5.6pp)
            _p_dir = (pb_dir or '')[-1]
            _a_dir = (actual_hhad or '')[-1]
            pb_hit = bool(_p_dir and _a_dir and _p_dir == _a_dir)
        elif pb_market == 'HAD双选':
            # 双选命中: 任一方向命中即可
            if '胜平' in pb_option:
                pb_hit = actual_had in ('胜', '平')
            elif '平负' in pb_option:
                pb_hit = actual_had in ('平', '负')
            elif '胜负' in pb_option:
                pb_hit = actual_had in ('胜', '负')
            else:
                pb_hit = False
        elif pb_market == 'HHAD双选':
            # 让球双选命中: 实际让球方向末字(胜/平/负)命中任一选中方向 (Ultra 11.32, 修复漏判)
            _hhad_dir = (actual_hhad or '')[-1]  # 受让胜/让胜→胜, 受让平/让平→平, ...
            if '让胜让平' in pb_option:
                pb_hit = _hhad_dir in ('胜', '平')
            elif '让胜让负' in pb_option:
                pb_hit = _hhad_dir in ('胜', '负')
            elif '让平让负' in pb_option:
                pb_hit = _hhad_dir in ('平', '负')
            else:
                pb_hit = False
        else:
            pb_hit = False
    else:
        pb_hit = False

    result = {
        'key': '',
        'home': result_data['home'],
        'away': result_data['away'],
        'league': result_data['league'],
        'actual_score': actual_score,
        # 半场缺失 → '' (入库解析为 NULL), 禁止拼成 "None-None"
        'half_score': (f"{half_home}-{half_away}"
                       if half_home is not None and half_away is not None else ''),
        'actual_had': actual_had,
        'actual_hhad': actual_hhad,
        'actual_hf': actual_hf_combo,
        'actual_tg': actual_tg_label,
        'goal_line': result_data['goal_line'],
        'total_goals': actual_total,
        'pred_had_dir': pred_had_dir,
        'pred_had_odds': pred_had.get('odds', ''),
        'pred_had_conf': pred_had.get('conf', ''),
        'pred_had_p': pred_had.get('p', ''),
        'pred_hhad_dir': pred_hhad_dir,
        'pred_hhad_odds': pred_hhad.get('odds', ''),
        'pred_hhad_conf': pred_hhad.get('conf', ''),
        'pred_hhad_p': pred_hhad.get('p', ''),
        'pred_hf_combo': pred_hf_combo,
        'pred_hf_main': pred_hf_main,
        'pred_tg_main': pred_tg_main,
        'pred_tg_top3': pred_tg.get('top3', ''),
        'pred_top3': top3_str,
        'pred_score_main': score_pred.get('main_dir') or '',
        'pred_market_gl': score_pred.get('market_gl_str') or '',
        'pred_file': pred_data['file'],
        'had_hit': had_hit,
        'hhad_hit': hhad_hit,
        'score_hit': score_hit,
        'hf_hit': hf_hit,
        'tg_hit': tg_hit,
        'tg_top3_hit': tg_top3_hit,
        'had_odds': result_data['had_odds'],
        'pb_hit': pb_hit,
        'pb_option': primary_bet.get('option', '') if primary_bet else '',
        'pb_market': primary_bet.get('market', '') if primary_bet else '',
        'pb_odds': primary_bet.get('odds', 0) if primary_bet else 0,
        'prediction': pred,
        'difficulty': pred.get('difficulty', 0),
        'model_agreement': pred.get('model_agreement', 0),
    }
    # Pro 3.0: 计算单场投注ROI
    result['roi'] = calculate_roi(result)
    return result


def verify_bet_guide(pred_data, result_data):
    """验证投注指南命中 — 四档(主推) + 首推(补充, PDF primary_bet)

    四档主推 (复刻 gen_bet_guide_html 原四档判定):
      🎯 draw   → 买 HAD 平局
      ✅ single → 买 HAD 主推方向
      ⚠️ cover  → 买 HHAD 覆盖项(让负/受让胜)
      🚫 avoid  → 不买 (hit=None, 不计入分母)
    首推补充 (命中率优先 = 预测PDF primary_bet):
      market=HAD  → 买 HAD 胜/平/负
      market=HHAD → 买 HHAD 让胜/让负/受让胜/...

    返回 {level, bet, hit, primary_market, primary_bet, primary_hit}
    """
    pred = pred_data.get('prediction', {})
    meta = pred_data.get('meta', {})
    had = pred.get('HAD', {})
    hh = pred.get('HHAD', {})
    league = meta.get('league', '')
    handicap = hh.get('handicap')
    had_open = had.get('had_open', True)

    actual_had = result_data.get('had_result', '')
    actual_hhad = result_data.get('hhad_result', '')

    # ===== 四档主推 =====
    if not had_open:
        hh_dir = hh.get('dir', '')
        if hh_dir:
            level, bet = 'single', hh_dir
            # 让球盘/让球赛果缺失 → 不判定 (None), 不写成未命中
            # 方向归一化: 受让胜/让胜→胜 (裸字符串比较会把 受让胜 误判为未中)
            hit = _cmp_dir(hh_dir, actual_hhad)
        else:
            level, bet, hit = 'avoid', '', None
    else:
        w, dr, l = _parse_probs(had.get('p', '0/0/0'))
        argmax_p = max(w, dr, l)
        level, _reason, _ds, _dsr, _dv, _dvr = classify(dr, argmax_p, w, l, league)
        if level == 'draw':
            bet = '平'
            hit = _cmp_dir('平', actual_had)
        elif level == 'single':
            bet = had.get('dir', '')
            hit = _cmp_dir(bet, actual_had) if bet else None
        elif level == 'cover':
            if handicap is not None:
                try:
                    bet = '受让胜' if float(handicap) > 0 else '让负'
                except Exception:
                    bet = hh.get('dir', '')
            else:
                bet = hh.get('dir', '')
            # 让球盘/让球赛果缺失 → 不判定 (None), 不写成未命中
            # 方向归一化: 受让胜/让胜→胜 (裸字符串比较会把 受让胜 误判为未中)
            hit = _cmp_dir(bet, actual_hhad) if bet else None
        else:  # avoid
            bet = ''
            hit = None

    # ===== 首推补充 (PDF primary_bet, 命中率优先) =====
    cmb = pred.get('cross_market') or {}
    pb = cmb.get('primary_bet') or {}
    primary_market = pb.get('market', '')
    primary_opt = pb.get('option', '')
    if primary_market == 'HAD':
        primary_bet = primary_opt.replace('HAD', '')
        primary_hit = _cmp_dir(primary_bet, actual_had) if primary_bet else None
    elif primary_market == 'HHAD':
        primary_bet = primary_opt.replace('HHAD', '')
        # 让球盘/让球赛果缺失 → 不判定 (None), 不写成未命中
        # 方向归一化: 受让胜/让胜→胜 (裸字符串比较会把 受让胜 误判为未中)
        primary_hit = _cmp_dir(primary_bet, actual_hhad) if primary_bet else None
    else:
        primary_bet, primary_hit = '', None

    return {'level': level, 'bet': bet, 'hit': hit,
            'primary_market': primary_market, 'primary_bet': primary_bet, 'primary_hit': primary_hit}


# ============================================================
# Phase 4.5: Pro 3.0 高级验证指标
# ============================================================
def calculate_roi(verified_match):
    """计算单场比赛的投注ROI (基于Kelly投注)
    
    如果预测HAD命中: 返回 = (odds - 1) * stake
    如果未命中: 返回 = -stake
    stake使用固定1单位(简化计算)
    """
    pred_odds = verified_match.get('pred_had_odds', 0)
    try:
        pred_odds = float(pred_odds)
    except:
        pred_odds = 0

    if pred_odds <= 0:
        return {'bet': 0, 'return': 0, 'roi': 0, 'profitable': None}

    bet = 1.0  # 固定1单位投注
    if verified_match.get('had_hit'):
        ret = (pred_odds - 1) * bet
        roi = (ret / bet) * 100
    else:
        ret = -bet
        roi = -100.0

    return {
        'bet': bet,
        'return': round(ret, 2),
        'roi': round(roi, 1),
        'profitable': verified_match.get('had_hit', False),
    }


def calibrate_confidence(verified_matches):
    """置信度校准分析 (Pro 3.1: 5星制)
    
    按置信度分为3档校准命中率:
    高 (4.0★+): 应 >= 60%
    中 (2.5-3.5★): 应 >= 45%
    低 (1.0-2.0★): 应 < 50%
    
    返回: {
        'calibration': [
            {'level': '★★★★+', 'total': N, 'hits': N, 'rate': X%, 'expected': '>=60%', 'status': 'good/warn'},
            ...
        ],
        'summary': '...',
    }
    """
    # Pro 3.1: 使用stars_to_score进行分组(兼容旧3星格式)
    conf_groups = {'高(4.0+)': [], '中(2.5-3.5)': [], '低(1.0-2.0)': []}
    for v in verified_matches:
        conf = str(v.get('pred_had_conf', ''))
        score = stars_to_score(conf)
        if score >= 4.0:
            conf_groups['高(4.0+)'].append(v)
        elif score >= 2.5:
            conf_groups['中(2.5-3.5)'].append(v)
        else:
            conf_groups['低(1.0-2.0)'].append(v)

    results = []
    expected_map = {'高(4.0+)': 60, '中(2.5-3.5)': 45, '低(1.0-2.0)': 0}
    label_map = {'高(4.0+)': '★★★★+', '中(2.5-3.5)': '★★~★★★½', '低(1.0-2.0)': '★~★★'}
    for level in ['高(4.0+)', '中(2.5-3.5)', '低(1.0-2.0)']:
        matches = conf_groups[level]
        if not matches:
            continue
        hits = sum(1 for v in matches if v.get('had_hit'))
        rate = hits / len(matches) * 100
        threshold = expected_map[level]
        if level == '低(1.0-2.0)':
            status = 'good' if rate < 50 else 'warn'
        else:
            status = 'good' if rate >= threshold else 'warn'
        # Ultra 19.0: 小样本区间 + 与实际预测概率的偏差
        lo, hi = _wilson_interval(hits, len(matches))
        pred_probs = []
        for v in matches:
            probs = _cal_parse_probs(v.get('pred_had_p', ''))
            d = str(v.get('pred_had_dir') or '')
            if probs and d in _CAL_DIRS:
                pred_probs.append(probs[_CAL_DIRS.index(d)])
        mean_pred = (sum(pred_probs) / len(pred_probs)) if pred_probs else None
        gap = (rate / 100 - mean_pred) if mean_pred is not None else None
        results.append({
            'level': label_map[level], 'total': len(matches), 'hits': hits,
            'rate': round(rate, 1), 'expected': f'>={threshold}%' if threshold > 0 else '<50%',
            'status': status,
            'ci95': [round(lo, 4), round(hi, 4)],
            'mean_pred': round(mean_pred, 4) if mean_pred is not None else None,
            'gap': round(gap, 4) if gap is not None else None,
            'significant': bool(mean_pred is not None and (hi < mean_pred or lo > mean_pred)),
        })

    # 生成摘要
    if not results:
        summary = '无置信度数据，无法校准。'
    else:
        parts = []
        for r in results:
            tag = '达标' if r['status'] == 'good' else '未达标'
            parts.append(f"{r['level']} {r['hits']}/{r['total']}={r['rate']}%({tag})")
        summary = '；'.join(parts)

    # Ultra 19.0: 分档加权校准误差 (只统计有预测概率的档)
    _num_ece = _den_ece = 0.0
    for r in results:
        if r.get('gap') is None:
            continue
        _num_ece += r['total'] * abs(r['gap'])
        _den_ece += r['total']
    tier_ece = round(_num_ece / _den_ece, 4) if _den_ece else None

    return {'calibration': results, 'summary': summary, 'tier_ece': tier_ece}


def calculate_rps(verified_matches):
    """Ranked Probability Score (Ultra 6.0 — 替代二元Brier)
    
    RPS是评估有序多分类(负<平<胜)概率预测的proper scoring rule。
    比二元Brier更准确，因为足球1X2有自然顺序。
    
    RPS = (1/(r-1)) * Σ_{i=1}^{r-1} (Σ_{j=1}^{i} p_j - Σ_{j=1}^{i} a_j)^2
    
    其中r=3(胜/平/负), p_j=预测概率, a_j=实际结果(0或1)
    
    参考: Constantinou & Fenton (2012) [$TRAE_REF](https://ideas.repec.org/a/bpj/jqsprt/v8y2012i1n12.html)
    
    返回: {'rps': float, 'log_loss': float, 'interpretation': str}
    """
    rps_scores = []
    log_loss_scores = []
    
    for v in verified_matches:
        p_str = str(v.get('pred_had_p', ''))
        pred_dir = v.get('pred_had_dir', '')
        if not p_str or not pred_dir or p_str == 'N/A':
            continue
        
        try:
            probs = [float(x.strip().rstrip('%')) / 100 for x in p_str.split('/')]
            if len(probs) != 3 or sum(probs) <= 0:
                continue
            # 字符串概率保留位可能造成总和略偏离1, 先归一化保证 proper scoring rule 口径
            probs = [x / sum(probs) for x in probs]
        except:
            continue

        # 实际结果向量: 胜=[1,0,0], 平=[0,1,0], 负=[0,0,1]
        actual_idx = ['胜', '平', '负'].index(pred_dir) if pred_dir in ['胜','平','负'] else -1
        if actual_idx < 0:
            continue
        
        # 只验证实际命中的方向
        if v.get('had_hit'):
            actual = [0, 0, 0]
            actual[actual_idx] = 1
        else:
            # 未命中，需要找到实际结果
            actual_had = v.get('actual_had', '')
            if actual_had in ['胜', '平', '负']:
                actual = [0, 0, 0]
                actual_idx_actual = ['胜', '平', '负'].index(actual_had)
                actual[actual_idx_actual] = 1
            else:
                continue
        
        # RPS计算: 累积概率差
        rps = 0.0
        for i in range(2):  # r-1=2
            cum_pred = sum(probs[:i+1])
            cum_actual = sum(actual[:i+1])
            rps += (cum_pred - cum_actual) ** 2
        rps /= 2.0  # r-1=2
        rps_scores.append(rps)
        
        # Log Loss: -Σ a_j * log(p_j)
        log_loss = 0.0
        for j in range(3):
            if actual[j] > 0:
                log_loss -= actual[j] * math.log(max(probs[j], 1e-10))
        log_loss_scores.append(log_loss)
    
    if not rps_scores:
        return {'rps': None, 'log_loss': None, 'interpretation': '数据不足'}
    
    avg_rps = sum(rps_scores) / len(rps_scores)
    avg_ll = sum(log_loss_scores) / len(log_loss_scores)
    
    if avg_rps < 0.15:
        interp = '优秀'
    elif avg_rps < 0.20:
        interp = '良好'
    elif avg_rps < 0.25:
        interp = '一般'
    else:
        interp = '需改进'
    
    return {
        'rps': round(avg_rps, 4),
        'log_loss': round(avg_ll, 4),
        'interpretation': interp,
        'n_samples': len(rps_scores),
    }


def _wilson_ci(hits, total, z=1.959964):
    """Wilson 95% 置信区间 (小样本/极端比例比 Wald 更稳健)"""
    if total <= 0:
        return (0.0, 0.0)
    p = hits / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def _exact_binom_sf(k, n, p0):
    """精确二项尾概率 P(X>=k), X~Binomial(n, p0)。n 过大时返回 None 交由正态近似。"""
    if n <= 0:
        return 1.0
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    if n > 5000:
        return None  # 避免大样本长循环, 由调用方回退正态近似
    total = 0.0
    for i in range(k, n + 1):
        total += math.comb(n, i) * (p0 ** i) * ((1 - p0) ** (n - i))
    return min(1.0, max(0.0, total))


def _power_at(n, p0, p1, alpha=0.05):
    """给定 n、基线 p0、备择 p1 时单侧检验的统计功效"""
    if n <= 0:
        return 0.0
    z_alpha = 1.644854  # 单侧 alpha=0.05
    se0 = math.sqrt(p0 * (1 - p0) / n)
    se1 = math.sqrt(p1 * (1 - p1) / n)
    if se1 <= 0:
        return 1.0
    arg = ((p1 - p0) - z_alpha * se0) / se1
    return 0.5 * (1 + math.erf(arg / math.sqrt(2)))


def _min_detectable_effect(n, p0, power=0.8, alpha=0.05):
    """当前样本量在给定功效下可检出的最小提升(绝对概率差)"""
    if n <= 0 or p0 >= 1:
        return None
    lo, hi = p0, 0.999999
    if _power_at(n, p0, hi, alpha) < power:
        return None  # 即使到 100% 也达不到目标功效
    for _ in range(80):
        mid = (lo + hi) / 2
        if _power_at(n, p0, mid, alpha) < power:
            lo = mid
        else:
            hi = mid
    return hi - p0


def calculate_significance(hits, total, baseline=0.333, baselines=None, label='HAD'):
    """统计显著性检验 — Ultra 14.0 全面升级

    A. 多基线: 均匀随机(33.3%) / 多数类 / 市场级, 避免单一弱基线高估成就
    B. 区间估计: Wilson 95% CI + 精确二项检验(正态近似仅作回退)
    C. 效应量 + 功效: Cohen's h、提升pp、当前样本可检出的最小差异(MDE)

    参数:
      hits/total: 命中数/有效样本数
      baseline: 默认基线(向后兼容, 默认 0.333)
      baselines: 额外基线 dict, 如 {'多数类': 0.421, '市场级': 0.52}
      label: 市场标签('HAD'/'HHAD')
    返回:
      {'z_score','p_value','significant','conclusion',
       'hit_rate','baseline','lift_pp','wilson_ci','exact_p','normal_p',
       'cohens_h','baselines','power'}
    """
    out = {
        'label': label, 'hits': hits, 'total': total,
        'z_score': 0, 'p_value': 1.0, 'significant': False,
        'hit_rate': round(hits / total, 4) if total else 0,
        'baseline': baseline, 'lift_pp': 0.0,
        'wilson_ci': (0.0, 0.0), 'exact_p': 1.0, 'normal_p': 1.0,
        'cohens_h': 0.0, 'baselines': {}, 'power': {},
        'conclusion': '',
    }
    if total < 10:
        out['conclusion'] = f'[{label}] 样本量不足({total}<10), 无法判断显著性'
        return out

    p = hits / total
    se = math.sqrt(baseline * (1 - baseline) / total)
    if se == 0:
        out['conclusion'] = f'[{label}] 标准误为0'
        return out

    z = (p - baseline) / se
    normal_p = 0.5 * (1 + math.erf(-z / math.sqrt(2)))
    exact_p = _exact_binom_sf(hits, total, baseline)
    use_exact = exact_p is not None
    p_value = exact_p if use_exact else normal_p
    significant = p_value < 0.05

    wilson_lo, wilson_hi = _wilson_ci(hits, total)
    cohens_h = 2 * math.asin(math.sqrt(p)) - 2 * math.asin(math.sqrt(baseline))

    # 多基线对照
    base_map = {'均匀随机': baseline}
    if baselines:
        base_map.update(baselines)
    base_results = {}
    for name, p0 in base_map.items():
        if not p0 or p0 <= 0 or p0 >= 1:
            continue
        se0 = math.sqrt(p0 * (1 - p0) / total)
        z0 = (p - p0) / se0 if se0 > 0 else 0
        pv0 = 0.5 * (1 + math.erf(-z0 / math.sqrt(2)))
        base_results[name] = {
            'baseline': round(p0, 4), 'z': round(z0, 2),
            'p': round(pv0, 4), 'significant': pv0 < 0.05,
        }

    # 功效分析
    mde = _min_detectable_effect(total, baseline, power=0.8)
    req_n = None
    if p > baseline:
        # 检出当前观测提升所需样本量(80%功效)
        lo, hi = 1, 100000
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if _power_at(mid, baseline, p, 0.05) >= 0.8:
                hi = mid
            else:
                lo = mid
        req_n = hi

    if significant:
        _pf = '<0.0001' if p_value < 0.0001 else f'={p_value:.4f}'
        if p_value < 0.01:
            conclusion = (f'[{label}] 高度显著(p{_pf}), 命中率{p*100:.1f}% '
                          f'高于基线{baseline*100:.1f}% (提升{(p-baseline)*100:+.1f}pp)')
        else:
            conclusion = (f'[{label}] 显著(p{_pf}), 命中率{p*100:.1f}% '
                          f'高于基线{baseline*100:.1f}% (提升{(p-baseline)*100:+.1f}pp)')
    else:
        _pf = '<0.0001' if p_value < 0.0001 else f'={p_value:.4f}'
        conclusion = f'[{label}] 不显著(p{_pf}), 命中率{p*100:.1f}%可能为随机波动'
        if mde is not None and (p - baseline) < mde:
            conclusion += f' (样本不足: n={total} 仅能检出>={mde*100:.1f}pp的提升)'
    # 市场基线告警
    if '市场级' in base_results and not base_results['市场级']['significant']:
        conclusion += '; 注意: 相对市场级基线不显著, 尚不能证明跑赢市场'

    out.update({
        'z_score': round(z, 2), 'p_value': round(p_value, 6),
        'significant': significant, 'lift_pp': round((p - baseline) * 100, 2),
        'wilson_ci': (round(wilson_lo, 4), round(wilson_hi, 4)),
        'exact_p': round(exact_p, 6) if use_exact else None,
        'normal_p': round(normal_p, 6),
        'cohens_h': round(cohens_h, 3),
        'baselines': base_results,
        'power': {
            'mde_pp': round(mde * 100, 2) if mde is not None else None,
            'required_n_80': req_n,
        },
        'conclusion': conclusion,
    })
    return out


def _bh_fdr(pvals):
    """Benjamini-Hochberg FDR 校正, 返回与输入等长的校正 p"""
    m = len(pvals)
    if m == 0:
        return []
    order = sorted(range(m), key=lambda i: pvals[i])
    adj = [1.0] * m
    prev = 1.0
    for rank in range(m, 0, -1):
        i = order[rank - 1]
        val = min(prev, pvals[i] * m / rank)
        adj[i] = min(1.0, val)
        prev = adj[i]
    return adj


def stratified_significance(verified_matches, min_n=10):
    """D. 分层显著性检验 + BH-FDR 多重比较校正 (Ultra 14.0)

    按联赛和置信度星级分层, 每组做二项检验, 再用 Benjamini-Hochberg
    控制错误发现率, 避免"多个分层里挑显著的"假阳性。
    """
    def _tier(v):
        conf = v.get('pred_had_conf', '') or ''
        stars = conf.count('★') + conf.count('☆') * 0.5
        if stars >= 4:
            return '★★★★+'
        if stars >= 3:
            return '★★★'
        if stars >= 2:
            return '★★'
        if stars > 0:
            return '★'
        return '无星级'

    groups = []
    for key, label in [('league', '联赛'), ('conf', '置信度')]:
        buckets = {}
        for v in verified_matches:
            if v.get('had_hit') is None:
                continue
            k = (v.get('league') or '未知') if key == 'league' else _tier(v)
            buckets.setdefault(k, []).append(v)
        items = []
        for k, g in buckets.items():
            n = len(g)
            h = sum(1 for x in g if x['had_hit'])
            if n < min_n:
                continue
            rate = h / n
            se = math.sqrt((1 / 3) * (2 / 3) / n)
            z = (rate - 1 / 3) / se if se > 0 else 0
            pv = 0.5 * (1 + math.erf(-z / math.sqrt(2)))
            items.append({'name': k, 'n': n, 'hits': h,
                          'rate': round(rate, 4), 'p': round(pv, 4)})
        if items:
            adj = _bh_fdr([x['p'] for x in items])
            for x, a in zip(items, adj):
                x['p_adj'] = round(a, 4)
                x['significant_raw'] = x['p'] < 0.05
                x['significant_adj'] = a < 0.05
            items.sort(key=lambda x: x['p'])
            groups.append({'label': label, 'items': items,
                           'm': len(items),
                           'fwer': round(1 - 0.95 ** len(items), 3)})
    return groups


def _shin_probs(odds):
    """Shin 去水法: 从 1X2 赔率还原真实概率(去除庄家抽水与热门-冷门偏差)"""
    inv = [1.0 / o for o in odds]
    S = sum(inv)
    if S <= 1:
        return [x / S for x in inv]
    lo, hi = 0.0, 0.99
    for _ in range(80):
        z = (lo + hi) / 2
        tot = 0.0
        for pv in inv:
            tot += (math.sqrt(z * z + 4 * (1 - z) * (pv * pv) / S) - z) / (2 * (1 - z))
        if tot > 1.0:
            lo = z
        else:
            hi = z
    z = (lo + hi) / 2
    probs = [(math.sqrt(z * z + 4 * (1 - z) * (pv * pv) / S) - z) / (2 * (1 - z)) for pv in inv]
    s = sum(probs)
    return [x / s for x in probs]


def mcnemar_vs_market(verified_matches, odds_db_path=None):
    """E. 配对 McNemar 检验 vs 市场 (Ultra 14.0)

    对同一批比赛比较"模型 argmax 是否正确"与"市场 Shin argmax 是否正确",
    检验二者差异是否显著。这是证明"跑赢市场"而非"跑赢随机"的唯一严格方式。

    匹配策略: 同日期 + 队名模糊(difflib) + 赛果一致性校验(不一致即丢弃),
    仅保留高置信匹配, 避免错配污染检验。
    """
    import os
    import difflib
    if odds_db_path is None:
        odds_db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    'predictions', 'historical_odds.db')
    if not os.path.exists(odds_db_path):
        return {'available': False, 'note': f'未找到 {odds_db_path}'}
    try:
        conn = sqlite3.connect(f'file:{odds_db_path}?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("""SELECT match_date, home_team, away_team, result,
                              sp_had_h h, sp_had_d d, sp_had_a a
                       FROM historical_matches
                       WHERE sp_had_h>1 AND sp_had_d>1 AND sp_had_a>1""")
        hist = [dict(r) for r in cur.fetchall()]
        conn.close()
    except Exception as e:
        return {'available': False, 'note': f'读取赔率库失败: {e}'}

    R2C = {'H': '胜', 'D': '平', 'A': '负'}
    dirs = ['胜', '平', '负']
    # 按主队首字分桶, 缩小模糊匹配范围
    buckets = {}
    for r in hist:
        hn = str(r['home_team']).strip()
        if not hn:
            continue
        buckets.setdefault(hn[0], []).append(r)

    def ratio(a, b):
        return difflib.SequenceMatcher(None, a, b).ratio()

    from datetime import datetime as _dt

    def _as_date(value):
        try:
            return _dt.strptime(str(value)[:10], '%Y-%m-%d').date()
        except Exception:
            return None

    def _rps_at(probs, idx):
        """单场 RPS: 累积概率差的平方和 / 2"""
        cum_p = [probs[0], probs[0] + probs[1]]
        cum_o = [1.0 if idx == 0 else 0.0, 1.0 if idx <= 1 else 0.0]
        return sum((x - y) ** 2 for x, y in zip(cum_p, cum_o)) / 2.0

    b = c_disc = 0          # b=模型对市场错, c=模型错市场对
    n_matched = 0
    model_hits = 0
    market_hits = 0
    date_rejected = 0       # 仅因日期不符被排除的候选场次
    unguarded = 0           # 本地缺日期、无法加护栏的场次
    rps_pairs = []          # (模型RPS, 市场RPS) 配对
    for v in verified_matches:
        if v.get('had_hit') is None:
            continue
        h = str(v.get('home', '')).strip()
        a = str(v.get('away', '')).strip()
        if not h or not a:
            continue
        own_date = _as_date(v.get('match_date') or v.get('verify_date'))
        pool = buckets.get(h[0], [])
        raw_cands = []
        for r in pool:
            sc = ratio(h, str(r['home_team']).strip()) + ratio(a, str(r['away_team']).strip())
            if sc >= 1.5:
                raw_cands.append((sc, r))
        # Ultra 18.0: 日期护栏 — 同一对阵在不同赛季反复出现, 只按队名匹配会把
        # 2026-11 的比赛配到 2026-05 的同名对阵赔率。仅允许同日或次日(凌晨场)。
        cands = []
        for sc, r in raw_cands:
            hist_date = _as_date(r.get('match_date'))
            if own_date and hist_date and not (0 <= (hist_date - own_date).days <= 1):
                continue
            cands.append((sc, r))
        if not cands:
            if raw_cands:
                date_rejected += 1
            continue
        if own_date is None:
            unguarded += 1
        if len(cands) > 1:
            # 同名对手可能多场(主客两回合): 用赛果一致性消歧, 仍不唯一则取最高分
            consistent = [x for x in cands if R2C.get(x[1]['result']) == v.get('actual_had')]
            cands = consistent if consistent else cands
        cands.sort(key=lambda x: -x[0])
        best = cands[0][1]
        try:
            mp = [float(x.strip().rstrip('%')) / 100 for x in str(v.get('pred_had_p', '')).split('/')]
        except Exception:
            continue
        if len(mp) != 3 or max(mp) <= 0 or sum(mp) <= 0:
            continue
        mp = [x / sum(mp) for x in mp]
        model_pred = dirs[mp.index(max(mp))]
        sp = _shin_probs([best['h'], best['d'], best['a']])
        market_pred = dirs[sp.index(max(sp))]
        actual = v.get('actual_had')
        mc = (model_pred == actual)
        mk = (market_pred == actual)
        n_matched += 1
        model_hits += 1 if mc else 0
        market_hits += 1 if mk else 0
        if mc and not mk:
            b += 1
        elif mk and not mc:
            c_disc += 1
        if actual in dirs:
            idx = dirs.index(actual)
            rps_pairs.append((_rps_at(mp, idx), _rps_at(sp, idx)))

    if n_matched < 10:
        return {'available': False, 'note': f'配对样本不足(n={n_matched})',
                'n_matched': n_matched}

    nd = b + c_disc
    if nd == 0:
        pv = 1.0
    else:
        # 精确二项(双侧): 2*P(X<=min(b,c)), X~Binom(nd,0.5)
        k = min(b, c_disc)
        tail = sum(math.comb(nd, i) * (0.5 ** nd) for i in range(0, k + 1))
        pv = min(1.0, 2 * tail)
    statistic = ((abs(b - c_disc) - 1) ** 2 / nd) if nd > 0 else 0.0
    significant = pv < 0.05
    if significant:
        better = '模型' if b > c_disc else '市场'
        conclusion = (f'{better}显著更优 (McNemar p={pv:.4f}, 配对n={n_matched}, '
                      f'模型独对{b}场/市场独对{c_disc}场)')
    else:
        conclusion = (f'模型与市场无显著差异 (McNemar p={pv:.4f}, 配对n={n_matched}, '
                      f'模型独对{b}场/市场独对{c_disc}场)')
    # ---- Ultra 18.0: 配对 RPS 比较 (同一配对子样本) + Bootstrap 区间 ----
    rps_out = {}
    if len(rps_pairs) >= 10:
        import random
        rps_model = sum(p[0] for p in rps_pairs) / len(rps_pairs)
        rps_market = sum(p[1] for p in rps_pairs) / len(rps_pairs)
        diffs = [p[0] - p[1] for p in rps_pairs]
        rng = random.Random(42)
        boots = []
        for _ in range(1000):
            sample = [diffs[rng.randrange(len(diffs))] for _ in range(len(diffs))]
            boots.append(sum(sample) / len(sample))
        boots.sort()
        ci_lo, ci_hi = boots[24], boots[974]
        rps_out = {
            'rps_model': round(rps_model, 6),
            'rps_market': round(rps_market, 6),
            'rps_delta': round(rps_model - rps_market, 6),
            'rpss_vs_market': (round(1 - rps_model / rps_market, 6)
                               if rps_market > 0 else None),
            'rps_delta_ci95': [round(ci_lo, 6), round(ci_hi, 6)],
            'rps_significant': not (ci_lo <= 0 <= ci_hi),
            'rps_model_better_n': sum(1 for d in diffs if d < 0),
            'rps_market_better_n': sum(1 for d in diffs if d > 0),
        }

    return {
        'available': True, 'n_matched': n_matched,
        'model_hits': model_hits, 'market_hits': market_hits,
        'model_rate': round(model_hits / n_matched, 4),
        'market_rate': round(market_hits / n_matched, 4),
        'b_model_only': b, 'c_market_only': c_disc,
        'statistic': round(statistic, 3), 'p_value': round(pv, 4),
        'significant': significant, 'conclusion': conclusion,
        'date_rejected': date_rejected, 'date_unguarded': unguarded,
        **rps_out,
    }



# ============================================================
# Ultra 6.1: 高级验证数学模型
# ============================================================

def _betacf(a, b, x, n_iter=300):
    """不完全Beta函数的连分式展开 (Lentz算法) — 数值稳定"""
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < 1e-300:
        d = 1e-300
    d = 1.0 / d
    h = d
    for k in range(1, n_iter + 1):
        m2 = 2 * k
        aa = k * (b - k) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-300:
            d = 1e-300
        c = 1.0 + aa / c
        if abs(c) < 1e-300:
            c = 1e-300
        d = 1.0 / d
        h *= d * c
        aa = -(a + k) * (qab + k) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-300:
            d = 1e-300
        c = 1.0 + aa / c
        if abs(c) < 1e-300:
            c = 1e-300
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 3e-14:
            break
    return h


def _beta_cdf(x, a, b):
    """正则化不完全Beta函数 I_x(a,b) — 精确CDF"""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    ln_bt = (math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
             + a * math.log(x) + b * math.log1p(-x))
    bt = math.exp(ln_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def _beta_ppf(q, a, b, n_iter=200):
    """Beta分布分位函数 — 精确CDF二分反解

    Ultra 18.0 修正: 旧实现用正态近似CDF做二分, 小样本(n<10)时区间明显失真
    (如 1/2 场次会被压成接近对称的宽区间); 现改用正则化不完全Beta函数,
    与 scipy.stats.beta.ppf 同口径。
    """
    if a <= 0 or b <= 0:
        return 0.5
    lo, hi = 0.0, 1.0
    for _ in range(n_iter):
        mid = (lo + hi) / 2
        if _beta_cdf(mid, a, b) < q:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def bayesian_hit_rate(hits, total, prior_alpha=1.0, prior_beta=1.0, baseline=1.0 / 3):
    """贝叶斯更新模型 — Beta-Binomial共轭 (Ultra 6.1, Ultra 18.0 升级)

    用Beta分布建模命中率, 克服小样本下频率估计的不稳定性。
    
    核心思想:
        先验: P(θ) ~ Beta(α₀, β₀)  — α₀=β₀=1为均匀先验
        似然: P(data|θ) ~ Binomial(hits, total, θ)
        后验: P(θ|data) ~ Beta(α₀ + hits, β₀ + misses)  — 共轭更新

    Ultra 18.0:
        1. 可信区间改用精确 Beta 分位数 (旧版内部是正态近似, 小样本失真)
        2. 输出 P(θ > baseline) — HAD 用 1/3 (随机猜) 作为基准,
           避免只看点估计就断言"跑赢随机"

    优势:
        1. 小样本下自动收缩(shrinkage)向先验均值, 防止过拟合
        2. 提供可信区间而非仅点估计, 量化不确定性
        3. 可用层次先验(Hierarchical)融合联赛级和全局级信息

    参数:
        hits: 命中次数
        total: 总场次
        prior_alpha: 先验alpha (1.0=均匀先验; 可用全局命中率缩放)
        prior_beta: 先验beta
    返回:
        {'posterior_mean': float, 'ci_lower': float, 'ci_upper': float,
         'shrinkage': float, 'interpretation': str}
    """
    if total == 0:
        return {'posterior_mean': 0.333, 'ci_lower': 0.0, 'ci_upper': 1.0,
                'shrinkage': 1.0, 'interpretation': '无数据, 使用先验',
                'n': 0, 'baseline': round(baseline, 4),
                'p_above_baseline': 1.0 - baseline,
                'credible_excludes_baseline': False}

    misses = total - hits
    post_alpha = prior_alpha + hits
    post_beta = prior_beta + misses

    # 后验均值 = α/(α+β)
    post_mean = post_alpha / (post_alpha + post_beta)

    # 95%可信区间 (精确 Beta 分位数)
    ci_lower = _beta_ppf(0.025, post_alpha, post_beta)
    ci_upper = _beta_ppf(0.975, post_alpha, post_beta)

    # P(θ > baseline): 后验质量高于基准的概率 (基准默认为随机猜 1/3)
    p_above = 1.0 - _beta_cdf(baseline, post_alpha, post_beta)
    excludes_baseline = ci_lower > baseline

    # 收缩因子: 后验均值与频率估计的差异程度
    freq_est = hits / total if total > 0 else 0
    shrinkage = abs(post_mean - freq_est) / max(freq_est, 0.01) if freq_est > 0 else 0

    # 解释
    if total >= 30:
        reliability = '高可靠'
    elif total >= 15:
        reliability = '中可靠'
    elif total >= 5:
        reliability = '低可靠(贝叶斯收缩显著)'
    else:
        reliability = '极低(严重依赖先验)'

    interp = (f"后验命中率{post_mean*100:.1f}% (95%CI: {ci_lower*100:.0f}%-{ci_upper*100:.0f}%), "
              f"P(θ>{baseline*100:.1f}%)={p_above:.3f}, {reliability}")

    return {
        'posterior_mean': round(post_mean, 4),
        'ci_lower': round(ci_lower, 4),
        'ci_upper': round(ci_upper, 4),
        'shrinkage': round(shrinkage, 4),
        'interpretation': interp,
        'post_alpha': round(post_alpha, 2),
        'post_beta': round(post_beta, 2),
        'n': total,
        'baseline': round(baseline, 4),
        'p_above_baseline': round(p_above, 4),
        'credible_excludes_baseline': excludes_baseline,
    }


# ============================================================
# Ultra 19.0: 校准分析基础设施
#   分箱(Wilson CI) / 校准斜率 / Spiegelhalter Z / Hosmer-Lemeshow
#   / Platt 重校准 + 分块交叉验证 / 预测端 isotonic 校准器校验
# ============================================================
_CAL_DIRS = ['胜', '平', '负']
_CAL_HDIRS = ['让胜', '让平', '让负']


def _logit(p):
    p = min(max(float(p), 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def _sigmoid(x):
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    z = math.exp(x)
    return z / (1.0 + z)


def _cal_parse_probs(raw):
    """'45%/28%/27%' → 归一化概率列表; 非法返回 None"""
    try:
        vals = [float(x.strip().rstrip('%')) for x in str(raw).split('/')]
    except Exception:
        return None
    if len(vals) != 3 or any(v < 0 for v in vals):
        return None
    total = sum(vals)
    if total <= 0:
        return None
    return [v / total for v in vals]


def _cal_bin_stats(pairs, n_bins=5, adaptive=False, min_per_bin=5):
    """(预测概率, 命中) 分箱统计 — 每箱带 Wilson 95%CI

    adaptive=True 时按等频分箱(每箱至少 min_per_bin 场), 避免等宽分箱在
    小样本下出现 1 场或 60 场的极端不均衡。
    """
    if not pairs:
        return [], 0.0, 0.0, 0

    groups = []
    if adaptive:
        srt = sorted(pairs, key=lambda x: x[0])
        k = max(1, min(n_bins, len(srt) // max(1, min_per_bin)))
        size = len(srt) / k
        for i in range(k):
            lo = int(round(i * size))
            hi = int(round((i + 1) * size)) if i < k - 1 else len(srt)
            part = srt[lo:hi]
            if part:
                groups.append((f"{part[0][0]*100:.0f}%-{part[-1][0]*100:.0f}%", part))
    else:
        buckets = {}
        for pr, hit in pairs:
            b = min(int(pr * n_bins), n_bins - 1)
            buckets.setdefault(b, []).append((pr, hit))
        for b in sorted(buckets):
            groups.append((f"{int(b * 100 / n_bins)}%-{int((b + 1) * 100 / n_bins)}%",
                           buckets[b]))

    bins, ece_sum, mce, total = [], 0.0, 0.0, 0
    for label, arr in groups:
        n = len(arr)
        mean_pred = sum(x[0] for x in arr) / n
        hits = sum(x[1] for x in arr)
        actual = hits / n
        gap = actual - mean_pred
        lo, hi = _wilson_interval(hits, n)
        bins.append({
            'bin_range': label,
            'count': n,
            'mean_pred': round(mean_pred, 4),
            'actual_rate': round(actual, 4),
            'gap': round(gap, 4),
            'ci95': [round(lo, 4), round(hi, 4)],
            'ci_excludes_pred': bool(hi < mean_pred or lo > mean_pred),
        })
        ece_sum += n * abs(gap)
        mce = max(mce, abs(gap))
        total += n
    return bins, (ece_sum / total if total else 0.0), mce, total


def _hosmer_lemeshow(pairs, n_bins=10):
    """Hosmer-Lemeshow 拟合优度检验 — 校准偏差的整体显著性"""
    bins, _, _, _ = _cal_bin_stats(pairs, n_bins=n_bins)
    if len(bins) < 3:
        return None, None, None
    chi2 = 0.0
    for b in bins:
        n = b['count']
        obs = b['actual_rate'] * n
        exp = b['mean_pred'] * n
        if exp > 1e-9 and (n - exp) > 1e-9:
            chi2 += (obs - exp) ** 2 / exp + ((n - obs) - (n - exp)) ** 2 / (n - exp)
    df = len(bins) - 2
    return round(chi2, 4), df, round(_chi2_sf(chi2, df), 4)


def _calibration_slope_intercept(pairs):
    """校准斜率/截距 (logistic: y ~ logit(p))

    完美校准时 slope=1, intercept=0。斜率<1 表示预测过于极端(过度自信),
    斜率>1 表示预测过于保守。用 Wald z 检验 slope=1。
    """
    if len(pairs) < 10:
        return None
    xs = [_logit(p) for p, _ in pairs]
    ys = [y for _, y in pairs]
    b0, b1 = 0.0, 1.0
    det = h00 = 0.0
    converged = False
    for _ in range(50):
        g0 = g1 = h00 = h01 = h11 = 0.0
        for x, y in zip(xs, ys):
            pr = _sigmoid(b0 + b1 * x)
            w = pr * (1 - pr)
            g0 += y - pr
            g1 += (y - pr) * x
            h00 += w
            h01 += w * x
            h11 += w * x * x
        det = h00 * h11 - h01 * h01
        if abs(det) < 1e-12:
            break
        d0 = (h11 * g0 - h01 * g1) / det
        d1 = (-h01 * g0 + h00 * g1) / det
        b0 += d0
        b1 += d1
        if abs(d0) < 1e-10 and abs(d1) < 1e-10:
            converged = True
            break
    se1 = math.sqrt(h00 / det) if det > 0 else None
    z = (b1 - 1.0) / se1 if se1 else None
    return {
        'intercept': round(b0, 4),
        'slope': round(b1, 4),
        'slope_se': round(se1, 4) if se1 else None,
        'slope_z': round(z, 3) if z is not None else None,
        'significant': bool(z is not None and abs(z) > 1.96),
        'converged': converged,
    }


def _spiegelhalter_z(pairs):
    """Spiegelhalter Z — 校准偏差的总体检验 (|Z|>1.96 显著)"""
    num = den = 0.0
    for p, y in pairs:
        pr = min(max(p, 1e-6), 1 - 1e-6)
        num += (y - pr) * (1 - 2 * pr)
        den += (1 - 2 * pr) ** 2 * pr * (1 - pr)
    if den <= 0:
        return None
    return round(num / math.sqrt(den), 4)


def _fit_platt(pairs):
    """Platt 缩放 y ~ sigmoid(a*logit(p)+b), Newton-Raphson"""
    a, b = 1.0, 0.0
    for _ in range(100):
        g0 = g1 = h00 = h01 = h11 = 0.0
        for p, y in pairs:
            x = _logit(p)
            pr = _sigmoid(a * x + b)
            w = pr * (1 - pr)
            g0 += (y - pr) * x
            g1 += (y - pr)
            h00 += w * x * x
            h01 += w * x
            h11 += w
        det = h00 * h11 - h01 * h01
        if abs(det) < 1e-14:
            break
        a += (h11 * g0 - h01 * g1) / det
        b += (-h01 * g0 + h00 * g1) / det
    return a, b


def _platt_logloss(pairs, a, b):
    if not pairs:
        return None
    s = 0.0
    for p, y in pairs:
        pr = min(max(_sigmoid(a * _logit(p) + b), 1e-9), 1 - 1e-9)
        s += -(y * math.log(pr) + (1 - y) * math.log(1 - pr))
    return s / len(pairs)


def _recalibration_check(pairs, folds=5, min_n=30):
    """重校准可行性: 拟合 Platt 并用分块交叉验证判断是否值得上线

    只有交叉验证同时改善 ECE 与 Log Loss 才建议上线, 否则明确输出"维持现状"。
    """
    if len(pairs) < min_n:
        return {'available': False,
                'reason': f'样本不足(n={len(pairs)}<{min_n}), 不做重校准拟合'}
    a, b = _fit_platt(pairs)
    ll_raw = _platt_logloss(pairs, 1.0, 0.0)
    ll_re = _platt_logloss(pairs, a, b)

    # 分块交叉验证: 按记录顺序切块(验证通常按日期排序), 避免随机泄漏
    order = list(pairs)
    size = max(1, len(order) // folds)
    cv_raw, cv_re = [], []
    for i in range(folds):
        lo = i * size
        hi = (i + 1) * size if i < folds - 1 else len(order)
        te = order[lo:hi]
        tr = order[:lo] + order[hi:]
        if not te or len(tr) < 10:
            continue
        aa, bb = _fit_platt(tr)
        for p, y in te:
            cv_raw.append((p, y))
            cv_re.append((min(max(_sigmoid(aa * _logit(p) + bb), 1e-6), 1 - 1e-6), y))

    ece_raw = _cal_bin_stats(cv_raw, n_bins=10)[1] if cv_raw else None
    ece_re = _cal_bin_stats(cv_re, n_bins=10)[1] if cv_re else None
    ece_delta = (ece_re - ece_raw) if (ece_raw is not None and ece_re is not None) else None
    ll_delta = (ll_re - ll_raw) if (ll_re is not None and ll_raw is not None) else None
    deploy = bool(ece_delta is not None and ece_delta < -0.005
                  and ll_delta is not None and ll_delta < 0)

    if deploy:
        reason = '交叉验证同时改善 ECE 与 Log Loss, 建议在预测端启用 Platt 概率校准'
    else:
        reason = '交叉验证未改善(或样本不足), 维持现状 — 不建议改动预测端概率'
    return {
        'available': True,
        'a': round(a, 4), 'b': round(b, 4),
        'logloss_raw': round(ll_raw, 4) if ll_raw is not None else None,
        'logloss_recal': round(ll_re, 4) if ll_re is not None else None,
        'logloss_delta': round(ll_delta, 4) if ll_delta is not None else None,
        'cv_ece_raw': round(ece_raw, 4) if ece_raw is not None else None,
        'cv_ece_recal': round(ece_re, 4) if ece_re is not None else None,
        'cv_ece_delta': round(ece_delta, 4) if ece_delta is not None else None,
        'deploy': deploy,
        'reason': reason,
    }


def _iso_predict(x, xs, ys):
    """isotonic 分段线性插值"""
    if not xs or not ys:
        return None
    if x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    for i in range(1, len(xs)):
        if x <= xs[i]:
            x0, x1, y0, y1 = xs[i - 1], xs[i], ys[i - 1], ys[i]
            if x1 == x0:
                return y1
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return ys[-1]


def evaluate_conf_calibrator(samples):
    """校验预测端 isotonic 置信度校准器的样本外表现

    预测端用 Δ=第一概率-第二概率 映射到期望命中率 (model_upgrades_params.json
    的 conf_calibrator)。此处把该映射应用到已验证样本, 检查"期望命中率"
    是否等于实际命中率。
    """
    path = os.path.join(PREDICTIONS_DIR, 'model_upgrades_params.json')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            params = json.load(f)
        calib = params.get('conf_calibrator') or {}
        xs, ys = calib.get('xs'), calib.get('ys')
        if not xs or not ys:
            return {'available': False, 'reason': '未训练置信度校准器'}
    except Exception as e:
        return {'available': False, 'reason': f'读取失败: {str(e)[:60]}'}

    pairs = []
    for s in samples:
        sp = sorted(s['p'], reverse=True)
        exp = _iso_predict(sp[0] - sp[1], xs, ys)
        if exp is None:
            continue
        pairs.append((min(max(exp, 0.0), 1.0), s['hit']))
    if len(pairs) < 10:
        return {'available': False, 'reason': f'可校验样本不足(n={len(pairs)})'}

    bins, ece, mce, n = _cal_bin_stats(pairs, n_bins=5)
    return {
        'available': True, 'n': n, 'ece': round(ece, 4), 'mce': round(mce, 4),
        'bins': bins, 'trained_n': calib.get('n'),
        'interpretation': f"置信度校准器样本外 ECE={ece:.3f} (n={n}, 训练n={calib.get('n')})",
    }


def _calibration_samples(verified_matches):
    """抽取校准样本 (方向缺失时用最大概率作为 top-label)"""
    samples = []
    for v in verified_matches:
        probs = _cal_parse_probs(v.get('pred_had_p', ''))
        actual = str(v.get('actual_had') or '').strip()
        if not probs or actual not in _CAL_DIRS:
            continue
        y = _CAL_DIRS.index(actual)
        pred_dir = str(v.get('pred_had_dir') or '').strip()
        idx = _CAL_DIRS.index(pred_dir) if pred_dir in _CAL_DIRS else probs.index(max(probs))
        try:
            score = stars_to_score(str(v.get('pred_had_conf') or ''))
        except Exception:
            score = 0.0
        samples.append({
            'p': probs, 'y': y, 'idx': idx, 'top': probs[idx],
            'hit': 1 if idx == y else 0, 'conf_score': score,
            'level': str(v.get('guide_level') or '').strip(),
            'hhad_p': _cal_parse_probs(v.get('pred_hhad_p', '')),
            'actual_hhad': str(v.get('actual_hhad') or '').strip(),
        })
    return samples


def _calibration_core(samples, n_bins=5):
    """校准核心计算 (供当前批次与累计口径复用)"""
    if not samples:
        return {'available': False, 'reason': '无有效概率样本', 'bins': [],
                'ece': 0.0, 'mce': 0.0, 'n': 0, 'tiers': [], 'by_level': {},
                'per_class': {}, 'hhad': None, 'draw': None, 'alerts': []}

    pairs = [(s['top'], s['hit']) for s in samples]
    bins, ece, mce, n = _cal_bin_stats(pairs, n_bins)
    ad_bins, ad_ece, ad_mce, _ = _cal_bin_stats(pairs, n_bins, adaptive=True)
    slope = _calibration_slope_intercept(pairs)
    z_sp = _spiegelhalter_z(pairs)
    hl_chi2, hl_df, hl_p = _hosmer_lemeshow(pairs)

    # 类别校准 (one-vs-rest): 暴露"平局概率"等单类系统性偏差
    per_class = {}
    for ci, cname in enumerate(_CAL_DIRS):
        cpairs = [(s['p'][ci], 1 if s['y'] == ci else 0) for s in samples]
        cbins, cece, cmce, cn = _cal_bin_stats(cpairs, n_bins=5)
        mean_pred = sum(x[0] for x in cpairs) / cn
        actual_rate = sum(x[1] for x in cpairs) / cn
        per_class[cname] = {
            'n': cn, 'ece': round(cece, 4), 'mce': round(cmce, 4),
            'mean_pred': round(mean_pred, 4), 'actual_rate': round(actual_rate, 4),
            'gap': round(actual_rate - mean_pred, 4), 'bins': cbins,
        }

    # 置信度分档
    tier_defs = (('高(4.0+)', lambda s: s['conf_score'] >= 4.0),
                 ('中(2.5-3.5)', lambda s: 2.5 <= s['conf_score'] < 4.0),
                 ('低(1.0-2.0)', lambda s: s['conf_score'] < 2.5))
    tiers, tier_ece_num, tier_ece_den = [], 0.0, 0
    for label, fn in tier_defs:
        arr = [s for s in samples if fn(s)]
        if not arr:
            continue
        tn = len(arr)
        mean_pred = sum(s['top'] for s in arr) / tn
        hits = sum(s['hit'] for s in arr)
        actual = hits / tn
        gap = actual - mean_pred
        lo, hi = _wilson_interval(hits, tn)
        tiers.append({
            'level': label, 'n': tn, 'hits': hits,
            'mean_pred': round(mean_pred, 4), 'actual_rate': round(actual, 4),
            'gap': round(gap, 4),
            'ci95': [round(lo, 4), round(hi, 4)],
            'significant': bool(hi < mean_pred or lo > mean_pred),
        })
        tier_ece_num += tn * abs(gap)
        tier_ece_den += tn
    tier_ece = tier_ece_num / tier_ece_den if tier_ece_den else 0.0

    # 四档引导层级
    by_level = {}
    for s in samples:
        key = s['level'] or '(未标注)'
        by_level.setdefault(key, []).append(s)
    for key, arr in by_level.items():
        ln = len(arr)
        mean_pred = sum(s['top'] for s in arr) / ln
        actual = sum(s['hit'] for s in arr) / ln
        by_level[key] = {'n': ln, 'mean_pred': round(mean_pred, 4),
                         'actual_rate': round(actual, 4),
                         'gap': round(actual - mean_pred, 4)}

    # HHAD 校准
    hhad = None
    hpairs = []
    for s in samples:
        if not s['hhad_p'] or s['actual_hhad'] not in _CAL_HDIRS:
            continue
        hidx = s['hhad_p'].index(max(s['hhad_p']))
        hpairs.append((s['hhad_p'][hidx], 1 if hidx == _CAL_HDIRS.index(s['actual_hhad']) else 0))
    if hpairs:
        hbins, hece, hmce, hn = _cal_bin_stats(hpairs, n_bins=5)
        hhad = {'n': hn, 'ece': round(hece, 4), 'mce': round(hmce, 4), 'bins': hbins}

    # 平局概率校准 (模型从不预测平局, 但平局概率本身必须校准)
    dp = [(s['p'][1], 1 if s['y'] == 1 else 0) for s in samples]
    dmean = sum(x[0] for x in dp) / len(dp)
    dactual = sum(x[1] for x in dp) / len(dp)
    dlo, dhi = _wilson_interval(int(round(dactual * len(dp))), len(dp))
    draw = {'n': len(dp), 'mean_pred': round(dmean, 4),
            'actual_rate': round(dactual, 4), 'gap': round(dactual - dmean, 4),
            'ci95': [round(dlo, 4), round(dhi, 4)]}

    # 偏差方向
    overall_pred = sum(b['mean_pred'] * b['count'] for b in bins) / n
    overall_actual = sum(b['actual_rate'] * b['count'] for b in bins) / n
    if overall_actual - overall_pred > 0.05:
        bias = '低估概率(保守)'
    elif overall_actual - overall_pred < -0.05:
        bias = '高估概率(激进)'
    else:
        bias = '无系统性偏差'

    # 严谨判定: ECE 好还必须整体显著性检验通过
    calibration_significant = bool(
        (slope or {}).get('significant')
        or (z_sp is not None and abs(z_sp) > 1.96)
        or (hl_p is not None and hl_p < 0.05))
    if ece < 0.05:
        grade = '优秀'
    elif ece < 0.10:
        grade = '良好'
    elif ece < 0.15:
        grade = '一般'
    else:
        grade = '需校准'
    reliable = bool(ece < 0.10 and not calibration_significant)

    recal = _recalibration_check(pairs)
    conf_cal = evaluate_conf_calibrator(samples)

    alerts = []
    for t in tiers:
        if t['n'] >= 10 and t['gap'] <= -0.10:
            alerts.append({
                'level': 'warning' if t['significant'] else 'info',
                'message': f"{t['level']}档{'显著' if t['significant'] else ''}高估 "
                           f"{-t['gap']*100:.1f}pp (预测{t['mean_pred']*100:.1f}% vs "
                           f"实际{t['actual_rate']*100:.1f}%, n={t['n']})"})
    if draw['gap'] <= -0.03:
        alerts.append({'level': 'warning',
                       'message': f"平局概率高估 {-draw['gap']*100:.1f}pp "
                                  f"(预测{draw['mean_pred']*100:.1f}% vs "
                                  f"实际{draw['actual_rate']*100:.1f}%)"})
    sig_bins = [b for b in bins if b['ci_excludes_pred']]
    if sig_bins:
        alerts.append({'level': 'warning',
                       'message': '概率箱 %s 的 95%%CI 未覆盖预测值, 存在显著局部偏差'
                                  % '/'.join(b['bin_range'] for b in sig_bins)})
    if recal.get('available') and not recal.get('deploy'):
        alerts.append({'level': 'info',
                       'message': '重校准交叉验证未改善, 维持现状(不改预测端概率)'})

    interp = (f"校准{grade}(ECE={ece:.3f}, 等频ECE={ad_ece:.3f}), {bias}, "
              f"样本{n}场, 置信度分档ECE={tier_ece:.3f}")
    if calibration_significant:
        interp += ', ⚠整体校准检验显著偏离'

    return {
        'available': True,
        'n': n,
        'n_bins': n_bins,
        'bins': bins,
        'ece': round(ece, 4),
        'mce': round(mce, 4),
        'adaptive_bins': ad_bins,
        'ece_adaptive': round(ad_ece, 4),
        'mce_adaptive': round(ad_mce, 4),
        'slope': slope,
        'spiegelhalter_z': z_sp,
        'hl': {'chi2': hl_chi2, 'df': hl_df, 'p': hl_p},
        'tiers': tiers,
        'tier_ece': round(tier_ece, 4),
        'by_level': by_level,
        'per_class': per_class,
        'hhad': hhad,
        'draw': draw,
        'recalibration': recal,
        'conf_calibrator': conf_cal,
        'alerts': alerts,
        'reliable': reliable,
        'bias': bias,
        'calibration_significant': calibration_significant,
        'interpretation': interp,
    }


def load_calibration_history(exclude_date=None, limit=500):
    """从 regression.db 只读加载历史验证记录, 供累计校准分析"""
    if not os.path.exists(DB_PATH):
        return []
    try:
        uri = 'file:%s?mode=ro' % DB_PATH.replace('\\', '/')
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        sql = ('SELECT verify_date, pred_had_dir, pred_had_p, pred_had_conf, '
               'pred_hhad_p, actual_had, actual_hhad, guide_level '
               'FROM verify_history WHERE actual_had IN (?,?,?)')
        params = list(_CAL_DIRS)
        if exclude_date:
            sql += ' AND verify_date != ?'
            params.append(exclude_date)
        sql += ' ORDER BY verify_date DESC, match_key DESC LIMIT ?'
        params.append(limit)
        rows = [dict(r) for r in conn.execute(sql, params)]
        conn.close()
        rows.reverse()  # 恢复时间正序, 供分块交叉验证使用
        return rows
    except Exception:
        return []


def calibration_analysis(verified_matches, n_bins=5, history=None):
    """概率校准分析 (Ultra 19.0)

    将预测按概率分箱, 对比"预测概率"与"实际命中率"。校准良好的模型,
    "预测70%"的比赛应该真的有约70%的命中率。

    升级点:
        1. 每箱 Wilson 95%CI, 标记偏差是否显著
        2. 整体检验: 校准斜率/截距 + Spiegelhalter Z + Hosmer-Lemeshow χ²
        3. 三类 one-vs-rest 校准 (暴露平局概率系统性高估)
        4. 置信度三星档 / 四档层级 / HHAD 分层校准
        5. 等频分箱对照 (小样本更稳健)
        6. Platt 重校准 + 分块交叉验证, 明确"是否值得上线"
        7. 预测端 isotonic 置信度校准器样本外校验
        8. history 传入时输出累计口径 (current + history)

    参数:
        verified_matches: 验证结果列表
        n_bins: 等宽分箱数 (默认5)
        history: 历史记录列表 (可选, 用于累计校准)
    返回: dict (见 _calibration_core) + 可选 cumulative
    """
    result = _calibration_core(_calibration_samples(verified_matches), n_bins)
    if history:
        hist_samples = _calibration_samples(history)
        if hist_samples:
            result['cumulative'] = _calibration_core(
                hist_samples + _calibration_samples(verified_matches), n_bins)
    return result


def confusion_matrix_analysis(verified_matches):
    """混淆矩阵分析 (Ultra 6.1)

    构建3x3混淆矩阵: 预测方向(行) × 实际方向(列)。
    揭示系统性预测偏差, 比单纯命中率更深入。

    矩阵解读:
        对角线 = 正确预测
        非对角线 = 错误模式
        例: 预测"胜"但实际"平"的频率高 → 模型高估主场优势

    衍生指标:
        1. 精确率(Precision): 预测某方向时, 实际是该方向的比例
        2. 召回率(Recall): 实际某方向时, 被正确预测的比例
        3. F1: 精确率与召回率的调和平均
        4. 系统性偏差识别: 哪个方向最容易被误判

    参数:
        verified_matches: 验证结果列表
    Ultra 12.0 升级:
        1. 行归一化条件分布(row_dist): 预测某方向时实际的分布
        2. support: 每类实际样本数
        3. macro-F1 / weighted-F1: 类不均衡感知的综合指标
        4. 零预测类检测: 实际出现但从未被预测的类别 (系统性漏判)
        5. 完整混淆对排名: 所有非对角项按次数降序 + 方向性偏差解释

    返回:
        {'matrix', 'row_dist', 'support', 'pred_count', 'precision', 'recall',
         'f1', 'macro_f1', 'weighted_f1', 'zero_pred_classes',
         'confusion_ranking', 'accuracy', 'worst_confusion', 'total', 'interpretation'}
    """
    directions = ['胜', '平', '负']
    matrix = {d: {d2: 0 for d2 in directions} for d in directions}

    for v in verified_matches:
        pred_dir = v.get('pred_had_dir', '')
        actual_had = v.get('actual_had', '')
        if pred_dir in directions and actual_had in directions:
            matrix[pred_dir][actual_had] += 1

    # 计算精确率、召回率、F1 + support(实际样本数)
    precision = {}
    recall = {}
    f1 = {}
    support = {}
    row_dist = {}   # 行归一化: 预测某方向时, 实际分布(百分比)
    pred_count = {}  # 每方向被预测次数
    for d in directions:
        tp = matrix[d][d]
        pred_total = sum(matrix[d].values())
        actual_total = sum(matrix[d2][d] for d2 in directions)
        pred_count[d] = pred_total
        support[d] = actual_total
        precision[d] = tp / pred_total if pred_total > 0 else 0
        recall[d] = tp / actual_total if actual_total > 0 else 0
        if precision[d] + recall[d] > 0:
            f1[d] = 2 * precision[d] * recall[d] / (precision[d] + recall[d])
        else:
            f1[d] = 0
        # 行归一化条件分布
        if pred_total > 0:
            row_dist[d] = {d2: round(matrix[d][d2] / pred_total * 100, 1) for d2 in directions}
        else:
            row_dist[d] = {d2: 0.0 for d2 in directions}

    # 整体准确率
    total = sum(matrix[d][d2] for d in directions for d2 in directions)
    correct = sum(matrix[d][d] for d in directions)
    accuracy = correct / total if total > 0 else 0

    # macro-F1: 各类 F1 的算术平均(每类等权, 暴露少数类表现)
    macro_f1 = sum(f1[d] for d in directions) / len(directions)
    # weighted-F1: 按 support 加权的 F1(反映样本分布)
    weighted_f1 = (sum(f1[d] * support[d] for d in directions) / total) if total > 0 else 0

    # 零预测类检测: 实际出现过(support>0)但从未被预测的类别 → 系统性漏判
    # 注: HAD 中"平"长期为零预测是 3 分类 argmax 的结构必然(P平需≥33.3%才能当选,
    #     真实平局率仅~23%), 非模型缺陷; 详见 engine/four_tier.py 中的实盘验证结论。
    zero_pred_classes = [d for d in directions if pred_count[d] == 0 and support[d] > 0]

    # 完整混淆对排名(非对角线, 按次数降序)
    pair_meaning = {
        ('胜', '平'): '高估主胜/低估平局',
        ('胜', '负'): '高估主队/低估客队',
        ('平', '胜'): '低估主胜/高估平局',
        ('平', '负'): '低估客胜/高估平局',
        ('负', '胜'): '低估主队/高估客队',
        ('负', '平'): '低估平局/高估客胜',
    }
    error_total = total - correct
    confusion_ranking = []
    for d in directions:
        for d2 in directions:
            if d != d2 and matrix[d][d2] > 0:
                confusion_ranking.append({
                    'pred': d,
                    'actual': d2,
                    'count': matrix[d][d2],
                    'share_of_errors_pct': round(matrix[d][d2] / error_total * 100, 1) if error_total > 0 else 0,
                    'meaning': pair_meaning.get((d, d2), ''),
                })
    confusion_ranking.sort(key=lambda x: -x['count'])

    # 最大混淆(兼容旧字段)
    worst_conf = ''
    worst_count = 0
    for d in directions:
        for d2 in directions:
            if d != d2 and matrix[d][d2] > worst_count:
                worst_count = matrix[d][d2]
                worst_conf = f"预测'{d}'实际'{d2}'({worst_count}次)"

    # 解释
    worst_f1_dir = min(f1, key=f1.get) if f1 else '无'
    interp = (f"整体准确率{accuracy*100:.1f}%, macro-F1={macro_f1:.2f}, "
              f"weighted-F1={weighted_f1:.2f}, 最弱方向'{worst_f1_dir}'(F1={f1.get(worst_f1_dir, 0):.2f})")
    if zero_pred_classes:
        interp += f", ⚠零预测类: {'/'.join(zero_pred_classes)}(召回率0%)"
    if worst_conf:
        interp += f", 主要误判: {worst_conf}"

    return {
        'matrix': matrix,
        'row_dist': row_dist,
        'support': support,
        'pred_count': pred_count,
        'precision': {d: round(precision[d], 4) for d in directions},
        'recall': {d: round(recall[d], 4) for d in directions},
        'f1': {d: round(f1[d], 4) for d in directions},
        'macro_f1': round(macro_f1, 4),
        'weighted_f1': round(weighted_f1, 4),
        'zero_pred_classes': zero_pred_classes,
        'confusion_ranking': confusion_ranking,
        'accuracy': round(accuracy, 4),
        'worst_confusion': worst_conf,
        'total': total,
        'interpretation': interp,
    }


def confusion_matrix_stratified(verified_matches):
    """分层混淆矩阵 (Ultra 12.0)

    分别按置信度星级和联赛构建混淆矩阵, 识别:
      1. 高置信度误判 (最昂贵的错误)
      2. 特定联赛的系统性偏差

    置信度星级从 pred_had_conf 解析 (如 '★★★'), 以 ★★☆ (2.5) 为分界。
    联赛仅统计样本 >= 20 的联赛。

    返回:
        {'by_confidence': {...}, 'by_league': {...}}
    """
    def _star_value(conf_str):
        """把星级字符串转数值: ★=1, ☆=0.5, 取总星数"""
        if not conf_str:
            return 0.0
        return conf_str.count('★') + conf_str.count('☆') * 0.5

    def _build(matches):
        """对给定比赛列表构建混淆矩阵 + 关键指标"""
        dirs = ['胜', '平', '负']
        m = {d: {d2: 0 for d2 in dirs} for d in dirs}
        for v in matches:
            p = v.get('pred_had_dir', '')
            a = v.get('actual_had', '')
            if p in dirs and a in dirs:
                m[p][a] += 1
        tot = sum(m[d][d2] for d in dirs for d2 in dirs)
        cor = sum(m[d][d] for d in dirs)
        acc = cor / tot if tot > 0 else 0
        return {'matrix': m, 'total': tot, 'correct': cor, 'accuracy': round(acc, 4)}

    # ---- 按置信度分层 ----
    high_conf = []
    low_conf = []
    for v in verified_matches:
        sv = _star_value(v.get('pred_had_conf', ''))
        if sv >= 3.0:
            high_conf.append(v)
        elif sv > 0:
            low_conf.append(v)
    by_confidence = {
        'high(>=3.0★)': _build(high_conf),
        'low(<3.0★)': _build(low_conf),
    }

    # ---- 按联赛分层 (样本 >= 20) ----
    league_groups = {}
    for v in verified_matches:
        lg = v.get('league', '')
        if lg:
            league_groups.setdefault(lg, []).append(v)
    by_league = {}
    for lg, group in sorted(league_groups.items(), key=lambda x: -len(x[1])):
        if len(group) >= 20:
            by_league[lg] = _build(group)

    return {'by_confidence': by_confidence, 'by_league': by_league}


def _aggregate_stats_by_date(verified_stats_list):
    """同日期多批次合并 — Ultra 18.0

    verify_stats 以 verify_date 为主键, 但历史库存在同一天多次验证写入的情况
    (不同 run_id)。CUSUM 依赖等距时间序列, 重复日期会放大该日偏差,
    因此先按日期合并: 命中数为加总, RPS 按场次加权平均。
    """
    by_date = {}
    for s in verified_stats_list or []:
        date = str(s.get('verify_date') or '')
        if not date:
            continue
        n = int(s.get('has_pred') or 0)
        h = int(s.get('had_hits') or 0)
        slot = by_date.setdefault(date, {
            'verify_date': date, 'has_pred': 0, 'had_hits': 0,
            '_rps_w': 0.0, '_rps_n': 0,
        })
        slot['has_pred'] += n
        slot['had_hits'] += h
        rps = s.get('avg_rps')
        if rps is not None and n > 0:
            slot['_rps_w'] += float(rps) * n
            slot['_rps_n'] += n
    out = []
    for date in sorted(by_date):
        slot = by_date[date]
        n = slot['has_pred']
        slot['had_rate'] = (slot['had_hits'] / n * 100) if n else None
        slot['rps'] = round(slot['_rps_w'] / slot['_rps_n'], 4) if slot['_rps_n'] else None
        out.append(slot)
    return out


def cusum_drift_detection(verified_stats_list, target_rate=None, threshold=3.0):
    """CUSUM模型漂移检测 (Ultra 8.0: 预警升级; Ultra 18.0: 口径修正)

    使用累积和控制图监控预测准确率随时间的变化。
    当模型性能发生漂移(突然下降或上升)时发出警报。

    Ultra 18.0 修正:
      1. target_rate 默认改为 None → 取前3批(基线期)的加权命中率,
         不再硬编码 50% (HAD 三分类的多数类基准实测仅约 42%,
         固定 50% 会把"正常水平"长期误判为漂移)
      2. 输入先按 verify_date 合并, 同一天多次验证不再重复计入

    Ultra 8.0 升级:
      1. 早期预警: CUSUM > 0.15 × threshold 时发出预警 (提前干预)
      2. 连续低命中检测: 连续3批命中率<40%时触发重标定建议
      3. 输出可操作建议 (降权Power/Elo源, 触发重标定)

    算法:
        对每批验证数据, 计算偏差 = target_rate - actual_rate
        CUSUM_pos = max(0, CUSUM_pos_prev + deviation)   — 检测下降
        CUSUM_neg = min(0, CUSUM_neg_prev + deviation)   — 检测上升
        若 |CUSUM| > threshold × sigma → 漂移警报

    参数:
        verified_stats_list: 按时间排序的验证统计列表 (from DB, 每条含verify_date, had_rate, has_pred)
        target_rate: 目标准确率 (默认50%, 体彩1X2合理水平)
        threshold: 控制限倍数 (3.0 = 3 sigma, 工业标准)
    返回:
        {'cusum_pos': float, 'cusum_neg': float, 'drift_detected': bool,
         'drift_direction': str, 'drift_point': str, 'interpretation': str,
         'early_warning': bool, 'consecutive_low': bool, 'recommendation': str}
    """
    if not verified_stats_list:
        return {'cusum_pos': 0, 'cusum_neg': 0, 'drift_detected': False,
                'drift_direction': '无', 'drift_point': '',
                'interpretation': '数据不足(需≥3批验证)',
                'early_warning': False, 'consecutive_low': False, 'recommendation': ''}

    verified_stats_list = [s for s in _aggregate_stats_by_date(verified_stats_list)
                           if s.get('had_rate') is not None]
    if len(verified_stats_list) < 3:
        return {'cusum_pos': 0, 'cusum_neg': 0, 'drift_detected': False,
                'drift_direction': '无', 'drift_point': '',
                'interpretation': '数据不足(需≥3批有效验证)',
                'early_warning': False, 'consecutive_low': False,
                'recommendation': '', 'n_batches': len(verified_stats_list)}

    # 目标水平: 未显式指定时取前3批(基线期)加权命中率
    target_source = 'explicit'
    if target_rate is None:
        base = verified_stats_list[:3]
        base_n = sum(int(s.get('has_pred') or 0) for s in base)
        base_h = sum(int(s.get('had_hits') or 0) for s in base)
        target_rate = (base_h / base_n) if base_n else 0.42
        target_source = 'baseline_first3'

    # 计算标准差估计 (用历史数据)
    rates = [s.get('had_rate', 0) / 100 for s in verified_stats_list if s.get('had_rate') is not None]
    if len(rates) < 2:
        sigma = 0.1  # 默认估计
    else:
        mean_r = sum(rates) / len(rates)
        sigma = math.sqrt(sum((r - mean_r) ** 2 for r in rates) / len(rates))
    sigma = max(sigma, 0.05)  # 下限5%

    cusum_pos = 0.0
    cusum_neg = 0.0
    control_limit = threshold * sigma
    # Ultra 8.0: 早期预警线 = 控制限的50% (如控制限0.30则预警线0.15)
    early_warning_limit = control_limit * 0.50
    drift_detected = False
    drift_direction = '无'
    drift_point = ''
    early_warning = False

    for s in verified_stats_list:
        actual_rate = (s.get('had_rate', 0) or 0) / 100
        deviation = target_rate - actual_rate
        cusum_pos = max(0, cusum_pos + deviation)
        cusum_neg = min(0, cusum_neg + deviation)

        if not drift_detected:
            if cusum_pos > control_limit:
                drift_detected = True
                drift_direction = '下降(准确率显著降低)'
                drift_point = s.get('verify_date', '')
            elif abs(cusum_neg) > control_limit:
                drift_detected = True
                drift_direction = '上升(准确率显著提高)'
                drift_point = s.get('verify_date', '')
        # Ultra 8.0: 早期预警 (CUSUM超过预警线但未超控制限)
        if cusum_pos > early_warning_limit and not drift_detected:
            early_warning = True

    # Ultra 8.0: 连续低命中检测 (最近3批命中率均<40%)
    consecutive_low = False
    recent_rates = [(s.get('had_rate', 0) or 0) / 100 for s in verified_stats_list[-3:]]
    if len(recent_rates) >= 3 and all(r < 0.40 for r in recent_rates):
        consecutive_low = True

    # 生成可操作建议
    recommendation = ''
    if drift_detected and '下降' in drift_direction:
        recommendation = '⚠️ 建议降权Power/Elo源(偏向市场赔率), 并触发模型重标定'
    elif consecutive_low:
        recommendation = '⚠️ 连续3批命中率<40%, 建议触发模型重标定(重新标定联赛参数+赔率区间)'
    elif early_warning:
        recommendation = '⚡ CUSUM接近控制限, 建议降权Power/Elo源(增加市场赔率权重)'

    if drift_detected:
        interp = f"检测到模型漂移: {drift_direction}, 起始点: {drift_point}"
        if recommendation:
            interp += f" | {recommendation}"
    elif consecutive_low:
        interp = f"模型稳定(CUSUM={cusum_pos:.2f}/{cusum_neg:.2f}, 控制限={control_limit:.2f}) | {recommendation}"
    elif early_warning:
        interp = f"⚠️ 早期预警(CUSUM={cusum_pos:.2f}, 预警线={early_warning_limit:.2f}, 控制限={control_limit:.2f}) | {recommendation}"
    else:
        interp = f"模型稳定(CUSUM={cusum_pos:.2f}/{cusum_neg:.2f}, 控制限={control_limit:.2f})"

    return {
        'cusum_pos': round(cusum_pos, 4),
        'cusum_neg': round(cusum_neg, 4),
        'drift_detected': drift_detected,
        'drift_direction': drift_direction,
        'drift_point': drift_point,
        'control_limit': round(control_limit, 4),
        'early_warning': early_warning,
        'consecutive_low': consecutive_low,
        'recommendation': recommendation,
        'interpretation': interp,
        'target_rate': round(target_rate, 4),
        'target_source': target_source,
        'n_batches': len(verified_stats_list),
    }


def cusum_metric_drift(verified_stats_list, metric='rps', target=None,
                       threshold=3.0):
    """proper score (RPS / Log Loss) 的 CUSUM 漂移检测 — Ultra 18.0

    命中率版 CUSUM 的盲区: 命中率只看 argmax 对错, 对"概率质量"不敏感
    (赢球但概率分配很差时命中率不变)。RPS 是 proper scoring rule,
    分数越低越好, 因此偏差方向与命中率版相反。

    Args:
        metric: 'rps' 或 'log_loss'
        target: 目标分数; None → 取前3批场次加权均值作为基线
    返回:
        {'metric','target','cusum','drift_detected','drift_direction',
         'drift_point','control_limit','sigma','n_batches','interpretation'}
    """
    series = _aggregate_stats_by_date(verified_stats_list)
    series = [s for s in series
              if s.get(metric) is not None and (s.get('has_pred') or 0) > 0]
    if len(series) < 3:
        return {'metric': metric, 'available': False,
                'interpretation': f'数据不足(需≥3批有{metric.upper()}的验证)'}

    values = [float(s[metric]) for s in series]
    weights = [max(1, int(s.get('has_pred') or 1)) for s in series]
    if target is None:
        base = series[:3]
        bw = sum(max(1, int(s.get('has_pred') or 1)) for s in base)
        target = sum(float(s[metric]) * max(1, int(s.get('has_pred') or 1))
                     for s in base) / bw
        target_source = 'baseline_first3'
    else:
        target_source = 'explicit'

    mean_v = sum(v * w for v, w in zip(values, weights)) / sum(weights)
    sigma = math.sqrt(sum(w * (v - mean_v) ** 2 for v, w in zip(values, weights))
                      / sum(weights))
    sigma = max(sigma, 0.01)
    limit = threshold * sigma

    cusum = 0.0
    detected = False
    point = ''
    for s in series:
        # 分数高于目标 = 退化
        cusum = max(0.0, cusum + (float(s[metric]) - target))
        if not detected and cusum > limit:
            detected = True
            point = s.get('verify_date', '')

    interp = (f"{metric.upper()} CUSUM={cusum:.4f}/控制限={limit:.4f} "
              f"(目标={target:.4f}, {target_source}, {len(series)}批)")
    if detected:
        interp = f"检测到{metric.upper()}漂移(变差), 起始点: {point} | " + interp

    return {
        'metric': metric, 'available': True,
        'target': round(target, 4), 'target_source': target_source,
        'cusum': round(cusum, 4), 'control_limit': round(limit, 4),
        'sigma': round(sigma, 4), 'drift_detected': detected,
        'drift_direction': '退化(分数变差)' if detected else '稳定',
        'drift_point': point, 'n_batches': len(series),
        'interpretation': interp,
    }


def _norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _gamma_p_series(a, x, n_iter=500):
    """正则化下不完全Gamma函数 P(a,x) 的级数展开"""
    if x <= 0:
        return 0.0
    ap = a
    total = 1.0 / a
    delta = total
    for _ in range(n_iter):
        ap += 1.0
        delta *= x / ap
        total += delta
        if abs(delta) < abs(total) * 1e-14:
            break
    return total * math.exp(-x + a * math.log(x) - math.lgamma(a))


def _gamma_q_cf(a, x, n_iter=500):
    """正则化上不完全Gamma函数 Q(a,x) 的连分式展开 (Lentz)"""
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, n_iter + 1):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 3e-14:
            break
    return h * math.exp(-x + a * math.log(x) - math.lgamma(a))


def _chi2_sf(x, df):
    """卡方分布上尾概率 — 用于逻辑回归整体似然比检验"""
    if x <= 0 or df <= 0:
        return 1.0
    a, z = df / 2.0, x / 2.0
    if z < a + 1.0:
        return max(0.0, 1.0 - _gamma_p_series(a, z))
    return _gamma_q_cf(a, z)


def _norm_ppf(p):
    """标准正态分位数 (二分逼近, 无需 scipy)"""
    if p <= 0:
        return -8.0
    if p >= 1:
        return 8.0
    lo, hi = -8.0, 8.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if _norm_cdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _percentile_ci(boot_sorted, ci=0.95):
    B = len(boot_sorted)
    alpha = (1 - ci) / 2
    lo = boot_sorted[min(max(int(B * alpha), 0), B - 1)]
    hi = boot_sorted[min(max(int(B * (1 - alpha)), 0), B - 1)]
    return (lo, hi)


def _bca_ci(theta_hat, boot_sorted, jack, ci=0.95):
    """BCa (bias-corrected and accelerated) 置信区间

    相对 percentile 的两处校正:
      z0 — 偏差校正: bootstrap 分布中位数相对观测值的偏移
      a  — 加速度: 由 jackknife 留一法估计的偏度
    返回 ((lo, hi), z0, a)
    """
    B = len(boot_sorted)
    if B < 100 or not jack:
        return _percentile_ci(boot_sorted, ci), 0.0, 0.0
    less = sum(1 for b in boot_sorted if b < theta_hat)
    prop = min(max(less / B, 1 / (2 * B)), 1 - 1 / (2 * B))
    z0 = _norm_ppf(prop)
    n = len(jack)
    jbar = sum(jack) / n
    num = sum((jbar - j) ** 3 for j in jack)
    den = 6 * (sum((jbar - j) ** 2 for j in jack) ** 1.5)
    a = num / den if den > 0 else 0.0
    alpha = (1 - ci) / 2

    def _q(p):
        zq = _norm_ppf(p)
        denom = 1 - a * (z0 + zq)
        if abs(denom) < 1e-9:
            denom = 1e-9
        adj = _norm_cdf(z0 + (z0 + zq) / denom)
        idx = min(max(int(adj * B), 0), B - 1)
        return boot_sorted[idx]

    return (_q(alpha), _q(1 - alpha)), z0, a


def bootstrap_confidence_interval(hits, total, n_bootstrap=10000, ci=0.95, seed=42):
    """Bootstrap 置信区间 — Ultra 15.0 升级

    在旧 percentile 法基础上补齐:
      - BCa 区间(偏差 z0 + jackknife 加速度 a 校正), 作为主口径
      - percentile / BCa / Wilson 三方对比
      - seed 可配置(默认42可复现)

    参数:
        hits: 命中次数; total: 总场次
        n_bootstrap: 重采样次数; ci: 置信水平; seed: 随机种子
    返回:
        {'point_estimate','ci_lower','ci_upper','ci_width','interpretation',
         'percentile','bca','wilson','z0','acceleration','n_bootstrap','seed'}
        其中 ci_lower/ci_upper 采用 BCa 口径(向后兼容旧字段)。
    """
    if total == 0:
        return {'point_estimate': 0, 'ci_lower': 0, 'ci_upper': 1,
                'ci_width': 1, 'interpretation': '无数据',
                'percentile': (0, 1), 'bca': (0, 1), 'wilson': (0, 1),
                'z0': 0.0, 'acceleration': 0.0,
                'n_bootstrap': n_bootstrap, 'seed': seed}

    import random
    rnd = random.Random(seed)

    point_est = hits / total
    sample = [1] * hits + [0] * (total - hits)

    boot_rates = []
    for _ in range(n_bootstrap):
        boot_rates.append(sum(rnd.choices(sample, k=total)) / total)
    boot_rates.sort()

    pct_lo, pct_hi = _percentile_ci(boot_rates, ci)
    # jackknife 留一法: 去掉第 i 个观测后的命中率
    jack = [(hits - x) / (total - 1) for x in sample] if total > 1 else [point_est]
    (bca_lo, bca_hi), z0, a = _bca_ci(point_est, boot_rates, jack, ci)
    w_lo, w_hi = _wilson_ci(hits, total)

    ci_lower, ci_upper = bca_lo, bca_hi
    ci_width = ci_upper - ci_lower

    if ci_width < 0.10:
        reliability = '高精度估计'
    elif ci_width < 0.20:
        reliability = '中精度估计'
    else:
        reliability = '低精度(样本量不足)'

    interp = (f"命中率{point_est*100:.1f}% (BCa {int(ci*100)}%CI: "
              f"{ci_lower*100:.0f}%-{ci_upper*100:.0f}%), {reliability}")

    return {
        'point_estimate': round(point_est, 4),
        'ci_lower': round(ci_lower, 4),
        'ci_upper': round(ci_upper, 4),
        'ci_width': round(ci_width, 4),
        'interpretation': interp,
        'percentile': (round(pct_lo, 4), round(pct_hi, 4)),
        'bca': (round(bca_lo, 4), round(bca_hi, 4)),
        'wilson': (round(w_lo, 4), round(w_hi, 4)),
        'z0': round(z0, 4),
        'acceleration': round(a, 4),
        'n_bootstrap': n_bootstrap,
        'seed': seed,
    }


def bootstrap_metrics(verified_matches, n_bootstrap=2000, ci=0.95, seed=42):
    """指标级 Bootstrap CI — Ultra 15.0 新增

    以"整场"为重采样单位(保持每场概率向量/玩法完整), 给出核心指标的区间:
      HAD命中率 / HHAD命中率 / RPS / Log Loss / Brier / macro-F1 / ROI
    每指标输出 mean + percentile + BCa 三种口径。

    命中率类指标回答"估计有多准", 指标级 CI 回答"模型与市场的差距是否真实":
    若模型 Log Loss 的 CI 与市场重叠, 则差异不可采信。
    """
    import random

    DIRS = ['胜', '平', '负']
    rows = []
    for v in verified_matches:
        if v.get('had_hit') is None:
            continue
        p = None
        try:
            p = [float(x.strip().rstrip('%')) / 100
                 for x in str(v.get('pred_had_p', '')).split('/')]
            if len(p) != 3 or max(p) <= 0:
                p = None
        except Exception:
            p = None
        if p:
            s = sum(p)
            p = [x / s for x in p]
        actual = v.get('actual_had')
        ai = DIRS.index(actual) if actual in DIRS else None
        roi = v.get('roi') or {}
        rows.append({
            'hit': 1 if v.get('had_hit') else 0,
            'hhad_hit': (1 if v.get('hhad_hit') else 0) if v.get('hhad_hit') is not None else None,
            'p': p, 'ai': ai,
            'bet': roi.get('bet', 0) or 0, 'ret': roi.get('return', 0) or 0,
        })
    n = len(rows)
    if n < 10:
        return {'available': False, 'note': f'样本不足(n={n})'}

    def _metrics(idxs):
        """对给定下标集合计算全部指标"""
        hits = 0
        hh_n = hh_h = 0
        ll_s = rps_s = br_s = 0.0
        pn = 0
        bet_s = ret_s = 0.0
        cm = [[0] * 3 for _ in range(3)]
        for i in idxs:
            r = rows[i]
            hits += r['hit']
            if r['hhad_hit'] is not None:
                hh_n += 1
                hh_h += r['hhad_hit']
            bet_s += r['bet']
            ret_s += r['ret']
            p, ai = r['p'], r['ai']
            if p and ai is not None:
                pn += 1
                ll_s += -math.log(max(p[ai], 1e-12))
                cum_p = [p[0], p[0] + p[1], 1.0]
                cum_o = [1.0 if ai == 0 else 0.0, 1.0 if ai <= 1 else 0.0, 1.0]
                rps_s += sum((a - b) ** 2 for a, b in zip(cum_p, cum_o)) / 2
                br_s += sum((p[k] - (1.0 if k == ai else 0.0)) ** 2 for k in range(3))
                pi = p.index(max(p))
                cm[pi][ai] += 1
        m = len(idxs)
        # macro-F1
        f1s = []
        for d in range(3):
            tp = cm[d][d]
            pred = sum(cm[d])
            supp = sum(cm[k][d] for k in range(3))
            prec = tp / pred if pred else 0.0
            rec = tp / supp if supp else 0.0
            f1s.append(2 * prec * rec / (prec + rec) if prec + rec > 0 else 0.0)
        return {
            'had_hit_rate': hits / m if m else None,
            'hhad_hit_rate': hh_h / hh_n if hh_n else None,
            'rps': rps_s / pn if pn else None,
            'log_loss': ll_s / pn if pn else None,
            'brier': br_s / pn if pn else None,
            'macro_f1': sum(f1s) / 3,
            'roi': (ret_s / bet_s - 1) if bet_s > 0 else None,
        }

    rnd = random.Random(seed)
    obs = _metrics(range(n))
    boots = {k: [] for k in obs}
    for _ in range(n_bootstrap):
        idxs = rnd.choices(range(n), k=n)
        m = _metrics(idxs)
        for k, val in m.items():
            if val is not None:
                boots[k].append(val)
    for k in boots:
        boots[k].sort()

    # jackknife 留一法 (每指标独立, 仅 n 次重算)
    jacks = {k: [] for k in obs}
    for i in range(n):
        idxs = [j for j in range(n) if j != i]
        m = _metrics(idxs)
        for k, val in m.items():
            if val is not None:
                jacks[k].append(val)

    out = {'available': True, 'n': n, 'n_bootstrap': n_bootstrap, 'metrics': {}}
    for k in obs:
        if obs[k] is None or len(boots[k]) < 100:
            continue
        pct = _percentile_ci(boots[k], ci)
        (bca, z0, a) = _bca_ci(obs[k], boots[k], jacks[k], ci)
        out['metrics'][k] = {
            'mean': round(obs[k], 4),
            'percentile': (round(pct[0], 4), round(pct[1], 4)),
            'bca': (round(bca[0], 4), round(bca[1], 4)),
            'z0': round(z0, 4), 'acceleration': round(a, 4),
        }
    return out


def logistic_factor_analysis(verified_matches):
    """逻辑回归因子分析 (Ultra 6.1)

    用梯度下降拟合逻辑回归模型, 识别哪些因素显著影响预测命中率。
    这超越了简单的分组统计, 能同时控制多个变量的影响。

    模型:
        P(hit) = σ(β₀ + β₁·odds + β₂·conf_score + β₃·difficulty + β₄·agreement)
        其中 σ(x) = 1/(1+e^(-x))

    输出:
        各因子的回归系数和方向(正/负影响)
        因子重要性排序
        模型整体拟合度(伪R²)

    应用:
        1. 若odds系数显著为负 → 高赔率预测更易错, 应降级
        2. 若difficulty系数显著为负 → 高难度比赛应更保守
        3. 若conf_score系数不显著 → 置信度评级可能不准, 需校准

    参数:
        verified_matches: 验证结果列表
    返回:
        {'coefficients': dict, 'importance': list, 'pseudo_r2': float,
         'interpretation': str}
    """
    # 构建特征矩阵
    features = []
    labels = []
    for v in verified_matches:
        pred = v.get('prediction', {})
        if not isinstance(pred, dict):
            continue

        odds = float(v.get('pred_had_odds', 0) or 0)
        conf_str = str(v.get('pred_had_conf', ''))
        conf_score = stars_to_score(conf_str)
        difficulty = float(pred.get('difficulty', 0) or 0)
        agreement = float(pred.get('model_agreement', 0) or 0)

        if odds <= 0 or conf_score == 0:
            continue

        # 标准化特征
        features.append([odds, conf_score, difficulty, agreement])
        labels.append(1 if v.get('had_hit') else 0)

    n = len(labels)
    if n < 10:
        return {'coefficients': {}, 'importance': [], 'pseudo_r2': 0,
                'interpretation': f'样本不足({n}<10), 无法拟合回归模型'}

    # 标准化 (Z-score) — 先算mean和std, 再一次性标准化
    n_feat = 4
    means = [0] * n_feat
    stds = [1] * n_feat
    for f in features:
        for j in range(n_feat):
            means[j] += f[j]
    for j in range(n_feat):
        means[j] /= n
    for j in range(n_feat):
        var = sum((f[j] - means[j]) ** 2 for f in features) / n
        stds[j] = math.sqrt(max(var, 1e-10))
    for f in features:
        for j in range(n_feat):
            f[j] = (f[j] - means[j]) / max(stds[j], 0.01)

    # 梯度下降
    lr = 0.01
    n_epochs = 500
    beta = [0.0] * (n_feat + 1)  # 截距 + 4个系数

    for epoch in range(n_epochs):
        gradients = [0.0] * (n_feat + 1)
        for i in range(n):
            z = beta[0]
            for j in range(n_feat):
                z += beta[j + 1] * features[i][j]
            pred = 1.0 / (1.0 + math.exp(-max(-50, min(50, z))))
            error = pred - labels[i]
            gradients[0] += error
            for j in range(n_feat):
                gradients[j + 1] += error * features[i][j]
        for j in range(n_feat + 1):
            beta[j] -= lr * gradients[j] / n

    # 计算伪R² (McFadden)
    ll_null = 0.0
    p_mean = sum(labels) / n
    for y in labels:
        if y == 1:
            ll_null += math.log(max(p_mean, 1e-10))
        else:
            ll_null += math.log(max(1 - p_mean, 1e-10))

    ll_model = 0.0
    for i in range(n):
        z = beta[0]
        for j in range(n_feat):
            z += beta[j + 1] * features[i][j]
        pred = 1.0 / (1.0 + math.exp(-max(-50, min(50, z))))
        if labels[i] == 1:
            ll_model += math.log(max(pred, 1e-10))
        else:
            ll_model += math.log(max(1 - pred, 1e-10))

    pseudo_r2 = 1 - ll_model / ll_null if ll_null != 0 else 0

    # 因子名称和方向
    feat_names = ['赔率', '置信度', '难度', '模型一致性']
    coefficients = {}
    importance = []
    for j in range(n_feat):
        name = feat_names[j]
        coef = beta[j + 1]
        coefficients[name] = round(coef, 4)
        direction = '正影响(提高命中率)' if coef > 0 else '负影响(降低命中率)'
        importance.append((name, abs(coef), direction))
    importance.sort(key=lambda x: x[1], reverse=True)

    # ---- Ultra 18.0: Wald 推断 + 整体似然比检验 ----
    # Fisher 信息矩阵 = X'WX, 其逆的对角线即系数方差
    def _matrix_inverse(mat):
        n_ = len(mat)
        aug = [list(mat[i]) + [1.0 if i == j else 0.0 for j in range(n_)]
               for i in range(n_)]
        for col in range(n_):
            pivot = max(range(col, n_), key=lambda r: abs(aug[r][col]))
            if abs(aug[pivot][col]) < 1e-12:
                return None
            aug[col], aug[pivot] = aug[pivot], aug[col]
            div = aug[col][col]
            aug[col] = [v / div for v in aug[col]]
            for r in range(n_):
                if r == col:
                    continue
                factor = aug[r][col]
                aug[r] = [aug[r][k] - factor * aug[col][k]
                          for k in range(2 * n_)]
        return [row[n_:] for row in aug]

    design = [[1.0] + row for row in features]
    fisher = [[0.0] * (n_feat + 1) for _ in range(n_feat + 1)]
    fitted = []
    for row in design:
        z = sum(b * x for b, x in zip(beta, row))
        fitted.append(1.0 / (1.0 + math.exp(-max(-50, min(50, z)))))
    for row, pred in zip(design, fitted):
        w = max(pred * (1 - pred), 1e-10)
        for i in range(n_feat + 1):
            for j in range(n_feat + 1):
                fisher[i][j] += w * row[i] * row[j]
    cov = _matrix_inverse(fisher)

    factor_stats = []
    pvals = []
    for j in range(n_feat):
        se = math.sqrt(max(cov[j + 1][j + 1], 0.0)) if cov else 0.0
        z = (beta[j + 1] / se) if se > 0 else 0.0
        pval = 2 * (1 - _norm_cdf(abs(z)))
        pvals.append(pval)
        factor_stats.append({
            'factor': feat_names[j],
            'coef': round(beta[j + 1], 4),
            'odds_ratio': round(math.exp(beta[j + 1]), 4),
            'se': round(se, 4),
            'z': round(z, 4),
            'p': round(pval, 6),
            'ci95': ([round(beta[j + 1] - 1.96 * se, 4),
                      round(beta[j + 1] + 1.96 * se, 4)] if se > 0 else None),
        })
    for stat, adj in zip(factor_stats, _bh_fdr(pvals)):
        stat['p_bh'] = round(adj, 6)
        stat['significant'] = adj < 0.05

    significant_factors = [s['factor'] for s in factor_stats if s['significant']]

    # 整体检验: H0 所有系数为0, LR ~ chi2(n_feat)
    lr_stat = max(0.0, 2 * (ll_model - ll_null))
    lr_p = _chi2_sf(lr_stat, n_feat)
    lr_test = {'lr_stat': round(lr_stat, 4), 'df': n_feat,
               'p': round(lr_p, 6), 'significant': lr_p < 0.05}

    # 解释
    top_factor = importance[0] if importance else ('无', 0, '')
    interp = f"伪R²={pseudo_r2:.3f}, 最重要因子: {top_factor[0]}({top_factor[2]})"
    if significant_factors:
        interp += f", 整体LR p={lr_p:.4f}, 显著因子: {'、'.join(significant_factors)}"
    else:
        interp += f", 整体LR p={lr_p:.4f}, BH校正后无显著因子"

    return {
        'coefficients': coefficients,
        'importance': [(name, round(imp, 4), direction) for name, imp, direction in importance],
        'pseudo_r2': round(pseudo_r2, 4),
        'sample_size': n,
        'interpretation': interp,
        'factor_stats': factor_stats,
        'lr_test': lr_test,
        'significant_factors': significant_factors,
        'n_significant': len(significant_factors),
    }


def calculate_brier_score(verified_matches):
    """Brier 分数 — Ultra 16.0 重写

    旧口径(已保留为 legacy): (预测方向概率 - 命中0/1)^2 的二分类 Brier,
    只评 argmax 方向, 忽略概率在其余两个方向的错误分配, 实测把 0.587 的真实
    误差显示成 0.2375 并误判"良好"。

    新主口径(与 bootstrap_metrics 统一): 真正的 3 分类 Brier
        BS = (1/N) Σ_i Σ_k (p_ik - o_ik)^2

    同时输出:
      - BSS (Brier Skill Score): 1 - BS/BS_ref, 基准为气候分布与均匀分布
      - Murphy 分解: BS = REL(校准误差) - RES(区分度) + UNC(不确定性)
        多分类恒等式按"每类二分解后求和"实现, UNC = Σ clim_k(1-clim_k) = BS_clim
      - HHAD(让球胜平负)同口径 Brier + BSS
    """
    DIRS = ['胜', '平', '负']
    HDIRS = ['让胜', '让平', '让负']

    def _parse(p_str, dirs):
        try:
            p = [float(x.strip().rstrip('%')) / 100 for x in str(p_str).split('/')]
        except Exception:
            return None
        if len(p) != 3 or max(p) <= 0:
            return None
        s = sum(p)
        return [x / s for x in p]

    def _decompose(probs_list, actual_idxs, n_bins=10):
        """Murphy 分解: 对每类做二分类分解后求和 (多分类 BS = Σ 各类 BS)"""
        N = len(actual_idxs)
        clim = [actual_idxs.count(k) / N for k in range(3)]
        rel = res = unc = 0.0
        per_class = {}
        for k in range(3):
            bins = {}
            for p, ai in zip(probs_list, actual_idxs):
                b = min(int(p[k] * n_bins), n_bins - 1)
                bins.setdefault(b, []).append((p[k], 1.0 if ai == k else 0.0))
            rel_k = res_k = 0.0
            for b, items in bins.items():
                nb = len(items)
                p_bar = sum(x[0] for x in items) / nb
                o_bar = sum(x[1] for x in items) / nb
                rel_k += (nb / N) * (p_bar - o_bar) ** 2
                res_k += (nb / N) * (o_bar - clim[k]) ** 2
            unc_k = clim[k] * (1 - clim[k])
            bs_k = sum((p[k] - (1.0 if ai == k else 0.0)) ** 2
                       for p, ai in zip(probs_list, actual_idxs)) / N
            per_class[DIRS[k]] = {'brier': round(bs_k, 4),
                                  'reliability': round(rel_k, 4),
                                  'resolution': round(res_k, 4),
                                  'uncertainty': round(unc_k, 4)}
            rel += rel_k
            res += res_k
            unc += unc_k
        return {'reliability': round(rel, 4), 'resolution': round(res, 4),
                'uncertainty': round(unc, 4), 'climatology': [round(x, 4) for x in clim],
                'per_class': per_class}

    def _block(probs_list, actual_idxs):
        if not probs_list:
            return None
        N = len(probs_list)
        bs = sum(sum((p[k] - (1.0 if ai == k else 0.0)) ** 2 for k in range(3))
                 for p, ai in zip(probs_list, actual_idxs)) / N
        dec = _decompose(probs_list, actual_idxs)
        clim = dec['climatology']
        bs_clim = sum(clim[k] * (1 - clim[k]) for k in range(3))
        return {
            'brier': round(bs, 4),
            'bs_clim': round(bs_clim, 4),
            'bss_clim': round(1 - bs / bs_clim, 4) if bs_clim > 0 else None,
            'bss_uniform': round(1 - bs / (2 / 3), 4),
            'decomposition': dec,
            'n': N,
        }

    had_probs, had_actuals, binary_scores = [], [], []
    hhad_probs, hhad_actuals = [], []
    for v in verified_matches:
        p = _parse(v.get('pred_had_p', ''), DIRS)
        actual = v.get('actual_had')
        if p and actual in DIRS:
            ai = DIRS.index(actual)
            had_probs.append(p)
            had_actuals.append(ai)
            pred_dir = v.get('pred_had_dir', '')
            if pred_dir in DIRS:
                hit = 1.0 if v.get('had_hit') else 0.0
                binary_scores.append((p[DIRS.index(pred_dir)] - hit) ** 2)
        hp = _parse(v.get('pred_hhad_p', ''), HDIRS)
        hactual = v.get('actual_hhad')
        if hp and hactual in HDIRS:
            hhad_probs.append(hp)
            hhad_actuals.append(HDIRS.index(hactual))

    had = _block(had_probs, had_actuals)
    if not had:
        return {'brier': None, 'interpretation': '数据不足'}

    bss = had['bss_clim']
    if bss is None:
        interp = '基准不适用(样本实际结果单一, BSS 无定义)'
    elif bss >= 0.15:
        interp = '优秀(BSS≥0.15)'
    elif bss >= 0.05:
        interp = '良好(0.05≤BSS<0.15)'
    elif bss >= 0:
        interp = '一般(仅略优于气候基准)'
    else:
        interp = '需改进(不如气候基准)'

    hhad = _block(hhad_probs, hhad_actuals)
    dec = had['decomposition']
    return {
        'brier': had['brier'],                       # 主口径: multiclass
        'brier_multi': had['brier'],
        'brier_binary': round(sum(binary_scores) / len(binary_scores), 4) if binary_scores else None,
        'n': had['n'],
        'bs_clim': had['bs_clim'],
        'bss_clim': had['bss_clim'],
        'bss_uniform': had['bss_uniform'],
        'climatology': dec['climatology'],
        'decomposition': {'reliability': dec['reliability'],
                          'resolution': dec['resolution'],
                          'uncertainty': dec['uncertainty']},
        'per_class': dec['per_class'],
        'hhad_brier': hhad['brier'] if hhad else None,
        'hhad_bss': hhad['bss_clim'] if hhad else None,
        'hhad_decomposition': ({'reliability': hhad['decomposition']['reliability'],
                                'resolution': hhad['decomposition']['resolution'],
                                'uncertainty': hhad['decomposition']['uncertainty']} if hhad else None),
        'interpretation': interp,
    }


def verify_kelly_bets(verified_matches):
    """验证Kelly投注策略的实际收益
    
    检查预测中标记为value=True的投注是否真的盈利
    """
    kelly_bets = []
    for v in verified_matches:
        # 从prediction中获取kelly数据(Pro 3.0新增)
        pred = v.get('prediction', v)  # 兼容不同数据结构
        kelly_data = None
        if isinstance(pred, dict):
            kelly_data = pred.get('kelly')
        if not kelly_data:
            # 从verified_match中直接获取
            continue

        had_kelly = kelly_data.get('HAD', {})
        if not had_kelly.get('value'):
            continue

        stake_pct = had_kelly.get('stake_pct', 0)
        if stake_pct <= 0:
            continue

        pred_odds = float(v.get('pred_had_odds') or 0)
        if pred_odds <= 0:
            continue

        bet = stake_pct / 100  # 转为比例
        if v.get('had_hit'):
            ret = bet * (pred_odds - 1)
        else:
            ret = -bet

        kelly_bets.append({
            'key': v.get('key', ''),
            'stake': round(bet * 100, 1),
            'odds': pred_odds,
            'hit': v.get('had_hit', False),
            'return': round(ret * 100, 1),
        })

    if not kelly_bets:
        return None

    total_stake = sum(b['stake'] for b in kelly_bets)
    total_return = sum(b['return'] for b in kelly_bets)
    # 修正ROI计算
    roi = (total_return / total_stake * 100) if total_stake > 0 else 0

    return {
        'bets': kelly_bets,
        'total_stake': round(total_stake, 1),
        'total_return': round(total_return, 1),
        'roi': round(roi, 1),
        'profitable': total_return > 0,
    }


HTML_CSS = """
:root {
  --bg: #0f1117; --bg2: #1a1d27; --bg3: #252937;
  --ink: #e8eaed; --muted: #8b92a5; --rule: #2d3142;
  --accent: #00d4aa; --green: #4ade80; --red: #f87171; --yellow: #ffd93d;
}
* { margin: 0; padding: 0; box-sizing: border-box; }
body {
  background: var(--bg); color: var(--ink);
  font-family: -apple-system, "Segoe UI", "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
  line-height: 1.7; font-size: 15px;
}
.container { max-width: 900px; margin: 0 auto; padding: 2rem 1.5rem 4rem; }
.hero { text-align: center; padding: 3rem 1rem 2rem; border-bottom: 1px solid var(--rule); margin-bottom: 2.5rem; }
.hero h1 { font-size: 1.8rem; font-weight: 800; margin-bottom: 0.5rem; }
.hero .subtitle { color: var(--muted); font-size: 0.95rem; }
.hero .badge {
  display: inline-block; padding: 0.3rem 1rem;
  background: rgba(0,212,170,0.12); border: 1px solid rgba(0,212,170,0.3);
  border-radius: 100px; color: var(--accent); font-size: 0.85rem; font-weight: 600; margin-top: 0.75rem;
}
.section { margin-bottom: 2.5rem; }
.section h2 {
  font-size: 1.25rem; font-weight: 700; margin-bottom: 1rem;
  padding-bottom: 0.5rem; border-bottom: 1px solid var(--rule);
  display: flex; align-items: center; gap: 0.5rem;
}
.section h2 .num { color: var(--accent); font-family: "SF Mono", monospace; font-size: 0.9rem; }
table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
th {
  text-align: left; padding: 0.6rem 0.75rem; color: var(--muted);
  font-weight: 600; font-size: 0.82rem; text-transform: uppercase;
  letter-spacing: 0.03em; border-bottom: 1px solid var(--rule);
}
td { padding: 0.7rem 0.75rem; border-bottom: 1px solid var(--rule); }
tr:hover td { background: rgba(255,255,255,0.02); }
.score { font-family: "SF Mono", monospace; font-weight: 700; font-size: 1rem; }
.hit { color: var(--green); font-weight: 700; }
.miss { color: var(--red); font-weight: 700; }
.tag {
  display: inline-block; padding: 0.15rem 0.5rem; border-radius: 4px;
  font-size: 0.78rem; font-weight: 600;
}
.tag-blue { background: rgba(0,212,170,0.12); color: var(--accent); }
.stat-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 1rem; margin-bottom: 1.5rem;
}
.stat-card {
  background: var(--bg2); border: 1px solid var(--rule); border-radius: 12px;
  padding: 1.2rem 1.25rem; text-align: center;
}
.stat-card .value { font-size: 2rem; font-weight: 800; font-family: "SF Mono", monospace; margin-bottom: 0.25rem; }
.stat-card .label { color: var(--muted); font-size: 0.82rem; }
.stat-card.green .value { color: var(--green); }
.stat-card.red .value { color: var(--red); }
.stat-card.accent .value { color: var(--accent); }
.stat-card.yellow .value { color: var(--yellow); }
.callout {
  background: rgba(0,212,170,0.06); border-left: 3px solid var(--accent);
  border-radius: 0 8px 8px 0; padding: 1rem 1.25rem; margin: 1rem 0; font-size: 0.9rem;
}
.callout.warning { background: rgba(255,217,61,0.06); border-left-color: var(--yellow); }
.callout strong { color: var(--ink); }
.lessons { counter-reset: lesson; }
.lessons li {
  list-style: none; position: relative; padding-left: 2.5rem;
  margin-bottom: 0.75rem; font-size: 0.9rem;
}
.lessons li::before {
  counter-increment: lesson; content: counter(lesson);
  position: absolute; left: 0; top: 0; width: 1.8rem; height: 1.8rem;
  background: var(--bg3); border-radius: 50%; display: flex;
  align-items: center; justify-content: center; font-size: 0.78rem;
  font-weight: 700; color: var(--accent); font-family: "SF Mono", monospace;
}
.match-card {
  background: var(--bg2); border: 1px solid var(--rule); border-radius: 12px;
  padding: 1.5rem; margin-bottom: 1.2rem;
}
.match-card .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 1rem; }
.match-card .match-id { font-family: "SF Mono", monospace; color: var(--accent); font-weight: 700; font-size: 0.85rem; }
.match-card .league { color: var(--muted); font-size: 0.85rem; }
.match-card .teams { font-size: 1.1rem; font-weight: 700; margin-bottom: 0.5rem; }
.match-card .score-row {
  font-size: 1.3rem; font-weight: 800; font-family: "SF Mono", monospace;
  color: var(--yellow); margin-bottom: 0.5rem;
}
.detail-table { font-size: 0.85rem; }
.detail-table th { font-size: 0.78rem; }
.detail-table td { padding: 0.5rem 0.75rem; }
footer { margin-top: 3rem; padding-top: 1.5rem; border-top: 1px solid var(--rule); text-align: center; color: var(--muted); font-size: 0.82rem; }
@media (max-width: 600px) { .stat-grid { grid-template-columns: 1fr 1fr; } .container { padding: 1rem; } .hero h1 { font-size: 1.4rem; } }
"""


def metric_skill_analysis(verified_matches, market_hit=None, window=20,
                          market_model_hit=None, market_n=None):
    """四指标基准技能分 + 时间趋势 — Ultra 17.0

    覆盖 HAD命中率 / HHAD命中率 / RPS / macro-F1:
      - 基准技能分: 多数类、均匀、气候分布、市场(可选)四类基准
      - macro-F1 结构上限: 零预测类(如平)使 F1=0, 上限=(3-零预测类数)/3,
        避免把"结构上限 0.667"误读成"离满分 1.0 还差很远"
      - 时间趋势: 前后半对比 + 非重叠滚动窗口(默认20场)

    HHAD 口径说明(2026-11-12 核查):
      分母 = hhad_hit 非 None 且实际让球方向可归一化的场次, 不因 HAD 概率缺失被剔除。
      覆盖率分母 = 本批至少有一项有效 HAD/HHAD 验证数据的场次。
      受让胜/受让平/受让负 与 让胜/让平/让负 经 _norm_dir 归一化,
      仅按 '让胜/让平/让负' 字面过滤会漏掉受让盘, 得出偏低的命中率。
    """
    DIRS = ['胜', '平', '负']

    def _parse(s):
        try:
            p = [float(x.strip().rstrip('%')) / 100 for x in str(s).split('/')]
        except Exception:
            return None
        if len(p) != 3 or max(p) <= 0:
            return None
        t = sum(p)
        return [x / t for x in p]

    def _rps(p, ai):
        cp = [p[0], p[0] + p[1]]
        co = [1.0 if ai == 0 else 0.0, 1.0 if ai <= 1 else 0.0]
        return sum((a - b) ** 2 for a, b in zip(cp, co)) / 2

    def _macro_f1(cm):
        f1s = []
        for k in range(3):
            tp = cm[k][k]
            pr = sum(cm[k])
            sp = sum(cm[j][k] for j in range(3))
            prec = tp / pr if pr else 0.0
            rec = tp / sp if sp else 0.0
            f1s.append(2 * prec * rec / (prec + rec) if prec + rec else 0.0)
        return f1s

    recs = []
    for v in verified_matches:
        p = _parse(v.get('pred_had_p'))
        actual = v.get('actual_had')
        pred_dir = v.get('pred_had_dir')
        had_valid = bool(p and actual in DIRS and pred_dir in DIRS)
        hhad_hit = v.get('hhad_hit')
        hhad_ai = _norm_dir(v.get('actual_hhad'))
        hhad_valid = hhad_hit is not None and hhad_ai in DIRS
        if not had_valid and not hhad_valid:
            continue
        recs.append({
            'p': p if had_valid else None,
            'ai': DIRS.index(actual) if actual in DIRS else None,
            'pi': DIRS.index(pred_dir) if pred_dir in DIRS else None,
            'hhad_hit': hhad_hit if hhad_valid else None,
            'hhad_ai': hhad_ai,
            'date': str(v.get('verify_date') or v.get('date')
                        or v.get('matchDate') or v.get('match_date') or ''),
        })
    had_recs = [x for x in recs if x['p'] is not None]
    n = len(had_recs)
    if n < 10:
        return {'available': False, 'note': f'样本不足(n={n})'}

    def _block(items):
        had = [x for x in items if x['p'] is not None]
        m = len(had)
        if not m:
            return None
        cm = [[0] * 3 for _ in range(3)]
        for x in had:
            cm[x['pi']][x['ai']] += 1
        f1s = _macro_f1(cm)
        zero_pred = [DIRS[k] for k in range(3) if sum(cm[k]) == 0]
        hh = [x for x in items
              if x['hhad_hit'] is not None and x['hhad_ai'] in DIRS]
        hh_actuals = [x['hhad_ai'] for x in hh]
        actuals = [x['ai'] for x in had]
        maj_n = max(actuals.count(k) for k in range(3))
        clim = [actuals.count(k) / m for k in range(3)]
        rps_v = sum(_rps(x['p'], x['ai']) for x in had) / m
        clim_rps = sum(_rps(clim, x['ai']) for x in had) / m
        uni_rps = sum(_rps([1 / 3] * 3, x['ai']) for x in had) / m
        ceiling = (3 - len(zero_pred)) / 3
        return {
            'n': m,
            'had_hit_rate': round(sum(1 for x in had if x['pi'] == x['ai']) / m, 4),
            'majority_baseline': round(maj_n / m, 4),
            'hhad_n': len(hh),
            'hhad_coverage': round(len(hh) / len(items), 4),
            'hhad_hit_rate': round(sum(1 for x in hh if x['hhad_hit']) / len(hh), 4) if hh else None,
            'hhad_majority': (round(max(hh_actuals.count(k) for k in DIRS) / len(hh_actuals), 4)
                              if hh_actuals else None),
            'rps': round(rps_v, 4),
            'rpss_clim': round(1 - rps_v / clim_rps, 4) if clim_rps > 0 else None,
            'rpss_uniform': round(1 - rps_v / uni_rps, 4),
            'macro_f1': round(sum(f1s) / 3, 4),
            'per_class_f1': [round(x, 4) for x in f1s],
            'zero_pred_classes': zero_pred,
            'macro_f1_ceiling': round(ceiling, 4),
            'macro_f1_ceiling_ratio': round((sum(f1s) / 3) / ceiling, 4) if ceiling > 0 else None,
        }

    overall = _block(recs)
    # 多数类 macro-F1 基准(全猜多数类), 与 HAD 有效样本保持一致
    maj_idx = max(range(3), key=lambda k: sum(1 for x in had_recs if x['ai'] == k))
    cm_maj = [[0] * 3 for _ in range(3)]
    for x in had_recs:
        cm_maj[maj_idx][x['ai']] += 1
    maj_f1 = sum(_macro_f1(cm_maj)) / 3
    overall['macro_f1_majority_baseline'] = round(maj_f1, 4)
    overall['had_delta_majority_pp'] = round(
        (overall['had_hit_rate'] - overall['majority_baseline']) * 100, 2)
    if market_hit is not None:
        # 市场对比优先使用 McNemar 配对样本, 避免总体模型命中率与配对子样本市场命中率混比
        paired_model_hit = (market_model_hit if market_model_hit is not None
                            else overall['had_hit_rate'])
        overall['market_hit_rate'] = market_hit
        overall['market_model_hit_rate'] = paired_model_hit
        overall['market_n'] = market_n
        overall['had_delta_market_pp'] = round((paired_model_hit - market_hit) * 100, 2)
    if overall['hhad_hit_rate'] is not None and overall['hhad_majority'] is not None:
        overall['hhad_delta_majority_pp'] = round(
            (overall['hhad_hit_rate'] - overall['hhad_majority']) * 100, 2)

    # 时间趋势
    dated = [x for x in recs if x['date']]
    trend = {'available': False}
    rolling = []
    if len(dated) >= 20:
        dated.sort(key=lambda x: x['date'])
        dates = sorted(set(x['date'] for x in dated))
        split = dates[len(dates) // 2]
        first = _block([x for x in dated if x['date'] < split])
        second = _block([x for x in dated if x['date'] >= split])
        deltas = {}
        for k in ('had_hit_rate', 'hhad_hit_rate', 'rps', 'macro_f1'):
            a, b = (first or {}).get(k), (second or {}).get(k)
            if a is not None and b is not None:
                # RPS 越低越好, 其余越高越好; 无变化单独标为持平
                if k == 'rps':
                    direction = '改善' if b < a else ('退化' if b > a else '持平')
                else:
                    direction = '改善' if b > a else ('退化' if b < a else '持平')
                deltas[k] = {'first': a, 'second': b, 'delta': round(b - a, 4),
                             'direction': direction}
        trend = {'available': True, 'split_date': split,
                 'first': first, 'second': second, 'deltas': deltas}
        for i in range(0, len(dated), window):
            chunk = dated[i:i + window]
            if len(chunk) < max(10, window // 2):
                continue
            b = _block(chunk)
            if not b:
                continue
            rolling.append({'range': f'{chunk[0]["date"]}~{chunk[-1]["date"]}',
                            'n': b['n'], 'had': b['had_hit_rate'],
                            'hhad': b['hhad_hit_rate'], 'rps': b['rps'],
                            'macro_f1': b['macro_f1']})
    return {'available': True, 'n': n, 'total_n': len(recs), 'overall': overall,
            'trend': trend, 'rolling': rolling}


def _wilson_interval(hits, n, z=1.96):
    """Wilson 得分区间 — 小样本比例区间, 优于正态近似"""
    if n <= 0:
        return 0.0, 1.0
    p = hits / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def _num(value, default=0.0):
    """宽松转float — 兼容 '', None, '58%', '1.85'"""
    if value is None or value == '':
        return default
    try:
        return float(str(value).strip().rstrip('%'))
    except Exception:
        return default


def betting_roi_analysis(verified_matches, n_bootstrap=1000, seed=42):
    """累计 ROI / 最大回撤 / Bootstrap 区间 — Ultra 18.0

    口径:
      固定 1 单位注额, 命中按欧洲赔率结算: 净收益 = 赔率-1, 未中 = -1。
      ROI = 净收益 / 总注额。按验证日期累计, 并计算最大回撤 (单位: 注)。

    同时输出赔率分档与主推层级分档, 用于定位亏损来源; 并与 Kelly 策略对照。
    """
    import random

    def _settle(items, odds_fn, hit_key):
        bets = []
        for v in items:
            odds = _num(odds_fn(v))
            if odds <= 1.0:
                continue
            hit = bool(v.get(hit_key))
            bets.append({
                'date': str(v.get('verify_date') or v.get('match_date') or ''),
                'key': str(v.get('key') or v.get('match_key') or ''),
                'odds': odds,
                'hit': hit,
                'ret': odds - 1.0 if hit else -1.0,
                'level': str(v.get('guide_level') or ''),
            })
        return bets

    def _summary(bets):
        n = len(bets)
        if not n:
            return {'available': False}
        hits = sum(1 for b in bets if b['hit'])
        net = sum(b['ret'] for b in bets)
        daily = {}
        for b in sorted(bets, key=lambda x: (x['date'], x['key'])):
            d = b['date'] or '未知'
            daily[d] = daily.get(d, 0.0) + b['ret']
        cum = peak = max_dd = 0.0
        curve = []
        for d in sorted(daily):
            cum += daily[d]
            peak = max(peak, cum)
            max_dd = max(max_dd, peak - cum)
            curve.append({'date': d, 'net': round(daily[d], 2), 'cum': round(cum, 2)})

        rng = random.Random(seed)
        rets = [b['ret'] for b in bets]
        means = []
        for _ in range(n_bootstrap):
            means.append(sum(rets[rng.randrange(n)] for _ in range(n)) / n)
        means.sort()
        lo = means[max(0, int(0.025 * n_bootstrap) - 1)]
        hi = means[min(n_bootstrap - 1, int(0.975 * n_bootstrap))]

        bucket_defs = [(0.0, 1.5, '≤1.50'), (1.5, 2.0, '1.50-2.00'),
                       (2.0, 3.0, '2.00-3.00'), (3.0, 1e9, '>3.00')]
        by_odds = {}
        for low, high, label in bucket_defs:
            group = [b for b in bets if low < b['odds'] <= high]
            if group:
                by_odds[label] = {
                    'n': len(group),
                    'hits': sum(1 for b in group if b['hit']),
                    'roi': round(sum(b['ret'] for b in group) / len(group), 4),
                }
        by_level = {}
        for level in sorted({b['level'] for b in bets if b['level']}):
            group = [b for b in bets if b['level'] == level]
            by_level[level] = {
                'n': len(group),
                'hits': sum(1 for b in group if b['hit']),
                'rate': round(sum(1 for b in group if b['hit']) / len(group), 4),
                'roi': round(sum(b['ret'] for b in group) / len(group), 4),
            }

        return {
            'available': True, 'n': n, 'hits': hits,
            'hit_rate': round(hits / n, 4),
            'net': round(net, 4), 'roi': round(net / n, 6),
            'roi_ci95': [round(lo, 6), round(hi, 6)],
            'max_drawdown': round(max_dd, 4),
            'avg_odds': round(sum(b['odds'] for b in bets) / n, 4),
            'curve': curve, 'by_odds': by_odds, 'by_level': by_level,
        }

    had_rows = [v for v in verified_matches if v.get('had_hit') is not None]
    primary_rows = [v for v in verified_matches if v.get('primary_hit') is not None]
    guide_rows = [v for v in verified_matches if v.get('guide_hit') is not None]

    def _primary_odds(v):
        return _num(v.get('pred_hhad_odds') if str(v.get('pb_market') or '').startswith('HHAD')
                    else v.get('pred_had_odds'))

    def _guide_odds(v):
        bet = str(v.get('guide_bet') or '')
        return (v.get('pred_hhad_odds') if bet.startswith(('让', '受让'))
                else v.get('pred_had_odds'))

    had = _summary(_settle(had_rows, lambda v: v.get('pred_had_odds'), 'had_hit'))
    primary = _summary(_settle(primary_rows, _primary_odds, 'primary_hit'))
    guide = _summary(_settle(guide_rows, _guide_odds, 'guide_hit'))

    kelly = verify_kelly_bets(verified_matches)

    parts = []
    for label, out in (('HAD', had), ('PDF主推', primary), ('四档引导', guide)):
        if out.get('available'):
            parts.append(f"{label} ROI={out['roi']*100:+.2f}% "
                         f"(净{out['net']:+.2f}单位/回撤{out['max_drawdown']:.2f})")
    interp = '; '.join(parts) if parts else '无可结算注单(缺少有效赔率)'

    return {
        'available': bool(had.get('available') or primary.get('available')
                          or guide.get('available')),
        'had': had, 'primary': primary, 'guide': guide,
        'kelly': kelly, 'interpretation': interp,
    }


def primary_direction_analysis(verified_matches, min_bin=8):
    """主推方向: 覆盖率 / 命中 / 概率校准 / 动态门槛 — Ultra 18.0

    主推 = PDF 给出的 primary_bet。除了命中率, 这里检查"声称概率是否可信":
    以 1/赔率 作为市场隐含胜率分箱, 对比实际命中率; 并给出建议下注门槛。
    """
    total = len(verified_matches)
    primary = [v for v in verified_matches if v.get('primary_hit') is not None]

    def _pb_dir(option, market, actual):
        """从 pb_option 直接重算命中 — 历史库的 pb_hit 存的是旧口径(未做让球归一化)"""
        opt = str(option or '')
        if not opt or not actual:
            return None
        body = opt.replace('HHAD', '').replace('HAD', '')
        if '双选' in opt or '/' in body:
            parts = [p for p in body.split('/') if p]
            return any(p[-1] == str(actual)[-1] for p in parts)
        return body[-1:] == str(actual)[-1:]

    pb = []
    for v in verified_matches:
        if not v.get('pb_option'):
            continue
        market = str(v.get('pb_market') or
                     ('HHAD' if str(v['pb_option']).startswith('HHAD') else 'HAD'))
        actual = v.get('actual_hhad') if market.startswith('HHAD') else v.get('actual_had')
        hit = _pb_dir(v.get('pb_option'), market, actual)
        if hit is None:
            continue
        row = dict(v)
        row['_pb_hit_calc'] = hit
        pb.append(row)
    guide = [v for v in verified_matches if v.get('guide_hit') is not None]

    def _rate(rows, key):
        if not rows:
            return {'n': 0, 'hits': 0, 'rate': None, 'ci95': None}
        hits = sum(1 for v in rows if v.get(key))
        lo, hi = _wilson_interval(hits, len(rows))
        return {'n': len(rows), 'hits': hits, 'rate': round(hits / len(rows), 4),
                'ci95': [round(lo, 4), round(hi, 4)]}

    def _primary_odds(v):
        return _num(v.get('pred_hhad_odds') if str(v.get('pb_market') or '').startswith('HHAD')
                    else v.get('pred_had_odds'))

    by_level = {}
    for level in sorted({str(v.get('guide_level') or '') for v in guide} - {''}):
        by_level[level] = _rate([v for v in guide if str(v.get('guide_level') or '') == level],
                                'guide_hit')

    by_market = {}
    for market in sorted({str(v.get('pb_market') or '') for v in primary} - {''}):
        by_market[market] = _rate(
            [v for v in primary if str(v.get('pb_market') or '') == market], 'primary_hit')

    # 概率校准: 市场隐含胜率分箱 vs 实际命中
    bins = [(0.0, 0.33, '<33%'), (0.33, 0.45, '33-45%'),
            (0.45, 0.60, '45-60%'), (0.60, 1.01, '≥60%')]
    calibration = []
    for low, high, label in bins:
        group = []
        for v in primary:
            odds = _primary_odds(v)
            if odds <= 1.0:
                continue
            if low < (1.0 / odds) <= high:
                group.append(v)
        if not group:
            continue
        hits = sum(1 for v in group if v.get('primary_hit'))
        implied = sum(1.0 / _primary_odds(v) for v in group) / len(group)
        avg_odds = sum(_primary_odds(v) for v in group) / len(group)
        lo_w, _ = _wilson_interval(hits, len(group))
        calibration.append({
            'bin': label, 'n': len(group), 'hits': hits,
            'actual': round(hits / len(group), 4),
            'implied': round(implied, 4),
            'avg_odds': round(avg_odds, 4),
            'ev_lower': round(lo_w * avg_odds - 1, 4),
        })

    # 动态门槛: 从高隐含胜率往下, 找到 Wilson 下界仍为正期望的最低分箱
    threshold = {'recommended_min_implied': None, 'reason': '样本不足, 不建议设门槛'}
    usable = [c for c in calibration if c['n'] >= min_bin]
    if usable:
        threshold['reason'] = '各隐含胜率档的正期望下界均 ≤0, 建议观望'
        for c in reversed(usable):
            if c['ev_lower'] > 0:
                threshold = {
                    'recommended_min_implied': c['implied'],
                    'bin': c['bin'],
                    'ev_lower': c['ev_lower'],
                    'reason': (f"{c['bin']} 区间 n={c['n']}, "
                               f"Wilson下界EV={c['ev_lower']:+.3f} > 0"),
                }
            else:
                break

    overall_p = _rate(primary, 'primary_hit')
    interp = (f"主推覆盖 {len(primary)}/{total} 场, 命中 "
              f"{(overall_p['rate'] or 0)*100:.1f}% "
              f"(95%CI {(overall_p['ci95'] or [0, 0])[0]*100:.0f}-"
              f"{(overall_p['ci95'] or [0, 0])[1]*100:.0f}%)")
    if threshold['recommended_min_implied'] is not None:
        interp += f"; 建议仅投隐含胜率≥{threshold['recommended_min_implied']*100:.0f}% 的主推"
    else:
        interp += '; 各档均未跑出正期望, 建议观望'

    return {
        'available': bool(primary),
        'n': total,
        'primary': overall_p,
        'pb': _rate(pb, '_pb_hit_calc'),
        'guide': _rate(guide, 'guide_hit'),
        'coverage': round(len(primary) / total, 4) if total else 0.0,
        'guide_coverage': round(len(guide) / total, 4) if total else 0.0,
        'by_level': by_level, 'by_market': by_market,
        'calibration': calibration, 'threshold': threshold,
        'interpretation': interp,
    }


def _poisson_pmf(lam, k):
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _poisson_nll(lam, y):
    """Poisson 负对数似然 (省略 log(y!) 常数项, 各口径可比)"""
    lam = max(0.05, lam)
    return lam - y * math.log(lam)


def xg_lambda_analysis(verified_matches, max_goal=8):
    """xG/λ 质量评估 — Ultra 20.1

    对每场已验证比赛, 用赛前滚动统计 (fetch_xg_rolling_stats) 重算
    xG 口径 λ, 与真实比分比较, 输出 proper scoring 指标:
      nll  — Poisson 负对数似然 (越低越好)
      mae  — 场均 |λ-实际进球|
      bias — 场均 (λ-实际进球), 正=高估; 等于"水平偏差/2", 会掩盖主客倾斜
      rps  — 由 λ 推出的 1X2 概率与实际赛果的 Ranked Probability Score

    Ultra 20.1 口径修正 (对齐生产链路):
      λ = 中性λ × 主场优势 (engine/lambda_model.py 的 home_adv 乘除法)。
      旧口径只用中性 λ, 会稳定报出"主队低估/客队高估"的假缺口。
      同时把 bias 拆成两项:
        level_bias — 水平偏差 (总λ-总进球), 反映进球总量口径
        tilt_bias  — 倾角偏差 ((λ主-λ客)-(实际主-实际客)), 反映主客分配
      恒等式: bias_home = level/2 + tilt/2, bias_away = level/2 - tilt/2。

    同时统计 xG 数据来源: real(team_xg) vs proxy(实际进球代理), 用于
    判断"真实 xG 是否已落地"。全部计算只读, 不写库。
    """
    from v215_e2e import fetch_xg_rolling_stats
    from engine.lambda_model import opponent_adjusted_lambdas
    try:
        from v215_e2e import LEAGUE_AVG_GF_MAP, LEAGUE_HOME_ADV
    except Exception:
        LEAGUE_AVG_GF_MAP, LEAGUE_HOME_ADV = {}, {}

    acc = {'n': 0, 'nll': 0.0, 'ae': 0.0, 'bias': 0.0, 'rps': 0.0,
           'lam_h': 0.0, 'lam_a': 0.0, 'goals_h': 0, 'goals_a': 0,
           'lam_h0': 0.0, 'lam_a0': 0.0, 'bias_neutral': 0.0,
           'bias_h': 0.0, 'bias_a': 0.0, 'ha': 0.0}
    by_league = {}
    real_n = proxy_n = missing = 0
    for v in verified_matches or []:
        score = str(v.get('actual_score') or '')
        m = re.match(r'^\s*(\d+)\s*[:：-]\s*(\d+)\s*$', score)
        if not m:
            continue
        hs, as_ = int(m.group(1)), int(m.group(2))
        date = str(v.get('match_date') or v.get('verify_date') or '')
        league = str(v.get('league') or '')
        home = str(v.get('home') or '')
        away = str(v.get('away') or '')
        if not (date and home and away):
            continue
        xg_h = fetch_xg_rolling_stats(home, date, league)
        xg_a = fetch_xg_rolling_stats(away, date, league)
        if not xg_h or not xg_a:
            missing += 1
            continue
        base = LEAGUE_AVG_GF_MAP.get(league, 1.3)
        lam_h0, lam_a0, _ = opponent_adjusted_lambdas(xg_h, xg_a, base)
        lam_h0 = max(0.05, min(lam_h0, 5.0))
        lam_a0 = max(0.05, min(lam_a0, 5.0))
        # Ultra 20.1 (口径对齐生产): 生产链路在 engine/lambda_model.py 才乘主场优势,
        # 评估若只用中性 λ, 会稳定报出"主队低估/客队高估"的假缺口 —
        # 大样本实测(1,456 场): 中性口径 bias 主 -0.175(5.2 SE)/客 +0.132,
        # 乘 HA 后收敛到 主 -0.038(1.1 SE)/客 +0.008, 即 HA 本身是校准的。
        _ha = LEAGUE_HOME_ADV.get(league, 1.15)
        lam_h = max(0.05, min(lam_h0 * _ha, 5.0))
        lam_a = max(0.05, min(lam_a0 / _ha, 5.0))
        # 1X2 概率 (独立 Poisson)
        ph = [_poisson_pmf(lam_h, k) for k in range(max_goal + 1)]
        pa = [_poisson_pmf(lam_a, k) for k in range(max_goal + 1)]
        p_h = p_d = p_a = 0.0
        for i in range(max_goal + 1):
            for j in range(max_goal + 1):
                p = ph[i] * pa[j]
                if i > j:
                    p_h += p
                elif i == j:
                    p_d += p
                else:
                    p_a += p
        tot = p_h + p_d + p_a
        p_h, p_d, p_a = p_h / tot, p_d / tot, p_a / tot
        outcome = 0 if hs > as_ else (1 if hs == as_ else 2)
        o1 = 1.0 if outcome <= 0 else 0.0
        o2 = 1.0 if outcome <= 1 else 0.0
        rps_v = ((p_h - o1) ** 2 + (p_h + p_d - o2) ** 2) / 2.0

        is_real = bool(xg_h.get('has_xg') and xg_a.get('has_xg'))
        if is_real:
            real_n += 1
        else:
            proxy_n += 1

        acc['n'] += 1
        acc['nll'] += _poisson_nll(lam_h, hs) + _poisson_nll(lam_a, as_)
        acc['ae'] += abs(lam_h - hs) + abs(lam_a - as_)
        acc['bias'] += (lam_h - hs) + (lam_a - as_)
        acc['rps'] += rps_v
        acc['lam_h'] += lam_h
        acc['lam_a'] += lam_a
        acc['lam_h0'] += lam_h0
        acc['lam_a0'] += lam_a0
        acc['bias_neutral'] += (lam_h0 - hs) + (lam_a0 - as_)
        acc['bias_h'] += lam_h - hs
        acc['bias_a'] += lam_a - as_
        acc['ha'] += _ha
        acc['goals_h'] += hs
        acc['goals_a'] += as_

        lb = by_league.setdefault(league or '未知', {'n': 0, 'nll': 0.0, 'ae': 0.0, 'rps': 0.0})
        lb['n'] += 1
        lb['nll'] += _poisson_nll(lam_h, hs) + _poisson_nll(lam_a, as_)
        lb['ae'] += abs(lam_h - hs) + abs(lam_a - as_)
        lb['rps'] += rps_v

    n = acc['n']
    if not n:
        return {'available': False, 'n': 0, 'missing': missing,
                'real_n': real_n, 'proxy_n': proxy_n,
                'note': '无可评估场次 (缺赛前球队统计或比分)'}
    out = {
        'available': True,
        'n': n,
        'nll': round(acc['nll'] / (2 * n), 6),
        'mae': round(acc['ae'] / (2 * n), 6),
        # bias = 两侧均值 = 水平偏差/2 (含主场优势的生产口径)
        'bias': round(acc['bias'] / (2 * n), 6),
        'bias_neutral': round(acc['bias_neutral'] / (2 * n), 6),
        'bias_home': round(acc['bias_h'] / n, 6),
        'bias_away': round(acc['bias_a'] / n, 6),
        'level_bias': round((acc['lam_h'] + acc['lam_a']
                             - acc['goals_h'] - acc['goals_a']) / n, 6),
        'tilt_bias': round((acc['lam_h'] - acc['lam_a']
                            - acc['goals_h'] + acc['goals_a']) / n, 6),
        'home_adv_mean': round(acc['ha'] / n, 4),
        'rps': round(acc['rps'] / n, 6),
        'lam_mean_home': round(acc['lam_h'] / n, 4),
        'lam_mean_away': round(acc['lam_a'] / n, 4),
        'lam_mean_home_neutral': round(acc['lam_h0'] / n, 4),
        'lam_mean_away_neutral': round(acc['lam_a0'] / n, 4),
        'goals_mean_home': round(acc['goals_h'] / n, 4),
        'goals_mean_away': round(acc['goals_a'] / n, 4),
        'real_n': real_n, 'proxy_n': proxy_n,
        'real_share': round(real_n / n, 4),
        'missing': missing,
        'by_league': {},
    }
    for lg, d in sorted(by_league.items(), key=lambda kv: -kv[1]['n'])[:8]:
        out['by_league'][lg] = {
            'n': d['n'],
            'nll': round(d['nll'] / (2 * d['n']), 4),
            'mae': round(d['ae'] / (2 * d['n']), 4),
            'rps': round(d['rps'] / d['n'], 4),
        }
    if real_n:
        out['note'] = f"xG 来源: 真实 {real_n} 场 / 代理 {proxy_n} 场"
    else:
        out['note'] = ('xG 全为实际进球代理 (team_xg 无数据): '
                       'overperformance/PPDA 两段修正未生效, 结果仅反映攻防口径')
    return out


def write_skill_state(payload):
    """写出预测端可读的技能状态快照 (运行时产物, 不入库、不提交)"""
    try:
        path = os.path.join(PREDICTIONS_DIR, 'skill_state.json')
        os.makedirs(PREDICTIONS_DIR, exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return path
    except Exception as e:
        print(f"  [skill_state] 写入失败: {e}")
        return None




def _reliability_svg(bins, size=300):
    """可靠性图 (SVG): 45°完全校准线 + 实际点, 点径随样本量"""
    if not bins:
        return ''
    pad = 34
    inner = size - 2 * pad

    def _x(v):
        return pad + v * inner

    def _y(v):
        return size - pad - v * inner

    out = [f'<svg viewBox="0 0 {size} {size}" width="100%" style="max-width:340px" '
           f'xmlns="http://www.w3.org/2000/svg">']
    out.append(f'<rect x="{pad}" y="{pad}" width="{inner}" height="{inner}" '
               f'fill="#fafbfc" stroke="#dfe4ea"/>')
    for t in (0.25, 0.5, 0.75):
        out.append(f'<line x1="{_x(t):.1f}" y1="{pad}" x2="{_x(t):.1f}" y2="{size-pad}" stroke="#eef1f4"/>')
        out.append(f'<line x1="{pad}" y1="{_y(t):.1f}" x2="{size-pad}" y2="{_y(t):.1f}" stroke="#eef1f4"/>')
    out.append(f'<line x1="{_x(0):.1f}" y1="{_y(0):.1f}" x2="{_x(1):.1f}" y2="{_y(1):.1f}" '
               f'stroke="#95a5a6" stroke-dasharray="5,4"/>')
    mx = max(b['count'] for b in bins) or 1
    for b in bins:
        r = 4 + 7 * math.sqrt(b['count'] / mx)
        color = '#27ae60' if abs(b['gap']) < 0.05 else ('#e67e22' if abs(b['gap']) < 0.10 else '#c0392b')
        cx, cy = _x(b['mean_pred']), _y(b['actual_rate'])
        out.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{color}" '
                   f'fill-opacity="0.55" stroke="{color}"/>')
        out.append(f'<text x="{cx:.1f}" y="{cy - r - 4:.1f}" font-size="10" fill="#555" '
                   f'text-anchor="middle">n={b["count"]}</text>')
    out.append(f'<text x="{size/2:.0f}" y="{size-8}" font-size="11" fill="#666" text-anchor="middle">预测概率 →</text>')
    out.append(f'<text x="12" y="{size/2:.0f}" font-size="11" fill="#666" '
               f'transform="rotate(-90 12 {size/2:.0f})" text-anchor="middle">实际命中率 →</text>')
    out.append('</svg>')
    return ''.join(out)


def _ultra61_html(cal_analysis, conf_matrix, boot_ci, bayes_overall, logistic_factors, cusum_out, sig_out, rps_out, conf_strat=None):
    """生成Ultra 6.1高级验证模型的HTML区块"""

    parts = []

    # 1. 贝叶斯估计 + Bootstrap CI
    parts.append('<div class="callout">')
    if bayes_overall:
        parts.append(f'<strong>贝叶斯命中率:</strong> {bayes_overall.get("interpretation", "N/A")}<br>')
        parts.append(f'&nbsp;&nbsp;后验均值={bayes_overall.get("posterior_mean", 0)*100:.1f}%, '
                      f'95%CI=[{bayes_overall.get("ci_lower", 0)*100:.0f}%-{bayes_overall.get("ci_upper", 0)*100:.0f}%], '
                      f'收缩因子={bayes_overall.get("shrinkage", 0):.3f}')
        _pb = bayes_overall.get('p_above_baseline')
        _bl = bayes_overall.get('baseline')
        if _pb is not None and _bl is not None:
            _excl = bayes_overall.get('credible_excludes_baseline')
            _c_bayes = '#27ae60' if _excl else '#c0392b'
            parts.append(f'<br>&nbsp;&nbsp;P(θ&gt;{_bl*100:.1f}%) = <strong>{_pb:.3f}</strong> '
                         f'(n={bayes_overall.get("n", 0)}), '
                         f'可信区间<b style="color:{_c_bayes}">'
                         f'{"已排除随机水平" if _excl else "未排除随机水平"}</b>')
    if boot_ci:
        parts.append(f'<br><strong>Bootstrap CI:</strong> {boot_ci.get("interpretation", "N/A")}')
        # Ultra 15.0: 方法对比 + 指标级 CI 表
        if boot_ci.get('percentile'):
            _pc = boot_ci['percentile']
            _bc = boot_ci.get('bca') or (boot_ci.get('ci_lower'), boot_ci.get('ci_upper'))
            _wl = boot_ci.get('wilson') or (0, 0)
            parts.append('<table><thead><tr><th>CI 方法</th><th>下界</th><th>上界</th>'
                         '<th>说明</th></tr></thead><tbody>')
            parts.append(f'<tr><td>percentile</td><td>{_pc[0]*100:.1f}%</td><td>{_pc[1]*100:.1f}%</td>'
                         '<td>旧口径, 未校正偏差</td></tr>')
            parts.append(f'<tr><td><strong>BCa(主口径)</strong></td><td><strong>{_bc[0]*100:.1f}%</strong></td>'
                         f'<td><strong>{_bc[1]*100:.1f}%</strong></td>'
                         f'<td>偏差 z0={boot_ci.get("z0")}, 加速度 a={boot_ci.get("acceleration")}</td></tr>')
            parts.append(f'<tr><td>Wilson</td><td>{_wl[0]*100:.1f}%</td><td>{_wl[1]*100:.1f}%</td>'
                         '<td>解析式参考</td></tr></tbody></table>')
        _bm = boot_ci.get('metrics') or {}
        if _bm:
            _NAMES = {'had_hit_rate': 'HAD命中率', 'hhad_hit_rate': 'HHAD命中率',
                      'rps': 'RPS', 'log_loss': 'Log Loss', 'brier': 'Brier',
                      'macro_f1': 'macro-F1', 'roi': 'ROI'}
            parts.append('<table><thead><tr><th>指标</th><th>均值</th>'
                         '<th>percentile 95%CI</th><th>BCa 95%CI</th></tr></thead><tbody>')
            for _k, _mv in _bm.items():
                _pc2, _bc2 = _mv['percentile'], _mv['bca']
                if _k in ('had_hit_rate', 'hhad_hit_rate', 'macro_f1', 'roi'):
                    _mean = f'{_mv["mean"]*100:.1f}%'
                    _pci = f'[{_pc2[0]*100:.1f}%, {_pc2[1]*100:.1f}%]'
                    _bci = f'[{_bc2[0]*100:.1f}%, {_bc2[1]*100:.1f}%]'
                else:
                    _mean = f'{_mv["mean"]:.4f}'
                    _pci = f'[{_pc2[0]:.4f}, {_pc2[1]:.4f}]'
                    _bci = f'[{_bc2[0]:.4f}, {_bc2[1]:.4f}]'
                parts.append(f'<tr><td>{_NAMES.get(_k, _k)}</td><td>{_mean}</td>'
                             f'<td>{_pci}</td><td><strong>{_bci}</strong></td></tr>')
            parts.append('</tbody></table>')
            parts.append('<div class="callout"><strong>指标级 CI 用法:</strong> '
                         '若模型 Log Loss / RPS 的 CI 与市场对应区间重叠, '
                         '则"模型优于市场"的差异不可采信。</div>')
    parts.append('</div>')

    # 2. 统计显著性 (Ultra 14.0: 多基线 + CI + 效应量 + 功效 + 分层FDR + 配对McNemar)
    if sig_out:
        cls = 'callout' if sig_out.get('significant') else 'callout warning'
        parts.append(f'<div class="{cls}"><strong>统计显著性:</strong> {sig_out.get("conclusion", "N/A")}</div>')
        _ci = sig_out.get('wilson_ci') or (0, 0)
        _pw = sig_out.get('power') or {}
        _kw = (f'95% CI [{_ci[0]*100:.1f}%, {_ci[1]*100:.1f}%] &nbsp;|&nbsp; '
               f'效应量 Cohen\'s h={sig_out.get("cohens_h", 0):.3f} &nbsp;|&nbsp; '
               f'n={sig_out.get("total", 0)} 可检出最小差={_pw.get("mde_pp")}pp'
               + (f' &nbsp;|&nbsp; 检出当前提升需 n≈{_pw.get("required_n_80")}' if _pw.get('required_n_80') else ''))
        parts.append(f'<div class="callout"><strong>估计精度:</strong> {_kw}</div>')
        _bl = sig_out.get('baselines') or {}
        if _bl:
            parts.append('<table><thead><tr><th>对照基线</th><th>基线值</th><th>z</th>'
                         '<th>p 值</th><th>结论</th></tr></thead><tbody>')
            for _bn, _bv in _bl.items():
                _c = '#c0392b' if not _bv['significant'] else '#27ae60'
                parts.append(f'<tr><td>{_bn}</td><td>{_bv["baseline"]*100:.1f}%</td>'
                             f'<td>{_bv["z"]:.2f}</td><td>{_bv["p"]:.4f}</td>'
                             f'<td style="color:{_c}">{"显著" if _bv["significant"] else "不显著"}</td></tr>')
            parts.append('</tbody></table>')
        _mc = sig_out.get('mcnemar') or {}
        if _mc.get('available'):
            _c2 = 'callout' if _mc.get('significant') else 'callout warning'
            parts.append(f'<div class="{_c2}"><strong>配对 McNemar (vs 市场):</strong> '
                         f'{_mc.get("conclusion", "")} &nbsp;|&nbsp; 模型命中率 '
                         f'{_mc.get("model_rate", 0)*100:.1f}% vs 市场 {_mc.get("market_rate", 0)*100:.1f}%</div>')
        elif _mc.get('note'):
            parts.append(f'<div class="callout warning"><strong>配对 McNemar:</strong> {_mc["note"]}</div>')
        _st = sig_out.get('stratified') or []
        if _st:
            parts.append('<table><thead><tr><th>分层</th><th>组</th><th>n</th><th>命中率</th>'
                         '<th>p</th><th>FDR校正p</th><th>校正后显著</th></tr></thead><tbody>')
            _rows = []
            for _grp in _st:
                for _it in _grp['items']:
                    _rows.append((_grp['label'], _it))
            for _lb, _it in _rows[:16]:
                _c3 = '#27ae60' if _it['significant_adj'] else '#7f8c8d'
                parts.append(f'<tr><td>{_lb}</td><td>{_it["name"]}</td><td>{_it["n"]}</td>'
                             f'<td>{_it["rate"]*100:.1f}%</td><td>{_it["p"]:.4f}</td>'
                             f'<td>{_it["p_adj"]:.4f}</td>'
                             f'<td style="color:{_c3}">{"是" if _it["significant_adj"] else "否"}</td></tr>')
            parts.append('</tbody></table>')
            parts.append('<div class="callout warning"><strong>多重比较提示:</strong> '
                         '未经 FDR 校正的"分层显著"不可直接采信——分层越多，族错误率越高。</div>')
        if sig_out.get('hhad'):
            _hh = sig_out['hhad']
            _cls2 = 'callout' if _hh.get('significant') else 'callout warning'
            parts.append(f'<div class="{_cls2}"><strong>HHAD 显著性:</strong> {_hh.get("conclusion", "N/A")}</div>')

    # 3. RPS和Log Loss
    if rps_out and rps_out.get('rps') is not None:
        parts.append(f'<div class="callout"><strong>RPS分数:</strong> {rps_out.get("rps")} | '
                      f'<strong>Log Loss:</strong> {rps_out.get("log_loss")} | {rps_out.get("interpretation", "")}</div>')

    # 4. 校准分析 (Ultra 19.0: 显著性 + 分层 + 可靠性图 + 重校准)
    if cal_analysis:
        if cal_analysis.get('available') is False:
            parts.append(f'<div class="callout warning"><strong>校准分析:</strong> '
                         f'{cal_analysis.get("reason", "无有效概率样本")}</div>')
        else:
            cls = 'callout' if cal_analysis.get('reliable') else 'callout warning'
            parts.append(f'<div class="{cls}"><strong>校准分析:</strong> '
                         f'{cal_analysis.get("interpretation", "N/A")}</div>')
            for a in cal_analysis.get('alerts') or []:
                ac = 'callout warning' if a.get('level') == 'warning' else 'callout'
                icon = '⚠' if a.get('level') == 'warning' else 'ℹ'
                parts.append(f'<div class="{ac}"><small>{icon} {a.get("message")}</small></div>')

            bins = cal_analysis.get('bins') or []
            if bins:
                parts.append(_reliability_svg(bins))

            # 整体校准检验
            sl = cal_analysis.get('slope') or {}
            hl = cal_analysis.get('hl') or {}
            _ece = cal_analysis.get('ece') or 0
            _grade = '优秀' if _ece < 0.05 else ('良好' if _ece < 0.10 else '需关注')
            parts.append('<table><thead><tr><th>整体校准检验</th><th>统计量</th>'
                         '<th>判定</th></tr></thead><tbody>')
            parts.append(f'<tr><td>ECE 等宽 / 等频</td><td>{cal_analysis.get("ece")} / '
                         f'{cal_analysis.get("ece_adaptive")}</td><td>{_grade}</td></tr>')
            if sl:
                parts.append(f'<tr><td>校准斜率 (理想=1)</td><td>{sl.get("slope")} '
                             f'(z={sl.get("slope_z")})</td>'
                             f'<td>{"显著偏离" if sl.get("significant") else "无显著偏离"}</td></tr>')
            _z = cal_analysis.get('spiegelhalter_z')
            if _z is not None:
                parts.append(f'<tr><td>Spiegelhalter Z</td><td>{_z}</td>'
                             f'<td>{"显著" if abs(_z) > 1.96 else "不显著"}</td></tr>')
            if hl.get('chi2') is not None:
                _hl_tag = '显著偏离' if (hl.get('p') or 1) < 0.05 else '校准良好'
                parts.append(f'<tr><td>Hosmer-Lemeshow χ²</td><td>{hl.get("chi2")} '
                             f'(df={hl.get("df")})</td><td>p={hl.get("p")} → {_hl_tag}</td></tr>')
            parts.append('</tbody></table>')

            # 等宽分箱表 (含 Wilson CI)
            if bins:
                parts.append('<table><thead><tr><th>概率区间</th><th>n</th><th>预测</th>'
                             '<th>实际</th><th>偏差</th><th>实际95%CI</th><th>偏差显著</th>'
                             '</tr></thead><tbody>')
                for b in bins:
                    gap_color = 'green' if abs(b['gap']) < 0.05 else ('orange' if abs(b['gap']) < 0.10 else 'red')
                    _ci = b.get('ci95') or [0, 0]
                    parts.append(f'<tr><td>{b["bin_range"]}</td><td>{b["count"]}</td>'
                                 f'<td>{b["mean_pred"]*100:.0f}%</td><td>{b["actual_rate"]*100:.0f}%</td>'
                                 f'<td style="color:{gap_color}">{b["gap"]*100:+.0f}%</td>'
                                 f'<td>[{_ci[0]*100:.0f}%,{_ci[1]*100:.0f}%]</td>'
                                 f'<td>{"是" if b.get("ci_excludes_pred") else "否"}</td></tr>')
                parts.append('</tbody></table>')

            # 类别校准 (one-vs-rest)
            pc = cal_analysis.get('per_class') or {}
            if pc:
                parts.append('<table><thead><tr><th>类别</th><th>n</th><th>平均预测</th>'
                             '<th>实际频率</th><th>偏差</th><th>类别ECE</th></tr></thead><tbody>')
                for cname in _CAL_DIRS:
                    c = pc.get(cname)
                    if not c:
                        continue
                    color = 'green' if abs(c['gap']) < 0.03 else ('orange' if abs(c['gap']) < 0.06 else 'red')
                    parts.append(f'<tr><td>{cname}</td><td>{c["n"]}</td>'
                                 f'<td>{c["mean_pred"]*100:.1f}%</td><td>{c["actual_rate"]*100:.1f}%</td>'
                                 f'<td style="color:{color}">{c["gap"]*100:+.1f}pp</td>'
                                 f'<td>{c["ece"]}</td></tr>')
                parts.append('</tbody></table>')

            # 置信度分档
            tiers = cal_analysis.get('tiers') or []
            if tiers:
                parts.append('<table><thead><tr><th>置信度档</th><th>n</th><th>预测</th>'
                             '<th>实际</th><th>偏差</th><th>95%CI</th><th>显著</th>'
                             '</tr></thead><tbody>')
                for t in tiers:
                    color = 'green' if abs(t['gap']) < 0.05 else ('orange' if abs(t['gap']) < 0.10 else 'red')
                    _ci = t.get('ci95') or [0, 0]
                    parts.append(f'<tr><td>{t["level"]}</td><td>{t["n"]}</td>'
                                 f'<td>{t["mean_pred"]*100:.1f}%</td><td>{t["actual_rate"]*100:.1f}%</td>'
                                 f'<td style="color:{color}">{t["gap"]*100:+.1f}pp</td>'
                                 f'<td>[{_ci[0]*100:.0f}%,{_ci[1]*100:.0f}%]</td>'
                                 f'<td>{"是" if t.get("significant") else "否"}</td></tr>')
                parts.append('</tbody></table>')

            # 四档引导层级
            levels = cal_analysis.get('by_level') or {}
            if levels:
                parts.append('<table><thead><tr><th>四档层级</th><th>n</th><th>预测</th>'
                             '<th>实际</th><th>偏差</th></tr></thead><tbody>')
                for lv, d in sorted(levels.items()):
                    color = 'green' if abs(d['gap']) < 0.05 else ('orange' if abs(d['gap']) < 0.10 else 'red')
                    parts.append(f'<tr><td>{lv}</td><td>{d["n"]}</td>'
                                 f'<td>{d["mean_pred"]*100:.1f}%</td><td>{d["actual_rate"]*100:.1f}%</td>'
                                 f'<td style="color:{color}">{d["gap"]*100:+.1f}pp</td></tr>')
                parts.append('</tbody></table>')

            # HHAD 校准
            hhad = cal_analysis.get('hhad')
            if hhad:
                parts.append(f'<div class="callout"><small><strong>HHAD 校准:</strong> '
                             f'ECE={hhad.get("ece")}, MCE={hhad.get("mce")}, '
                             f'n={hhad.get("n")}</small></div>')

            # 重校准可行性
            rec = cal_analysis.get('recalibration') or {}
            if rec.get('available'):
                rcls = 'callout warning' if rec.get('deploy') else 'callout'
                _ld = rec.get('logloss_delta')
                _cd = rec.get('cv_ece_delta')
                _lds = f'{_ld:+.4f}' if _ld is not None else 'N/A'
                _cds = f'{_cd:+.4f}' if _cd is not None else 'N/A'
                parts.append(f'<div class="{rcls}"><strong>重校准验证:</strong> '
                             f'{rec.get("reason")}<br><small>样本内LogLoss '
                             f'{rec.get("logloss_raw")}→{rec.get("logloss_recal")} ({_lds}); '
                             f'交叉验证ECE {rec.get("cv_ece_raw")}→{rec.get("cv_ece_recal")} '
                             f'({_cds})</small></div>')
            elif rec.get('reason'):
                parts.append(f'<div class="callout"><small><strong>重校准验证:</strong> '
                             f'{rec.get("reason")}</small></div>')

            # 预测端 isotonic 置信度校准器
            cc = cal_analysis.get('conf_calibrator') or {}
            if cc.get('available'):
                _cc_ece = cc.get('ece') or 0
                _ccls = 'callout' if _cc_ece < 0.10 else 'callout warning'
                parts.append(f'<div class="{_ccls}"><small><strong>预测端置信度校准器:</strong> '
                             f'{cc.get("interpretation")}</small></div>')

            # 累计口径
            cum = cal_analysis.get('cumulative') or {}
            if cum.get('available'):
                parts.append(f'<div class="callout"><small><strong>累计校准 (含历史):</strong> '
                             f'n={cum.get("n")}, ECE={cum.get("ece")}, '
                             f'置信度分档ECE={cum.get("tier_ece")}, 平局偏差='
                             f'{(cum.get("draw") or {}).get("gap")}</small></div>')

    # 5. 混淆矩阵
    if conf_matrix:
        parts.append(f'<div class="callout"><strong>混淆矩阵:</strong> {conf_matrix.get("interpretation", "N/A")}</div>')
        # 零预测类警告
        if conf_matrix.get('zero_pred_classes'):
            zp = '/'.join(conf_matrix['zero_pred_classes'])
            parts.append(f'<div class="callout warning"><strong>⚠ 零预测类警告:</strong> '
                         f'模型从未预测过"{zp}", 该类召回率为 0%, 属系统性漏判, 需检查类别先验/阈值。</div>')
        matrix = conf_matrix.get('matrix', {})
        row_dist = conf_matrix.get('row_dist', {})
        support = conf_matrix.get('support', {})
        pred_count = conf_matrix.get('pred_count', {})
        directions = ['胜', '平', '负']
        # 双口径表头: 每格 = 计数(行%)
        parts.append('<table><thead><tr><th>预测\\实际</th>')
        for d in directions:
            parts.append(f'<th>{d}</th>')
        parts.append('<th>预测数</th><th>精确率</th><th>召回率</th><th>F1</th></tr></thead><tbody>')
        for d in directions:
            parts.append(f'<tr><td><strong>{d}</strong></td>')
            for d2 in directions:
                val = matrix.get(d, {}).get(d2, 0)
                pct = row_dist.get(d, {}).get(d2, 0)
                cls = 'hit' if d == d2 and val > 0 else ''
                parts.append(f'<td class="{cls}">{val}<br><small>{pct:.0f}%</small></td>')
            prec = conf_matrix.get('precision', {}).get(d, 0)
            rec = conf_matrix.get('recall', {}).get(d, 0)
            f1 = conf_matrix.get('f1', {}).get(d, 0)
            pc = pred_count.get(d, 0)
            parts.append(f'<td>{pc}</td><td>{prec*100:.0f}%</td><td>{rec*100:.0f}%</td>'
                         f'<td>{f1*100:.0f}%</td></tr>')
        # 实际样本(support)行
        parts.append('<tr><td><strong>实际样本</strong></td>')
        for d2 in directions:
            parts.append(f'<td>{support.get(d2, 0)}</td>')
        parts.append('<td colspan="4"><small>macro-F1='
                     f'{conf_matrix.get("macro_f1", 0)*100:.0f}% | weighted-F1='
                     f'{conf_matrix.get("weighted_f1", 0)*100:.0f}%</small></td></tr>')
        parts.append('</tbody></table>')
        # 混淆对排名
        ranking = conf_matrix.get('confusion_ranking', [])
        if ranking:
            parts.append('<div class="callout"><strong>混淆对排名 (按次数):</strong></div>')
            parts.append('<table><thead><tr><th>预测→实际</th><th>次数</th>'
                         '<th>占错误比</th><th>偏差含义</th></tr></thead><tbody>')
            for item in ranking:
                parts.append(f'<tr><td>{item["pred"]} → {item["actual"]}</td>'
                             f'<td>{item["count"]}</td>'
                             f'<td>{item["share_of_errors_pct"]:.1f}%</td>'
                             f'<td>{item["meaning"]}</td></tr>')
            parts.append('</tbody></table>')
        # 分层混淆矩阵
        if conf_strat:
            for group_name, group_label, strata in [
                ('by_confidence', '置信度分层', conf_strat.get('by_confidence', {})),
                ('by_league', '联赛分层(样本≥20)', conf_strat.get('by_league', {})),
            ]:
                if not strata:
                    continue
                parts.append(f'<div class="callout"><strong>{group_label}混淆矩阵:</strong></div>')
                parts.append('<table><thead><tr><th>分层</th><th>样本</th><th>准确率</th>'
                             '<th>预测胜→胜/平/负</th><th>预测平→胜/平/负</th>'
                             '<th>预测负→胜/平/负</th></tr></thead><tbody>')
                for sname, sdata in strata.items():
                    m = sdata.get('matrix', {})
                    cells = []
                    for pd in directions:
                        cells.append(' / '.join(str(m.get(pd, {}).get(ad, 0)) for ad in directions))
                    parts.append(f'<tr><td>{sname}</td><td>{sdata.get("total", 0)}</td>'
                                 f'<td>{sdata.get("accuracy", 0)*100:.1f}%</td>'
                                 f'<td>{cells[0]}</td><td>{cells[1]}</td><td>{cells[2]}</td></tr>')
                parts.append('</tbody></table>')

    # 6. 因子分析
    if logistic_factors and logistic_factors.get('importance'):
        parts.append(f'<div class="callout"><strong>因子分析:</strong> {logistic_factors.get("interpretation", "N/A")}</div>')
        parts.append('<table><thead><tr><th>因子</th><th>标准化系数</th><th>OR</th>'
                     '<th>SE</th><th>z</th><th>p</th><th>FDR p</th><th>结论</th></tr></thead><tbody>')
        for stat in logistic_factors.get('factor_stats') or []:
            _sig = stat.get('significant')
            _color = '#27ae60' if _sig else '#7f8c8d'
            parts.append(f'<tr><td>{stat["factor"]}</td><td>{stat["coef"]:+.4f}</td>'
                         f'<td>{stat["odds_ratio"]:.4f}</td><td>{stat["se"]:.4f}</td>'
                         f'<td>{stat["z"]:+.2f}</td><td>{stat["p"]:.4f}</td>'
                         f'<td>{stat.get("p_bh", 1):.4f}</td>'
                         f'<td style="color:{_color}">{"显著" if _sig else "不显著"}</td></tr>')
        parts.append('</tbody></table>')
        _lr = logistic_factors.get('lr_test') or {}
        if _lr:
            _cls_lr = 'callout' if _lr.get('significant') else 'callout warning'
            parts.append(f'<div class="{_cls_lr}"><strong>整体似然比检验:</strong> '
                         f'LR={_lr.get("lr_stat")}, df={_lr.get("df")}, '
                         f'p={_lr.get("p"):.4f} — '
                         f'{"模型整体显著" if _lr.get("significant") else "模型整体不显著, 因子无法解释命中差异"}</div>')
        if not logistic_factors.get('n_significant'):
            parts.append('<div class="callout warning"><strong>结论:</strong> '
                         'BH 校正后无显著因子 — 赔率/置信度/难度/一致性在当前样本下均不能'
                         '稳定区分命中与未中, 不应据系数大小调整预测权重。</div>')

    # 7. CUSUM漂移检测 (Ultra 8.0: 早期预警+连续低命中; Ultra 18.0: 基线自适应)
    if cusum_out:
        _improving = str(cusum_out.get('drift_direction') or '').startswith('上升')
        if cusum_out.get('drift_detected') and not _improving:
            cls = 'callout warning'
        elif cusum_out.get('early_warning') or cusum_out.get('consecutive_low'):
            cls = 'callout warning'
        else:
            cls = 'callout'
        _cusum_note = ' (改善方向, 无需干预)' if _improving else ''
        parts.append(f'<div class="{cls}"><strong>CUSUM漂移检测:</strong> '
                     f'{cusum_out.get("interpretation", "N/A")}{_cusum_note}</div>')
        if cusum_out.get('target_rate') is not None:
            parts.append(f'<div class="callout"><small>目标水平={cusum_out.get("target_rate")} '
                         f'({cusum_out.get("target_source", "")}), '
                         f'批次={cusum_out.get("n_batches", 0)}</small></div>')

    return '\n'.join(parts)


def generate_html_report(verified_matches, stats, date_str, brier_result=None, calibration=None, kelly_result=None,
                        cal_analysis=None, conf_matrix=None, boot_ci=None, bayes_overall=None,
                        logistic_factors=None, cusum_out=None, sig_out=None, rps_out=None,
                        conf_strat=None, skill_out=None, roi_out=None, primary_out=None,
                        cusum_rps=None, xg_out=None):
    """生成HTML验证报告
    brier_result / calibration / kelly_result 可由调用方(main)预先计算后传入,
    避免重复计算(终端输出/HTML报告/数据库复用同一份结果); 未传入时回退到本地计算(向后兼容)。
    """
    # 修复: 只统计有预测的场次, 排除无预测的场次
    pred_matches = [v for v in verified_matches
                    if v.get('pred_had_dir') and v['pred_had_dir'] != '无预测']
    total = len(pred_matches) if pred_matches else len(verified_matches)
    had_hits = sum(1 for v in pred_matches if v['had_hit'])
    hhad_hits = sum(1 for v in pred_matches if v['hhad_hit'])
    score_hits = sum(1 for v in pred_matches if v['score_hit'])
    hf_hits = sum(1 for v in pred_matches if v.get('hf_hit'))
    tg_hits = sum(1 for v in pred_matches if v.get('tg_hit'))

    # 生成HTML
    rows_html = []
    for v in verified_matches:
        had_class = 'hit' if v['had_hit'] else 'miss'
        hhad_class = 'hit' if v['hhad_hit'] else 'miss'
        score_class = 'hit' if v['score_hit'] else 'miss'
        hf_class = 'hit' if v.get('hf_hit') else 'miss'
        tg_class = 'hit' if v.get('tg_hit') else 'miss'
        actual_hf = v.get('actual_hf', '')
        pred_hf = v.get('pred_hf_combo', '')
        hf_str = '命中' if v.get('hf_hit') else '未中'
        actual_tg = v.get('actual_tg', '')
        pred_tg = v.get('pred_tg_main', '')
        tg_str = '命中' if v.get('tg_hit') else '未中'
        # Ultra 3.0: 可预测性评分 (difficulty 0-100, 越高越难预测)
        diff = v.get('difficulty')
        difficulty_display = f"{int(diff)}" if isinstance(diff, (int, float)) else '-'
        # Ultra 6.0: 主推命中情况
        pb_option_display = v.get('pb_option', '')
        pb_hit_flag = v.get('pb_hit')
        if pb_option_display:
            pb_class = 'hit' if pb_hit_flag else 'miss'
            pb_text = '命中' if pb_hit_flag else '未中'
            # L8: 对插入HTML的队名/方向做转义, 防止特殊字符破坏结构
            pb_cell = f'<td class="{pb_class}">{html.escape(str(pb_option_display))} {pb_text}</td>'
        else:
            pb_cell = '<td>-</td>'
        rows_html.append(f"""
        <tr>
          <td><span class="tag tag-blue">{html.escape(str(v['key']))}</span></td>
          <td>{html.escape(str(v['home']))} vs {html.escape(str(v['away']))}</td>
          <td class="score">{html.escape(str(v['actual_score']))}</td>
          <td>{html.escape(str(v['actual_had']))}</td>
          <td class="{had_class}">{html.escape(str(v['pred_had_dir']))}</td>
          <td class="{had_class}">{'命中' if v['had_hit'] else '未中'}</td>
          <td>{html.escape(str(v['actual_hhad']))}</td>
          <td class="{hhad_class}">{html.escape(str(v['pred_hhad_dir']))}</td>
          <td class="{hhad_class}">{'命中' if v['hhad_hit'] else '未中'}</td>
          <td>{html.escape(str(actual_tg))}球</td>
          <td class="{tg_class}">{html.escape(str(pred_tg))}</td>
          <td class="{tg_class}">{tg_str}</td>
          <td>{html.escape(str(actual_hf))}</td>
          <td class="{hf_class}">{html.escape(str(pred_hf))}</td>
          <td class="{hf_class}">{hf_str}</td>
          <td>{html.escape(str(difficulty_display))}</td>
          {pb_cell}
        </tr>""")

    had_rate = had_hits / total * 100 if total else 0
    hhad_rate = hhad_hits / total * 100 if total else 0
    score_rate = score_hits / total * 100 if total else 0
    hf_rate = hf_hits / total * 100 if total else 0
    tg_rate = tg_hits / total * 100 if total else 0

    # Pro 3.0: 高级验证指标 (ROI / Brier / 置信度校准 / Kelly)
    bet_matches = [v for v in verified_matches if (v.get('roi') or {}).get('bet', 0) > 0]
    total_bet = sum((v.get('roi') or {}).get('bet', 0) for v in bet_matches)
    total_ret = sum((v.get('roi') or {}).get('return', 0) for v in bet_matches)
    cum_roi = (total_ret / total_bet * 100) if total_bet > 0 else None
    if brier_result is None:
        brier_result = calculate_brier_score(verified_matches)
    brier_val = brier_result.get('brier')
    brier_interp = brier_result.get('interpretation', '')
    if calibration is None:
        calibration = calibrate_confidence(verified_matches)
    if kelly_result is None:
        kelly_result = verify_kelly_bets(verified_matches)

    # Ultra 18.0: 顶部"累计ROI"改用跨批次累计口径 (roi_out); 缺省回退本批 roi 字段
    _had_roi = (roi_out or {}).get('had') or {}
    if _had_roi.get('available'):
        cum_roi = _had_roi['roi'] * 100
    if cum_roi is None:
        roi_card_class = 'accent'
        roi_value = 'N/A'
    elif cum_roi > 0:
        roi_card_class = 'green'
        roi_value = f"{cum_roi:+.1f}%"
    else:
        roi_card_class = 'red'
        roi_value = f"{cum_roi:+.1f}%"
    brier_value = f"{brier_val}" if brier_val is not None else 'N/A'

    # Ultra 16.0: Brier BSS + Murphy 分解 HTML
    brier_detail_html = ''
    if brier_val is not None and brier_result.get('decomposition'):
        _dec = brier_result['decomposition']
        _bss = brier_result.get('bss_clim')
        _bss_u = brier_result.get('bss_uniform')
        _bin = brier_result.get('brier_binary')
        # 小样本时 bss_clim/bss_uniform 可能为 None, 表格显示 "-" 而非崩溃
        _bss_txt = f'{_bss:+.4f}' if _bss is not None else '-'
        _bss_u_txt = f'{_bss_u:+.4f}' if _bss_u is not None else '-'
        _rows = [
            '<table><thead><tr><th>口径/分解</th><th>数值</th><th>含义</th></tr></thead><tbody>',
            f'<tr><td><strong>multiclass Brier(主口径)</strong></td><td><strong>{brier_val}</strong></td>'
            '<td>3 类概率全量误差, 与 Bootstrap 口径统一</td></tr>',
            f'<tr><td>binary Brier(legacy)</td><td>{_bin}</td>'
            '<td>旧口径, 仅 argmax 方向, 系统性低估误差</td></tr>',
            f'<tr><td>BSS vs 气候基准</td><td>{_bss_txt}</td>'
            f'<td>基准 BS={brier_result.get("bs_clim")}, &gt;0 才优于"永远猜分布"</td></tr>',
            f'<tr><td>BSS vs 均匀基准</td><td>{_bss_u_txt}</td><td>基准 BS=0.6667</td></tr>',
            f'<tr><td>Reliability 校准误差</td><td>{_dec.get("reliability")}</td>'
            '<td>越小越好; 概率与频率的偏离</td></tr>',
            f'<tr><td>Resolution 区分度</td><td>{_dec.get("resolution")}</td>'
            '<td>越大越好; 拉开不同场次差异的能力</td></tr>',
            f'<tr><td>Uncertainty 不确定性</td><td>{_dec.get("uncertainty")}</td>'
            '<td>数据固有, 等于气候基准 BS</td></tr>',
            '</tbody></table>',
            '<div class="callout">恒等式: BS = REL − RES + UNC(分箱近似, 实测偏差&lt;0.002, '
            '来自箱内概率异质性)。若 REL 占主导 → 需要概率校准; 若 RES 过低 → 模型缺乏区分度。</div>',
        ]
        if brier_result.get('hhad_brier') is not None:
            _rows.insert(4, f'<tr><td>HHAD multiclass Brier</td><td>{brier_result["hhad_brier"]}</td>'
                            f'<td>让球胜平负, BSS={brier_result.get("hhad_bss")}</td></tr>')
        brier_detail_html = ''.join(_rows)

    # Ultra 17.0: 四指标技能分 + 时间趋势 HTML
    skill_section_html = ''
    if skill_out and skill_out.get('available'):
        _ov = skill_out['overall']
        _sp = ['<h3>四指标基准技能分</h3>',
               '<table><thead><tr><th>指标</th><th>模型</th><th>基准</th><th>技能</th></tr></thead><tbody>']
        _sp.append(f'<tr><td>HAD 命中率</td><td>{_ov["had_hit_rate"]*100:.1f}%</td>'
                   f'<td>多数类 {_ov["majority_baseline"]*100:.1f}%</td>'
                   f'<td>{_ov["had_delta_majority_pp"]:+.1f}pp</td></tr>')
        if _ov.get('market_hit_rate') is not None:
            _paired_n = f'n={_ov["market_n"]}' if _ov.get('market_n') is not None else '同口径'
            _sp.append(f'<tr><td>HAD vs 市场(配对{_paired_n})</td>'
                       f'<td>{_ov["market_model_hit_rate"]*100:.1f}%</td>'
                       f'<td>市场 {_ov["market_hit_rate"]*100:.1f}%</td>'
                       f'<td>{_ov["had_delta_market_pp"]:+.1f}pp</td></tr>')
        if _ov.get('hhad_hit_rate') is not None:
            _hh_base = (f'{_ov["hhad_majority"]*100:.1f}%'
                        if _ov.get('hhad_majority') is not None else 'N/A')
            _hh_delta = (f'{_ov["hhad_delta_majority_pp"]:+.1f}pp'
                         if _ov.get('hhad_delta_majority_pp') is not None else 'N/A')
            _sp.append(f'<tr><td>HHAD 命中率</td><td>{_ov["hhad_hit_rate"]*100:.1f}%</td>'
                       f'<td>多数类 {_hh_base}</td><td>{_hh_delta} '
                       f'(有效{_ov["hhad_n"]}/{skill_out["total_n"]}场, 覆盖率{_ov["hhad_coverage"]*100:.0f}%)</td></tr>')
        _rpss_clim = (f'{_ov["rpss_clim"]:+.4f}' if _ov.get('rpss_clim') is not None else 'N/A')
        _sp.append(f'<tr><td>RPS</td><td>{_ov["rps"]}</td><td>气候/均匀基准</td>'
                   f'<td>RPSS={_rpss_clim} / {_ov["rpss_uniform"]:+.4f}</td></tr>')
        _sp.append(f'<tr><td>macro-F1</td><td>{_ov["macro_f1"]}</td>'
                   f'<td>多数类 {_ov["macro_f1_majority_baseline"]}</td>'
                   f'<td>结构上限{_ov["macro_f1_ceiling"]}, '
                   f'达成率{_ov["macro_f1_ceiling_ratio"]*100:.0f}%</td></tr>')
        _sp.append('</tbody></table>')
        _sp.append('<div class="callout">HAD/HHAD 技能为相对多数类或市场的命中率差值(pp); '
                   'RPSS &gt;0 表示优于对应基准, RPS 越低越好。HHAD 分母仅含方向归一化后可判定的场次。</div>')
        _deltas = (skill_out.get('trend') or {}).get('deltas') or {}
        if _deltas:
            _NAMES = {'had_hit_rate': 'HAD命中率', 'hhad_hit_rate': 'HHAD命中率',
                      'rps': 'RPS', 'macro_f1': 'macro-F1'}
            _sp.append('<h3>前后半时间趋势</h3>'
                       '<table><thead><tr><th>指标</th><th>前半</th><th>后半</th>'
                       '<th>变化</th><th>方向</th></tr></thead><tbody>')
            for _k, _dv in _deltas.items():
                _cls = ('hit' if _dv['direction'] == '改善'
                        else ('miss' if _dv['direction'] == '退化' else ''))
                _sp.append(f'<tr><td>{_NAMES.get(_k, _k)}</td><td>{_dv["first"]}</td>'
                           f'<td>{_dv["second"]}</td><td>{_dv["delta"]:+.4f}</td>'
                           f'<td class="{_cls}">{_dv["direction"]}</td></tr>')
            _sp.append('</tbody></table>')
        _rolling = skill_out.get('rolling') or []
        if _rolling:
            _sp.append('<h3>非重叠滚动窗口</h3>'
                       '<table><thead><tr><th>窗口</th><th>n</th><th>HAD</th><th>HHAD</th>'
                       '<th>RPS</th><th>macro-F1</th></tr></thead><tbody>')
            for _w in _rolling:
                _hh = f'{_w["hhad"]*100:.1f}%' if _w.get('hhad') is not None else '—'
                _sp.append(f'<tr><td>{_w["range"]}</td><td>{_w["n"]}</td>'
                           f'<td>{_w["had"]*100:.1f}%</td><td>{_hh}</td>'
                           f'<td>{_w["rps"]}</td><td>{_w["macro_f1"]}</td></tr>')
            _sp.append('</tbody></table>')
        skill_section_html = ''.join(_sp)

    # Ultra 18.0: 累计 ROI / 主推方向校准 / RPS 漂移 决策区
    decision_section_html = ''
    if roi_out and roi_out.get('available'):
        _dp = ['<h3>累计 ROI 与最大回撤 (固定1注)</h3>',
               '<table><thead><tr><th>策略</th><th>注数</th><th>命中率</th>'
               '<th>净收益(注)</th><th>ROI</th><th>ROI 95%CI</th><th>最大回撤(注)</th>'
               '</tr></thead><tbody>']
        for _label, _key in (('HAD', 'had'), ('PDF主推', 'primary'), ('四档引导', 'guide')):
            _r = roi_out.get(_key) or {}
            if not _r.get('available'):
                continue
            _ci = _r['roi_ci95']
            _color = '#27ae60' if _r['roi'] > 0 else '#c0392b'
            _dp.append(f'<tr><td>{_label}</td><td>{_r["n"]}</td>'
                       f'<td>{_r["hit_rate"]*100:.1f}%</td><td>{_r["net"]:+.2f}</td>'
                       f'<td style="color:{_color}"><strong>{_r["roi"]*100:+.2f}%</strong></td>'
                       f'<td>[{_ci[0]*100:+.1f}%, {_ci[1]*100:+.1f}%]</td>'
                       f'<td>{_r["max_drawdown"]:.2f}</td></tr>')
        _dp.append('</tbody></table>')

        _had = roi_out.get('had') or {}
        if _had.get('by_odds'):
            _dp.append('<table><thead><tr><th>赔率档</th><th>注数</th><th>命中</th>'
                       '<th>ROI</th></tr></thead><tbody>')
            for _bucket, _v in _had['by_odds'].items():
                _color = '#27ae60' if _v['roi'] > 0 else '#c0392b'
                _dp.append(f'<tr><td>{_bucket}</td><td>{_v["n"]}</td><td>{_v["hits"]}</td>'
                           f'<td style="color:{_color}">{_v["roi"]*100:+.2f}%</td></tr>')
            _dp.append('</tbody></table>')
        if _had.get('curve'):
            _dp.append('<table><thead><tr><th>验证日</th><th>当日净收益</th>'
                       '<th>累计净收益</th></tr></thead><tbody>')
            for _c in _had['curve']:
                _color = '#27ae60' if _c['cum'] >= 0 else '#c0392b'
                _dp.append(f'<tr><td>{_c["date"]}</td><td>{_c["net"]:+.2f}</td>'
                           f'<td style="color:{_color}"><strong>{_c["cum"]:+.2f}</strong></td></tr>')
            _dp.append('</tbody></table>')
        _dp.append(f'<div class="callout"><small>{roi_out.get("interpretation", "")}</small></div>')
        decision_section_html += ''.join(_dp)

    if primary_out and primary_out.get('available'):
        _po = primary_out
        _p = _po['primary']
        _ci = _p['ci95'] or [0, 0]
        _dp2 = ['<h3>主推方向命中与概率校准</h3>',
                f'<div class="callout"><strong>主推:</strong> {_po.get("interpretation", "")}</div>',
                '<table><thead><tr><th>口径</th><th>n</th><th>命中</th><th>命中率</th>'
                '<th>95%CI</th></tr></thead><tbody>']
        for _label, _key in (('PDF主推', 'primary'), ('主推旧字段pb', 'pb'),
                             ('四档引导', 'guide')):
            _r = _po.get(_key) or {}
            if not _r.get('n'):
                continue
            _rci = _r.get('ci95') or [0, 0]
            _dp2.append(f'<tr><td>{_label}</td><td>{_r["n"]}</td><td>{_r["hits"]}</td>'
                        f'<td>{( _r["rate"] or 0)*100:.1f}%</td>'
                        f'<td>[{_rci[0]*100:.1f}%, {_rci[1]*100:.1f}%]</td></tr>')
        _dp2.append('</tbody></table>')

        if _po.get('by_level'):
            _dp2.append('<table><thead><tr><th>四档层级</th><th>n</th><th>命中率</th>'
                        '<th>95%CI</th></tr></thead><tbody>')
            for _lvl, _r in _po['by_level'].items():
                _rci = _r.get('ci95') or [0, 0]
                _dp2.append(f'<tr><td>{_lvl}</td><td>{_r["n"]}</td>'
                            f'<td>{(_r["rate"] or 0)*100:.1f}%</td>'
                            f'<td>[{_rci[0]*100:.1f}%, {_rci[1]*100:.1f}%]</td></tr>')
            _dp2.append('</tbody></table>')

        if _po.get('calibration'):
            _dp2.append('<table><thead><tr><th>隐含胜率档</th><th>n</th><th>实际命中</th>'
                        '<th>隐含胜率</th><th>均价</th><th>Wilson下界EV</th></tr></thead><tbody>')
            for _c in _po['calibration']:
                _color = '#27ae60' if _c['ev_lower'] > 0 else '#c0392b'
                _dp2.append(f'<tr><td>{_c["bin"]}</td><td>{_c["n"]}</td>'
                            f'<td>{_c["actual"]*100:.1f}%</td>'
                            f'<td>{_c["implied"]*100:.1f}%</td>'
                            f'<td>{_c["avg_odds"]:.2f}</td>'
                            f'<td style="color:{_color}">{_c["ev_lower"]:+.3f}</td></tr>')
            _dp2.append('</tbody></table>')
        _th = _po.get('threshold') or {}
        _cls_th = 'callout' if _th.get('recommended_min_implied') else 'callout warning'
        _dp2.append(f'<div class="{_cls_th}"><strong>动态门槛:</strong> '
                    f'{_th.get("reason", "N/A")}</div>')
        decision_section_html += ''.join(_dp2)

    if cusum_rps and cusum_rps.get('available'):
        _cls_rps = 'callout warning' if cusum_rps.get('drift_detected') else 'callout'
        decision_section_html += (
            f'<div class="{_cls_rps}"><strong>RPS 漂移(CUSUM):</strong> '
            f'{cusum_rps.get("interpretation", "")}</div>')

    # Ultra 20.1: xG/λ 质量 — 赛前滚动统计重算 λ, 与真实进球对比
    if xg_out and xg_out.get('available'):
        _xg = ['<h3>xG / λ 质量 (赛前滚动统计)</h3>']
        _cls_xg = 'callout' if xg_out.get('real_n') else 'callout warning'
        _xg.append(f'<div class="{_cls_xg}"><strong>数据来源:</strong> '
                   f'{xg_out.get("note", "")}</div>')
        _xg.append('<table><thead><tr><th>指标</th><th>值</th><th>说明</th></tr></thead><tbody>')
        _xg.append(f'<tr><td>Poisson NLL</td><td>{xg_out["nll"]:.4f}</td>'
                   f'<td>每队次负对数似然, 越低越好</td></tr>')
        _xg.append(f'<tr><td>MAE</td><td>{xg_out["mae"]:.4f}</td>'
                   f'<td>场均 |λ-实际进球|</td></tr>')
        _bias_color = '#c0392b' if max(abs(xg_out['bias_home']),
                                       abs(xg_out['bias_away'])) > 0.10 else '#27ae60'
        _xg.append(f'<tr><td>bias 主 / 客</td>'
                   f'<td style="color:{_bias_color}">{xg_out["bias_home"]:+.3f} / '
                   f'{xg_out["bias_away"]:+.3f}</td>'
                   f'<td>正=高估, 负=低估 (已乘主场优势, 对齐生产口径)</td></tr>')
        _lb_color = '#c0392b' if abs(xg_out['level_bias']) > 0.15 else '#27ae60'
        _tb_color = '#c0392b' if abs(xg_out['tilt_bias']) > 0.15 else '#27ae60'
        _xg.append(f'<tr><td>水平 / 倾角偏差</td>'
                   f'<td><span style="color:{_lb_color}">{xg_out["level_bias"]:+.3f}</span> / '
                   f'<span style="color:{_tb_color}">{xg_out["tilt_bias"]:+.3f}</span></td>'
                   f'<td>水平=总λ-总进球; 倾角=(λ主-λ客)-(实际主-实际客); '
                   f'bias主=水平/2+倾角/2</td></tr>')
        _xg.append(f'<tr><td>RPS</td><td>{xg_out["rps"]:.4f}</td>'
                   f'<td>由 λ 推出的 1X2 概率与实际赛果</td></tr>')
        _xg.append(f'<tr><td>λ vs 实际</td><td>主 {xg_out["lam_mean_home"]:.2f} / '
                   f'{xg_out["goals_mean_home"]:.2f} · 客 {xg_out["lam_mean_away"]:.2f} / '
                   f'{xg_out["goals_mean_away"]:.2f}</td>'
                   f'<td>含主场优势 (HA均值 {xg_out.get("home_adv_mean", 1.15):.3f}); '
                   f'中性口径 λ主 {xg_out.get("lam_mean_home_neutral", 0):.2f} / '
                   f'λ客 {xg_out.get("lam_mean_away_neutral", 0):.2f}</td></tr>')
        _xg.append(f'<tr><td>样本</td><td>{xg_out["n"]}</td>'
                   f'<td>真实xG {xg_out["real_n"]} / 代理 {xg_out["proxy_n"]}, '
                   f'缺统计 {xg_out.get("missing", 0)}</td></tr>')
        _xg.append('</tbody></table>')
        if xg_out.get('by_league'):
            _xg.append('<table><thead><tr><th>联赛</th><th>n</th><th>NLL</th>'
                       '<th>MAE</th><th>RPS</th></tr></thead><tbody>')
            for _lg, _d in xg_out['by_league'].items():
                _xg.append(f'<tr><td>{html.escape(str(_lg))}</td><td>{_d["n"]}</td>'
                           f'<td>{_d["nll"]:.4f}</td><td>{_d["mae"]:.4f}</td>'
                           f'<td>{_d["rps"]:.4f}</td></tr>')
            _xg.append('</tbody></table>')
        decision_section_html += ''.join(_xg)

    # Pro 3.0: 构建置信度校准表格行 (Ultra 19.0: 补预测概率/CI/偏差)
    calib_rows = []
    for r in calibration.get('calibration', []):
        status_cls = 'hit' if r['status'] == 'good' else 'miss'
        status_text = '达标' if r['status'] == 'good' else '未达标'
        _mp = r.get('mean_pred')
        _gap = r.get('gap')
        _ci = r.get('ci95') or [0, 0]
        _mp_s = f'{_mp*100:.1f}%' if _mp is not None else '—'
        if _gap is None:
            _gap_s = '—'
        else:
            _gc = 'green' if abs(_gap) < 0.05 else ('orange' if abs(_gap) < 0.10 else 'red')
            _gap_s = f'<span style="color:{_gc}">{_gap*100:+.1f}pp</span>'
        calib_rows.append(
            f"<tr><td>{r['level']}</td><td>{r['total']}</td><td>{r['hits']}</td>"
            f"<td>{r['rate']}%</td><td>{r['expected']}</td>"
            f"<td>{_mp_s}</td><td>[{_ci[0]*100:.0f}%,{_ci[1]*100:.0f}%]</td>"
            f"<td>{_gap_s}</td>"
            f"<td class=\"{status_cls}\">{status_text}</td></tr>"
        )
    calib_rows_html = ''.join(calib_rows) if calib_rows else '<tr><td colspan="9">无置信度数据</td></tr>'

    # Pro 3.0: 构建Kelly验证表格行
    if kelly_result:
        kelly_rows = []
        for b in kelly_result.get('bets', []):
            hit_cls = 'hit' if b.get('hit') else 'miss'
            kelly_rows.append(
                f"<tr><td><span class=\"tag tag-blue\">{b.get('key','')}</span></td>"
                f"<td>{b.get('stake')}</td><td>{b.get('odds')}</td>"
                f"<td class=\"{hit_cls}\">{'命中' if b.get('hit') else '未中'}</td>"
                f"<td class=\"{hit_cls}\">{b.get('return')}</td></tr>"
            )
        kelly_profit_cls = 'green' if kelly_result.get('profitable') else 'red'
        kelly_section_html = f"""
<div class="section">
  <h2><span class="num">04</span> Kelly投注验证</h2>
  <div class="stat-grid">
    <div class="stat-card accent"><div class="value">{kelly_result.get('total_stake')}</div><div class="label">总投注(%)</div></div>
    <div class="stat-card {kelly_profit_cls}"><div class="value">{kelly_result.get('total_return')}</div><div class="label">总收益(%)</div></div>
    <div class="stat-card {kelly_profit_cls}"><div class="value">{kelly_result.get('roi')}%</div><div class="label">Kelly ROI</div></div>
  </div>
  <table>
    <thead><tr><th>场次</th><th>投注(%)</th><th>赔率</th><th>结果</th><th>收益(%)</th></tr></thead>
    <tbody>{''.join(kelly_rows)}</tbody>
  </table>
</div>
"""
    else:
        kelly_section_html = """
<div class="section">
  <h2><span class="num">04</span> Kelly投注验证</h2>
  <div class="callout warning"><strong>无 Kelly 投注数据</strong>: 本次验证未发现标记为 value=True 的Kelly投注。</div>
</div>
"""

    html_output = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>赛果验证报告 Ultra 6.1 — {date_str}</title>
<style>
{HTML_CSS}
</style>
</head>
<body>
<div class="container">

<div class="hero">
  <h1>赛果验证报告 Ultra 6.1</h1>
  <div class="subtitle">{date_str} | Ultra 6.1 策略验证 | 贝叶斯更新 · 校准分析 · 混淆矩阵 · CUSUM漂移检测</div>
  <div class="badge">HAD命中率 {had_hits}/{total} = {had_rate:.0f}%</div>
</div>

<div class="section">
  <h2><span class="num">01</span> 命中率总览</h2>
  <div class="stat-grid">
    <div class="stat-card green">
      <div class="value">{had_hits}/{total}</div>
      <div class="label">HAD命中</div>
    </div>
    <div class="stat-card {'green' if hhad_rate >= 50 else 'red'}">
      <div class="value">{hhad_hits}/{total}</div>
      <div class="label">HHAD命中</div>
    </div>
    <div class="stat-card accent">
      <div class="value">{had_rate:.0f}%</div>
      <div class="label">HAD命中率</div>
    </div>
    <div class="stat-card {'green' if hhad_rate >= 50 else 'red'}">
      <div class="value">{hhad_rate:.0f}%</div>
      <div class="label">HHAD命中率</div>
    </div>
    <div class="stat-card yellow">
      <div class="value">{score_hits}/{total}</div>
      <div class="label">比分命中(Top3)</div>
    </div>
    <div class="stat-card {'green' if hf_rate >= 30 else 'accent'}">
      <div class="value">{hf_hits}/{total}</div>
      <div class="label">半全场命中</div>
    </div>
    <div class="stat-card {'green' if tg_rate >= 30 else 'accent'}">
      <div class="value">{tg_hits}/{total}</div>
      <div class="label">总进球命中</div>
    </div>
    <div class="stat-card {roi_card_class}">
      <div class="value">{roi_value}</div>
      <div class="label">累计ROI(固定1单位)</div>
    </div>
    <div class="stat-card accent">
      <div class="value">{brier_value}</div>
      <div class="label">Brier分数 ({brier_interp})</div>
    </div>
  </div>
  <table>
    <thead>
      <tr>
        <th>场次</th><th>对阵</th><th>比分</th>
        <th>实际HAD</th><th>预测HAD</th><th>验证</th>
        <th>实际HHAD</th><th>预测HHAD</th><th>验证</th>
        <th>实际总进球</th><th>预测总进球</th><th>验证</th>
        <th>实际半全场</th><th>预测半全场</th><th>验证</th>
        <th>可预测性</th><th>主推</th>
      </tr>
    </thead>
    <tbody>
      {''.join(rows_html)}
    </tbody>
  </table>
</div>
"""

    # 逐场详细分析
    detail_cards = []
    for v in verified_matches:
        had_tag = 'tag-green' if v['had_hit'] else 'tag-red'
        hhad_tag = 'tag-green' if v['hhad_hit'] else 'tag-red'
        detail_cards.append(f"""
  <div class="match-card">
    <div class="header">
      <span class="match-id">{v['key']} {v['home']} vs {v['away']}</span>
      <span class="league">{v['league']} | 来源: {v['pred_file']}</span>
    </div>
    <div class="teams">{v['home']} {v['actual_score']} {v['away']}</div>
    <div class="score-row">{' : '.join(v['actual_score'].split('-')) if '-' in v['actual_score'] else v['actual_score']}</div>
    <table class="detail-table">
      <thead>
        <tr><th>预测项</th><th>预测</th><th>概率</th><th>赔率</th><th>实际</th><th>结果</th></tr>
      </thead>
      <tbody>
        <tr>
          <td>HAD</td>
          <td>{v['pred_had_dir']}</td>
          <td>{v['pred_had_p']}</td>
          <td>{v['pred_had_odds']}</td>
          <td>{v['actual_had']}</td>
          <td class="{'hit' if v['had_hit'] else 'miss'}">{'命中' if v['had_hit'] else '未中'}</td>
        </tr>
        <tr>
          <td>HHAD{('(让' + str(int(abs(v['goal_line']))) + '球)') if v['goal_line'] is not None else '(让球盘未获取)'}</td>
          <td>{v['pred_hhad_dir']}</td>
          <td>{v['pred_hhad_p']}</td>
          <td>{v['pred_hhad_odds']}</td>
          <td>{v['actual_hhad']}</td>
          <td class="{'hit' if v['hhad_hit'] else 'miss'}">{'命中' if v['hhad_hit'] else '未中'}</td>
        </tr>
        <tr>
          <td>比分Top3</td>
          <td colspan="3">{v['pred_top3']}</td>
          <td>{v['actual_score']}</td>
          <td class="{'hit' if v['score_hit'] else 'miss'}">{'命中' if v['score_hit'] else '未中'}</td>
        </tr>
        <tr>
          <td>盘口</td>
          <td colspan="2">{v['pred_market_gl']}</td>
          <td>总进球: {v['total_goals']}</td>
          <td colspan="2">半场: {v['half_score']}</td>
        </tr>
      </tbody>
    </table>
  </div>""")

    html_output += f"""
<div class="section">
  <h2><span class="num">02</span> 逐场详细分析</h2>
  {''.join(detail_cards)}
</div>

<div class="section">
  <h2><span class="num">03</span> 置信度校准 & Brier分数</h2>
  <div class="meta">星级口径: HAD.conf={PRED_HAD_STAR_CALIBER} (预测文件 SWOT 融合后) / HHAD.conf={PRED_HHAD_STAR_CALIBER} (SWOT 融合前)，两口径不可互换。</div>
  <div class="callout">
    <strong>Brier分数: {brier_value} ({brier_interp})</strong> — 3 分类全量口径, 越低越好(0=完美, 均匀基准=0.667, 气候基准见下表)。
  </div>
  {brier_detail_html}
  {skill_section_html}
  {decision_section_html}
  <div class="callout warning">
    <strong>校准摘要:</strong> {calibration.get('summary', '无数据')}
  </div>
  <table>
    <thead><tr><th>置信度</th><th>场次</th><th>命中</th><th>命中率</th><th>预期</th>
    <th>预测概率</th><th>95%CI</th><th>偏差</th><th>状态</th></tr></thead>
    <tbody>{calib_rows_html}</tbody>
  </table>
</div>
{kelly_section_html}
<div class="section">
  <h2><span class="num">04</span> Ultra 6.1 高级验证模型</h2>
{_ultra61_html(cal_analysis, conf_matrix, boot_ci, bayes_overall, logistic_factors, cusum_out, sig_out, rps_out, conf_strat)}
</div>
<div class="section">
  <h2><span class="num">05</span> 回归分析与教训</h2>
  <div class="callout warning">
    <strong>验证日期: {date_str}</strong><br>
    共验证 {total} 场比赛, HAD命中率 {had_rate:.0f}%, HHAD命中率 {hhad_rate:.0f}%, 比分命中率 {score_rate:.0f}%, 半全场命中率 {hf_rate:.0f}%。
  </div>
  <ol class="lessons">
    {generate_lessons(verified_matches, stats)}
  </ol>
</div>

<footer>
  赛果验证报告 Ultra 6.1 | 贝叶斯更新 · 校准分析 · 混淆矩阵 · CUSUM漂移检测 | {time.strftime('%Y-%m-%d %H:%M:%S')}
</footer>

</div>
</body>
</html>"""
    return html_output


def generate_lessons(verified_matches, stats):
    """根据验证结果自动生成回归分析教训 (Ultra 2.0: 只统计有预测的场次)"""
    lessons = []
    # Ultra 2.0: 只使用有预测的场次, 排除无预测场次对统计的干扰
    pred_matches = [v for v in verified_matches if v.get('pred_had_dir') and v['pred_had_dir'] != '无预测']

    total = len(pred_matches)
    had_hits = sum(1 for v in pred_matches if v['had_hit'])
    hhad_hits = sum(1 for v in pred_matches if v['hhad_hit'])
    score_hits = sum(1 for v in pred_matches if v['score_hit'])

    if total == 0:
        return ''.join(f'<li><strong>本次验证无有效预测数据。</strong></li>')

    # 教训1: 整体命中率
    had_rate = had_hits / total * 100
    hhad_rate = hhad_hits / total * 100
    lessons.append(f"<strong>整体命中率: HAD {had_rate:.0f}% ({had_hits}/{total}), HHAD {hhad_rate:.0f}% ({hhad_hits}/{total})</strong>。"
                   f"比分Top3命中率 {score_hits}/{total}。")

    # 教训2: 低赔率命中分析
    low_odds_matches = [v for v in pred_matches if v['pred_had_odds'] and
                        isinstance(v['pred_had_odds'], (int, float, str)) and
                        _safe_float(v['pred_had_odds']) < 1.8]
    if low_odds_matches:
        low_hits = sum(1 for v in low_odds_matches if v['had_hit'])
        low_rate = low_hits / len(low_odds_matches) * 100
        lessons.append(f"<strong>低赔率(≤1.80)主胜/客胜: {low_hits}/{len(low_odds_matches)} = {low_rate:.0f}%</strong>。"
                       "低赔率方向在本次验证中" + ("表现稳定" if low_rate >= 70 else "存在风险") + "。")

    # 教训3: 高赔率爆冷分析
    high_odds_matches = [v for v in pred_matches if v['pred_had_odds'] and
                         isinstance(v['pred_had_odds'], (int, float, str)) and
                         _safe_float(v['pred_had_odds']) > 2.5]
    if high_odds_matches:
        high_hits = sum(1 for v in high_odds_matches if v['had_hit'])
        high_rate = high_hits / len(high_odds_matches) * 100
        lessons.append(f"<strong>高赔率(>2.50)方向: {high_hits}/{len(high_odds_matches)} = {high_rate:.0f}%</strong>。"
                       "高赔率方向" + ("有价值" if high_rate >= 40 else "风险较高，建议谨慎") + "。")

    # 教训4: HAD与HHAD一致性
    both_correct = sum(1 for v in pred_matches if v['had_hit'] and v['hhad_hit'])
    both_wrong = sum(1 for v in pred_matches if not v['had_hit'] and not v['hhad_hit'])
    lessons.append(f"<strong>HAD与HHAD同时命中: {both_correct}/{total}</strong>，同时未中: {both_wrong}/{total}。"
                   "当HAD和HHAD方向一致时置信度更高。")

    # 教训5: 让球方向分析
    hhad_let_win = [v for v in pred_matches if v['pred_hhad_dir'] == '让胜']
    hhad_let_loss = [v for v in pred_matches if v['pred_hhad_dir'] == '让负']
    hhad_let_draw = [v for v in pred_matches if v['pred_hhad_dir'] == '让平']

    for dir_name, matches_list in [('让胜', hhad_let_win), ('让负', hhad_let_loss), ('让平', hhad_let_draw)]:
        if matches_list:
            hits = sum(1 for v in matches_list if v['hhad_hit'])
            rate = hits / len(matches_list) * 100
            lessons.append(f"<strong>HHAD{dir_name}方向: {hits}/{len(matches_list)} = {rate:.0f}%</strong>。")

    # 教训6: 总进球分析
    total_goals_list = [v['total_goals'] for v in pred_matches]
    if total_goals_list:
        avg_goals = sum(total_goals_list) / len(total_goals_list)
        over_2_5 = sum(1 for g in total_goals_list if g >= 3)
        under_2_5 = sum(1 for g in total_goals_list if g <= 2)
        lessons.append(f"<strong>总进球分析: 场均{avg_goals:.1f}球, 大2.5球 {over_2_5}场, 小2.5球 {under_2_5}场</strong>。")

    # 教训7: 置信度分析 (Pro 3.1: 5星制, 高=4.0★+)
    high_conf = [v for v in pred_matches if stars_to_score(str(v.get('pred_had_conf', ''))) >= 4.0]
    if high_conf:
        hc_hits = sum(1 for v in high_conf if v['had_hit'])
        hc_rate = hc_hits / len(high_conf) * 100
        lessons.append(f"<strong>高置信度(★★★★+)预测: {hc_hits}/{len(high_conf)} = {hc_rate:.0f}%</strong>。"
                       "高置信度预测" + ("可靠性高" if hc_rate >= 70 else "需进一步验证") + "。")

    # Ultra 6.0: 主推命中率
    pb_matches = [v for v in pred_matches if v.get('pb_option')]
    if pb_matches:
        pb_hits = sum(1 for v in pb_matches if v.get('pb_hit'))
        pb_rate = pb_hits / len(pb_matches) * 100
        lessons.append(f"<strong>主推命中率: {pb_hits}/{len(pb_matches)} = {pb_rate:.0f}%</strong>。"
                       "主推方向" + ("可靠性高" if pb_rate >= 60 else "需优化") + "。")

    if not lessons:
        lessons.append("<strong>数据不足，无法生成回归分析。</strong>")

    return ''.join(f'<li>{l}</li>' for l in lessons)


def _safe_float(val):
    """安全转float, 失败返回999"""
    try:
        return float(val)
    except (ValueError, TypeError):
        return 999.0


# ============================================================
# Phase 6: 回归分析数据库
# ============================================================
def safe_alter(conn, table, column, definition):
    """安全添加列(如果已存在则跳过)"""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    except:
        pass  # 列已存在


# Ultra-Opt (数据正确性): 写库前自动备份 regression.db
# 目的: 误配赛果/手动比分/模型重训等写坏历史库时可在 predictions/backups/ 快速回滚
# 默认保留最近 10 份; SPORTTERY_DB_BACKUP=0 可关闭, SPORTTERY_DB_BACKUP_KEEP 可调份数
BACKUP_DIR = os.path.join(PREDICTIONS_DIR, 'backups')


def backup_db(reason=''):
    """用 SQLite 在线备份 API 复制 regression.db (安全, 不阻塞/不损坏)

    Returns: 备份文件路径; 无库/失败/已关闭时返回 None (仅告警, 不中断验证流程)
    """
    if os.environ.get('SPORTTERY_DB_BACKUP', '1').strip().lower() in ('0', 'false', 'no', 'off'):
        return None
    if not os.path.exists(DB_PATH):
        return None
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        ts = time.strftime('%Y%m%d_%H%M%S')
        dst = os.path.join(BACKUP_DIR, f'regression_{ts}.db')
        src = sqlite3.connect(DB_PATH)
        try:
            dst_conn = sqlite3.connect(dst)
            try:
                src.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src.close()
        # 只保留最近 N 份
        try:
            keep = max(1, int(os.environ.get('SPORTTERY_DB_BACKUP_KEEP', '10')))
        except ValueError:
            keep = 10
        backups = sorted(f for f in os.listdir(BACKUP_DIR)
                         if f.startswith('regression_') and f.endswith('.db'))
        for old in backups[:-keep]:
            try:
                os.remove(os.path.join(BACKUP_DIR, old))
            except OSError:
                pass
        size_kb = os.path.getsize(dst) // 1024
        print(f"  [备份] regression.db → backups/{os.path.basename(dst)} ({size_kb}KB"
              f"{', 触发: ' + reason if reason else ''})")
        return dst
    except Exception as e:
        print(f"  ⚠️ [备份] regression.db 备份失败(继续验证): {str(e)[:80]}")
        return None


def init_db():
    """初始化SQLite回归数据库"""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout=5000")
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
    # Ultra 18.0: 市场配对RPS / 累计ROI / 主推方向 / 因子显著性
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

    conn.commit()
    conn.close()


def _odds_or_none(val):
    """赔率入库统一口径: 缺失/0/非法 → NULL (0 不是有效赔率, 不得写成有效值)"""
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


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


def save_to_db(verified_matches, stats, date_str, lessons_text, brier_result=None,
               sig_result=None, boot_result=None, skill_result=None,
               roi_result=None, primary_result=None, factor_result=None,
               calibration_result=None, xg_result=None):
    """将验证结果保存到回归数据库
    brier_result 可由调用方(main)预先计算后传入, 避免与终端输出/HTML报告重复计算;
    未传入时回退到本地计算(向后兼容)。
    """
    backup_db('保存验证结果')
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout=5000")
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
        roi_return = roi_info.get('return', 0) if roi_info.get('bet', 0) > 0 else None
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
            (date_str, v['key'], date_str,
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
        difficulty = pred.get('difficulty', 0) if isinstance(pred, dict) else 0
        model_agree = pred.get('model_agreement', 0) if isinstance(pred, dict) else 0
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
                if len(hhad_probs) == 3:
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
                   1 if v.get('pb_hit') else 0, v.get('pb_option', ''),
                   float(v.get('pb_odds') or 0),
                   v.get('pred_had_conf', ''), v.get('pred_hhad_conf', ''),
                   v.get('pred_had_p', ''), v.get('pred_hhad_p', ''),
                   v.get('actual_had', ''), v.get('actual_hhad', ''),
                   v.get('difficulty', 0), v.get('model_agreement', 0),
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
        _ph = v.get('primary_hit')
        c.execute('''UPDATE verify_history SET guide_level=?, guide_market=?, guide_bet=?, guide_hit=?,
                     primary_market=?, primary_bet=?, primary_hit=?
                     WHERE verify_date=? AND match_key=?''',
                  (v.get('guide_level', ''), v.get('primary_market', ''),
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
    had_rate = had_hits / had_denom * 100 if had_denom else 0
    hhad_rate = hhad_hits / hhad_denom * 100 if hhad_denom else 0
    score_rate = score_hits / has_pred * 100 if has_pred else 0
    # M13: 计算均值时同样排除赛果未获取的记录(total_goals=-1)
    valid_stats = [v for v in verified_matches
                   if v.get('data_available', True) and v.get('actual_score') != '数据未获取']
    # 缺失(None)不参与均值, 禁止按 0 计入
    total_goals_list = [v.get('total_goals') for v in valid_stats
                        if v.get('total_goals') is not None]
    avg_goals = sum(total_goals_list) / len(total_goals_list) if total_goals_list else 0
    over25 = sum(1 for g in total_goals_list if g >= 3)
    under25 = sum(1 for g in total_goals_list if g <= 2)

    # Pro 3.0: 累计ROI与Brier分数
    bet_matches = [v for v in verified_matches if (v.get('roi') or {}).get('bet', 0) > 0]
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
         run_id, engine_version, verified_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (date_str, total, has_pred, had_hits, hhad_hits, score_hits,
         had_rate, hhad_rate, score_rate, avg_goals, over25, under25,
         lessons_text, now, avg_roi, brier_score,
         run_id, engine_version, now))
    # Pro 3.2: 半全场统计 (单独UPDATE, 兼容旧库)
    hf_hits_val = sum(1 for v in verified_matches if v.get('hf_hit'))
    hf_rate_val = hf_hits_val / has_pred * 100 if has_pred else 0
    c.execute('''UPDATE verify_stats SET hf_hits=?, hf_rate=?
                 WHERE verify_date=?''',
              (hf_hits_val, hf_rate_val, date_str))
    # Pro 3.2: 总进球数统计 (单独UPDATE, 兼容旧库)
    tg_hits_val = sum(1 for v in verified_matches if v.get('tg_hit'))
    tg_rate_val = tg_hits_val / has_pred * 100 if has_pred else 0
    c.execute('''UPDATE verify_stats SET tg_hits=?, tg_rate=?
                 WHERE verify_date=?''',
              (tg_hits_val, tg_rate_val, date_str))
    # Ultra 6.0: RPS和主推统计
    rps_result = calculate_rps(verified_matches)
    avg_rps = rps_result.get('rps')
    avg_ll = rps_result.get('log_loss')
    pb_hits_val = sum(1 for v in verified_matches if v.get('pb_hit'))
    pb_rate_val = pb_hits_val / has_pred * 100 if has_pred else 0
    c.execute('''UPDATE verify_stats SET avg_rps=?, avg_log_loss=?, pb_hits=?, pb_rate=?
                 WHERE verify_date=?''',
              (avg_rps, avg_ll, pb_hits_val, pb_rate_val, date_str))
    # Ultra 11.0: HHAD (让球胜平负) 汇总评分
    _hhad_rps_vals = [v.get('hhad_rps_score') for v in verified_matches
                      if v.get('hhad_rps_score') is not None]
    _hhad_ll_vals = [v.get('hhad_log_loss') for v in verified_matches
                     if v.get('hhad_log_loss') is not None]
    _avg_hhad_rps = round(sum(_hhad_rps_vals) / len(_hhad_rps_vals), 4) if _hhad_rps_vals else None
    _avg_hhad_ll = round(sum(_hhad_ll_vals) / len(_hhad_ll_vals), 4) if _hhad_ll_vals else None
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
    # Ultra 18.0: 市场配对RPS / 累计ROI / 主推方向 / 因子显著性落库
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
    guide_rate_val = (guide_hits_val / guide_bets_val * 100) if guide_bets_val else 0
    c.execute('''UPDATE verify_stats SET guide_bets=?, guide_hits=?, guide_rate=?
                 WHERE verify_date=?''',
              (guide_bets_val, guide_hits_val, guide_rate_val, date_str))
    # Ultra 12.x: 首推补充统计
    primary_bets_val = stats.get('primary_bets', 0)
    primary_hits_val = stats.get('primary_hits', 0)
    primary_rate_val = (primary_hits_val / primary_bets_val * 100) if primary_bets_val else 0
    c.execute('''UPDATE verify_stats SET primary_bets=?, primary_hits=?, primary_rate=?
                 WHERE verify_date=?''',
              (primary_bets_val, primary_hits_val, primary_rate_val, date_str))

    conn.commit()
    conn.close()


def get_historical_stats():
    """从数据库获取历史累计统计"""
    if not os.path.exists(DB_PATH):
        return None
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout=5000")
    c = conn.cursor()

    # 累计统计
    c.execute('''SELECT
        COUNT(*) as total_matches,
        SUM(has_pred) as total_pred,
        SUM(had_hits) as total_had,
        SUM(hhad_hits) as total_hhad,
        SUM(score_hits) as total_score,
        AVG(avg_goals) as avg_goals,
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
        AVG(total_goals) as avg_goals
        FROM verify_history WHERE pred_file != '无' AND pred_file != '' ''')
    detail = c.fetchone()

    # 按HAD方向统计
    c.execute('''SELECT pred_had_dir, COUNT(*), SUM(had_hit)
        FROM verify_history WHERE pred_had_dir != '' AND pred_had_dir != '无预测'
        GROUP BY pred_had_dir''')
    had_dirs = c.fetchall()

    # 按HHAD方向统计
    c.execute('''SELECT pred_hhad_dir, COUNT(*), SUM(hhad_hit)
        FROM verify_history WHERE pred_hhad_dir != '' AND pred_hhad_dir != '无预测'
        GROUP BY pred_hhad_dir''')
    hhad_dirs = c.fetchall()

    # Ultra 6.0: RPS和Log Loss历史
    c.execute('''SELECT AVG(rps_score), AVG(log_loss) 
        FROM verify_history WHERE rps_score IS NOT NULL''')
    rps_row = c.fetchone()
    
    # Ultra 6.0: 主推命中率
    c.execute('''SELECT COUNT(*), SUM(pb_hit) 
        FROM verify_history WHERE pb_option IS NOT NULL AND pb_option != '' ''')
    pb_row = c.fetchone()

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
        'total_pred': row[1] or 0,
        'total_had': row[2] or 0,
        'total_hhad': row[3] or 0,
        'total_score': row[4] or 0,
        'avg_goals': row[5] or 0,
        'total_over25': row[6] or 0,
        'total_under25': row[7] or 0,
        'detail_total': detail[0] or 0,
        'detail_had': detail[1] or 0,
        'detail_hhad': detail[2] or 0,
        'detail_score': detail[3] or 0,
        'detail_hf': detail[4] or 0 if len(detail) > 4 else 0,
        'detail_tg': detail[5] or 0 if len(detail) > 5 else 0,
        'detail_avg_goals': detail[6] or 0 if len(detail) > 6 else 0,
        'total_hf': detail[4] or 0 if len(detail) > 4 else 0,
        'total_tg': detail[5] or 0 if len(detail) > 5 else 0,
        'had_dirs': had_dirs,
        'hhad_dirs': hhad_dirs,
        'recent': recent,
        'avg_rps': rps_row[0] if rps_row and rps_row[0] else None,
        'avg_log_loss': rps_row[1] if rps_row and rps_row[1] else None,
        'pb_total': pb_row[0] if pb_row else 0,
        # 报表聚合加固: SUM(pb_hit) 在全组 pb_hit 均为 NULL 时返回 NULL, 统一转 0
        'pb_hits': (pb_row[1] or 0) if pb_row else 0,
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

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout=5000")
    c = conn.cursor()

    result = {'sample_size': 0, 'overall_rate': 0, 'recommendation': ''}

    # 1. 整体命中率 (用于设定层次先验)
    c.execute('''SELECT COUNT(*), SUM(had_hit) FROM verify_history
        WHERE pred_had_dir != '' AND pred_had_dir != '无预测' ''')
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
            WHERE pred_had_dir != '' AND pred_had_dir != '无预测' AND league = ?
            GROUP BY league ORDER BY COUNT(*) DESC''', (league,))
    else:
        c.execute('''SELECT league, COUNT(*), SUM(had_hit) FROM verify_history
            WHERE pred_had_dir != '' AND pred_had_dir != '无预测'
            GROUP BY league ORDER BY COUNT(*) DESC''')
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
        WHERE pred_had_dir != '' AND pred_had_dir != '无预测'
        GROUP BY pred_had_dir''')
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

    # 4. 按置信度统计 (5档)
    c.execute('''SELECT
        CASE
            WHEN pred_had_conf LIKE '%★★★★★' THEN '5星'
            WHEN pred_had_conf LIKE '%★★★★%' THEN '4星'
            WHEN pred_had_conf LIKE '%★★★%' THEN '3星'
            WHEN pred_had_conf LIKE '%★★%' THEN '2星'
            ELSE '1星'
        END as conf_tier,
        COUNT(*), SUM(had_hit) FROM verify_history
        WHERE pred_had_dir != '' AND pred_had_dir != '无预测' AND pred_had_conf != ''
        GROUP BY conf_tier''')
    confidence_stats = {}
    for tier, cnt, ht in c.fetchall():
        freq = ht / cnt if cnt else 0
        bayes = bayesian_hit_rate(ht or 0, cnt, prior_alpha, prior_beta)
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
        WHERE pred_had_dir != '' AND pred_had_dir != '无预测' AND pred_had_odds > 0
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
        WHERE pred_had_probs IS NOT NULL AND pred_had_probs != '' ''')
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
        had_rate = total_had / total_pred * 100 if total_pred else 0
        hhad_rate = total_hhad / total_pred * 100 if total_pred else 0
        score_rate = total_score / total_pred * 100 if total_pred else 0
        hf_rate = total_hf / total_pred * 100 if total_pred else 0
        tg_rate = total_tg / total_pred * 100 if total_pred else 0

        html_parts.append(f'''
<div class="callout">
  <strong>历史累计统计 ({hist_stats["total_matches"]}场, 有预测{total_pred}场)</strong><br>
  HAD累计命中率: {total_had}/{total_pred} = {had_rate:.1f}%<br>
  HHAD累计命中率: {total_hhad}/{total_pred} = {hhad_rate:.1f}%<br>
  比分Top3累计命中率: {total_score}/{total_pred} = {score_rate:.1f}%<br>
  半全场累计命中率: {total_hf}/{total_pred} = {hf_rate:.1f}%<br>
  总进球数累计命中率: {total_tg}/{total_pred} = {tg_rate:.1f}%<br>
  场均进球: {hist_stats["avg_goals"]:.1f} | 大2.5球: {hist_stats["total_over25"]}场 | 小2.5球: {hist_stats["total_under25"]}场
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
                html_parts.append(f'<tr><td>{r.get("verify_date","")}</td><td>{r.get("total",0)}</td><td>{r.get("has_pred",0)}</td><td>{r.get("had_hits",0)}</td><td>{r.get("hhad_hits",0)}</td><td>{r.get("score_hits",0)}</td><td>{(r.get("had_rate") or 0):.0f}%</td></tr>')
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
            'pred_had_odds': '', 'pred_had_conf': '', 'pred_had_p': '',
            'pred_hhad_dir': '', 'pred_hhad_odds': '', 'pred_hhad_conf': '', 'pred_hhad_p': '',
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
        # 预测降级归因 (degraded 语义): 仅在有明确降级证据时写入, 否则 NULL
        v['pred_degraded'] = _pred_degraded_from_meta(
            (predictions.get(key) or {}).get('meta') or {})
        # ★ 投注指南验证: 四档(主推) + 首推(补充=PDF主推)
        g = verify_bet_guide(predictions[key], result)
        v['guide_level'] = g['level']            # 四档
        v['guide_market'] = g['primary_market']  # 首推市场 (存库用)
        v['guide_bet'] = g['bet']                # 四档方向
        v['guide_hit'] = g['hit']                # 四档命中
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
              f"四档[{g['level']}]{guide_str} | 首推[{g['primary_market']}]{prim_str}")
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
            'pred_had_odds': '',
            'pred_had_conf': '',
            'pred_had_p': '',
            'pred_hhad_dir': '无预测',
            'pred_hhad_odds': '',
            'pred_hhad_conf': '',
            'pred_hhad_p': '',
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

    # 500.com作为末位fallback (zqbfzb无比分时)
    need_500 = [] if _historical else [k for k in match_keys
                if k not in results_zqbfzb or ':' not in results_zqbfzb[k].get('sectionsNo999', '')]
    results_500 = {}
    if need_500:
        print(f"\n  500.com fallback: {len(need_500)}场无比分, 尝试500.com...")
        results_500 = fetch_500_results(need_500)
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
    score_hits = sum(1 for v in has_pred if v['score_hit'])
    hf_hits = sum(1 for v in has_pred if v.get('hf_hit'))
    tg_hits = sum(1 for v in has_pred if v.get('tg_hit'))
    # ★ 投注指南统计: 四档(主推) + 首推(补充=PDF主推)
    guide_bets = [v for v in has_pred if v.get('guide_hit') is not None]  # 四档有推荐(非avoid)
    guide_hits = sum(1 for v in guide_bets if v['guide_hit'])
    guide_by_level = {}
    for v in guide_bets:
        lv = v.get('guide_level', '?')
        d = guide_by_level.setdefault(lv, {'n': 0, 'hit': 0})
        d['n'] += 1
        if v['guide_hit']:
            d['hit'] += 1
    n_avoid = sum(1 for v in has_pred if v.get('guide_hit') is None)
    # 首推补充统计
    primary_bets = [v for v in has_pred if v.get('primary_hit') is not None]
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
        'primary_by_market': primary_by_market,
        # 异常隔离汇总 (仅本次运行, 不写入统计口径)
        'skipped_errors': skipped_errors,
        'skipped_count': len(skipped_errors),
    }

    print(f"\n  统计: 有预测{len(has_pred)}/{total}, HAD命中{had_hits}/{len(had_denom)} ({had_hits/len(had_denom)*100:.0f}%), "
          f"HHAD命中{hhad_hits}/{len(hhad_denom)} ({hhad_hits/len(hhad_denom)*100:.0f}%), "
          f"比分命中{score_hits}, 半全场命中{hf_hits}, 总进球命中{tg_hits}")
    if guide_bets:
        _lv_zh = {'draw': '🎯平局直击', 'single': '✅单选', 'cover': '⚠️双选兜底', 'avoid': '🚫避开'}
        _lv_parts = []
        for lv in ('draw', 'single', 'cover'):
            d = guide_by_level.get(lv)
            if d:
                _lv_parts.append(f"{_lv_zh.get(lv, lv)}{d['hit']}/{d['n']}")
        print(f"  🎯 四档主推: 命中{guide_hits}/{len(guide_bets)} ({guide_hits/len(guide_bets)*100:.1f}%, 另有🚫避开{n_avoid}场) | " + " ".join(_lv_parts))
    else:
        print(f"  🎯 四档主推: 无可验证场次(避开{n_avoid}场)")
    if primary_bets:
        _pm_zh = {'HAD': '✅胜平负', 'HHAD': '🎯让球'}
        _pm_parts = []
        for mk in ('HAD', 'HHAD'):
            d = primary_by_market.get(mk)
            if d:
                _pm_parts.append(f"{_pm_zh.get(mk, mk)}{d['hit']}/{d['n']}")
        print(f"  📌 首推参考(PDF主推): 命中{primary_hits}/{len(primary_bets)} ({primary_hits/len(primary_bets)*100:.1f}%) | " + " ".join(_pm_parts))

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
    _ci = sig_out.get('wilson_ci') or (0, 0)
    print(f"     95%CI=[{_ci[0]*100:.1f}%, {_ci[1]*100:.1f}%] 效应量h={sig_out.get('cohens_h', 0):.3f} "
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
    bet_ms = [v for v in verified_matches if (v.get('roi') or {}).get('bet', 0) > 0]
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
    # Ultra 18.0: 累计ROI + 主推方向校准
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
            _rc = _r['roi_ci95']
            print(f"  [Ultra18.0] ROI[{_label}]: {_r['roi']*100:+.2f}% "
                  f"(净{_r['net']:+.2f}注, 最大回撤{_r['max_drawdown']:.2f}, "
                  f"CI[{_rc[0]*100:+.1f}%,{_rc[1]*100:+.1f}%], n={_r['n']})")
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
              f"(真实xG {xg_out['real_n']} / 代理 {xg_out['proxy_n']})")
        print(f"  [Ultra20.1] bias 主{xg_out['bias_home']:+.3f} / 客{xg_out['bias_away']:+.3f} | "
              f"水平{xg_out['level_bias']:+.3f} 倾角{xg_out['tilt_bias']:+.3f} | "
              f"HA均值{xg_out['home_adv_mean']:.3f} (中性口径 bias={xg_out['bias_neutral']:+.4f})")
        print(f"  [Ultra20.1] λ均值: 主{xg_out['lam_mean_home']:.2f} vs 实际{xg_out['goals_mean_home']:.2f} | "
              f"客{xg_out['lam_mean_away']:.2f} vs 实际{xg_out['goals_mean_away']:.2f}")
        print(f"  [Ultra20.1] {xg_out.get('note')}")
    else:
        print(f"  [Ultra20.1] xG/λ质量: {xg_out.get('note')}")
    roi_str = f"{cum_roi_out:+.1f}%" if cum_roi_out is not None else "N/A"
    print(f"  [Pro3.0] 累计ROI(固定1单位): {roi_str} (投注{len(bet_ms)}场)")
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
    # 使用输入日期(开盘日)作为报告日期, 而非比赛实际日期
    input_date_match = re.match(r'(\d{4}-\d{2}-\d{2})', INPUT)
    if input_date_match:
        date_str = input_date_match.group(1)
    else:
        match_dates = sorted(set(r.get('matchDate', '') for r in target_results.values() if r.get('matchDate')))
        date_str = match_dates[0] if match_dates else (date_range[0] if date_range else time.strftime('%Y-%m-%d'))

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
    print(f"  当次回归分析: HAD {had_hits}/{len(has_pred)}, HHAD {hhad_hits}/{len(has_pred)}, 比分 {score_hits}/{len(has_pred)}。")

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


# M串N 容错串关表 — 单一来源: engine.bet_decision.PARLAY_FOLDS
from engine.bet_decision import PARLAY_FOLDS as _PARLAY_FOLDS


def settle_sim_bets(verified_matches):
    """结算模拟投注 — 验证赛果时自动计算盈亏

    逻辑:
        1. 从sim_bets表读取pending状态的投注
        2. 对每注的每场比赛, 检查赛果是否命中
        3. M串1: 全部命中才中奖, 奖金 = 2元 × 各场赔率连乘 × 倍数
        4. 更新status/actual_payout/profit
    """
    import json as _json

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout=5000")
    c = conn.cursor()

    # 获取所有待结算投注 (表可能不存在)
    try:
        c.execute("SELECT bet_id, bet_type, stake, multiplier, total_odds, potential_payout, matches_json FROM sim_bets WHERE status='pending'")
        pending_bets = c.fetchall()
    except sqlite3.OperationalError:
        pending_bets = []

    if not pending_bets:
        print("  无待结算的模拟投注")
        conn.close()
        return

    # Ultra-Opt: 结算会改写 sim_bets, 写前先备份
    conn.close()
    backup_db('模拟投注结算')
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout=5000")
    c = conn.cursor()

    # 构建验证结果索引 (key → actual_had/actual_hhad)
    verified_map = {}
    for v in verified_matches:
        key = v.get('key', '')
        verified_map[key] = {
            'actual_had': v.get('actual_had', ''),   # 胜/平/负
            'actual_hhad': v.get('actual_hhad', ''),  # 让胜/让平/让负
            'actual_score': v.get('actual_score', ''),
            'actual_hf': v.get('actual_hf', ''),     # P-45: 半全场 (胜胜/平负...)
            'actual_tg': v.get('actual_tg', ''),     # P-45: 总进球 (0/1/.../7+)
        }

    settled_count = 0
    still_pending = 0

    for bet in pending_bets:
        bet_id, bet_type, stake, multiplier, total_odds, potential_payout, matches_json = bet

        # L3: matches_json解析防护 — 解析失败保留pending并跳过该注
        try:
            matches = _json.loads(matches_json)
        except Exception as _je:
            print(f"  ⚠️ {bet_id} matches_json解析失败, 保留待结算: {_je}")
            still_pending += 1
            continue

        # 检查每场比赛是否都有赛果
        all_resolved = True
        hits = []  # 每场命中标记

        for m in matches:
            key = m['key']
            v = verified_map.get(key)
            # S6: '数据未获取'占位值truthy, 不能仅靠not判断 — 显式识别占位值
            if not v or v.get('actual_had') in ('', '数据未获取', None):
                # 该场比赛还没有赛果(或赛果为占位值)
                all_resolved = False
                break

            # 判断命中: 投注方向 vs 实际结果
            bet_dir = m['bet_dir']  # 胜/平/负 或 让胜/让平/让负
            market = m['market']

            if market == 'HHAD':
                actual = v.get('actual_hhad', '')
                # S6: HHAD玩法需检查actual_hhad是否缺失
                if actual in ('', '数据未获取', None):
                    all_resolved = False
                    break
            elif market == '总进球':
                # P-45: bet_dir='3球' → 归一 '3'; actual_tg='3'/'7+'
                actual = v.get('actual_tg', '')
                if actual in ('', '数据未获取', None):
                    all_resolved = False
                    break
            elif market == '半全场':
                # P-45: bet_dir='负负' vs actual_hf='负负'
                actual = v.get('actual_hf', '')
                if actual in ('', '数据未获取', None):
                    all_resolved = False
                    break
            elif market == '比分':
                # P-45: bet_dir='1-2' vs actual_score='1-2'
                actual = v.get('actual_score', '')
                if actual in ('', '数据未获取', None):
                    all_resolved = False
                    break
            else:
                actual = v.get('actual_had', '')

            if market in ('总进球', '半全场', '比分'):
                # P-45: 新玩法直接精确比对 (总进球归一 '球' 后缀)
                _bd = str(bet_dir).replace('球', '') if market == '总进球' else str(bet_dir)
                _cmp = (_bd == str(actual))
            else:
                _cmp = _cmp_dir(bet_dir, actual)
            if _cmp is None:
                # 方向标签无法归一 → 不可判定, 保持待结算 (不写成未中, 也不猜)
                all_resolved = False
                break
            hits.append(_cmp)

        if not all_resolved:
            still_pending += 1
            continue

        all_hit = all(hits)
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        _mp = re.match(r'^(\d+)串(\d+)$', bet_type or '')

        # 资金未配置: 只记录命中与状态, 金额字段留 NULL (不按 0 或 20 元兜底)
        if stake is None or multiplier is None:
            n_hit = sum(hits)
            if _mp and _mp.group(2) != '1':
                _M = int(_mp.group(1))
                _folds = _PARLAY_FOLDS.get(_M, {}).get(bet_type, [_M])
                status = ('won' if n_hit == len(hits)
                          else ('partial' if n_hit >= min(_folds) else 'lost'))
            else:
                status = 'won' if all_hit else 'lost'
            icon = '✅' if status == 'won' else ('🔶' if status == 'partial' else '❌')
            print(f"  {icon} {bet_id} {bet_type} 命中{n_hit}/{len(hits)}场 "
                  f"金额未配置（资金未配置，不做金额结算）")
            c.execute('''UPDATE sim_bets SET status=?, actual_payout=?, profit=?, verified_at=?
                         WHERE bet_id=?''',
                      (status, None, None, now, bet_id))
            settled_count += 1
            continue

        # M串N 容错串关结算 (借鉴 SportteryAPI parlay.ts):
        # 奖金 = Σ 命中组合 (2元×Π赔率×倍数), 单票封顶500万
        if _mp and _mp.group(2) != '1':
            from itertools import combinations as _comb
            _M = int(_mp.group(1))
            _folds = _PARLAY_FOLDS.get(_M, {}).get(bet_type, [_M])
            hit_legs = [m for m, ok in zip(matches, hits) if ok]
            payout = 0.0
            for size in _folds:
                for combo in _comb(hit_legs, size):
                    co = 1.0
                    for leg in combo:
                        co *= leg['odds']
                    payout += 2 * co * multiplier
            actual_payout = round(min(payout, 5_000_000), 2)
            profit = round(actual_payout - stake, 2)
            status = 'won' if profit > 0 else ('partial' if actual_payout > 0 else 'lost')
            n_hit = sum(hits)
            icon = '✅' if status == 'won' else ('🔶' if status == 'partial' else '❌')
            print(f"  {icon} {bet_id} {bet_type} 命中{n_hit}/{len(hits)}场 奖金{actual_payout}元 盈亏{profit:+.2f}元")
            for m, ok in zip(matches, hits):
                v = verified_map.get(m['key'], {})
                market = m['market']
                actual = v.get('actual_hhad', '') if market == 'HHAD' else v.get('actual_had', '')
                print(f"     {m['key']} {m['home']} vs {m['away']} → {m['option']}@{m['odds']} {'✓' if ok else '✗'} (实际{actual})")
        elif all_hit:
            # 中奖! 奖金 = 2元 × 总赔率 × 倍数
            actual_payout = round(2 * total_odds * multiplier, 2)
            profit = round(actual_payout - stake, 2)
            status = 'won'
            print(f"  ✅ {bet_id} {bet_type} 中奖! 奖金{actual_payout}元 净赚{profit}元")
            for m in matches:
                v = verified_map.get(m['key'], {})
                print(f"     {m['key']} {m['home']} vs {m['away']} → {m['option']}@{m['odds']} ✓ ({v.get('actual_score','')})")
        else:
            # 未中奖
            actual_payout = 0
            profit = round(-stake, 2)
            status = 'lost'
            print(f"  ❌ {bet_id} {bet_type} 未中奖 亏损{abs(profit)}元")
            for m, ok in zip(matches, hits):
                v = verified_map.get(m['key'], {})
                market = m['market']
                actual = v.get('actual_hhad', '') if market == 'HHAD' else v.get('actual_had', '')
                print(f"     {m['key']} {m['home']} vs {m['away']} → {m['option']}@{m['odds']} {'✓' if ok else '✗'} (实际{actual})")

        c.execute('''UPDATE sim_bets SET status=?, actual_payout=?, profit=?, verified_at=?
                     WHERE bet_id=?''',
                  (status, actual_payout, profit, now, bet_id))
        settled_count += 1

    conn.commit()
    conn.close()

    # 汇总
    if settled_count > 0:
        print(f"\n  本次结算: {settled_count}注")
    if still_pending > 0:
        print(f"  仍待结算: {still_pending}注 (赛果未出)")

    # 显示累计统计
    show_sim_stats()


def show_sim_stats():
    """显示模拟投注累计统计"""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout=5000")
    c = conn.cursor()
    try:
        c.execute("SELECT status, COUNT(*), SUM(stake), SUM(actual_payout), SUM(profit) FROM sim_bets GROUP BY status")
        rows = c.fetchall()
    except sqlite3.OperationalError:
        # 修复: sim_bets 表不存在(全新环境)时不应崩溃, 静默跳过
        conn.close()
        return
    conn.close()

    if not rows:
        return

    _has_missing = any(stake is None for _, _, stake, _, _ in rows)
    total_stake = sum(stake for _, _, stake, _, _ in rows if stake is not None)
    total_payout = sum(payout for _, _, _, payout, _ in rows if payout is not None)
    settled_stake = sum(stake for status, _, stake, _, _ in rows
                        if status in ('won', 'lost', 'partial') and stake is not None)
    settled_profit = sum(profit for status, _, _, _, profit in rows
                         if status in ('won', 'lost', 'partial') and profit is not None)
    won = lost = pending = partial = 0

    for status, count, _stake, _payout, _profit in rows:
        if status == 'won':
            won = count
        elif status == 'lost':
            lost = count
        elif status == 'partial':
            partial = count
        elif status == 'pending':
            pending = count

    _pt = f"/{partial}保本" if partial else ""
    if _has_missing:
        print(f"\n  📊 模拟投注累计: {won}中/{lost}未中{_pt}/{pending}待结 | "
              f"投入— 回收— 盈亏—（含资金未配置注单）")
        return

    # Net profit = total recovered - total invested (consistent with show_history)
    net_profit = total_payout - total_stake
    print(f"\n  📊 模拟投注累计: {won}中/{lost}未中{_pt}/{pending}待结 | 投入{total_stake}元 回收{total_payout:.0f}元 盈亏{net_profit:+.0f}元", end='')
    if total_stake > 0:
        print(f" ROI={net_profit/total_stake*100:+.1f}%", end='')
    if settled_stake > 0:
        print(f" (已结算ROI={settled_profit/settled_stake*100:+.1f}%)", end='')
    print()


if __name__ == '__main__':
    main()
