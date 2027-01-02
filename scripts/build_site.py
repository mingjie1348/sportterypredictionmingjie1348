#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建静态门户站点 site/ — 供 GitHub Pages 自动部署 (统一存储基础)。

纯标准库实现, 无第三方依赖。所有数据来自统一访问门面 storage.store 背后的
正式主库 predictions/portal.db (由 PortalStore 从结构化源建库), 本脚本只读库
渲染, 不再扫描/复制任何 HTML、PDF 报告文件。站点只产出 index.html / 404.html
/ assets / .nojekyll, 不引用任何外部脚本/字体, 可离线预览。

布局: 紧凑页头 + 吸顶导航 + 单一指标带 + 批次结果(筛选排序 / 口径说明 /
批次概览 / 分组逐场表) + 全局回测 + DuckDB 多维分析 + 数据库档案。
信息层级按「总览 → 逐场结果 → 汇总验证 → 维度分析 → 存储档案」递进,
汇总数值只出现一次, 字段口径全站说明一次, 桌面端宽表与移动端逐场卡片共用
同一份数据。CSS/JS 采用集中式设计令牌, 满足 WCAG AA 对比度与键盘/屏幕
阅读器可达性, 支持深浅主题切换。

用法:
    python scripts/build_site.py                 # 输出到 <repo>/site
    python scripts/build_site.py --out /tmp/site # 自定义输出目录
    python scripts/build_site.py --rebuild-db    # 先重建统一库再渲染
