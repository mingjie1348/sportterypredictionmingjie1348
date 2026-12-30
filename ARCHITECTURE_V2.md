# 竞彩足球预测系统 — 架构重构设计

> **版本**: Architecture 2.0 | **日期**: 2026-11-04 (进度更新 2026-11-21)
> **目标**: 将 37 个顶层脚本 + 单体 442KB 引擎重构为分层、可测试、可演进的模块化系统，同时保持 `run.py` 命令与铁律不变。
>
> **当前进度**:
> - ✅ `engine/` 已承接 `predict_match` 全链路，且不再反向依赖 `data/`、`presentation/`
>   （`result_builder` → `engine/result_builder.py`，`history_features` → `engine/history_features.py`）；
> - ✅ `v215_verify.py` 已拆出 `verification/`（core/stats/lessons/directions/paths/db_utils），
>   CLI 与输出保持不变；
> - ✅ 新增 `tests/` pytest 回归网（契约 + golden snapshot + 分层守卫）；
> - ✅ 入口 wrapper 改为按 `__file__` 定位，任意工作目录可用；
> - ⏳ 待办：`v215_e2e.py` 取数/报告部分继续下沉、存储层统一、ruff/CI 门禁。

---

## 一、现状诊断

### 1.1 核心问题

| 问题 | 现状 | 影响 |
|------|------|------|
| **单体脚本** | `v215_e2e.py` 442.9KB、`v215_verify.py` 178.9KB，单文件承担取数+预测+SWOT+报告+入库 | 难以定位 bug、无法单测、改动易回归 |
| **脚本膨胀** | 顶层 37 个 .py + scripts/ 15 个分析脚本，职责重叠 | 维护成本高、入口混乱、版本靠文件名(v215_) |
| **分层缺失** | 旧 `src/` 采集器与 `lab/` ML 管线已随 P3-7 清理；`src/config.py` 仅保留生产队名映射，主逻辑仍在 v215_*.py | 单一体系，但核心仍是脚本式主流程 |
| **文件耦合** | 预测→pred_*.json→验证→regression.db→重训→params.json 全靠文件约定，无接口契约 | 格式变更难追溯、阶段间无类型保障 |
| **配置散落** | 脚本顶部常量、JSON 标定文件、环境变量三处并存 | 改配置需跨文件搜索、铁律约束无代码级保障 |

### 1.2 脚本分类（37 个顶层脚本）

```
核心引擎(单体):   v215_e2e / v215_verify / v215_update
数据源:           nowscore_fetch / qiumiwu_fetch / collect_mls / collect_mls_500
                  leisu_session
SWOT:             swot_auto / swot_fast_v3 / swot_fusion_v3
模型/校准:        model_upgrades / recalibrate_model / gen_drift_state / cusum_recheck
工具:             run / launcher / sync / memory / team_names / match_utils
                  version_archive / msn_simulator / pdf_fonts
一次性补丁:       run_patch_260813 / inject_first_leg / cup_leg_penalty
```

---

## 二、设计原则

1. **按职责分层，不按版本命名** — 消除 `v215_` 前缀，版本交给 git
2. **铁律代码化** — 数据源优先级、5% 阈值、不伪造数据等约束进入类型系统与运行时断言
3. **接口契约化** — 阶段间用 dataclass/Pydantic 模型传递，不再靠裸 dict + 文件约定
4. **可测试** — 核心预测逻辑纯函数化，数据获取可 mock
5. **渐进迁移** — 不一次性重写，按层剥离，`run.py` 命令始终可用
6. **数据源插件化** — sporttery/nowscore/500.com/leisu 统一接口，优先级由编排层控制

---

## 三、目标架构（分层）

