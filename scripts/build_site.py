#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建静态门户站点 site/ — 供 GitHub Pages 自动部署 (统一存储基础)。

纯标准库实现, 无第三方依赖。所有数据来自统一访问门面 storage.store 背后的
正式主库 predictions/portal.db (由 PortalStore 从结构化源建库), 本脚本只读库
渲染, 不再扫描/复制任何 HTML、PDF 报告文件。站点只产出 index.html / 404.html
/ assets / .nojekyll, 不引用任何外部脚本/字体, 可离线预览。

布局: 沉浸式数据看板 — Hero 总览 + 吸顶导航 + 指标带 + 批次卡片(单列全宽,
自包含全量预测结果与逐场回测验证) + 全局回测趋势(SVG 复合图) + DuckDB 多维
分析(条形图 + 明细表联动) + 统一数据库档案。CSS/JS 采用集中式设计令牌,
满足 WCAG AA 对比度与键盘/屏幕阅读器可达性, 支持深浅主题切换。

用法:
    python scripts/build_site.py                 # 输出到 <repo>/site
    python scripts/build_site.py --out /tmp/site # 自定义输出目录
    python scripts/build_site.py --rebuild-db    # 先重建统一库再渲染
"""
import argparse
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


def write_assets(out_dir):
    """写入静态资源 (CSS/JS), 无外部依赖。"""
    assets = out_dir / 'assets'
    assets.mkdir(parents=True, exist_ok=True)

    css = r'''*{box-sizing:border-box;margin:0;padding:0}
:root{
  color-scheme:light;
  --bg:#f1f5fb;--surface:#fff;--surface-2:#f8faff;--surface-3:#edf2fc;
  --ink:#13203a;--ink-2:#3c4d70;--sub:#5d6e92;--muted:#5a6a91;--line:#dfe7f4;--line-2:#eaf0f9;
  --brand:#3152d6;--brand-ink:#2542b8;--brand-2:#0aa2e0;--brand-soft:rgba(49,82,214,.10);
  --up:#c81e4a;--down:#0b7a45;--warn:#a64806;--info:#3152d6;
  --up-soft:rgba(200,30,74,.11);--down-soft:rgba(11,122,69,.11);
  --warn-soft:rgba(180,83,9,.11);--info-soft:rgba(49,82,214,.10);
  --intent-strong:#1d4ed8;--intent-strong-ink:#fff;
  --intent-confirm:#0b647a;--intent-confirm-soft:rgba(14,116,144,.12);
  --intent-neutral:#4b5d85;--intent-caution:#a64806;--intent-caution-soft:rgba(180,83,9,.12);
  --intent-fade:#7f1d1d;--intent-fade-ink:#fff;
  --hero-1:#12245e;--hero-2:#2543b4;--hero-3:#0c6fb8;
  --space-1:4px;--space-2:8px;--space-3:12px;--space-4:16px;--space-5:20px;
  --space-6:24px;--space-8:32px;--space-10:40px;--space-12:48px;--space-16:64px;
  --fs-2xs:11px;--fs-xs:12px;--fs-sm:13px;--fs-base:14px;--fs-md:16px;
  --fs-lg:19px;--fs-xl:24px;--fs-2xl:30px;--fs-3xl:36px;
  --radius-sm:6px;--radius-md:10px;--radius-lg:16px;--radius-xl:22px;--radius-pill:999px;
  --shadow-xs:0 1px 2px rgba(18,36,94,.05);
  --shadow-sm:0 2px 8px rgba(18,36,94,.06);
  --shadow-md:0 4px 14px rgba(18,36,94,.05),0 18px 44px rgba(18,36,94,.06);
  --shadow-lg:0 10px 30px rgba(18,36,94,.14);
  --t-fast:150ms ease;--t-normal:280ms cubic-bezier(.2,.8,.2,1);
}
:root[data-theme="dark"]{
  color-scheme:dark;
  --bg:#0b1120;--surface:#141d33;--surface-2:#1a2540;--surface-3:#223052;
  --ink:#eaf0ff;--ink-2:#c4d0ec;--sub:#9cadcf;--muted:#8fa1c6;
  --line:#2a3859;--line-2:#223050;
  --brand:#89a6ff;--brand-ink:#a7bdff;--brand-2:#4cc4f5;--brand-soft:rgba(137,166,255,.14);
  --up:#fb7185;--down:#34d399;--warn:#fbbf24;--info:#89a6ff;
  --up-soft:rgba(251,113,133,.14);--down-soft:rgba(52,211,153,.14);
  --warn-soft:rgba(251,191,36,.14);--info-soft:rgba(137,166,255,.14);
  --intent-strong:#93c5fd;--intent-strong-ink:#0b1120;
  --intent-confirm:#67e8f9;--intent-confirm-soft:rgba(103,232,249,.16);
  --intent-neutral:#9cadcf;--intent-caution:#fbbf24;--intent-caution-soft:rgba(251,191,36,.16);
  --intent-fade:#fca5a5;--intent-fade-ink:#0b1120;
  --hero-1:#0a1433;--hero-2:#172c78;--hero-3:#0b4f86;
  --shadow-xs:0 1px 2px rgba(0,0,0,.25);
  --shadow-sm:0 2px 8px rgba(0,0,0,.28);
  --shadow-md:0 4px 14px rgba(0,0,0,.28),0 18px 44px rgba(0,0,0,.24);
  --shadow-lg:0 10px 30px rgba(0,0,0,.4);
}
html{scroll-behavior:smooth;scroll-padding-top:76px;-webkit-text-size-adjust:100%}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;background:var(--bg);color:var(--ink);line-height:1.6;-webkit-font-smoothing:antialiased;overflow-x:hidden}
.wrap{max-width:1280px;margin:0 auto;padding:0 var(--space-6)}
.tbl-wrap,.chart-scroll{-webkit-overflow-scrolling:touch;overscroll-behavior-x:contain}
button,.icon-btn,button.btn,.totop{touch-action:manipulation;-webkit-tap-highlight-color:transparent}
.m-head{display:none}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.skip{position:absolute;left:-9999px;top:var(--space-2);background:var(--surface);color:var(--brand);padding:var(--space-2) var(--space-3);border-radius:var(--radius-md);z-index:100;box-shadow:var(--shadow-lg)}
.skip:focus{left:var(--space-4)}
:focus-visible{outline:2px solid var(--brand);outline-offset:2px}

/* ---------- Hero ---------- */
header.hero{background:linear-gradient(125deg,var(--hero-1),var(--hero-2) 52%,var(--hero-3));color:#fff;padding:var(--space-10) 0 var(--space-12);position:relative;overflow:hidden;isolation:isolate}
header.hero:before{content:"";position:absolute;inset:0;background-image:linear-gradient(rgba(255,255,255,.045) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.045) 1px,transparent 1px);background-size:44px 44px;mask-image:linear-gradient(180deg,#000,transparent 88%);z-index:-1}
header.hero:after{content:"";position:absolute;right:-110px;top:-140px;width:520px;height:520px;border-radius:50%;background:radial-gradient(circle,rgba(96,195,255,.24),transparent 68%);z-index:-1}
.hero-in{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(280px,.85fr);gap:var(--space-8);align-items:center}
.hero-eyebrow{display:inline-flex;align-items:center;gap:var(--space-2);font-size:var(--fs-xs);font-weight:700;letter-spacing:1.4px;text-transform:uppercase;color:#b9d4ff;margin-bottom:var(--space-3)}
.hero-eyebrow .dot{width:8px;height:8px;border-radius:50%;background:#4ade80;box-shadow:0 0 0 4px rgba(74,222,128,.2)}
h1{font-size:var(--fs-3xl);font-weight:800;letter-spacing:.4px;line-height:1.25}
.badge{display:inline-block;background:rgba(10,25,80,.34);border:1px solid rgba(255,255,255,.38);border-radius:var(--radius-pill);padding:3px var(--space-3);font-size:var(--fs-2xs);font-weight:700;letter-spacing:.6px;vertical-align:middle;margin-left:var(--space-2)}
.sub{font-size:var(--fs-sm);color:#d2e2ff;margin-top:var(--space-3);max-width:760px}
.hero-chips{display:flex;gap:var(--space-2);flex-wrap:wrap;margin-top:var(--space-5)}
.hero-chip{display:inline-flex;align-items:center;gap:6px;background:rgba(255,255,255,.11);border:1px solid rgba(255,255,255,.18);border-radius:var(--radius-pill);padding:4px var(--space-3);font-size:var(--fs-xs);color:#eaf2ff}
.hero-chip b{color:#fff}
.hero-card{background:rgba(255,255,255,.10);border:1px solid rgba(255,255,255,.20);border-radius:var(--radius-xl);padding:var(--space-5);backdrop-filter:blur(12px);box-shadow:0 16px 40px rgba(6,16,52,.22)}
.hero-card .hc-t{font-size:var(--fs-xs);font-weight:700;letter-spacing:1px;color:#b9d4ff;text-transform:uppercase;margin-bottom:var(--space-3)}
.hero-score{display:flex;align-items:center;gap:var(--space-4)}
.ring{width:92px;height:92px;flex:none}
.ring .track{fill:none;stroke:rgba(255,255,255,.18);stroke-width:9}
.ring .fill{fill:none;stroke:#5eead4;stroke-width:9;stroke-linecap:round;transform:rotate(-90deg);transform-origin:50% 50%}
.ring .pct{fill:#fff;font-size:22px;font-weight:800;text-anchor:middle;dominant-baseline:central}
.ring .lbl{fill:#c7dbff;font-size:9px;text-anchor:middle}
.hero-score .hs-v{font-size:var(--fs-xl);font-weight:800;line-height:1.2}
.hero-score .hs-k{font-size:var(--fs-xs);color:#c7dbff}
.hero-mini{display:grid;grid-template-columns:repeat(3,1fr);gap:var(--space-2);margin-top:var(--space-4);padding-top:var(--space-3);border-top:1px solid rgba(255,255,255,.16)}
.hero-mini div{text-align:center}
.hero-mini b{display:block;font-size:var(--fs-md);font-variant-numeric:tabular-nums}
.hero-mini span{font-size:var(--fs-2xs);color:#c7dbff}

/* ---------- Sticky nav ---------- */
.topnav{position:sticky;top:0;z-index:30;background:color-mix(in srgb,var(--surface) 88%,transparent);backdrop-filter:blur(14px);border-bottom:1px solid var(--line);box-shadow:var(--shadow-xs)}
.nav-in{display:flex;align-items:center;gap:var(--space-4);min-height:56px}
.nav-brand{font-size:var(--fs-sm);font-weight:800;color:var(--ink);text-decoration:none;white-space:nowrap;display:flex;align-items:center;gap:6px}
.nav-links{display:flex;gap:var(--space-1);margin-left:auto;flex-wrap:wrap}
.nav-links a{padding:6px var(--space-3);border-radius:var(--radius-pill);font-size:var(--fs-sm);font-weight:600;color:var(--sub);text-decoration:none;transition:background var(--t-fast),color var(--t-fast)}
.nav-links a:hover,.nav-links a.active{background:var(--brand-soft);color:var(--brand)}
.icon-btn{background:var(--surface-2);color:var(--sub);border:1px solid var(--line);border-radius:var(--radius-md);padding:6px var(--space-3);font-size:var(--fs-xs);font-weight:700;cursor:pointer;min-height:34px;font-family:inherit;transition:border-color var(--t-fast),color var(--t-fast)}
.icon-btn:hover{border-color:var(--brand);color:var(--brand)}

main{padding:var(--space-8) 0 var(--space-16)}

/* ---------- KPI ---------- */
.kpis{display:grid;grid-template-columns:repeat(6,1fr);gap:var(--space-3);margin-bottom:var(--space-4)}
.kpi{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-lg);padding:var(--space-4) var(--space-4) var(--space-3);box-shadow:var(--shadow-sm);position:relative;overflow:hidden;transition:transform var(--t-normal),box-shadow var(--t-normal)}
.kpi:hover{transform:translateY(-2px);box-shadow:var(--shadow-md)}
.kpi:before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--brand);opacity:.65}
.kpi.kpi-pos:before{background:var(--up)}.kpi.kpi-neg:before{background:var(--down)}
.kpi .k{font-size:var(--fs-xs);color:var(--sub);font-weight:600}
.kpi .v{font-size:var(--fs-2xl);font-weight:800;color:var(--ink);line-height:1.2;margin-top:var(--space-1);font-variant-numeric:tabular-nums;letter-spacing:-.5px}
.kpi .v.red{color:var(--up)}.kpi .v.green{color:var(--down)}
.kpi .hint-k{font-size:var(--fs-2xs);color:var(--muted);margin-top:2px}
.roi-pos{color:var(--up)}.roi-neg{color:var(--down)}

/* ---------- Section ---------- */
.sec{font-size:var(--fs-xl);font-weight:800;margin:var(--space-12) 0 var(--space-4);display:flex;align-items:baseline;gap:var(--space-3);flex-wrap:wrap;letter-spacing:-.2px}
.sec:first-child{margin-top:var(--space-6)}
.sec .sec-no{font-size:var(--fs-xs);font-weight:800;color:var(--brand);background:var(--brand-soft);border-radius:var(--radius-sm);padding:2px var(--space-2);align-self:center}
.sec small{font-size:var(--fs-sm);font-weight:500;color:var(--sub)}
.sec-rule{flex:1;height:1px;background:var(--line);min-width:20px}

/* ---------- Toolbar ---------- */
.toolbar{display:flex;gap:var(--space-2);flex-wrap:wrap;align-items:center;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-lg);padding:var(--space-3);box-shadow:var(--shadow-sm);margin-bottom:var(--space-4)}
input,select,button.btn{background:var(--surface-2);color:var(--ink);border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-2) var(--space-3);font-size:var(--fs-sm);font-family:inherit;min-height:42px;transition:border-color var(--t-fast),box-shadow var(--t-fast)}
input:focus,select:focus{border-color:var(--brand);box-shadow:0 0 0 3px var(--brand-soft)}
input[type=search]{flex:1;min-width:220px}
button.btn{cursor:pointer}
button.btn:hover{border-color:var(--brand);color:var(--brand)}
.hint{font-size:var(--fs-xs);color:var(--sub);margin-left:auto;font-variant-numeric:tabular-nums}

/* ---------- Batch card ---------- */
.grid{display:grid;grid-template-columns:1fr;gap:var(--space-4)}
.bcard{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-xl);box-shadow:var(--shadow-md);overflow:hidden;display:flex;flex-direction:column}
.bcard-head{padding:var(--space-4) var(--space-5);border-bottom:1px solid var(--line-2);background:linear-gradient(180deg,var(--surface-2),var(--surface));display:flex;align-items:center;gap:var(--space-4);flex-wrap:wrap}
.bcard-title{display:flex;align-items:center;gap:var(--space-3);flex-wrap:wrap;min-width:0}
.bcard-date{font-size:var(--fs-md);font-weight:800;letter-spacing:.2px}
.bcard-id{font-size:var(--fs-sm);color:var(--sub);font-weight:600}
.pill{font-size:var(--fs-2xs);background:var(--surface-3);color:var(--brand);border-radius:var(--radius-pill);padding:2px var(--space-2);font-weight:700;white-space:nowrap}
.pill.g{background:var(--down-soft);color:var(--down)}
.pill.o{background:var(--warn-soft);color:var(--warn)}
.pill.newest{border:1px solid var(--brand);color:var(--brand)}
.status{margin-left:auto;font-size:var(--fs-xs);font-weight:800;border-radius:var(--radius-pill);padding:3px var(--space-3);white-space:nowrap}
.status.done{background:var(--info-soft);color:var(--info)}
.status.wait{background:var(--surface-3);color:var(--sub)}
.bcard-meta{font-size:var(--fs-xs);color:var(--muted);margin-left:auto;display:flex;gap:var(--space-3);flex-wrap:wrap}
.bt-strip{display:grid;grid-template-columns:repeat(6,1fr);gap:1px;background:var(--line);border-bottom:1px solid var(--line)}
.bt-strip .cell{background:var(--surface);padding:var(--space-3) var(--space-3);text-align:center}
.bt-strip .cell .v{font-size:var(--fs-md);font-weight:800;line-height:1.25;font-variant-numeric:tabular-nums}
.bt-strip .cell .v.red{color:var(--up)}.bt-strip .cell .v.green{color:var(--down)}.bt-strip .cell .v.blue{color:var(--brand)}
.bt-strip .cell .k{font-size:var(--fs-2xs);color:var(--sub);margin-top:2px}
.mini-bar{height:3px;background:var(--surface-3);border-radius:var(--radius-pill);margin-top:6px;overflow:hidden}
.mini-bar i{display:block;height:100%;border-radius:var(--radius-pill);background:var(--brand)}
.mini-bar i.up,.mini-bar i.red{background:var(--up)}.mini-bar i.down,.mini-bar i.green{background:var(--down)}
.mini-bar i.blue{background:var(--brand)}
.bt-empty{padding:var(--space-3) var(--space-5);font-size:var(--fs-xs);color:var(--sub);border-bottom:1px solid var(--line);background:var(--surface-2)}
.tbl-wrap{overflow-x:auto;flex:1}
table{width:100%;border-collapse:collapse;font-size:var(--fs-xs);min-width:0;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:var(--space-2) var(--space-3);border-bottom:1px solid var(--line-2);white-space:nowrap}
th{color:var(--sub);font-weight:700;font-size:var(--fs-2xs);background:var(--surface-2);letter-spacing:.3px;position:sticky;top:0;z-index:1}
thead tr:first-child th{position:static}
.th-group th{text-align:center;letter-spacing:1px;text-transform:none}
.th-group .grp-pred{background:var(--surface-3);color:var(--brand)}
.th-group .grp-verify{background:var(--info-soft);color:var(--info)}
.bt-col{background:var(--surface-2);border-left:1px solid var(--line)}
table>tbody:last-child>tr:last-child td{border-bottom:none}
tbody tr:hover{background:var(--brand-soft)}
tbody tr.verified-row{background:var(--up-soft)}
tbody tr.verified-row td:first-child{box-shadow:inset 3px 0 0 var(--up)}
.dir{font-weight:800}
.dir.win{color:var(--up)}.dir.lose{color:var(--down)}.dir.draw{color:var(--warn)}
.stars{color:var(--warn);font-size:var(--fs-xs)}
.mini{font-size:var(--fs-2xs);color:var(--muted)}
.hit{color:var(--up);font-weight:800}.miss{color:var(--down);font-weight:800}.na{color:var(--muted)}
.mark{display:inline-block;min-width:20px;text-align:center;border-radius:var(--radius-sm);padding:0 4px;font-weight:800}
.mark.hit{background:var(--up-soft)}.mark.miss{background:var(--down-soft)}
.score-real{font-weight:800;color:var(--ink)}
.bcard-foot{padding:var(--space-3) var(--space-5);font-size:var(--fs-2xs);color:var(--muted);border-top:1px solid var(--line-2);display:flex;gap:var(--space-4);flex-wrap:wrap;background:var(--surface-2)}
.bcard-foot b{color:var(--ink-2)}
/* 初赔信号 + 庄家意图 副行 */
tr.sig-row td{padding:0 var(--space-3) var(--space-3);border-bottom:1px solid var(--line-2);background:var(--surface-2)}
.sig-wrap{display:flex;flex-wrap:wrap;gap:var(--space-2) var(--space-5);align-items:flex-start;padding:var(--space-2) var(--space-3);border:1px dashed var(--line);border-radius:var(--radius-md);background:var(--surface);font-size:var(--fs-2xs);color:var(--ink-2)}
.sig-block{display:flex;flex-wrap:wrap;align-items:center;gap:var(--space-2);min-width:0}
.sig-title{font-weight:800;color:var(--brand);background:var(--brand-soft);border-radius:var(--radius-pill);padding:1px var(--space-2);white-space:nowrap}
.sig-item{display:inline-flex;align-items:center;gap:3px;white-space:nowrap}
.sig-k{color:var(--muted)}
.sig-item b{font-variant-numeric:tabular-nums;color:var(--ink)}
.arrow{color:var(--sub)}
.it-badge{font-weight:800;border-radius:var(--radius-pill);padding:1px var(--space-2);white-space:nowrap}
/* 庄家意图五档独立风险色阶 (蓝→青→灰→琥珀→红棕), 与涨跌红绿解耦, 并配几何符号双编码 */
.it-badge.it-strong{background:var(--intent-strong);color:var(--intent-strong-ink)}
.it-badge.it-confirm{background:var(--intent-confirm-soft);color:var(--intent-confirm)}
.it-badge.it-neutral{background:var(--surface-3);color:var(--intent-neutral)}
.it-badge.it-caution{background:var(--intent-caution-soft);color:var(--intent-caution)}
.it-badge.it-fade{background:var(--intent-fade);color:var(--intent-fade-ink)}
.it-badge .it-icon{margin-right:4px;font-size:10px}
.sig-move{font-weight:800;font-variant-numeric:tabular-nums;white-space:nowrap}
.sig-move.neg{color:var(--up)}.sig-move.pos{color:var(--down)}
.sig-note{color:var(--sub);line-height:1.5}

/* ---------- Panels & charts ---------- */
.bt-grid,.an-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:var(--space-3);margin-bottom:var(--space-4)}
.bt-kpi{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-lg);padding:var(--space-4) var(--space-5);box-shadow:var(--shadow-sm)}
.bt-kpi .v{font-size:var(--fs-2xl);font-weight:800;color:var(--brand);font-variant-numeric:tabular-nums;line-height:1.2}
.bt-kpi .v.pos{color:var(--up)}.bt-kpi .v.neg{color:var(--down)}
.bt-kpi .k{font-size:var(--fs-xs);color:var(--sub);margin-top:2px}
.bt-panel{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-xl);padding:var(--space-5);box-shadow:var(--shadow-sm);margin-bottom:var(--space-4)}
.panel-h{display:flex;align-items:center;gap:var(--space-3);flex-wrap:wrap;margin-bottom:var(--space-4)}
.panel-h h3{font-size:var(--fs-md);font-weight:800}
.panel-h .legend{display:flex;gap:var(--space-3);margin-left:auto;font-size:var(--fs-2xs);color:var(--sub);flex-wrap:wrap}
.legend span{display:inline-flex;align-items:center;gap:5px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px}
.legend i.line{height:3px;width:16px;border-radius:2px}
.chart-svg{width:100%;height:auto;display:block;min-width:620px}
.chart-scroll{overflow-x:auto}
.chart-svg .grid-l{stroke:var(--line);stroke-width:1}
.chart-svg .base-l{stroke:var(--warn);stroke-width:1;stroke-dasharray:5 4;opacity:.8}
.chart-svg .axis-t{fill:var(--muted);font-size:11px;font-family:inherit}
.chart-svg .bar-r{fill:var(--brand);opacity:.20}
.chart-svg .bar-r:hover{opacity:.45}
.chart-svg .line-rate{fill:none;stroke:var(--brand);stroke-width:2.5;stroke-linejoin:round;stroke-linecap:round}
.chart-svg .line-roi{fill:none;stroke:var(--up);stroke-width:2;stroke-dasharray:5 3;stroke-linejoin:round;stroke-linecap:round}
.chart-svg .dot-rate{fill:var(--surface);stroke:var(--brand);stroke-width:2.5}
.chart-svg .dot-roi{fill:var(--up);stroke:var(--surface);stroke-width:1.5}
.bt-table{width:100%;min-width:600px}
.v2-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:var(--space-3)}
.v2-card{border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-4);background:var(--surface-2)}
.v2-card h4{font-size:var(--fs-sm);margin-bottom:var(--space-2);display:flex;align-items:center;gap:var(--space-2)}
.v2-row{display:flex;justify-content:space-between;font-size:var(--fs-xs);padding:var(--space-1) 0;border-bottom:1px dashed var(--line)}
.v2-row:last-child{border-bottom:none}
.chip-ok,.chip-no{display:inline-block;font-size:var(--fs-2xs);border-radius:var(--radius-pill);padding:2px var(--space-2);font-weight:700}
.chip-ok{background:var(--down-soft);color:var(--down)}
.chip-no{background:var(--warn-soft);color:var(--warn)}

/* ---------- Analytics ---------- */
.an-bar{display:flex;align-items:center;gap:var(--space-3);flex-wrap:wrap;margin-bottom:var(--space-4)}
.an-bar select{min-height:38px;padding:var(--space-2) var(--space-3);font-size:var(--fs-sm);font-weight:600}
.an-bar .tip{font-size:var(--fs-xs);color:var(--sub);margin-left:auto}
.bars{display:grid;gap:var(--space-2)}
.bar-row{display:grid;grid-template-columns:minmax(90px,170px) 1fr 116px;gap:var(--space-3);align-items:center;font-size:var(--fs-xs)}
.bar-row .bl{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ink-2);font-weight:600}
.bar-track{position:relative;height:16px;border-radius:var(--radius-sm);background:var(--surface-3);overflow:hidden}
.bar-track .ref{position:absolute;top:0;bottom:0;width:1px;background:var(--warn);opacity:.85;z-index:2}
.bar-fill{height:100%;border-radius:var(--radius-sm);background:linear-gradient(90deg,var(--brand-2),var(--brand));transition:width var(--t-normal)}
.bar-fill.low{background:linear-gradient(90deg,#f0abfc,var(--up))}
.bar-row .bv{text-align:right;font-variant-numeric:tabular-nums;color:var(--sub)}
.bar-row .bv b{color:var(--ink)}
.an-split{display:grid;grid-template-columns:minmax(300px,.85fr) minmax(0,1.15fr);gap:var(--space-4);align-items:start}
.an-split .bt-panel{margin-bottom:0}
.db-note{font-size:var(--fs-xs);color:var(--sub);margin-top:var(--space-3);line-height:1.8}

/* ---------- DB archive ---------- */
.db-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:var(--space-3);margin-bottom:var(--space-4)}
.db-card{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-lg);padding:var(--space-4);box-shadow:var(--shadow-sm);position:relative;overflow:hidden}
.db-card .t{font-size:var(--fs-sm);font-weight:700;display:flex;align-items:center;gap:var(--space-2)}
.db-card .t code{font-size:var(--fs-xs);background:var(--brand-soft);color:var(--brand);border-radius:var(--radius-sm);padding:1px var(--space-2);font-family:ui-monospace,Menlo,Consolas,monospace}
.db-card .n{font-size:var(--fs-2xl);font-weight:800;color:var(--ink);margin-top:var(--space-1);font-variant-numeric:tabular-nums;line-height:1.2}
.db-card .d{font-size:var(--fs-2xs);color:var(--sub);margin-top:2px}
.db-layers{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:var(--space-3);margin-top:var(--space-4)}
.db-layer{border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-3) var(--space-4);background:var(--surface-2)}
.db-layer b{display:block;font-size:var(--fs-lg);color:var(--brand);font-variant-numeric:tabular-nums}
.db-layer span{font-size:var(--fs-xs);color:var(--sub)}

.empty{text-align:center;color:var(--sub);padding:var(--space-12);font-size:var(--fs-sm);background:var(--surface);border:1px dashed var(--line);border-radius:var(--radius-lg)}
.more{display:block;margin:var(--space-6) auto 0;padding:var(--space-3) var(--space-8);font-weight:700}
.totop{position:fixed;right:var(--space-6);bottom:var(--space-6);width:44px;height:44px;border-radius:50%;border:1px solid var(--line);background:var(--surface);color:var(--brand);font-size:18px;font-weight:800;cursor:pointer;box-shadow:var(--shadow-lg);display:none;z-index:40}
.totop.show{display:block}
footer{text-align:center;color:var(--sub);font-size:var(--fs-xs);padding:var(--space-8) 0 var(--space-10);border-top:1px solid var(--line);background:var(--surface-2)}

/* ---------- Responsive ---------- */
@media(max-width:1100px){.kpis{grid-template-columns:repeat(3,1fr)}.hero-in{grid-template-columns:1fr}.an-split{grid-template-columns:minmax(0,1fr)}.an-split>*{min-width:0}.db-grid{grid-template-columns:repeat(2,1fr)}}
@media(max-width:760px){
  html{scroll-padding-top:112px}
  .wrap{padding:0 var(--space-4)}
  header.hero{padding:var(--space-6) 0 var(--space-8)}
  header.hero:after{width:320px;height:320px;right:-90px;top:-90px}
  .hero-in{gap:var(--space-4)}
  h1{font-size:var(--fs-2xl)}
  .badge{display:inline-block;margin:6px 0 0;width:fit-content}
  .sub{font-size:var(--fs-xs)}
  .hero-chips{margin-top:var(--space-4)}
  .hero-card{padding:var(--space-4)}
  .ring{width:76px;height:76px}
  .hero-score{gap:var(--space-3)}
  .hero-score .hs-v{font-size:var(--fs-xl)}
  .hero-mini b{font-size:var(--fs-base)}
  .nav-in{flex-wrap:wrap;gap:0;padding-top:6px;padding-bottom:6px;min-height:0}
  .nav-brand{display:flex;order:1;font-size:var(--fs-xs)}
  .icon-btn{order:2;margin-left:auto;min-height:32px;padding:4px var(--space-3)}
  .nav-links{order:3;width:100%;margin-left:0;flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;gap:2px;padding-top:4px}
  .nav-links::-webkit-scrollbar{display:none}
  .nav-links a{flex:none;white-space:nowrap;padding:5px var(--space-3);font-size:var(--fs-xs)}
  main{padding:var(--space-6) 0 var(--space-10)}
  .kpis{grid-template-columns:repeat(2,1fr);gap:var(--space-2)}
  .kpi{padding:var(--space-3)}
  .kpi .v{font-size:var(--fs-xl)}
  .kpi .hint-k{line-height:1.35}
  .sec{margin:var(--space-8) 0 var(--space-3);font-size:var(--fs-lg);gap:var(--space-2)}
  .sec small{flex-basis:100%;font-size:var(--fs-xs)}
  .sec-rule{display:none}
  .toolbar{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:var(--space-2);padding:var(--space-2)}
  input[type=search]{flex:none;grid-column:1/-1;min-width:0}
  .toolbar select{min-width:0;width:100%;padding:var(--space-2)}
  #order{grid-column:1/-1}
  input,select,button.btn{font-size:16px;min-height:44px}
  .hint{grid-column:1/-1;margin-left:0;width:100%;text-align:right}
  .bcard-head{padding:var(--space-3) var(--space-4);gap:var(--space-2)}
  .bcard-date{font-size:var(--fs-base)}
  .bcard-id{font-size:var(--fs-xs)}
  .status{margin-left:0}
  .bcard-meta{margin-left:0;width:100%;gap:var(--space-2);font-size:var(--fs-2xs)}
  .bcard-foot{padding:var(--space-3) var(--space-4);gap:var(--space-2);flex-direction:column}
  .bt-empty{padding:var(--space-3) var(--space-4)}
  .bt-strip{grid-template-columns:repeat(3,1fr)}
  .bt-strip .cell{padding:var(--space-2) 4px}
  .bt-strip .cell .v{font-size:var(--fs-sm)}
  .bt-strip .cell .k{font-size:10px}
  .bt-grid,.an-grid{grid-template-columns:repeat(2,1fr);gap:var(--space-2)}
  .bt-kpi{padding:var(--space-3) var(--space-4)}
  .bt-kpi .v{font-size:var(--fs-xl)}
  .bt-panel{padding:var(--space-4) var(--space-3)}
  .panel-h{gap:var(--space-2);margin-bottom:var(--space-3)}
  .panel-h .legend{margin-left:0;width:100%}
  .chart-svg{min-width:540px}
  .bt-table{min-width:520px}
  .bar-row{grid-template-columns:minmax(0,1fr) auto;gap:4px var(--space-2)}
  .bars{min-width:0}
  .bar-row .bl{grid-column:1;grid-row:1}
  .bar-row .bv{grid-column:2;grid-row:1}
  .bar-track{grid-column:1/-1;grid-row:2}
  .an-bar .tip{margin-left:0;width:100%}
  .an-bar select{min-height:40px}
  .db-grid{grid-template-columns:repeat(2,1fr);gap:var(--space-2)}
  .db-card{padding:var(--space-3)}
  .db-card .n{font-size:var(--fs-xl)}
  .db-layers{grid-template-columns:repeat(auto-fit,minmax(140px,1fr))}
  .v2-grid{grid-template-columns:1fr}
  .more{width:100%;padding:var(--space-3);font-size:var(--fs-sm)}
  .totop{right:var(--space-3);bottom:calc(var(--space-3) + env(safe-area-inset-bottom,0px));width:40px;height:40px}
  footer{padding:var(--space-6) 0 calc(var(--space-8) + env(safe-area-inset-bottom,0px));line-height:1.7}
}
/* 手机端: 逐场明细改为卡片式布局, 消除 15 列横向滚动 */
@media(max-width:680px){
  .bcard .tbl-wrap{overflow-x:visible;padding:var(--space-3);display:grid;gap:var(--space-3);background:var(--surface-2)}
  .bcard table,.bcard table tbody,.bcard table tr,.bcard table td{display:block;width:auto}
  .bcard table thead{display:none}
  .bcard table .match-body{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-md);box-shadow:var(--shadow-xs);overflow:hidden}
  .bcard table .m-head{display:block;padding:var(--space-3);border-bottom:1px solid var(--line-2);background:linear-gradient(180deg,var(--surface-2),var(--surface))}
  .m-head-top{display:flex;align-items:center;gap:var(--space-2);flex-wrap:wrap;font-size:var(--fs-2xs);color:var(--sub)}
  .m-no{background:var(--brand);color:#fff;border-radius:var(--radius-sm);padding:1px 6px;font-weight:800;letter-spacing:.3px}
  .m-lg{font-weight:700}
  .m-vtag{margin-left:auto;background:var(--info-soft);color:var(--info);border-radius:var(--radius-pill);padding:1px var(--space-2);font-weight:700}
  .m-vs{font-size:var(--fs-base);line-height:1.4;margin-top:var(--space-2);overflow-wrap:anywhere}
  .m-head-tags{display:flex;align-items:center;gap:var(--space-2);flex-wrap:wrap;margin-top:var(--space-2);font-size:var(--fs-xs)}
  .m-head-tags .pill{font-size:var(--fs-2xs)}
  .bcard table .m-row{font-size:0;padding:var(--space-2) var(--space-1)}
  .bcard table .m-row td{display:inline-flex;vertical-align:top;width:50%;align-items:baseline;justify-content:space-between;gap:var(--space-2);padding:5px var(--space-2);border-bottom:1px dashed var(--line-2);white-space:normal;text-align:right;font-size:var(--fs-xs);overflow-wrap:anywhere}
  .bcard table .m-row td:nth-child(-n+4){display:none}
  .bcard table .m-row td:nth-child(9),.bcard table .m-row td:nth-child(10),.bcard table .m-row td:nth-child(11){width:100%;padding-left:var(--space-3);padding-right:var(--space-3)}
  .bcard table .m-row td:nth-last-child(-n+4){border-bottom:none}
  .bcard table .m-row td::before{content:attr(data-label);margin-right:auto;flex:none;font-size:var(--fs-2xs);color:var(--muted);font-weight:600;white-space:nowrap;text-align:left}
  .bcard table tbody tr:hover{background:transparent}
  .bcard table .m-row.verified-row{background:var(--up-soft)}
  .bcard table .m-row.verified-row td:first-child{box-shadow:none}
  .bcard table tr.sig-row td{padding:0;border-top:1px dashed var(--line);border-bottom:none;background:var(--surface-2)}
  .bcard table .sig-wrap{display:flex;flex-direction:column;gap:var(--space-2);padding:var(--space-2) var(--space-3);border:none;border-radius:0;background:var(--surface-2);overflow-wrap:anywhere}
  .bcard table .sig-block{gap:var(--space-2);min-width:0;max-width:100%}
  .bcard table .sig-item,.bcard table .sig-note,.bcard table .sig-wrap .mini{white-space:normal}
}
@media(max-width:480px){h1{font-size:var(--fs-xl)}.hero-score{flex-wrap:wrap}.kpi .v{font-size:var(--fs-lg)}.bt-strip .cell .v{font-size:var(--fs-base)}}
/* 内联 SVG 图标系统 */
.icon-sprite{position:absolute;width:0;height:0;overflow:hidden}
.ico{width:1em;height:1em;display:inline-block;vertical-align:-.16em;fill:none;stroke:currentColor;stroke-width:1.85;stroke-linecap:round;stroke-linejoin:round;flex:none}
.ico-ball{width:1.15em;height:1.15em;vertical-align:-.18em}
.theme-btn{display:inline-flex;align-items:center;gap:6px}
/* 异步数据加载骨架屏 */
.load-state{display:grid;place-items:center;min-height:56vh;padding:var(--space-8) 0}
.load-state[hidden]{display:none}
.load-card{width:100%;max-width:760px;text-align:center}
.load-spin{width:34px;height:34px;margin:0 auto var(--space-3);border:3px solid var(--line);border-top-color:var(--brand);border-radius:50%;animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.load-title{font-size:var(--fs-lg);font-weight:700;color:var(--ink)}
.load-sub{font-size:var(--fs-xs);color:var(--muted);margin-top:var(--space-1)}
.load-skel{display:grid;grid-template-columns:repeat(3,1fr);gap:var(--space-3);margin-top:var(--space-5)}
.load-skel span{height:104px;border-radius:var(--radius-md);background:linear-gradient(90deg,var(--surface-3) 25%,var(--surface-2) 50%,var(--surface-3) 75%);background-size:200% 100%;animation:shimmer 1.4s ease-in-out infinite}
@keyframes shimmer{to{background-position:-200% 0}}
.load-fail{padding:var(--space-6);border:1px solid var(--line);border-radius:var(--radius-lg);background:var(--surface)}
.load-fail p{font-size:var(--fs-sm);color:var(--muted);margin:var(--space-2) 0 var(--space-4)}
@media(max-width:640px){.load-skel{grid-template-columns:repeat(2,1fr)}}
@media(prefers-reduced-motion:reduce){*,*:before,*:after{transition:none!important;animation:none!important;scroll-behavior:auto!important}}
'''
    (assets / 'style.css').write_text(css, encoding='utf-8')

    js = r'''(function(){
  function boot(DATA){
  var batches=DATA.batches||[];
  var PAGE=8,shownCount=PAGE;
  var LATEST_ID='',LATEST_TS='';
  batches.forEach(function(b){
    if((b.savedAt||'')>LATEST_TS){LATEST_TS=b.savedAt||'';LATEST_ID=b.id}
  });
  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
  function dirCls(d){return d==='胜'||d==='让胜'?'win':d==='负'||d==='让负'?'lose':d==='平'||d==='让平'?'draw':''}
  function stars(c){return c&&c.indexOf('★')>=0?'<span class="stars">'+esc(c)+'</span>':esc(c||'')}
  function num(v,d){return v==null?'-':Number(v).toFixed(d==null?1:d)}
  function fmtN(n){return (n||0).toLocaleString('zh-CN')}
  function debounce(fn,ms){var t;return function(){var a=arguments,c=this;clearTimeout(t);t=setTimeout(function(){fn.apply(c,a)},ms)}}
  function pct(v){return Math.max(0,Math.min(100,Number(v)||0))}
  var COLS=['编号','联赛','对阵','胜平负','赔率','信心','概率','让球','比分TOP3','大小球',
            '实际赛果','HAD','HHAD','比分','ROI'];
  function sigNum(v,d){return v==null?'-':String(Number(Number(v).toFixed(d==null?2:d)))}
  function goalLine(v){return v==null?'-':sigNum(Math.abs(Number(v)),2)}
  function hcap(v){if(v==null)return '-';var n=Number(v);if(!isFinite(n))return '-';if(n===0)return '平手';return n<0?'主让'+sigNum(-n,2):'主受让'+sigNum(n,2)}
  function intentRow(m){
    var ini=(m.initial&&typeof m.initial==='object')?m.initial:null;
    var it=(m.intent&&typeof m.intent==='object')?m.intent:null;
    if(!ini&&!(it&&it.tier))return '';
    var blocks=[];
    if(ini){
      var parts=[];
      if(ini.ouzhi_init||ini.ouzhi_now)
        parts.push('<span class="sig-item"><span class="sig-k">欧赔</span><b>'+esc(ini.ouzhi_init||'-')+'</b><span class="arrow">→</span><b>'+esc(ini.ouzhi_now||'-')+'</b>'+(ini.ouzhi_n?'<span class="mini">('+esc(ini.ouzhi_n)+'家)</span>':'')+'</span>');
      if(ini.yazhi_init!=null||ini.yazhi_now!=null)
        parts.push('<span class="sig-item"><span class="sig-k">亚盘</span><b>'+esc(hcap(ini.yazhi_init))+'</b><span class="arrow">→</span><b>'+esc(hcap(ini.yazhi_now))+'</b></span>');
      if(ini.dx_init!=null||ini.dx_now!=null)
        parts.push('<span class="sig-item"><span class="sig-k">大小球</span><b>'+esc(goalLine(ini.dx_init))+'</b><span class="arrow">→</span><b>'+esc(goalLine(ini.dx_now))+'</b></span>');
      if(parts.length)
        blocks.push('<div class="sig-block"><span class="sig-title">初赔</span>'+parts.join('')+(m.marketGlSource?'<span class="mini">'+esc(m.marketGlSource)+'</span>':'')+'</div>');
    }
    if(it&&it.tier){
      var TIER={
        'strong_confirm':['it-strong','◆'],'confirm':['it-confirm','●'],
        'neutral':['it-neutral','○'],'caution':['it-caution','▲'],'fade':['it-fade','⊘']
      };
      var tier=String(it.tier),pair=TIER[tier]||['it-neutral','○'],cls=pair[0],icon=pair[1];
      var mv=(it.model_move_rel_pct==null?null:Number(it.model_move_rel_pct));
      blocks.push('<div class="sig-block"><span class="sig-title">庄家意图</span>'+
        '<span class="it-badge '+cls+'"><span class="it-icon" aria-hidden="true">'+icon+'</span>'+esc(it.tier_label||tier)+'</span>'+
        ((mv==null||!isFinite(mv))?'':'<span class="sig-move '+(mv<0?'neg':(mv>0?'pos':''))+'">'+(mv>0?'+':'')+num(mv,1)+'%</span>')+
        (it.note?'<span class="sig-note">'+esc(it.note)+'</span>':'')+'</div>');
    }
    return '<tr class="sig-row"><td colspan="15"><div class="sig-wrap">'+blocks.join('')+'</div></td></tr>'
  }
  function matchRows(list,batchId){
    var head='<thead><tr class="th-group"><th colspan="10" class="grp-pred" scope="colgroup">预测结果 · 10 列</th>'+
      '<th colspan="5" class="grp-verify" scope="colgroup">回测验证 · 5 列</th></tr><tr>'+
      COLS.map(function(c,i){return '<th scope="col"'+(i>=10?' class="bt-col"':'')+'>'+c+'</th>'}).join('')+'</tr></thead>';
    function td(i,content){return '<td data-label="'+COLS[i]+'">'+content+'</td>'}
    var body=list.map(function(m){
      var v=m.verify||{};
      var real=(v.hs!=null&&v.as!=null)?'<span class="score-real">'+num(v.hs,0)+' : '+num(v.as,0)+'</span> <span class="mini">'+esc(v.hadResult||'')+'</span>':'<span class="na">—</span>';
      var mhead='<tr class="m-head"><td colspan="15">'+
        '<div class="m-head-top"><span class="m-no">'+esc(m.no)+'</span><span class="m-lg">'+esc(m.league)+'</span>'+
        (m.verify?'<span class="m-vtag">已验证</span>':'')+'</div>'+
        '<div class="m-vs"><b>'+esc(m.home)+'</b> vs '+esc(m.away)+'</div>'+
        '<div class="m-head-tags"><span class="dir '+dirCls(m.hadDir)+'">'+esc(m.hadDir||'-')+'</span>'+
        '<span class="pill">信心 '+stars(m.conf)+'</span>'+
        (m.hhadDir?'<span class="pill">'+esc(m.hhadDir)+'</span>':'')+'</div></td></tr>';
      var row='<tr class="m-row'+(m.verify?' verified-row':'')+'">'+
        td(0,esc(m.no))+td(1,esc(m.league))+td(2,'<b>'+esc(m.home)+'</b> vs '+esc(m.away))+
        td(3,'<span class="dir '+dirCls(m.hadDir)+'">'+esc(m.hadDir||'-')+'</span>')+
        td(4,esc(m.hadOdds==null?'-':m.hadOdds))+td(5,stars(m.conf))+
        td(6,'<span class="mini">'+esc(m.hadP||'-')+'</span>')+
        td(7,esc(m.hhadDir||'-')+(m.hhadHandicap!=null?' <span class="mini">'+num(m.hhadHandicap,1)+'</span>':''))+
        td(8,esc((m.top3||[]).join(' / ')||'-'))+td(9,esc(m.ou||'-')+(m.totalExpected!=null?' <span class="mini">'+num(m.totalExpected,1)+'</span>':''))+
        td(10,real)+
        td(11,'<span class="mark '+(v.hadHit==null?'na':(v.hadHit>=1?'hit':'miss'))+'">'+(v.hadHit==null?'—':(v.hadHit>=1?'✓':'✗'))+'</span>')+
        td(12,'<span class="mark '+(v.hhadHit==null?'na':(v.hhadHit>=1?'hit':'miss'))+'">'+(v.hhadHit==null?'—':(v.hhadHit>=1?'✓':'✗'))+'</span>')+
        td(13,'<span class="mark '+(v.scoreHit==null?'na':(v.scoreHit>=1?'hit':'miss'))+'">'+(v.scoreHit==null?'—':(v.scoreHit>=1?'✓':'✗'))+'</span>')+
        td(14,(v.roi==null?'<span class="na">—</span>':'<span class="'+(v.roi>=0?'hit':'miss')+'">'+num(v.roi,1)+'</span>'))+'</tr>';
      return '<tbody class="match-body">'+mhead+row+intentRow(m)+'</tbody>'
    }).join('');
    return '<table><caption class="sr-only">'+esc(batchId||'批次')+' 的逐场预测结果与回测验证明细, 共 '+list.length+' 场, 15 列</caption>'+
      head+body+'</table>'
  }
  function btStrip(bt){
    if(!bt||!bt.verified)return '<div class="bt-empty">该批次暂无逐场验证数据（赛果未回写 / 待验证）</div>';
    function cell(v,cls,k,bar){return '<div class="cell"><div class="v '+cls+'">'+(v==null?'-':v)+'</div><div class="k">'+k+'</div>'+
      (bar==null?'':'<div class="mini-bar"><i class="'+cls+'" style="width:'+pct(bar)+'%"></i></div>')+'</div>'}
    var roi=bt.avgRoi;
    return '<div class="bt-strip">'+
      cell(bt.verified+'/'+bt.total,'blue','已验证场次',bt.verified/bt.total*100)+
      cell(num(bt.hadRate)+'%','red','HAD命中率',bt.hadRate)+
      cell(num(bt.hhadRate)+'%','red','HHAD命中率',bt.hhadRate)+
      cell(num(bt.scoreRate)+'%','red','比分命中率',bt.scoreRate)+
      cell((roi==null?'-':(roi>=0?'+':'')+num(roi,1)+'%'),(roi!=null&&roi>=0?'red':'green'),'平均ROI',
           roi==null?null:Math.min(100,Math.abs(roi)*2+20))+
      cell(num(bt.avgRps,3),'blue','平均RPS',Math.max(0,100-(bt.avgRps||0)*160))+'</div>'
  }
  function renderCard(b){
    var s=b.stats||{},bt=b.backtest||{},done=bt.verified>0;
    var head='<div class="bcard-head"><div class="bcard-title">'+
      '<span class="bcard-date">'+esc(b.matchDate||b.id)+'</span>'+
      '<span class="bcard-id">批次 '+esc(b.id)+'</span>'+
      (b.id===LATEST_ID?'<span class="pill newest">最新一期</span>':'')+
      '<span class="pill">'+s.count+' 场</span>'+
      '<span class="pill">'+s.leagues+' 联赛</span>'+
      (s.singles?'<span class="pill g">'+s.singles+' 单关</span>':'')+
      '<span class="status '+(done?'done':'wait')+'">'+(done?'已回测 '+bt.verified+' 场':'待验证')+'</span></div>'+
      '<div class="bcard-meta"><span>预测文件 '+esc(b.file)+'</span>'+(b.savedAt?'<span>生成 '+esc(b.savedAt)+'</span>':'')+
      (done?'<span>命中 '+bt.hits+' 场</span>':'')+'</div></div>';
    var foot='<div class="bcard-foot"><span>每场含 <b>胜平负/让球/比分/大小球</b> 预测</span>'+
      '<span>信号行: <b>初赔(欧赔/亚盘/大小球) → 即时 · 庄家意图档位</b></span>'+
      '<span>回测列: <b>实际赛果 · HAD/HHAD/比分命中 · ROI</b></span></div>';
    return '<div class="bcard">'+head+btStrip(bt)+
      '<div class="tbl-wrap" tabindex="0" role="region" aria-label="'+esc(b.id)+' 逐场预测与回测明细, 可横向滚动">'+
      matchRows(b.matches||[],b.id)+'</div>'+foot+'</div>'
  }
  function currentList(){
    var q=(document.getElementById('q').value||'').trim().toLowerCase();
    var league=document.getElementById('league').value;
    var st=document.getElementById('status').value;
    var order=document.getElementById('order').value;
    var arr=batches.filter(function(b){
      if(league&&!(b.matches||[]).some(function(m){return m.league===league}))return false;
      if(st==='done'&&!(b.backtest&&b.backtest.verified>0))return false;
      if(st==='wait'&&(b.backtest&&b.backtest.verified>0))return false;
      if(!q)return true;
      return (b.id||'').toLowerCase().indexOf(q)>=0||(b.matches||[]).some(function(m){
        return [m.no,m.home,m.away,m.league].some(function(v){return (v||'').toLowerCase().indexOf(q)>=0})
      })
    });
    if(order==='newest'){
      arr=arr.slice().sort(function(a,b){
        var ka=(a.matchDate||a.id||''),kb=(b.matchDate||b.id||'');
        if(ka!==kb)return ka>kb?-1:1;
        return (b.savedAt||'').localeCompare(a.savedAt||'')
      })
    }else if(order==='backtest'){
      arr=arr.slice().sort(function(a,b){return (b.backtest&&b.backtest.verified>0?1:0)-(a.backtest&&a.backtest.verified>0?1:0)})
    }
    return arr
  }
  function apply(reset,appendOnly){
    if(reset)shownCount=PAGE;
    var arr=currentList(),box=document.getElementById('batches');
    if(!arr.length){box.innerHTML='<div class="empty">没有匹配的批次卡片</div>'}
    else if(appendOnly&&box.querySelector('.bcard')){
      var prev=box.querySelectorAll('.bcard').length;
      var add=arr.slice(prev,shownCount).map(renderCard).join('');
      if(add)box.insertAdjacentHTML('beforeend',add)
    }
    else{box.innerHTML=arr.slice(0,shownCount).map(renderCard).join('')}
    var more=document.getElementById('more');
    if(more){more.style.display=shownCount<arr.length?'block':'none';more.textContent='加载更多 ('+Math.min(PAGE,arr.length-shownCount)+' / 剩余 '+(arr.length-shownCount)+')'}
    document.getElementById('shown').textContent='显示 '+Math.min(shownCount,arr.length)+' / '+arr.length+' 个批次卡片'
  }
  function trendSvg(trend){
    var W=960,H=250,L=44,R=48,T=26,B=38,pw=W-L-R,ph=H-T-B;
    var maxN=Math.max.apply(null,trend.map(function(v){return v.has_pred||0}).concat([1]));
    var maxRate=Math.min(100,Math.max.apply(null,trend.map(function(v){return v.had_rate||0}).concat([60])));
    var rateTop=Math.min(100,Math.ceil((maxRate+6)/10)*10);
    var rois=trend.map(function(v){return v.roi==null?0:v.roi});
    var minRoi=Math.min.apply(null,rois.concat([0])),maxRoi=Math.max.apply(null,rois.concat([0]));
    var roiPad=Math.max(5,(maxRoi-minRoi)*.15);
    minRoi=minRoi-roiPad;maxRoi=maxRoi+roiPad;
    var x=function(i){return L+(trend.length<2?pw/2:i*pw/(trend.length-1))};
    var bw=Math.max(8,Math.min(26,pw/trend.length*.52));
    var yRate=function(v){return T+ph-(pct(v)/rateTop)*ph};
    var yRoi=function(v){return T+ph-((v-minRoi)/(maxRoi-minRoi||1))*ph};
    var yN=function(v){return T+ph-(v/maxN)*ph*.65};
    var s='<div class="chart-scroll"><svg class="chart-svg" viewBox="0 0 '+W+' '+H+'" role="img" aria-label="近 '+trend.length+' 个验证日的场次、HAD 命中率与 ROI 趋势复合图, 具体数值见下方明细表">';
    [0,25,50,75,100].forEach(function(p){
      var yy=T+ph-(p/100)*ph;
      s+='<line class="grid-l" x1="'+L+'" y1="'+yy.toFixed(1)+'" x2="'+(W-R)+'" y2="'+yy.toFixed(1)+'"/>';
      s+='<text class="axis-t" x="'+(L-8)+'" y="'+(yy+4).toFixed(1)+'" text-anchor="end">'+Math.round(p/100*rateTop)+'%</text>';
    });
    var y60=yRate(60);
    s+='<line class="base-l" x1="'+L+'" y1="'+y60.toFixed(1)+'" x2="'+(W-R)+'" y2="'+y60.toFixed(1)+'"/>';
    s+='<text class="axis-t" x="'+(W-R+6)+'" y="'+(y60+4).toFixed(1)+'" fill="var(--warn)">60% 线</text>';
    s+='<text class="axis-t" x="'+(W-R+6)+'" y="'+(T+8)+'" fill="var(--up)">ROI</text>';
    s+='<text class="axis-t" x="'+(W-R+6)+'" y="'+(T+ph)+'" fill="var(--up)">'+num(minRoi,0)+'%</text>';
    trend.forEach(function(v,i){
      var cx=x(i),bh=T+ph-yN(v.has_pred||0);
      s+='<rect class="bar-r" x="'+(cx-bw/2).toFixed(1)+'" y="'+(T+ph-bh).toFixed(1)+'" width="'+bw.toFixed(1)+'" height="'+bh.toFixed(1)+'" rx="3"><title>'+esc(v.date)+' · '+v.has_pred+' 场</title></rect>';
      if(i%(Math.ceil(trend.length/9))===0||i===trend.length-1)
        s+='<text class="axis-t" x="'+cx.toFixed(1)+'" y="'+(H-12)+'" text-anchor="middle">'+esc((v.date||'').slice(5))+'</text>';
    });
    s+='<path class="line-roi" d="'+trend.map(function(v,i){return (i?'L':'M')+x(i).toFixed(1)+' '+yRoi(rois[i]).toFixed(1)}).join(' ')+'"/>';
    s+='<path class="line-rate" d="'+trend.map(function(v,i){return (i?'L':'M')+x(i).toFixed(1)+' '+yRate(v.had_rate||0).toFixed(1)}).join(' ')+'"/>';
    trend.forEach(function(v,i){
      var cx=x(i);
      s+='<circle class="dot-roi" cx="'+cx.toFixed(1)+'" cy="'+yRoi(rois[i]).toFixed(1)+'" r="3"><title>'+esc(v.date)+' · ROI '+num(v.roi,1)+'%</title></circle>';
      s+='<circle class="dot-rate" cx="'+cx.toFixed(1)+'" cy="'+yRate(v.had_rate||0).toFixed(1)+'" r="4"><title>'+esc(v.date)+' · HAD '+num(v.had_rate)+'%</title></circle>';
    });
    return s+'</svg></div>'
  }
  function renderBacktest(bt){
    var box=document.getElementById('backtest');
    if(!bt||!bt.available){box.innerHTML='<div class="empty">暂无回测/验证数据</div>';return}
    var vs=bt.verify_summary||{}, h='';
    h+='<div class="bt-grid">'+
      '<div class="bt-kpi"><div class="v">'+num(vs.batches,0)+'</div><div class="k">验证批次</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(vs.matches,0)+'</div><div class="k">验证场次</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(vs.avg_rate)+'%</div><div class="k">平均胜平负命中率</div></div>'+
      '<div class="bt-kpi"><div class="v '+(vs.avg_roi>=0?'pos':'neg')+'">'+(vs.avg_roi>=0?'+':'')+num(vs.avg_roi,1)+'%</div><div class="k">平均 ROI</div></div>'+
      '</div>';
    var trend=(bt.verify||[]).slice(0,20).reverse();
    if(trend.length){
      h+='<div class="bt-panel"><div class="panel-h"><h3>胜平负命中率 · ROI 趋势</h3>'+
        '<div class="legend"><span><i class="line" style="background:var(--brand)"></i>HAD 命中率</span>'+
        '<span><i class="line" style="background:var(--up)"></i>ROI</span>'+
        '<span><i style="background:var(--brand);opacity:.25"></i>验证场次</span></div></div>'+
        trendSvg(trend)+'</div>';
      h+='<div class="bt-panel"><div class="panel-h"><h3>验证明细</h3><div class="legend">近 20 个验证日</div></div>'+
        '<div class="tbl-wrap" tabindex="0" role="region" aria-label="近 20 批验证明细, 可横向滚动">'+
        '<table class="bt-table"><caption class="sr-only">近 20 批验证明细</caption><thead><tr>'+
        '<th scope="col">验证日</th><th scope="col">场次</th><th scope="col">HAD命中</th><th scope="col">HHAD命中</th>'+
        '<th scope="col">ROI</th><th scope="col">RPS</th><th scope="col">主推命中</th></tr></thead><tbody>'+
        (bt.verify||[]).slice(0,20).map(function(v){
          return '<tr><td>'+esc(v.date)+'</td><td>'+v.has_pred+'</td><td>'+num(v.had_rate)+'%</td>'+
            '<td>'+num(v.hhad_rate)+'%</td><td class="'+(v.roi>=0?'hit':'miss')+'">'+(v.roi>=0?'+':'')+num(v.roi,1)+'%</td>'+
            '<td>'+num(v.rps,3)+'</td><td>'+num(v.primary_rate)+'%</td></tr>'
        }).join('')+'</tbody></table></div></div>';
    }
    if((bt.v2||[]).length){
      h+='<div class="panel-h" style="margin:24px 0 12px"><h3>V2 时间外回测</h3><div class="legend">市场基线 vs 影子模型</div></div><div class="v2-grid">'+
        bt.v2.map(function(v){
          var sc=v.scores||{}, row=function(k,label){var o=sc[k];return o?'<div class="v2-row"><span>'+label+'</span><b>RPS '+num(o.rps,3)+' · LL '+num(o.logloss,3)+'</b></div>':''};
          return '<div class="v2-card"><h4>'+esc(v.market)+' <span class="'+(v.gate_passed?'chip-ok':'chip-no')+'">'+
            (v.gate_passed?'门控通过':'维持基线')+'</span></h4>'+
            '<div class="v2-row"><span>OOS 样本</span><b>'+fmtN(v.n)+'</b></div>'+
            row('market','市场基线')+row('model','影子模型')+row('blend','融合模型')+
            '<div style="font-size:12px;color:var(--sub);margin-top:8px">'+esc(v.verdict)+'</div></div>'
        }).join('')+'</div>';
    }
    if((bt.recheck||[]).length){
      h+='<div class="bt-panel" style="margin-top:16px"><div class="panel-h"><h3>定期复查</h3>'+
        '<div class="legend">'+(bt.recheck_generated?esc(bt.recheck_generated):'')+'</div></div>'+
        '<div style="display:flex;gap:10px;flex-wrap:wrap">'+
        bt.recheck.map(function(r){return '<span class="'+(r.ok?'chip-ok':'chip-no')+'">'+esc(r.label)+'</span>'}).join('')+'</div></div>';
    }
    box.innerHTML=h
  }
  function dimBars(d){
    var rows=(d.rows||[]).slice().sort(function(a,b){return (b.had_rate||0)-(a.had_rate||0)}).slice(0,12);
    if(!rows.length)return '<div class="empty">该维度暂无聚合数据</div>';
    var max=Math.max.apply(null,rows.map(function(r){return r.had_rate||0}).concat([60]));
    return '<div class="bars">'+rows.map(function(r){
      var rate=r.had_rate||0;
      return '<div class="bar-row"><div class="bl" title="'+esc(r.dim)+'">'+esc(r.dim)+'</div>'+
        '<div class="bar-track"><div class="ref" style="left:'+(60/Math.max(100,max)*100).toFixed(1)+'%"></div>'+
        '<div class="bar-fill'+(rate<60?' low':'')+'" style="width:'+(rate/Math.max(100,max)*100).toFixed(1)+'%"></div></div>'+
        '<div class="bv"><b>'+num(rate)+'%</b> · '+fmtN(r.n)+' 场</div></div>'
    }).join('')+'</div>'
  }
  function dimTable(d){
    var rows=d.rows||[];
    if(!rows.length)return '<div class="empty">该维度暂无聚合数据</div>';
    var head='<thead><tr>'+
      ['维度','场次','HAD命中','HHAD命中','比分命中','平均ROI','平均RPS'].map(function(c){
        return '<th scope="col">'+c+'</th>'}).join('')+'</tr></thead>';
    var body=rows.map(function(r){
      return '<tr><td><b>'+esc(r.dim)+'</b></td><td>'+fmtN(r.n)+'</td>'+
        '<td>'+num(r.had_rate)+'%</td><td>'+num(r.hhad_rate)+'%</td>'+
        '<td>'+num(r.score_rate)+'%</td>'+
        '<td class="'+(r.avg_roi!=null&&r.avg_roi>=0?'hit':'miss')+'">'+
          (r.avg_roi==null?'-':(r.avg_roi>=0?'+':'')+num(r.avg_roi,2))+'</td>'+
        '<td>'+num(r.avg_rps,4)+'</td></tr>'
    }).join('');
    return '<div class="tbl-wrap" tabindex="0" role="region" aria-label="'+esc(d.label||'维度')+' 聚合明细, 可横向滚动">'+
      '<table class="bt-table"><caption class="sr-only">'+esc(d.label||'维度')+
      ' 维度下的命中率与收益聚合, 共 '+rows.length+' 组</caption>'+head+'<tbody>'+body+'</tbody></table></div>'
  }
  function renderAnalytics(a){
    var box=document.getElementById('analytics');
    if(!a||!a.available){box.innerHTML='<div class="empty">暂无 DuckDB 分析数据（可选分析层未运行或 duckdb 未安装，门户与回测数据不受影响）</div>';return}
    var ov=a.overview||{},dims=a.dimensions||{},keys=Object.keys(dims);
    var h='<div class="an-grid">'+
      '<div class="bt-kpi"><div class="v">'+fmtN(ov.n)+'</div><div class="k">关联验证场次</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(ov.had_rate)+'%</div><div class="k">HAD 命中率</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(ov.hhad_rate)+'%</div><div class="k">HHAD 命中率</div></div>'+
      '<div class="bt-kpi"><div class="v '+(ov.avg_roi>=0?'pos':'neg')+'">'+
        (ov.avg_roi==null?'-':(ov.avg_roi>=0?'+':'')+num(ov.avg_roi,2))+'</div><div class="k">平均 ROI</div></div>'+
      '</div>';
    if(keys.length){
      h+='<div class="bt-panel"><div class="an-bar"><h3>维度聚合</h3>'+
        '<select id="an-dim" aria-label="选择分析维度">'+keys.map(function(k){
          return '<option value="'+esc(k)+'">'+esc((dims[k]||{}).label||k)+'</option>'}).join('')+
        '</select><span class="tip" id="an-dim-tip"></span></div>'+
        '<div class="an-split"><div id="an-dim-chart"></div><div id="an-dim-body"></div></div></div>';
    }
    var trend=a.trend||[];
    if(trend.length){
      h+='<div class="bt-panel"><div class="an-bar"><h3>按验证日趋势</h3>'+
        '<span class="tip">近 '+Math.min(trend.length,20)+' 个验证日 · 窗口聚合</span></div>'+
        '<div class="tbl-wrap" tabindex="0" role="region" aria-label="按验证日的多维聚合趋势, 可横向滚动">'+
        '<table class="bt-table"><caption class="sr-only">按验证日的命中率与收益趋势, 共 '+trend.length+' 个日期</caption>'+
        '<thead><tr><th scope="col">验证日</th><th scope="col">场次</th><th scope="col">HAD命中</th>'+
        '<th scope="col">HHAD命中</th><th scope="col">比分命中</th><th scope="col">平均ROI</th>'+
        '<th scope="col">平均RPS</th></tr></thead><tbody>'+
        trend.slice(0,20).map(function(r){
          return '<tr><td>'+esc(r.date)+'</td><td>'+fmtN(r.n)+'</td><td>'+num(r.had_rate)+'%</td>'+
            '<td>'+num(r.hhad_rate)+'%</td><td>'+num(r.score_rate)+'%</td>'+
            '<td class="'+(r.avg_roi!=null&&r.avg_roi>=0?'hit':'miss')+'">'+
              (r.avg_roi==null?'-':(r.avg_roi>=0?'+':'')+num(r.avg_roi,2))+'</td>'+
            '<td>'+num(r.avg_rps,4)+'</td></tr>'
        }).join('')+'</tbody></table></div></div>';
    }
    h+='<div class="db-note">分析引擎 <b>'+esc(a.engine||'duckdb')+'</b> 只读 '+
      esc(a.source||'portal.db')+' 做多表 JOIN 聚合 (联赛 / 方向 / 难度 / 数据质量 × 命中率 · ROI · RPS), '+
      '结果快照回写主库 <b>analytics</b> 表, 生成于 '+esc(a.generated_at||'-')+'。'+
      'DuckDB 为可选 OLAP 分析层, 不改动 SQLite 正式主库职责, 缺失时门户与回测数据照常更新。</div>';
    box.innerHTML=h;
    var sel=document.getElementById('an-dim');
    if(sel){
      function draw(){
        var d=dims[sel.value]||{rows:[]};
        document.getElementById('an-dim-body').innerHTML=dimTable(d);
        var ch=document.getElementById('an-dim-chart');
        if(ch)ch.innerHTML=dimBars(d);
        document.getElementById('an-dim-tip').textContent=(d.rows||[]).length+' 组 · '+num(ov.avg_rps,4)+' 全局平均 RPS';
      }
      sel.addEventListener('change',draw);draw();
    }
  }
  function renderDb(db){
    var box=document.getElementById('dbinfo');
    if(!db||!db.tables){box.innerHTML='<div class="empty">暂无数据库信息</div>';return}
    var fallback={
      batches:'预测批次主表',matches:'全量场次预测明细',verify_detail:'逐场验证命中明细',
      verify_stats:'每日验证统计趋势',v2_backtest:'V2 时间外回测结果',recheck:'定期复查四步结论',
      analytics:'DuckDB 多维聚合快照'
    };
    var desc=db.table_desc||fallback, order=Object.keys(desc);
    var h='<div class="db-grid">'+order.map(function(t){
      return '<div class="db-card"><div class="t"><code>'+esc(t)+'</code></div>'+
        '<div class="n">'+fmtN(db.tables[t]||0)+'</div><div class="d">'+esc(desc[t]||'')+' · 条记录</div></div>'
    }).join('')+'</div>';
    var layers=db.layers||{}, lk=Object.keys(layers);
    if(lk.length){
      h+='<div class="db-layers">'+lk.map(function(k){var l=layers[k]||{};
        return '<div class="db-layer"><b>'+fmtN(l.count||0)+'</b><span>'+esc(l.label||k)+'</span></div>'
      }).join('')+'</div>';
    }
    h+='<div class="db-note">统一存储基础 · 正式主库 <b>'+esc(db.name||'portal.db')+'</b>'+
      ' (schema v'+esc(db.schema_version||'1')+', 迁移域 '+esc(db.domain||'portal')+')'+
      ' · 构建于 '+esc(db.built_at||'-')+'。门户所有数据(预测/回测/验证)均经统一访问门面从该库读取, '+
      '路径 / schema / 连接由集中式基础层管理, 不再生成或托管任何 HTML/PDF 报告文件。</div>';
    box.innerHTML=h
  }

  /* 主题切换 */
  var root=document.documentElement,tbtn=document.getElementById('theme');
  function setTheme(t){root.dataset.theme=t;
    if(tbtn){
      tbtn.innerHTML='<svg class="ico" aria-hidden="true"><use href="#i-'+(t==='dark'?'sun':'moon')+'"></use></svg><span>'+(t==='dark'?'浅色':'深色')+'</span>';
      tbtn.setAttribute('aria-label',t==='dark'?'切换到浅色主题':'切换到深色主题');
      tbtn.setAttribute('aria-pressed',t==='dark'?'true':'false');
    }
    try{localStorage.setItem('portal-theme',t)}catch(e){}}
  setTheme(root.dataset.theme||'light');
  if(tbtn)tbtn.addEventListener('click',function(){setTheme(root.dataset.theme==='dark'?'light':'dark')});

  /* 导航高亮 + 回到顶部 */
  var links=Array.prototype.slice.call(document.querySelectorAll('.nav-links a'));
  var secs=links.map(function(a){return document.querySelector(a.getAttribute('href'))}).filter(Boolean);
  var totop=document.getElementById('totop');
  function onScroll(){
    var y=window.scrollY||0;
    if(totop)totop.classList.toggle('show',y>600);
    var cur=secs[0];
    secs.forEach(function(s){if(s&&s.getBoundingClientRect().top<=140)cur=s});
    links.forEach(function(a){a.classList.toggle('active',cur&&a.getAttribute('href')==='#'+cur.id)});
  }
  window.addEventListener('scroll',onScroll,{passive:true});onScroll();
  if(totop)totop.addEventListener('click',function(){window.scrollTo({top:0,behavior:'smooth'})});

  var leagues={};
  batches.forEach(function(b){(b.matches||[]).forEach(function(m){if(m.league)leagues[m.league]=1})});
  var sel=document.getElementById('league');
  Object.keys(leagues).sort().forEach(function(l){var o=document.createElement('option');o.value=l;o.textContent=l;sel.appendChild(o)});
  document.getElementById('q').addEventListener('input',debounce(function(){apply(true)},150));
  sel.addEventListener('change',function(){apply(true)});
  document.getElementById('status').addEventListener('change',function(){apply(true)});
  document.getElementById('order').addEventListener('change',function(){apply(true)});
  document.getElementById('more').addEventListener('click',function(){shownCount+=PAGE;apply(false,true)});
  renderBacktest(DATA.backtest);
  renderAnalytics(DATA.analytics);
  renderDb(DATA.db);
  apply(true);
  document.getElementById('gen-time').textContent=DATA.generatedAt||'';
  if(loadBox)loadBox.hidden=true;
  }
  var loadBox=document.getElementById('load-state');
  function fail(msg){
    if(!loadBox)return;
    loadBox.hidden=false;
    loadBox.innerHTML='<div class="load-card load-fail"><div class="load-title">数据加载失败</div><p>'+msg+'</p><button type="button" class="btn" onclick="location.reload()">重新加载</button></div>';
  }
  function fallback(){
    var s=document.createElement('script');s.src='assets/data.js';
    s.onload=function(){if(window.__SITE_DATA__)boot(window.__SITE_DATA__);else fail('未找到本地数据文件，请重新生成站点。')};
    s.onerror=function(){fail('无法读取 assets/data.json，请检查站点文件完整性。')};
    document.head.appendChild(s);
  }
  if(location.protocol==='file:'){fallback()}
  else{
    fetch('assets/data.json',{cache:'no-cache'})
      .then(function(r){if(!r.ok)throw new Error('HTTP '+r.status);return r.json()})
      .then(boot)
      .catch(fallback);
  }
})();
'''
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
    avg_roi = vs.get('avg_roi')
    analytics = payload.get('analytics') or {}
    ov = analytics.get('overview') or {}
    # 全站统一命中率口径: 优先 verify_summary.avg_rate (与平均 ROI 同源), 否则回退 analytics.overview.had_rate
    had_rate = float(avg_rate if avg_rate is not None else (ov.get('had_rate') or 0))
    rate_text = f'{had_rate:.1f}%' if had_rate else '-'
    circ = 2 * 3.14159265 * 36
    dash = circ * min(100, max(0, had_rate)) / 100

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
<header class="hero"><div class="wrap">
  <div class="hero-in">
    <div>
      <div class="hero-eyebrow"><span class="dot"></span>AUTOMATED DATA PORTAL · 每日 17:00 自动更新</div>
      <h1><svg class="ico ico-ball" aria-hidden="true"><use href="#i-ball"></use></svg> {html.escape(payload['siteName'])}<span class="badge">SQLITE + DUCKDB OLAP</span></h1>
      <div class="sub">统一存储基础层驱动（portal.db 正式主库 + DuckDB 可选分析层）。每个批次卡片自包含全量预测结果与逐场回测验证，由 GitHub Actions 全自动生成发布。</div>
      <div class="hero-chips">
        <span class="hero-chip">● 数据链路 <b>全自动</b></span>
        <span class="hero-chip">主库 Schema <b>v{payload['db'].get('schema_version', '3')}</b></span>
        <span class="hero-chip">分析引擎 <b>{html.escape(str(analytics.get('engine') or 'duckdb'))}</b></span>
        <span class="hero-chip">零外部依赖 <b>离线可看</b></span>
      </div>
    </div>
    <div class="hero-card" aria-label="数据健康度总览">
      <div class="hc-t">数据健康度 · 平均 HAD 命中率</div>
      <div class="hero-score">
        <svg class="ring" viewBox="0 0 92 92" role="img" aria-label="平均 HAD 命中率 {rate_text}">
          <circle class="track" cx="46" cy="46" r="36"/>
          <circle class="fill" cx="46" cy="46" r="36" stroke-dasharray="{dash:.1f} {circ:.1f}"/>
          <text class="pct" x="46" y="43">{rate_text}</text>
          <text class="lbl" x="46" y="63">HAD</text>
        </svg>
        <div>
          <div class="hs-v">{len(payload['batches'])} <span style="font-size:13px;font-weight:600">批次</span></div>
          <div class="hs-k">累计 {total_matches} 场预测 · {verified_matches} 场逐场验证</div>
          <div class="hs-k" style="margin-top:4px">平均 ROI <span class="{'roi-pos' if (avg_roi or 0) >= 0 else 'roi-neg'}">{(f'{avg_roi:+.1f}%' if avg_roi is not None else '-')}</span></div>
        </div>
      </div>
      <div class="hero-mini">
        <div><b>{total_leagues}</b><span>覆盖联赛</span></div>
        <div><b>{verified_batches}</b><span>已回测批次</span></div>
        <div><b>{len((analytics.get('dimensions') or {}).get('by_league', {}).get('rows') or [])}</b><span>分析联赛维度</span></div>
      </div>
    </div>
  </div>
</div></header>
<nav class="topnav" aria-label="页面导航"><div class="wrap nav-in">
  <a class="nav-brand" href="#main"><svg class="ico" aria-hidden="true"><use href="#i-ball"></use></svg> 竞彩预测数据中心</a>
  <div class="nav-links">
    <a href="#batches-sec">批次卡片</a>
    <a href="#backtest-sec">全局回测</a>
    <a href="#analytics-sec">多维分析</a>
    <a href="#db-sec">数据库档案</a>
  </div>
  <button class="icon-btn theme-btn" id="theme" type="button" aria-label="切换到深色主题" aria-pressed="false"><svg class="ico" aria-hidden="true"><use href="#i-moon"></use></svg><span>深色</span></button>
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
  <div class="kpis">
    <div class="kpi"><div class="k">预测批次</div><div class="v">{len(payload['batches'])}</div><div class="hint-k">每批次含全量预测与回测</div></div>
    <div class="kpi"><div class="k">预测场次</div><div class="v">{total_matches}</div><div class="hint-k">覆盖 {total_leagues} 个联赛</div></div>
    <div class="kpi"><div class="k">覆盖联赛</div><div class="v">{total_leagues}</div><div class="hint-k">胜平负 / 让球 / 比分 / 大小球</div></div>
    <div class="kpi"><div class="k">已回测批次</div><div class="v">{verified_batches}</div><div class="hint-k">{verified_matches} 场逐场验证</div></div>
    <div class="kpi"><div class="k">逐场验证</div><div class="v">{verified_matches}</div><div class="hint-k">HAD / HHAD / 比分 / ROI</div></div>
    <div class="kpi{' kpi-pos' if (avg_roi or 0) >= 0 else ' kpi-neg'}"><div class="k">平均 HAD 命中率</div><div class="v">{rate_text}</div><div class="hint-k">平均 ROI <span class="{'roi-pos' if (avg_roi or 0) >= 0 else 'roi-neg'}">{(f'{avg_roi:+.1f}%' if avg_roi is not None else '-')}</span></div></div>
  </div>

  <div class="sec" id="batches-sec"><span class="sec-no">01</span>批次卡片 <small>预测结果 + 回测验证，逐场对照</small><span class="sec-rule"></span></div>
  <div class="toolbar">
    <input type="search" id="q" placeholder="搜索球队 / 联赛 / 场次编号 / 批次…" aria-label="搜索">
    <select id="league" aria-label="联赛筛选"><option value="">全部联赛</option></select>
    <select id="status" aria-label="回测状态"><option value="">全部状态</option><option value="done">仅已回测</option><option value="wait">仅待验证</option></select>
    <select id="order" aria-label="排序"><option value="newest" selected>最新一期优先</option><option value="backtest">已回测优先</option></select>
    <span class="hint" id="shown" role="status" aria-live="polite"></span>
  </div>
  <div class="grid" id="batches"></div>
  <button class="btn more" id="more">加载更多</button>

  <div class="sec" id="backtest-sec"><span class="sec-no">02</span>全局回测与验证 <small>命中率 / ROI 趋势 · 验证明细 · V2 影子 · 定期复查</small><span class="sec-rule"></span></div>
  <div id="backtest"></div>

  <div class="sec" id="analytics-sec"><span class="sec-no">03</span>DuckDB 多维分析 <small>可选 OLAP 分析层 · 联赛/方向/难度/数据质量 × 命中率·ROI·RPS</small><span class="sec-rule"></span></div>
  <div id="analytics"></div>

  <div class="sec" id="db-sec"><span class="sec-no">04</span>统一数据库档案 <small>portal.db 表结构 · 存储分层</small><span class="sec-rule"></span></div>
  <div id="dbinfo"></div>
</main>
<button class="totop" id="totop" type="button" aria-label="回到顶部"><svg class="ico" aria-hidden="true"><use href="#i-arrow-up"></use></svg></button>
<footer class="wrap">生成时间：<span id="gen-time"></span> · 全自动流水线更新 · 统一存储基础 · portal.db 正式主库 + DuckDB OLAP</footer>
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
