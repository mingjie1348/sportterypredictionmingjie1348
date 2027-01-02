"""data.base — 数据源抽象基类 + 优先级编排器

铁律（🔒 锁定）：
  - 数据源优先级 sporttery > nowscore > 500.com > leisu
  - data_available=False 的结果不覆盖已有结果、不入库
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta

from domain.enums import DataSourceName
from domain.rules import DATA_SOURCE_PRIORITY


class DataSource(ABC):
    """数据源抽象基类

    每个数据源实现三个能力：取场次、取赔率、取赛果。
    不支持的能力返回空 dict。
    """

    name: DataSourceName

    @property
    def priority(self) -> int:
        """铁律优先级（数字越小越优先）"""
        return DATA_SOURCE_PRIORITY.get(self.name, 99)

    def fetch_matches(self, date_range: tuple[str, str]) -> dict:
        """获取指定日期范围内的场次列表（默认不支持）"""
        return {}

    def fetch_odds(self, match_keys: list[str]) -> dict[str, dict]:
        """获取指定场次的赔率（默认不支持）"""
        return {}

    @abstractmethod
    def fetch_results(self, match_keys: list[str]) -> dict[str, dict]:
        """获取指定场次的赛果（必须实现）"""
        ...


class DataSourceOrchestrator:
    """按铁律优先级编排多个数据源，失败自动降级

    用法:
        orch = DataSourceOrchestrator([SportterySource(), NowscoreSource(), Fetch500Source()])
        results, used = orch.get_results(["周日001", "周日002"])
    """

    def __init__(self, sources: list[DataSource]):
        # 铁律：按优先级排序
        self.sources = sorted(sources, key=lambda s: s.priority)

    def get_results(self, match_keys: list[str]) -> tuple[dict[str, dict], list[DataSourceName]]:
        """按优先级依次获取赛果，已获取的场次不再请求后续数据源

        Returns:
            (results, used_sources) — results 为 {match_key: result_dict}，
            used_sources 为实际使用的数据源列表（可审计）
        """
        results: dict[str, dict] = {}
        used: list[DataSourceName] = []

        for src in self.sources:
            missing = [k for k in match_keys if k not in results]
            if not missing:
                break
            try:
                batch = src.fetch_results(missing)
            except Exception:
                # 单个数据源失败不中断，继续降级
                continue
            for k, r in batch.items():
                # 铁律：data_available=False 的结果不覆盖
                if r.get("data_available", True):
                    results[k] = r
            used.append(src.name)

        return results, used

    def get_odds(self, match_keys: list[str]) -> tuple[dict[str, dict], list[DataSourceName]]:
        """按优先级获取赔率（逻辑同上）"""
        results: dict[str, dict] = {}
        used: list[DataSourceName] = []
        for src in self.sources:
            missing = [k for k in match_keys if k not in results]
            if not missing:
                break
            try:
                batch = src.fetch_odds(missing)
            except Exception:
                continue
            for k, r in batch.items():
                if r:
                    results[k] = r
            used.append(src.name)
        return results, used

    def collect_verification_results(self, match_keys, *, date_range, target_day,
                                     historical, log=print):
        """编排生产赛果取数与合并 (与 v215_verify.py Phase2 逐行等价)。

        数据源通过已排序的 DataSource 适配器获取; 铁律优先级与历史批次保护不变。
        """
        _target_day = target_day
        _historical = historical
        sporttery = next((src for src in self.sources
                          if src.name == DataSourceName.SPORTTERY), None)
        fallback = next((src for src in self.sources
                         if src.name == DataSourceName.FETCH500), None)
        fetch_zqbfzb_results = sporttery.fetch_live_results if sporttery else (lambda _: {})
        fetch_match_results = sporttery.fetch_official_results if sporttery else (lambda _: {})
        fetch_500_results = fallback.fetch_results if fallback else (lambda _k, date=None: {})
        log("\n[Phase2] 通过 DataSourceOrchestrator 编排赛果取数 (优先级: "
            "sporttery > nowscore > 500.com > leisu)...")
        # Phase 2: 从sporttery比分直播API获取赛果 (Ultra 7.11: 主数据源)
        # 历史批次(非今日): 直播页与500按"周X编号"索引, 会错配到本周同编号场次;
        # 此类验证只信官方按日期返回的终局赛果, 避免污染回归库。
        _target_day = (datetime.strptime(date_range[0], '%Y-%m-%d') + timedelta(days=3)).strftime('%Y-%m-%d')
        _historical = _target_day < datetime.now().strftime('%Y-%m-%d')
        log("\n[Phase2] 从sporttery比分直播(zqbfzb)获取赛果(优先)...")
        results_zqbfzb = {} if _historical else fetch_zqbfzb_results(match_keys)
        if _historical:
            log("  [历史批次] 跳过直播页匹配, 仅使用官方按日期赛果")
        log(f"  zqbfzb获取到 {len(results_zqbfzb)} 场比赛赛果")

        # 从sporttery赛果API获取补充数据(赔率/goalLine/winFlag)
        log("\n  从sporttery赛果API获取赔率补充...")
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
            log(f"\n  500.com fallback: {len(need_500)}场待补, 尝试500.com (date={_target_day})...")
            results_500 = fetch_500_results(need_500, date=_target_day)
            log(f"  500.com获取到 {len(results_500)} 场比赛赛果")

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

        return target_results