```
┌─────────────────────────────────────────────────────────────┐
│  app/  应用编排层 (CLI / 定时任务入口)                        │
│  ├─ cli.py            run.py 的命令实现 (predict/verify/...) │
│  └─ pipeline.py       预测→验证→重训 全流程编排              │
├─────────────────────────────────────────────────────────────┤
│  presentation/  表现层                                       │
│  └─ formatters.py     星级/赔率/概率的展示格式化             │
├─────────────────────────────────────────────────────────────┤
│  engine/  预测引擎层 (纯逻辑，无 IO)                          │
│  ├─ predict.py        七步预测主流程 (predict_match)         │
│  ├─ probability.py    四源概率融合 + Shin + Logit 校准       │
│  ├─ poisson.py        负二项分布 + Dixon-Coles 比分矩阵      │
│  ├─ draw.py           平局窗口模型 (DrawWindowModel)         │
│  ├─ fusion.py         SWOT 概率迁移 + 交叉市场决胜            │
│  └─ confidence.py     置信度校准 + 热度护栏星级分档          │
├─────────────────────────────────────────────────────────────┤
│  domain/  领域模型层                                         │
│  ├─ models.py         Match / Odds / Prediction / Result     │
│  │                   (dataclass, 历史参考契约, 非生产入口)   │
│  ├─ enums.py          玩法/方向/数据源/置信度 枚举            │
│  └─ rules.py          数据源优先级 + 校准最小样本量                 │
├─────────────────────────────────────────────────────────────┤
│  calibrate/  校准与训练层                                    │
│  ├─ odds_calibrator.py   赔率→概率 isotonic (PAV)           │
│  ├─ dc_model.py          Dixon-Coles 攻防强度拟合            │
│  ├─ conf_calibrator.py   置信度 ECE 校准                     │
│  ├─ draw_window.py       平局窗口 logistic                   │
│  └─ trainer.py           train_all 统一训练入口               │
├─────────────────────────────────────────────────────────────┤
│  data/  数据源层 (插件化)                                    │
│  ├─ base.py             DataSource 抽象基类 + 优先级协议     │
│  ├─ sporttery.py        体彩核心 (赔率/赛果/场次)            │
│  ├─ nowscore.py         主力辅助 (盘口/近况/交锋)            │
│  ├─ fetch500.py         降级备用 (欧指/大小球)               │
│  ├─ leisu.py            SWOT 情报 (WAF 绕过)                │
│  └─ cache.py            磁盘缓存 + 限流 + 重试               │
├─────────────────────────────────────────────────────────────┤
│  storage/  持久化层                                         │
│  ├─ regression_db.py    verify_history / verify_stats 读写   │
│  ├─ (退役) 旧赛果库已迁至 Parquet 冻结归档                   │
│  ├─ params_store.py     model_upgrades_params.json 读写      │
│  └─ pred_store.py       pred_*.json 预测文件读写 + 版本归档  │
├─────────────────────────────────────────────────────────────┤
│  config/  配置层 (路径与铁律常量)                            │
│  └─ settings.py         路径/阈值/配比/开关 (环境变量覆盖)   │
│     标定契约唯一注册表: scripts/calibration_cycle.py        │
└─────────────────────────────────────────────────────────────┘
```

### 依赖方向（只允许上层依赖下层）

```
app → presentation → engine → domain
              ↘ calibrate ↗
              ↘ data → storage → config
```

**engine 层绝不依赖 data/storage** — 预测逻辑纯函数化；生产实际契约由 `engine.runtime_config.RuntimeConfig`（入参）与 `engine.prob_state.ProbState` + `pred_*.json` 动态 dict（输出）承载，`domain.models` 仅为历史领域参考契约。

### 版本标识分层（P2-8）

| 标识 | 语义 | 位置 |
|---|---|---|
| `ENGINE_VERSION` | 生产引擎版本（如 `Ultra 13.16+opt`） | `v215_e2e.py`；标定 JSON 的 `version` 字段为生成时引擎版本 |
| `config_schema` | 参数/工件契约版本（`static.v1` / `gated.v2` / `legacy.v1`） | `scripts/calibration_cycle.py::check_freshness()` |
| `ProbState.VERSION` | 概率状态快照契约版本（`p1`） | `engine/prob_state.py` |
| `ARTIFACT_VERSION` / `schema` | V2 影子模型工件与实时输入契约版本 | `prediction_v2/artifacts.py` / `realtime.py` |
| `SCHEMA` / `FULL_CONTRACT_VERSION` | 周期探针报告与 Parquet 湖仓清单契约版本 | `scripts/calibration_cycle.py` / `storage/lake/full.py` |

引擎版本与契约版本独立演进，不得用 `version` 字符串推断配置 schema。

---

## 四、核心数据契约（domain/models.py）