"""
import argparse
import os
import html
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
for _p in (str(ROOT), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
from storage import get_store  # noqa: E402  (统一访问门面)
from site_templates import SITE_CSS, SITE_JS  # noqa: E402


def write_assets(out_dir):
    """写入静态资源 (CSS/JS), 无外部依赖。"""
    assets = out_dir / 'assets'
    assets.mkdir(parents=True, exist_ok=True)

    css = SITE_CSS
    (assets / 'style.css').write_text(css, encoding='utf-8')

    js = SITE_JS
    (assets / 'app.js').write_text(js, encoding='utf-8')


def render_index(out_dir, payload):
    """渲染首页, 数据拆为异步 assets/data.json (file:// 下回退 data.js)。"""
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    (out_dir / 'assets' / 'data.json').write_text(raw, encoding='utf-8')
    # file:// 协议下 fetch 受 CORS 限制, 提供脚本形式兜底, 仅按需加载
    (out_dir / 'assets' / 'data.js').write_text(
        'window.__SITE_DATA__=' + raw.replace('<', '\\u003c') + ';', encoding='utf-8')
    total_matches = sum(b['stats']['count'] for b in payload['batches'])
    total_leagues = len({m['league'] for b in payload['batches'] for m in b['matches'] if m['league']})
    verified_batches = sum(1 for b in payload['batches'] if b['backtest']['verified'] > 0)
    verified_matches = sum(b['backtest']['verified'] for b in payload['batches'])
    vs = payload['backtest'].get('verify_summary') or {}
    avg_rate = vs.get('avg_rate')
    avg_brier = vs.get('avg_brier')
    analytics = payload.get('analytics') or {}
    ov = analytics.get('overview') or {}
    # 全站统一命中率口径: 优先 verify_summary.avg_rate, 否则回退 analytics.overview.had_rate
    had_rate = float(avg_rate if avg_rate is not None else (ov.get('had_rate') or 0))
    rate_text = f'{had_rate:.1f}%' if had_rate else '-'
    brier_text = f'{avg_brier:.3f}' if avg_brier is not None else '-'

    # 其它 4 种玩法: 与 avg_rate 完全同源同口径 (verify_stats 逐日命中率算术平均, 1 位小数 %)
    def _rate_text(v):
        return f'{float(v):.1f}%' if v is not None else '-'

    play_rates = (
        ('平均让球胜平负命中率', _rate_text(vs.get('avg_hhad_rate')), 'HHAD · 让球胜平负'),
        ('平均比分命中率', _rate_text(vs.get('avg_score_rate')), 'CRS · 比分 Top3'),
        ('平均总进球命中率', _rate_text(vs.get('avg_tg_rate')), 'TTG · 总进球 0~7+ Top1'),
        ('平均半全场命中率', _rate_text(vs.get('avg_hf_rate')), 'HAFU · 半全场 Top1'),
    )
    play_kpis = ''.join(
        f'<div class="kpi"><div class="k">{html.escape(k)}</div>'
        f'<div class="v">{html.escape(v)}</div>'
        f'<div class="hint-k">{html.escape(hint)}</div></div>'
        for k, v, hint in play_rates)
    tg_options = ''.join('<option value="%s球">%s球</option>' % (b, b)
                         for b in ('0', '1', '2', '3', '4', '5', '6', '7+'))

    doc = f'''<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="竞彩足球预测数据与回测验证静态门户 (纯数据库设计)">
<title>{html.escape(payload['siteName'])}</title>
<script>try{{var t=localStorage.getItem('portal-theme');if(t)document.documentElement.dataset.theme=t;else if(matchMedia('(prefers-color-scheme:dark)').matches)document.documentElement.dataset.theme='dark'}}catch(e){{}}</script>
<link rel="stylesheet" href="assets/style.css">
</head>
<body>
<svg class="icon-sprite" aria-hidden="true" xmlns="http://www.w3.org/2000/svg">
  <symbol id="i-ball" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7.5l3.6 2.6-1.4 4.2H9.8L8.4 10.1 12 7.5zM12 3v4.5M3.9 9.1l4.5 1M20.1 9.1l-4.5 1M7.5 19.2l2.3-4.9M16.5 19.2l-2.3-4.9"/></symbol>
  <symbol id="i-moon" viewBox="0 0 24 24"><path d="M20 14.5A8 8 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z"/></symbol>
  <symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2.5M12 19.5V22M4.9 4.9l1.8 1.8M17.3 17.3l1.8 1.8M2 12h2.5M19.5 12H22M4.9 19.1l1.8-1.8M17.3 6.7l1.8-1.8"/></symbol>
  <symbol id="i-arrow-up" viewBox="0 0 24 24"><path d="M12 19V5M5 12l7-7 7 7"/></symbol>
</svg>
<a class="skip" href="#main">跳到主要内容</a>
<header class="site-head"><div class="wrap head-in">
  <div class="head-main">
    <div class="head-eyebrow"><span class="dot"></span>数据每日自动更新</div>
    <h1><svg class="ico ico-ball" aria-hidden="true"><use href="#i-ball"></use></svg> {html.escape(payload['siteName'])}</h1>
    <div class="head-sub">逐场预测 · 回测验证 · 多维分析 · 数据档案</div>
  </div>
  <div class="head-meta">
    <span class="meta-chip">数据生成 <b>{html.escape(payload.get('generatedAt') or '-')}</b></span>
    <button class="icon-btn theme-btn" id="theme" type="button" aria-label="切换到深色主题" aria-pressed="false"><svg class="ico" aria-hidden="true"><use href="#i-moon"></use></svg><span>深色</span></button>
  </div>
</div></header>
<nav class="topnav" aria-label="页面导航"><div class="wrap nav-in">
  <div class="nav-links">
    <a href="#overview-sec">总览指标</a>
    <a href="#batches-sec">逐场结果</a>
    <a href="#backtest-sec">全局回测</a>
    <a href="#analytics-sec">多维分析</a>
    <a href="#db-sec">数据库档案</a>
  </div>
</div></nav>
<main class="wrap" id="main">
  <div class="load-state" id="load-state" role="status" aria-live="polite" aria-label="正在加载预测数据">
    <div class="load-card">
      <div class="load-spin" aria-hidden="true"></div>
      <div class="load-title">正在加载预测数据…</div>
      <div class="load-sub">读取 {len(payload['batches'])} 个批次的预测与回测结果</div>
      <div class="load-skel" aria-hidden="true"><span></span><span></span><span></span><span></span><span></span><span></span></div>
    </div>
  </div>
  <div class="sec" id="overview-sec"><span class="sec-no">00</span>数据总览 <small>全站唯一汇总口径 · 预测规模与验证质量</small><span class="sec-rule"></span></div>
  <div class="kpis kpis-lead">
    <div class="kpi kpi-hero"><div class="k">平均 HAD 命中率</div><div class="v">{rate_text}</div><div class="hint-k">平均 Brier <b>{brier_text}</b> · 全站唯一汇总口径</div></div>
    <div class="kpi"><div class="k">预测批次</div><div class="v">{len(payload['batches'])}</div><div class="hint-k">每批次含全量预测与回测</div></div>
    <div class="kpi"><div class="k">预测场次</div><div class="v">{total_matches}</div><div class="hint-k">覆盖 {total_leagues} 个联赛</div></div>
    <div class="kpi"><div class="k">覆盖联赛</div><div class="v">{total_leagues}</div><div class="hint-k">胜平负 / 让球 / 比分 / 总进球</div></div>
    <div class="kpi"><div class="k">已回测批次</div><div class="v">{verified_batches}</div><div class="hint-k">{verified_matches} 场逐场验证</div></div>
    <div class="kpi"><div class="k">逐场验证</div><div class="v">{verified_matches}</div><div class="hint-k">HAD / HHAD / 比分命中</div></div>
  </div>
  <div class="kpis kpis-play" aria-label="其它玩法平均命中率">
    {play_kpis}
  </div>

  <div class="sec" id="batches-sec"><span class="sec-no">01</span>逐场预测与回测 <small>按批次分组 · 筛选排序后逐场对照</small><span class="sec-rule"></span></div>
  <div class="toolbar" role="search" aria-label="批次与场次筛选排序">
    <input type="search" id="q" placeholder="搜索球队 / 联赛 / 场次编号 / 批次…" aria-label="搜索">
    <div class="tb-group"><span class="tb-label">筛选</span>
      <select id="league" aria-label="联赛筛选"><option value="">全部联赛</option></select>
      <select id="status" aria-label="回测状态"><option value="">全部状态</option><option value="done">仅已回测</option><option value="wait">仅待验证</option></select>
      <select id="tg" aria-label="总进球筛选" aria-describedby="tg-error"><option value="">全部总进球</option>{tg_options}</select>
    </div>
    <span class="tb-sep" aria-hidden="true"></span>
    <div class="tb-group"><span class="tb-label">排序</span>
      <select id="order" aria-label="排序"><option value="newest" selected>最新一期优先</option><option value="backtest">已回测优先</option><option value="rate">HAD 命中率优先</option></select>
      <button class="btn ghost" id="reset" type="button" disabled>清空筛选</button>
    </div>
    <span class="hint" id="shown" role="status" aria-live="polite"></span>
  </div>
  <div class="form-error" id="tg-error" role="alert" aria-live="assertive" hidden></div>
  <details class="caliber" id="caliber">
    <summary>字段与口径说明</summary>
    <div class="caliber-body" id="caliber-body"></div>
  </details>
  <div class="grid" id="batches"></div>
  <button class="btn more" id="more">加载更多</button>

  <div class="sec" id="backtest-sec"><span class="sec-no">02</span>全局回测与验证 <small>命中率趋势 · 验证明细 · V2 影子 · 定期复查</small><span class="sec-rule"></span></div>
  <div id="backtest"></div>

  <div class="sec" id="analytics-sec"><span class="sec-no">03</span>DuckDB 多维分析 <small>可选 OLAP 分析层 · 联赛/方向/难度/数据质量 × 命中率·RPS</small><span class="sec-rule"></span></div>
  <div id="analytics"></div>

  <div class="sec" id="db-sec"><span class="sec-no">04</span>统一数据库档案 <small>portal.db 表结构 · 存储分层</small><span class="sec-rule"></span></div>
  <div id="dbinfo"></div>
</main>
<button class="totop" id="totop" type="button" aria-label="回到顶部"><svg class="ico" aria-hidden="true"><use href="#i-arrow-up"></use></svg></button>
<footer class="wrap">生成时间：<span id="gen-time"></span> · 全自动流水线每日更新</footer>
<script src="assets/app.js" defer></script>
</body>
</html>
'''
    (out_dir / 'index.html').write_text(doc, encoding='utf-8')
    (out_dir / '404.html').write_text(
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta http-equiv="refresh" content="0;url=./"><title>404</title></head>'
        '<body><p>页面不存在，<a href="./">返回首页</a></p></body></html>',
        encoding='utf-8')
    (out_dir / '.nojekyll').write_text('', encoding='utf-8')


def build(out_dir, rebuild_db=False):
    portal = get_store().portal
    if rebuild_db:
        portal.build()
    payload = portal.read_payload()  # 只读统一主库, 不再扫描 HTML/PDF 报告
    payload['siteName'] = '竞彩预测数据中心'
    payload['generatedAt'] = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    raw_status = os.environ.get('SPORTTERY_PIPELINE_STATUS')
    if raw_status:
        try:
            payload['_pipeline_status'] = json.loads(raw_status)
        except (ValueError, TypeError):
            pass

    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / 'assets').mkdir(parents=True, exist_ok=True)
    write_assets(out_dir)
    render_index(out_dir, payload)
    return payload


def main(argv=None):
    parser = argparse.ArgumentParser(description='生成静态门户站点 (读统一库)')
    parser.add_argument('--out', default=str(ROOT / 'site'), help='输出目录')
    parser.add_argument('--rebuild-db', action='store_true', help='先重建统一库再渲染')
    args = parser.parse_args(argv)
    out_dir = Path(args.out).resolve()
    payload = build(out_dir, rebuild_db=args.rebuild_db)
    print(f'[build_site] 输出目录: {out_dir}')
    print(f'[build_site] 数据源: {payload["db"]["name"]} (schema v{payload["db"]["schema_version"]})')
    print(f'[build_site] 预测批次: {len(payload["batches"])}')
    print(f'[build_site] 已回测批次: '
          f'{sum(1 for b in payload["batches"] if b["backtest"]["verified"] > 0)}')
    print(f'[build_site] 库表: {payload["db"]["tables"]}')
    print('[build_site] 完成 (无 HTML/PDF 报告产物)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