```python
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

class Market(str, Enum):
    HAD = "HAD"        # 胜平负
    HHAD = "HHAD"      # 让球胜平负
    CRS = "CRS"        # 比分
    TTG = "TTG"        # 总进球
    HAFU = "HAFU"      # 半全场

class Direction(str, Enum):
    WIN = "胜"; DRAW = "平"; LOSS = "负"
    HANDICAP_WIN = "让胜"; HANDICAP_DRAW = "让平"; HANDICAP_LOSS = "让负"

class DataSourceName(str, Enum):
    SPORTTERY = "sporttery"
    NOWSCORE = "nowscore"
    FETCH500 = "500.com"
    LEISU = "leisu"

@dataclass(frozen=True)
class Odds:
    h: float; d: float; a: float
    goal_line: float = 0.0       # 让球数 (负=让, 正=受让)

@dataclass(frozen=True)
class Match:
    key: str                     # matchNumStr, 如 "周日001"
    home: str; away: str
    league: str
    match_date: str
    odds: Odds
    source: DataSourceName = DataSourceName.SPORTTERY

@dataclass
class ScoreProb:
    """单场比分概率矩阵 (Dixon-Coles 输出)"""
    matrix: dict[tuple[int,int], float]   # (h,a) -> prob
    lambda_h: float; lambda_a: float

@dataclass
class Prediction:
    match_key: str
    had: Direction                    # 主推胜平负方向
    had_probs: dict[Direction, float] # 胜/平/负概率
    hhad: Direction
    hhad_probs: dict[Direction, float]
    score_top3: list[tuple[int,int,float]]
    total_goals_main: str
    half_full_main: str
    confidence: str                   # 星级
    primary_bet: dict                 # 概率最高主推方向
    engine_version: str

@dataclass
class MatchResult:
    match_key: str
    home_score: Optional[int]   # None = 未获取 (绝不默认0)
    away_score: Optional[int]
    had: Optional[Direction]
    hhad: Optional[Direction]
    source: DataSourceName
    data_available: bool        # False = 跳过验证, 不入库
```

**铁律保障**: `MatchResult` 的 `home_score` 为 `Optional[int]`，类型系统层面杜绝"无比分默认 0-0"。

---

## 五、数据源插件化（data/base.py）

```python
from abc import ABC, abstractmethod
from domain.models import Match, MatchResult, Odds

class DataSource(ABC):
    name: DataSourceName
    priority: int          # 数字越小优先级越高 (sporttery=0)

    @abstractmethod
    def fetch_matches(self, date_range) -> list[Match]: ...

    @abstractmethod
    def fetch_odds(self, match_keys) -> dict[str, Odds]: ...

    @abstractmethod
    def fetch_results(self, match_keys) -> dict[str, MatchResult]: ...

class DataSourceOrchestrator:
    """按 sporttery > nowscore > 500.com 优先级编排, 失败降级"""
    def __init__(self, sources: list[DataSource]):
        self.sources = sorted(sources, key=lambda s: s.priority)

    def get_results(self, keys):
        results = {}
        tried = set()
        for src in self.sources:
            missing = [k for k in keys if k not in results]
            if not missing:
                break
            batch = src.fetch_results(missing)
            for k, r in batch.items():
                if r.data_available:       # 铁律: 未获取不覆盖
                    results[k] = r
            tried.add(src.name)
        return results, tried   # 返回实际使用的数据源, 可审计
```

**铁律代码化**: 优先级在 `Orchestrator` 排序，任何数据源调整必须改这里；`data_available=False` 的结果不入库。

---

## 六、预测引擎纯函数化（engine/predict.py）

```python
def predict_match(
    match: Match,
    aux_stats: AuxStats,          # nowscore 近况/交锋 (可空)
    calibrators: CalibratorBundle, # odds_calibrator/dc_model/...
    swot: Optional[SWOT] = None,
) -> Prediction:
    """纯函数: 输入数据 → 输出预测, 无任何 IO/副作用"""
    # Step 1-7 七步预测 (从 v215_e2e.py 剥离)
    ...
    return Prediction(...)
```

**关键改动**: 从 v215_e2e.py 中剥离出 `predict_match`，去除其中的网络请求、文件读写，全部由 `app/pipeline.py` 注入数据。

---

## 七、配置统一（config/settings.py）

```python
import os
from dataclasses import dataclass

@dataclass(frozen=True)
class Settings:
    workspace: str = os.environ.get("SPORTTERY_WORKSPACE", ".")

    # 数据源优先级
    source_priority: tuple = ("sporttery", "nowscore", "500.com")

    # 校准器最小样本 (model_upgrades.py MIN_SAMPLES)
    min_samples: dict = field(default_factory=lambda: {
        "odds_cal": 150, "dc_fit": 120,
        "draw_window": 40, "conf_ece": 40,
    })

    @property
    def predictions_dir(self): return f"{self.workspace}/predictions"

SETTINGS = Settings()
```

**铁律保障**: `frozen=True` 防止运行时篡改；数据源优先级与最小样本量收敛到此处，强分歧阈值由 `engine/thresholds.py` 统一定义。

---

## 八、Pipeline 编排（app/pipeline.py）

```python
def run_predict(business_date, match_keys):
    """预测全流程"""
    matches = orchestrator.fetch_matches(business_date)
    aux = orchestrator.fetch_aux_stats([m.key for m in matches])
    calibrators = params_store.load_calibrators()
    predictions = [predict_match(m, aux.get(m.key), calibrators)
                   for m in matches]
    pred_store.save(predictions, business_date)
    report_pdf.generate(predictions)
    return predictions

def run_verify(business_date):
    """验证 + 入库"""
    pred = pred_store.load(business_date)
    results, sources = orchestrator.get_results([p.match_key for p in pred])
    verified = [verify_one(p, results[p.match_key])
                for p in pred if p.match_key in results]
    regression_db.save(verified)
    return aggregate_stats(verified)

def run_retrain():
    """重训校准器"""
    samples = regression_db.load_all()
    return trainer.train_all(samples)
```

---

## 九、增量迁移路径（4 阶段，每阶段可独立交付）

### 阶段 1: 领域模型 + 配置统一（1-2 天）
- 新建 `domain/`、`config/`，定义 dataclass 与 Settings
- 不改 v215_*.py，仅新增层
- **验收**: `domain.models` 可独立 import，Settings 加载无误

### 阶段 2: 数据源插件化（2-3 天）
- 新建 `data/`，将 nowscore_fetch / sporttery API / 500.com 逻辑迁入
- v215_e2e.py / v215_verify.py 内部调用改为委托 `data.*`
- **验收**: `run.py predict` / `verify` 输出与重构前完全一致 (diff JSON)

### 阶段 3: 预测引擎纯函数化（3-5 天）
- 从 v215_e2e.py 剥离 `predict_match` 到 `engine/`
- v215_e2e.py 变为薄壳: 取数 → engine.predict_match → 存文件
- model_upgrades.py 迁入 `calibrate/`
- **验收**: 相同输入下 engine.predict_match 输出与旧逻辑逐字段一致

### 阶段 4: 验证 + 报告 + 清理（2-3 天）
- v215_verify.py 拆为 verify 逻辑 + report_pdf + report_html
- 删除一次性补丁脚本 (run_patch_260813 / inject_first_leg / cup_leg_penalty)
- v215_*.py 重命名为无版本号 (predict.py / verify.py / update.py)
- **验收**: run.py 全部命令正常，回归库与参数文件格式不变

---

## 十、迁移约束（不可违反）

| 约束 | 说明 |
|------|------|
| 不改动铁律 | 5% 阈值、数据源优先级、不伪造数据 — 全部原样迁入 |
| 不破坏命令 | `run.py predict/verify/update/...` 参数与输出格式保持兼容 |
| 不丢数据 | regression.db / *.json 格式不变；旧赛果已冻结入 Parquet 湖仓 |
| 不一次重写 | 每阶段独立可验证，旧脚本与新模块并存直至验收通过 |
| 不执行 commit | 重构期间不 git commit，完成后由用户决定 |

---

## 十一、预期收益

1. **可测试**: engine 层纯函数，可单元测试七步预测各环节
2. **可定位**: bug 从 442KB 单体缩小到具体模块
3. **可演进**: 新数据源/新校准器只需实现接口，不改主流程
4. **可审计**: 数据源使用记录、铁律校验有代码级断言
5. **可维护**: 顶层脚本从 37 个收敛到 ~10 个，职责清晰

---

*本设计为架构方案，未修改任何现有代码。实施需按阶段 1→4 逐步推进。*
