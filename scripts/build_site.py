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
  --bg:#f4f7fc;--surface:#fff;--surface-2:#f8fafd;--surface-3:#edf3fb;
  --ink:#14213d;--ink-2:#354668;--sub:#5b6c8e;--muted:#667794;--line:#dce5f2;--line-2:#eaf0f8;
  --brand:#2b4fd0;--brand-ink:#fff;--brand-2:#0d8fd0;--brand-soft:rgba(43,79,208,.09);
  --up:#c81e4a;--down:#0b7a45;--warn:#a64806;--info:#2b4fd0;
  --up-soft:rgba(200,30,74,.10);--down-soft:rgba(11,122,69,.10);
  --warn-soft:rgba(166,72,6,.10);--info-soft:rgba(43,79,208,.09);
  --intent-strong:#1d4ed8;--intent-strong-ink:#fff;
  --intent-confirm:#0b647a;--intent-confirm-soft:rgba(14,116,144,.12);
  --intent-neutral:#4b5d85;--intent-caution:#a64806;--intent-caution-soft:rgba(166,72,6,.12);
  --intent-fade:#7f1d1d;--intent-fade-ink:#fff;
  --space-1:4px;--space-2:8px;--space-3:12px;--space-4:16px;--space-5:20px;
  --space-6:24px;--space-8:32px;--space-10:40px;--space-12:48px;--space-16:64px;
  --fs-2xs:11px;--fs-xs:12px;--fs-sm:13px;--fs-base:14px;--fs-md:16px;
  --fs-lg:19px;--fs-xl:23px;--fs-2xl:28px;--fs-3xl:32px;
  --radius-sm:6px;--radius-md:10px;--radius-lg:14px;--radius-pill:999px;
  --shadow-xs:0 1px 2px rgba(18,36,94,.04);--shadow-sm:0 2px 8px rgba(18,36,94,.06);--shadow-md:0 10px 30px -12px rgba(18,36,94,.20);
  --t-fast:140ms ease;--t-normal:240ms cubic-bezier(.2,.8,.2,1);--t-slow:420ms cubic-bezier(.22,1,.36,1);
  --lift:-2px;
}
:root[data-theme="dark"]{
  color-scheme:dark;
  --bg:#0b1120;--surface:#141d33;--surface-2:#1a2540;--surface-3:#223052;
  --ink:#eaf0ff;--ink-2:#c4d0ec;--sub:#9cadcf;--muted:#8fa1c6;--line:#2a3859;--line-2:#223050;
  --brand:#89a6ff;--brand-ink:#0b1120;--brand-2:#4cc4f5;--brand-soft:rgba(137,166,255,.14);
  --up:#fb7185;--down:#34d399;--warn:#fbbf24;--info:#89a6ff;
  --up-soft:rgba(251,113,133,.14);--down-soft:rgba(52,211,153,.14);
  --warn-soft:rgba(251,191,36,.14);--info-soft:rgba(137,166,255,.14);
  --intent-strong:#93c5fd;--intent-strong-ink:#0b1120;
  --intent-confirm:#67e8f9;--intent-confirm-soft:rgba(103,232,249,.16);
  --intent-neutral:#9cadcf;--intent-caution:#fbbf24;--intent-caution-soft:rgba(251,191,36,.16);
  --intent-fade:#fca5a5;--intent-fade-ink:#0b1120;
  --shadow-xs:0 1px 2px rgba(0,0,0,.22);--shadow-sm:0 2px 8px rgba(0,0,0,.26);--shadow-md:0 10px 30px -10px rgba(0,0,0,.5);
}
html{scroll-behavior:smooth;scroll-padding-top:64px;-webkit-text-size-adjust:100%}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;background:radial-gradient(1100px 420px at 82% -160px,var(--brand-soft),transparent 65%) no-repeat,var(--bg);color:var(--ink);line-height:1.55;-webkit-font-smoothing:antialiased;overflow-x:hidden}
.wrap{max-width:1400px;margin:0 auto;padding:0 var(--space-6)}
.tbl-wrap,.chart-scroll{-webkit-overflow-scrolling:touch;overscroll-behavior-x:contain;scrollbar-width:thin;scrollbar-color:var(--line) transparent}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-thumb{background:var(--line);border-radius:var(--radius-pill);border:2px solid transparent;background-clip:content-box}
::-webkit-scrollbar-thumb:hover{background:var(--sub);background-clip:content-box}
::selection{background:var(--brand-soft)}
button,.icon-btn,button.btn,.totop{touch-action:manipulation;-webkit-tap-highlight-color:transparent}
.m-head{display:none}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.skip{position:absolute;left:-9999px;top:var(--space-2);background:var(--surface);color:var(--brand);padding:var(--space-2) var(--space-3);border-radius:var(--radius-md);z-index:100;box-shadow:var(--shadow-sm)}
.skip:focus{left:var(--space-4)}
:focus-visible{outline:2px solid var(--brand);outline-offset:2px}
.icon-sprite{position:absolute;width:0;height:0;overflow:hidden}
.ico{width:1em;height:1em;display:inline-block;vertical-align:-.16em;fill:none;stroke:currentColor;stroke-width:1.85;stroke-linecap:round;stroke-linejoin:round;flex:none}
.ico-ball{width:1.15em;height:1.15em;vertical-align:-.18em}

/* ---------- 紧凑页头 ---------- */
header.site-head{background:linear-gradient(180deg,color-mix(in srgb,var(--brand-soft) 55%,var(--surface)),var(--surface) 74%);border-bottom:1px solid var(--line);border-top:3px solid var(--brand)}
.head-in{display:flex;align-items:center;gap:var(--space-5);min-height:88px;padding:var(--space-4) 0;flex-wrap:wrap}
.head-main{min-width:0;flex:1 1 420px}
.head-eyebrow{display:flex;align-items:center;gap:var(--space-2);font-size:var(--fs-2xs);font-weight:700;letter-spacing:.8px;color:var(--brand);text-transform:uppercase}
.head-eyebrow .dot{width:7px;height:7px;border-radius:50%;background:var(--down);animation:pulse 2.8s var(--t-slow) infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 color-mix(in srgb,var(--down) 40%,transparent)}70%{box-shadow:0 0 0 9px transparent}100%{box-shadow:0 0 0 0 transparent}}
h1{font-size:var(--fs-2xl);font-weight:800;letter-spacing:-.3px;line-height:1.3;display:flex;align-items:center;gap:var(--space-2);flex-wrap:wrap}
.head-sub{font-size:var(--fs-xs);color:var(--sub);margin-top:var(--space-1)}
.head-meta{display:flex;align-items:center;gap:var(--space-2);flex-wrap:wrap;font-size:var(--fs-2xs);color:var(--sub)}
.meta-chip{background:var(--surface-2);border:1px solid var(--line);border-radius:var(--radius-sm);padding:4px var(--space-2);white-space:nowrap}
.meta-chip b{color:var(--ink-2);font-variant-numeric:tabular-nums}
.icon-btn{background:var(--surface-2);color:var(--sub);border:1px solid var(--line);border-radius:var(--radius-md);padding:6px var(--space-3);font-size:var(--fs-xs);font-weight:700;cursor:pointer;min-height:34px;font-family:inherit;display:inline-flex;align-items:center;gap:6px;transition:border-color var(--t-fast),color var(--t-fast)}
.icon-btn:hover{border-color:var(--brand);color:var(--brand)}

/* ---------- 吸顶导航 ---------- */
.topnav{position:sticky;top:0;z-index:30;background:color-mix(in srgb,var(--surface) 92%,transparent);backdrop-filter:blur(12px);border-bottom:1px solid var(--line)}
.nav-in{display:flex;align-items:center;gap:var(--space-4);min-height:48px}
.nav-links{display:flex;gap:2px;margin-left:0;flex-wrap:wrap}
.nav-links a{padding:6px var(--space-3);border-radius:var(--radius-sm);font-size:var(--fs-sm);font-weight:600;color:var(--sub);text-decoration:none;white-space:nowrap;transition:background var(--t-fast),color var(--t-fast)}
.nav-links a:hover{background:var(--brand-soft);color:var(--brand)}
.nav-links a.active{background:var(--brand-soft);color:var(--brand);box-shadow:inset 0 -2px 0 var(--brand)}
main{padding:var(--space-8) 0 var(--space-12)}

/* ---------- 总览指标: hero 焦点 + 规模/玩法卡片带 ---------- */
.kpis{display:grid;gap:var(--space-2);background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-lg);padding:var(--space-3);box-shadow:var(--shadow-xs)}
.kpis-lead{grid-template-columns:minmax(200px,1.35fr) repeat(5,minmax(0,1fr))}
.kpis-play{grid-template-columns:repeat(4,minmax(0,1fr));margin-top:var(--space-2)}
.kpi{background:var(--surface-2);border-radius:var(--radius-md);padding:var(--space-3) var(--space-4);min-width:0;transition:transform var(--t-fast),box-shadow var(--t-fast);animation:rise .5s var(--t-slow) backwards}
.kpi:hover{transform:translateY(var(--lift));box-shadow:var(--shadow-md)}
@keyframes rise{from{opacity:0;transform:translateY(10px)}}
.kpis-lead .kpi:nth-child(2){animation-delay:50ms}
.kpis-lead .kpi:nth-child(3){animation-delay:100ms}
.kpis-lead .kpi:nth-child(4){animation-delay:150ms}
.kpis-lead .kpi:nth-child(5){animation-delay:200ms}
.kpis-lead .kpi:nth-child(6){animation-delay:250ms}
.kpis-play .kpi{animation-delay:300ms}
.kpi .k{font-size:var(--fs-2xs);color:var(--sub);font-weight:700;letter-spacing:.2px}
.kpi .v{font-size:var(--fs-xl);font-weight:800;color:var(--ink);line-height:1.25;margin-top:2px;font-variant-numeric:tabular-nums;letter-spacing:-.4px}
.kpi .hint-k{font-size:var(--fs-2xs);color:var(--muted);margin-top:2px;line-height:1.4}
/* hero: 全站唯一焦点指标 (平均 HAD 命中率) */
.kpi-hero{background:linear-gradient(135deg,var(--brand-soft),color-mix(in srgb,var(--brand) 4%,var(--surface)));position:relative;overflow:hidden}
.kpi-hero:before{content:"";position:absolute;inset:0 auto 0 0;width:3px;border-radius:var(--radius-pill);background:linear-gradient(180deg,var(--brand),var(--brand-2))}
.kpi-hero .k{color:var(--brand);font-size:var(--fs-xs)}
.kpi-hero .v{font-size:var(--fs-3xl);color:var(--brand);letter-spacing:-.8px}
.kpi-hero .hint-k{color:var(--ink-2)}

/* ---------- 区块标题 ---------- */
.sec{font-size:var(--fs-lg);font-weight:800;margin:var(--space-12) 0 var(--space-3);display:flex;align-items:baseline;gap:var(--space-3);flex-wrap:wrap;letter-spacing:-.2px}
.sec:first-child{margin-top:var(--space-6)}
.sec .sec-no{font-size:var(--fs-2xs);font-weight:800;color:var(--brand);background:var(--brand-soft);border-radius:var(--radius-sm);padding:2px var(--space-2);align-self:center;font-variant-numeric:tabular-nums;transition:transform var(--t-fast)}
.sec:hover .sec-no{transform:scale(1.08)}
.sec small{font-size:var(--fs-xs);font-weight:500;color:var(--sub)}
.sec-rule{flex:1;height:1px;background:var(--line);min-width:20px}
.sub-h{font-size:var(--fs-base);font-weight:800;display:flex;align-items:center;gap:var(--space-2);flex-wrap:wrap}
.sub-h .legend{display:flex;gap:var(--space-3);margin-left:auto;font-size:var(--fs-2xs);color:var(--sub);font-weight:500;flex-wrap:wrap}
.legend{display:flex;gap:var(--space-3);font-size:var(--fs-2xs);color:var(--sub);flex-wrap:wrap;align-items:center}
.legend span{display:inline-flex;align-items:center;gap:5px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px}
.legend i.line{height:3px;width:16px;border-radius:2px}

/* ---------- 筛选排序条 ---------- */
.toolbar{display:flex;gap:var(--space-2);flex-wrap:wrap;align-items:center;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-lg);padding:var(--space-2) var(--space-3);box-shadow:var(--shadow-xs);margin-bottom:var(--space-3)}
.tb-group{display:flex;align-items:center;gap:var(--space-2);flex-wrap:wrap}
.tb-sep{width:1px;height:24px;background:var(--line);margin:0 2px}
.tb-label{font-size:var(--fs-2xs);font-weight:700;color:var(--muted);white-space:nowrap}
input,select,button.btn{background:var(--surface-2);color:var(--ink);border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-2) var(--space-3);font-size:var(--fs-sm);font-family:inherit;min-height:38px;transition:border-color var(--t-fast),box-shadow var(--t-fast)}
input:focus,select:focus{border-color:var(--brand);box-shadow:0 0 0 3px var(--brand-soft)}
input[type=search]{flex:1;min-width:220px}
button.btn{cursor:pointer;font-weight:600;transition:border-color var(--t-fast),color var(--t-fast),background var(--t-fast),transform var(--t-fast)}
button.btn:hover{border-color:var(--brand);color:var(--brand);background:var(--brand-soft)}
button.btn:active{transform:translateY(1px)}
button.btn:disabled{opacity:.45;cursor:default}
button.btn.ghost{background:transparent}
.hint{font-size:var(--fs-xs);color:var(--sub);margin-left:auto;font-variant-numeric:tabular-nums;white-space:nowrap}
select[aria-invalid=true]{border-color:var(--up);box-shadow:0 0 0 3px var(--up-soft)}
.form-error{background:var(--up-soft);border:1px solid var(--up);color:var(--up);border-radius:var(--radius-md);padding:8px var(--space-3);font-size:var(--fs-xs);font-weight:600;margin:calc(-1 * var(--space-2)) 0 var(--space-3)}
.form-error[hidden]{display:none}
.caliber{background:var(--surface-2);border:1px solid var(--line);border-radius:var(--radius-md);margin-bottom:var(--space-4);font-size:var(--fs-2xs);color:var(--sub)}
.caliber summary{cursor:pointer;padding:8px var(--space-3);font-weight:700;color:var(--ink-2);list-style:none;display:flex;align-items:center;gap:6px}
.caliber summary::-webkit-details-marker{display:none}
.caliber summary:before{content:"▸";color:var(--brand);font-size:10px;transition:transform var(--t-fast)}
.caliber[open] summary:before{transform:rotate(90deg)}
.caliber-body{display:flex;gap:var(--space-2) var(--space-5);flex-wrap:wrap;padding:0 var(--space-3) var(--space-3);border-top:1px dashed var(--line)}
.caliber-body span b{color:var(--ink-2)}

/* ---------- 批次卡片 ---------- */
.grid{display:grid;grid-template-columns:1fr;gap:var(--space-4)}
.bcard{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-lg);box-shadow:var(--shadow-xs);overflow:hidden;transition:box-shadow var(--t-normal),border-color var(--t-normal)}
.bcard:hover{border-color:color-mix(in srgb,var(--brand) 28%,var(--line));box-shadow:var(--shadow-md)}
.bcard-head{padding:var(--space-3) var(--space-4);border-bottom:1px solid var(--line-2);background:var(--surface-2);display:flex;align-items:center;gap:var(--space-3);flex-wrap:wrap}
.bcard-title{display:flex;align-items:center;gap:var(--space-2);flex-wrap:wrap;min-width:0}
.bcard-date{font-size:var(--fs-base);font-weight:800;letter-spacing:.1px}
.bcard-id{font-size:var(--fs-xs);color:var(--sub);font-weight:600}
.pill{font-size:var(--fs-2xs);background:var(--surface-3);color:var(--ink-2);border-radius:var(--radius-sm);padding:2px var(--space-2);font-weight:700;white-space:nowrap}
.pill.newest{background:var(--brand-soft);color:var(--brand);border:1px solid color-mix(in srgb,var(--brand) 35%,transparent)}
.status{font-size:var(--fs-2xs);font-weight:800;border-radius:var(--radius-pill);padding:3px var(--space-3);white-space:nowrap;margin-left:auto}
.status.done{background:var(--info-soft);color:var(--info)}
.status.wait{background:var(--surface-3);color:var(--sub)}
.bcard-meta{width:100%;font-size:var(--fs-2xs);color:var(--muted);display:flex;gap:var(--space-3);flex-wrap:wrap}
.bcard-meta span+span:before{content:"· ";color:var(--muted)}
.bt-strip{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:1px;background:var(--line);border-bottom:1px solid var(--line)}
.bt-strip .cell{background:var(--surface);padding:var(--space-2) var(--space-4)}
.bt-strip .cell .v{font-size:var(--fs-md);font-weight:800;line-height:1.25;font-variant-numeric:tabular-nums}
.bt-strip .cell .v.blue{color:var(--brand)}.bt-strip .cell .v.red{color:var(--up)}
.bt-strip .cell .k{font-size:var(--fs-2xs);color:var(--sub);margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mini-bar{height:3px;background:var(--surface-3);border-radius:var(--radius-pill);margin-top:5px;overflow:hidden}
.mini-bar i{display:block;height:100%;border-radius:var(--radius-pill);background:var(--brand)}
.mini-bar i.red{background:var(--up)}
.bt-empty{padding:var(--space-2) var(--space-4);font-size:var(--fs-2xs);color:var(--sub);border-bottom:1px solid var(--line-2);background:var(--surface-2)}
.tbl-wrap{overflow-x:auto;flex:1}
table{width:100%;border-collapse:collapse;font-size:var(--fs-xs);min-width:0;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:6px var(--space-3);border-bottom:1px solid var(--line-2);white-space:nowrap}
th{color:var(--sub);font-weight:700;font-size:var(--fs-2xs);background:var(--surface-2);letter-spacing:.2px;position:sticky;top:0;z-index:1}
thead tr:first-child th{position:static}
.th-group th{text-align:center;letter-spacing:.6px;font-size:var(--fs-2xs);padding:5px var(--space-2)}
.th-group .grp-pred{background:var(--surface-3);color:var(--brand)}
.th-group .grp-verify{background:var(--info-soft);color:var(--info)}
.bt-col{background:color-mix(in srgb,var(--info-soft) 45%,var(--surface))!important;border-left:1px solid var(--line)}
table>tbody:last-child>tr:last-child td{border-bottom:none}
tbody tr{transition:background var(--t-fast)}
tbody tr:hover{background:var(--brand-soft)}
tbody tr.verified-row{background:var(--up-soft)}
tbody tr.verified-row td:first-child{box-shadow:inset 3px 0 0 var(--up)}
.c-no{color:var(--sub);font-weight:700}
.c-home{font-weight:700;color:var(--ink)}
.c-odds{font-weight:700;color:var(--ink)}
.c-smain,.c-tg{color:var(--ink-2)}
.score-main{font-weight:800;color:var(--ink);font-variant-numeric:tabular-nums}
.score-prob{display:inline-block;margin-left:4px;padding:1px 5px;border-radius:var(--radius-sm);background:var(--brand-soft);color:var(--brand);font-weight:700;font-size:var(--fs-2xs);font-variant-numeric:tabular-nums;white-space:nowrap}
.dir{font-weight:800}
.dir.win{color:var(--up)}.dir.lose{color:var(--down)}.dir.draw{color:var(--warn)}
.stars{color:var(--warn);font-size:var(--fs-xs);letter-spacing:.5px;white-space:nowrap}
.mini{font-size:var(--fs-2xs);color:var(--muted)}
.hit{color:var(--up);font-weight:800}.miss{color:var(--down);font-weight:800}.na{color:var(--muted)}
.mark{display:inline-block;min-width:20px;text-align:center;border-radius:var(--radius-sm);padding:0 4px;font-weight:800}
.mark.hit{background:var(--up-soft)}.mark.miss{background:var(--down-soft)}
.score-real{font-weight:800;color:var(--ink)}
/* 半全场预测与赛果 (与比分/赛果列同一语义样式) */
.c-hafu,.c-hafu-v{color:var(--ink-2)}
.hf-pred{font-weight:800;color:var(--ink)}
.hf-act{font-weight:800;color:var(--ink)}
.hf-half{color:var(--sub);font-weight:600}
.hf-sep{color:var(--muted);margin:0 3px}
/* 半全场详情 + 初赔信号 + 庄家意图 副行 */
tr.sig-row td{padding:0 var(--space-3) var(--space-2);border-bottom:1px solid var(--line-2);background:var(--surface-2)}
.sig-wrap{display:flex;flex-wrap:wrap;gap:var(--space-1) var(--space-5);align-items:flex-start;padding:6px var(--space-3);border-left:2px solid var(--line);background:var(--surface);font-size:var(--fs-2xs);color:var(--ink-2)}
.hf-row .sig-wrap,.score-row .sig-wrap,.tg-row .sig-wrap{border-left-color:var(--info)}
.tg-main-item b{color:var(--brand)}
.sig-block{display:flex;flex-wrap:wrap;align-items:center;gap:var(--space-2);min-width:0}
.sig-title{font-weight:800;color:var(--brand);background:var(--brand-soft);border-radius:var(--radius-sm);padding:1px 6px;white-space:nowrap}
.sig-item{display:inline-flex;align-items:center;gap:3px;white-space:nowrap}
.sig-k{color:var(--muted)}
.sig-item b{font-variant-numeric:tabular-nums;color:var(--ink)}
.arrow{color:var(--sub)}
.it-badge{font-weight:800;border-radius:var(--radius-sm);padding:1px var(--space-2);white-space:nowrap}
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
.more{display:block;margin:var(--space-4) auto 0;padding:var(--space-2) var(--space-8)}

/* ---------- 汇总面板 ---------- */
.bt-grid,.an-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:var(--space-3);margin-bottom:var(--space-4)}
.bt-kpi{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-3) var(--space-4);box-shadow:var(--shadow-xs);transition:transform var(--t-fast),box-shadow var(--t-fast)}
.bt-kpi:hover{transform:translateY(var(--lift));box-shadow:var(--shadow-sm)}
.bt-kpi .v{font-size:var(--fs-xl);font-weight:800;color:var(--brand);font-variant-numeric:tabular-nums;line-height:1.25}
.bt-kpi .v.pos{color:var(--up)}.bt-kpi .v.neg{color:var(--down)}
.bt-kpi .k{font-size:var(--fs-xs);color:var(--sub);margin-top:1px}
.panel{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-lg);padding:var(--space-4) var(--space-5);box-shadow:var(--shadow-xs);margin-bottom:var(--space-4)}
.panel-h{display:flex;align-items:center;gap:var(--space-3);flex-wrap:wrap;margin-bottom:var(--space-3)}
.panel-h .legend{margin-left:auto}
.chart-svg{width:100%;height:auto;display:block;min-width:620px}
.chart-scroll{overflow-x:auto}
.chart-svg .grid-l{stroke:var(--line);stroke-width:1}
.chart-svg .base-l{stroke:var(--warn);stroke-width:1;stroke-dasharray:5 4;opacity:.8}
.chart-svg .axis-t{fill:var(--muted);font-size:11px;font-family:inherit}
.chart-svg .bar-r{fill:var(--brand);opacity:.20}
.chart-svg .bar-r:hover{opacity:.45}
.chart-svg .line-rate{fill:none;stroke:var(--brand);stroke-width:2.5;stroke-linejoin:round;stroke-linecap:round}
.chart-svg .dot-rate{fill:var(--surface);stroke:var(--brand);stroke-width:2.5}
.bt-table{width:100%;min-width:600px}
.v2-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:var(--space-3)}
.v2-card{border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-4);background:var(--surface-2)}
.v2-card h4{font-size:var(--fs-sm);margin-bottom:var(--space-2);display:flex;align-items:center;gap:var(--space-2);flex-wrap:wrap}
.v2-row{display:flex;justify-content:space-between;font-size:var(--fs-xs);padding:var(--space-1) 0;border-bottom:1px dashed var(--line)}
.v2-row:last-child{border-bottom:none}
.chip-ok,.chip-no{display:inline-block;font-size:var(--fs-2xs);border-radius:var(--radius-sm);padding:2px var(--space-2);font-weight:700}
.chip-ok{background:var(--down-soft);color:var(--down)}
.chip-no{background:var(--warn-soft);color:var(--warn)}
.recheck-list{display:flex;gap:var(--space-2);flex-wrap:wrap}

/* ---------- 多维分析 ---------- */
.an-bar{display:flex;align-items:center;gap:var(--space-3);flex-wrap:wrap;margin-bottom:var(--space-3)}
.an-bar select{min-height:36px;padding:var(--space-1) var(--space-3);font-size:var(--fs-sm);font-weight:600}
.an-bar .tip{font-size:var(--fs-xs);color:var(--sub);margin-left:auto}
.bars{display:grid;gap:var(--space-2)}
.bar-row{display:grid;grid-template-columns:minmax(90px,170px) 1fr 116px;gap:var(--space-3);align-items:center;font-size:var(--fs-xs)}
.bar-row .bl{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ink-2);font-weight:600}
.bar-track{position:relative;height:14px;border-radius:var(--radius-sm);background:var(--surface-3);overflow:hidden}
.bar-track .ref{position:absolute;top:0;bottom:0;width:1px;background:var(--warn);opacity:.85;z-index:2}
.bar-fill{height:100%;border-radius:var(--radius-sm);background:linear-gradient(90deg,var(--brand-2),var(--brand));transition:width var(--t-normal),filter var(--t-fast)}
.bar-row:hover .bar-fill{filter:saturate(1.2) brightness(1.03)}
.bar-fill.low{background:linear-gradient(90deg,#f0abfc,var(--up))}
.bar-row .bv{text-align:right;font-variant-numeric:tabular-nums;color:var(--sub)}
.bar-row .bv b{color:var(--ink)}
.an-split{display:grid;grid-template-columns:minmax(300px,.85fr) minmax(0,1.15fr);gap:var(--space-4);align-items:start}
.db-note{font-size:var(--fs-xs);color:var(--sub);line-height:1.75;margin-top:var(--space-3)}

/* ---------- 数据库档案 ---------- */
.db-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:var(--space-3);margin-bottom:var(--space-3)}
.db-card{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-3) var(--space-4);box-shadow:var(--shadow-xs);transition:transform var(--t-fast),box-shadow var(--t-fast)}
.db-card:hover{transform:translateY(var(--lift));box-shadow:var(--shadow-sm)}
.db-card .t{font-size:var(--fs-xs);font-weight:700;display:flex;align-items:center;gap:var(--space-2)}
.db-card .t code{font-size:var(--fs-2xs);background:var(--brand-soft);color:var(--brand);border-radius:var(--radius-sm);padding:1px 6px;font-family:ui-monospace,Menlo,Consolas,monospace}
.db-card .n{font-size:var(--fs-lg);font-weight:800;color:var(--ink);margin-top:4px;font-variant-numeric:tabular-nums;line-height:1.2}
.db-card .d{font-size:var(--fs-2xs);color:var(--sub);margin-top:1px}
.db-layers{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:var(--space-3)}
.db-layer{border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-3) var(--space-4);background:var(--surface-2)}
.db-layer b{display:block;font-size:var(--fs-md);color:var(--brand);font-variant-numeric:tabular-nums}
.db-layer span{font-size:var(--fs-xs);color:var(--sub)}

.empty{text-align:center;color:var(--sub);padding:var(--space-8);font-size:var(--fs-sm);background:var(--surface);border:1px dashed var(--line);border-radius:var(--radius-md)}
.totop{position:fixed;right:var(--space-6);bottom:var(--space-6);width:40px;height:40px;border-radius:50%;border:1px solid var(--line);background:var(--surface);color:var(--brand);font-size:16px;font-weight:800;cursor:pointer;box-shadow:var(--shadow-sm);display:none;z-index:40;transition:transform var(--t-fast),box-shadow var(--t-fast),border-color var(--t-fast)}
.totop.show{display:block;animation:pop .3s var(--t-normal) backwards}
.totop:hover{transform:translateY(-2px);border-color:var(--brand);box-shadow:var(--shadow-md)}
@keyframes pop{from{opacity:0;transform:translateY(8px)}}
footer{text-align:center;color:var(--sub);font-size:var(--fs-2xs);padding:var(--space-6) 0 var(--space-8);border-top:1px solid var(--line);background:var(--surface)}

/* ---------- 加载态 ---------- */
.load-state{display:grid;place-items:center;min-height:56vh;padding:var(--space-8) 0}
.load-state[hidden]{display:none}
.load-card{width:100%;max-width:760px;text-align:center}
.load-spin{width:32px;height:32px;margin:0 auto var(--space-3);border:3px solid var(--line);border-top-color:var(--brand);border-radius:50%;animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.load-title{font-size:var(--fs-lg);font-weight:700;color:var(--ink)}
.load-sub{font-size:var(--fs-xs);color:var(--muted);margin-top:var(--space-1)}
.load-skel{display:grid;grid-template-columns:repeat(3,1fr);gap:var(--space-3);margin-top:var(--space-5)}
.load-skel span{height:104px;border-radius:var(--radius-md);background:linear-gradient(90deg,var(--surface-3) 25%,var(--surface-2) 50%,var(--surface-3) 75%);background-size:200% 100%;animation:shimmer 1.4s ease-in-out infinite}
@keyframes shimmer{to{background-position:-200% 0}}
.load-fail{padding:var(--space-6);border:1px solid var(--line);border-radius:var(--radius-lg);background:var(--surface)}
.load-fail p{font-size:var(--fs-sm);color:var(--muted);margin:var(--space-2) 0 var(--space-4)}

/* ---------- 响应式: 平板 ---------- */
@media(max-width:1100px){
  .kpis-lead{grid-template-columns:repeat(3,minmax(0,1fr))}
  .kpis-lead .kpi-hero{grid-column:1/-1}
  .kpis-play{grid-template-columns:repeat(2,minmax(0,1fr))}
  .an-split{grid-template-columns:minmax(0,1fr)}
  .db-grid{grid-template-columns:repeat(3,minmax(0,1fr))}
}
/* ---------- 响应式: 手机通用 ---------- */
@media(max-width:760px){
  html{scroll-padding-top:54px}
  .wrap{padding:0 var(--space-4)}
  .head-in{min-height:0;padding:var(--space-3) 0;gap:var(--space-2)}
  .head-main{flex:1 1 100%}
  h1{font-size:var(--fs-lg)}
  h1 .badge{font-size:10px}
  .head-sub{font-size:var(--fs-2xs)}
  .head-meta{width:100%;justify-content:space-between}
  .meta-chip{font-size:10px}
  .nav-in{flex-wrap:wrap;gap:0;padding:4px 0;min-height:0}
  .nav-links{order:1;width:100%;margin-left:0;flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;gap:2px}
  .nav-links::-webkit-scrollbar{display:none}
  .nav-links a{flex:none;white-space:nowrap;padding:5px var(--space-3);font-size:var(--fs-xs)}
  main{padding:var(--space-4) 0 var(--space-10)}
  .kpis{padding:var(--space-2)}
  .kpis-lead{grid-template-columns:repeat(2,minmax(0,1fr))}
  .kpis-lead .kpi:last-child{grid-column:1/-1}
  .kpi{padding:var(--space-2) var(--space-3)}
  .kpi .v{font-size:var(--fs-lg)}
  .kpi-hero .v{font-size:var(--fs-2xl)}
  .sec{margin:var(--space-8) 0 var(--space-2);font-size:var(--fs-md);gap:var(--space-2)}
  .sec small{flex-basis:100%;font-size:var(--fs-2xs)}
  .sec-rule{display:none}
  .toolbar{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:var(--space-2);padding:var(--space-2)}
  .toolbar .tb-group{display:contents}
  .tb-sep,.tb-label{display:none}
  input[type=search]{flex:none;grid-column:1/-1;min-width:0}
  .toolbar select{min-width:0;width:100%;padding:var(--space-2)}
  #q,#reset{grid-column:1/-1}
  input,select,button.btn{font-size:16px;min-height:44px}
  .hint{grid-column:1/-1;margin-left:0;text-align:right}
  .caliber-body{flex-direction:column;gap:var(--space-2)}
  .bcard-head{padding:var(--space-3);gap:var(--space-2)}
  .bcard-date{font-size:var(--fs-base)}
  .status{margin-left:0}
  .bcard-meta{gap:var(--space-2)}
  .bt-strip{grid-template-columns:repeat(3,minmax(0,1fr))}
  .bt-strip .cell{padding:var(--space-2) var(--space-3)}
  .bt-strip .cell .v{font-size:var(--fs-sm)}
  .bt-grid,.an-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:var(--space-2)}
  .bt-kpi{padding:var(--space-2) var(--space-3)}
  .bt-kpi .v{font-size:var(--fs-lg)}
  .panel{padding:var(--space-3)}
  .panel-h .legend{margin-left:0;width:100%}
  .chart-svg{min-width:540px}
  .bt-table{min-width:520px}
  .bar-row{grid-template-columns:minmax(0,1fr) auto;gap:4px var(--space-2)}
  .bar-row .bl{grid-column:1;grid-row:1}
  .bar-row .bv{grid-column:2;grid-row:1}
  .bar-track{grid-column:1/-1;grid-row:2}
  .an-bar .tip{margin-left:0;width:100%}
  .an-bar select{min-height:40px}
  .db-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:var(--space-2)}
  .db-card{padding:var(--space-2) var(--space-3)}
  .db-card .n{font-size:var(--fs-md)}
  .db-layers{grid-template-columns:repeat(auto-fit,minmax(140px,1fr))}
  .v2-grid{grid-template-columns:1fr}
  .more{width:100%;padding:var(--space-2);font-size:var(--fs-sm)}
  .totop{right:var(--space-3);bottom:calc(var(--space-3) + env(safe-area-inset-bottom,0px));width:38px;height:38px}
  footer{padding:var(--space-4) 0 calc(var(--space-6) + env(safe-area-inset-bottom,0px));line-height:1.7}
}
/* ---------- 手机端: 逐场结果改为分级卡片, 消除横向滚动 ---------- */
@media(max-width:680px){
  .bcard .tbl-wrap{overflow-x:visible;padding:var(--space-3);display:grid;gap:var(--space-3);background:var(--surface-2)}
  .bcard table,.bcard table tbody,.bcard table tr,.bcard table td{display:block;width:auto}
  .bcard table thead{display:none}
  .bcard table .match-body{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-md);box-shadow:var(--shadow-xs);overflow:hidden}
  .m-head{display:block;padding:var(--space-3);border-bottom:1px solid var(--line-2);background:linear-gradient(180deg,var(--surface-2),var(--surface))}
  .m-head-top{display:flex;align-items:center;gap:var(--space-2);flex-wrap:wrap;font-size:var(--fs-2xs);color:var(--sub)}
  .m-no{background:var(--brand);color:#fff;border-radius:var(--radius-sm);padding:1px 6px;font-weight:800;letter-spacing:.3px}
  .m-lg{font-weight:700}
  .m-vtag{margin-left:auto;background:var(--info-soft);color:var(--info);border-radius:var(--radius-sm);padding:1px 6px;font-weight:700}
  .m-vs{font-size:var(--fs-base);font-weight:700;line-height:1.4;margin-top:var(--space-2);overflow-wrap:anywhere}
  .m-key{display:flex;align-items:center;gap:var(--space-2);flex-wrap:wrap;margin-top:var(--space-2);font-size:var(--fs-xs)}
  .m-key .dir{padding:1px 8px;border-radius:var(--radius-sm);background:var(--surface-3)}
  .m-key .m-odd{font-weight:800;font-variant-numeric:tabular-nums}
  .bcard table .m-row{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:0;padding:var(--space-1) 0;font-size:0}
  .bcard table .m-row td{grid-column:span 3;display:flex;vertical-align:top;align-items:baseline;justify-content:space-between;gap:var(--space-2);padding:6px var(--space-3);border-bottom:1px dashed var(--line-2);white-space:normal;text-align:right;font-size:var(--fs-xs);overflow-wrap:anywhere}
  .bcard table .m-row td:nth-child(-n+4){display:none}
  .bcard table .m-row td.c-smain,.bcard table .m-row td.c-tg,.bcard table .m-row td.c-real,
  .bcard table .m-row td.c-hafu,.bcard table .m-row td.c-hafu-v,
  .bcard table .m-row td.c-tg-v{grid-column:span 6}
  .bcard table .m-row td.c-had,.bcard table .m-row td.c-hhad,.bcard table .m-row td.c-score{grid-column:span 2;justify-content:center;gap:4px;padding:6px 4px}
  .bcard table .m-row td::before{content:attr(data-label);margin-right:auto;flex:none;font-size:var(--fs-2xs);color:var(--muted);font-weight:600;white-space:nowrap;text-align:left}
  .bcard table .m-row td.c-had::before,.bcard table .m-row td.c-hhad::before,.bcard table .m-row td.c-score::before{display:none}
  .bcard table .m-row td.c-had::after,.bcard table .m-row td.c-hhad::after,.bcard table .m-row td.c-score::after{content:attr(data-label);font-size:10px;color:var(--muted);font-weight:600}
  .bcard table .m-row td.c-had{padding-left:var(--space-3)}
  .bcard table .m-row td.c-score{padding-right:var(--space-3)}
  .bcard table tbody tr:hover{background:transparent}
  .bcard table .m-row.verified-row{background:var(--up-soft)}
  .bcard table .m-row.verified-row td:first-child{box-shadow:none}
  .bcard table tr.sig-row td{padding:0;border-top:1px dashed var(--line);border-bottom:none;background:var(--surface-2)}
  .bcard table .sig-wrap{display:flex;flex-direction:column;gap:var(--space-2);padding:var(--space-2) var(--space-3);border-left:none;background:var(--surface-2);overflow-wrap:anywhere}
  .bcard table .sig-block{gap:var(--space-2);min-width:0;max-width:100%}
  .bcard table .sig-item,.bcard table .sig-note,.bcard table .sig-wrap .mini{white-space:normal}
}
@media(max-width:480px){
  h1{font-size:var(--fs-md)}
  .kpi .v{font-size:var(--fs-base)}
  .kpi-hero .v{font-size:var(--fs-xl)}
  .bt-strip .cell .v{font-size:var(--fs-base)}
}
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
  var STAR_SCORE={'½':0.5,'★':1,'★½':1.5,'★★':2,'★★½':2.5,'★★★':3,'★★★½':3.5,'★★★★':4,'★★★★½':4.5,'★★★★★':5};
  function stars(c){
    var raw=String(c==null?'':c).trim();
    if(STAR_SCORE[raw]==null)return '<span class="na">星级缺失</span>';
    return '<span class="stars">'+esc(raw)+'</span>';
  }
  function num(v,d){if(v==null||v==='')return '-';var n=Number(v);if(!isFinite(n))return '-';return n.toFixed(d==null?1:d)}
  function fmtN(n){return (n||0).toLocaleString('zh-CN')}
  function debounce(fn,ms){var t;return function(){var a=arguments,c=this;clearTimeout(t);t=setTimeout(function(){fn.apply(c,a)},ms)}}
  function pct(v){if(v==null||v==='')return null;var n=Number(v);if(!isFinite(n))return null;return Math.max(0,Math.min(100,n))}
  function scoreProb(v){
    if(v==null||v==='')return '';
    var n=Number(v);
    if(!isFinite(n)||n<=0||n>100)return '';
    return n.toFixed(1)+'%';
  }
  function scorePred(m){
    var s=(m.scoreMain||'').trim(),p=scoreProb(m.scoreProb);
    if(!s||!/^\d+-\d+$/.test(s))return '<span class="na">—</span>';
    return '<b class="score-main">'+esc(s)+'</b>'+(p?' <span class="score-prob">'+esc(p)+'</span>':'');
  }
  function scorePill(m){
    var s=(m.scoreMain||'').trim(),p=scoreProb(m.scoreProb);
    return (s&&/^\d+-\d+$/.test(s))?'<span class="pill">比分 '+esc(s)+(p?' <b>'+esc(p)+'</b>':'')+'</span>':'';
  }
  var COLS=['编号','联赛','对阵','胜平负','赔率','信心','概率','让球','比分','总进球','半全场',
            '实际赛果','HAD','HHAD','比分','半全场','总进球'];
  var CLS=['c-no','c-league','c-vs','c-dir','c-odds','c-conf','c-prob','c-handicap',
           'c-smain','c-tg','c-hafu','c-real','c-had','c-hhad','c-score','c-hafu-v','c-tg-v'];
  function sigNum(v,d){if(v==null||v==='')return '-';var n=Number(v);if(!isFinite(n))return '-';return String(Number(n.toFixed(d==null?2:d)))}
  function goalLine(v){if(v==null||v==='')return '-';var n=Number(v);if(!isFinite(n)||Math.abs(n)<0.25||Math.abs(n)>15)return '-';return sigNum(Math.abs(n),2)}
  var TG_BUCKETS=['0','1','2','3','4','5','6','7+'];
  function validTg(v){var s=String(v==null?'':v).trim();var m=s.match(/^(\d+\+?)球/);return (m&&TG_BUCKETS.indexOf(m[1])>=0)?s:''}
  function tgBucket(v){var s=validTg(v);return s?s.match(/^(\d+\+?)球/)[1]:''}
  /* 总进球: 球标识与概率一一对应 (主推 '3球(24.1%)' / tgProb, 分布 tgProbs / tgTop3) */
  function tgLabel(v){
    var m=String(v==null?'':v).trim().match(/^(\d+\+?)球/);
    return (m&&TG_BUCKETS.indexOf(m[1])>=0)?m[1]+'球':'';
  }
  function tgProbPct(v){
    if(typeof v==='number')return scoreProb(v);
    var m=String(v==null?'':v).match(/\((\d+(?:\.\d+)?)%\)/);
    return m?scoreProb(m[1]):'';
  }
  function tgPred(m){
    var lab=tgLabel(m.tgMain),p=tgProbPct(m.tgProb!=null?m.tgProb:m.tgMain);
    if(!lab)return '<span class="na">—</span>';
    return '<b class="score-main">'+esc(lab)+'</b>'+(p?' <span class="score-prob">'+esc(p)+'</span>':'');
  }
  function tgPill(m){
    var lab=tgLabel(m.tgMain),p=tgProbPct(m.tgProb!=null?m.tgProb:m.tgMain);
    return lab?'<span class="pill">总进球 '+esc(lab)+(p?' <b>'+esc(p)+'</b>':'')+'</span>':'';
  }
  function tgResult(v){
    var act=v.actualTg||'';
    if(!act)return '<span class="na">—</span>';
    var hit=v.tgHit==null?'na':(v.tgHit>=1?'hit':'miss');
    var pred=v.predTg?tgLabel(v.predTg):'',pp=v.predTg?tgProbPct(v.predTg):'';
    return '<span class="mark '+hit+'">'+(v.tgHit==null?'—':(v.tgHit>=1?'✓':'✗'))+'</span> '+
      '<b class="tg-act">'+esc(act)+'球</b>'+
      (pred?'<span class="mini">推 '+esc(pred)+(pp?' '+esc(pp):'')+'</span>':'');
  }
  function tgRow(m){
    var map={},main=tgLabel(m.tgMain);
    if(m.tgProbs&&typeof m.tgProbs==='object'){
      Object.keys(m.tgProbs).forEach(function(k){
        var lab=tgLabel(k),p=scoreProb(m.tgProbs[k]);
        if(lab&&p)map[lab]=p;
      });
    }
    if(m.tgTop3)String(m.tgTop3).split(/\s+/).forEach(function(seg){
      var q=seg.match(/^(\d+\+?球):(\d+(?:\.\d+)?)%$/);
      if(q&&tgLabel(q[1]))map[q[1]]=scoreProb(q[2]);
    });
    if(main){
      var mp=tgProbPct(m.tgProb!=null?m.tgProb:m.tgMain);
      if(mp)map[main]=mp;
    }
    var keys=Object.keys(map);
    if(!keys.length)return '';
    keys.sort(function(a,b){return TG_BUCKETS.indexOf(tgBucket(a))-TG_BUCKETS.indexOf(tgBucket(b))});
    var parts=keys.map(function(k){
      return '<span class="sig-item'+(k===main?' tg-main-item':'')+'">'+
        '<span class="sig-k">'+esc(k)+'</span><b>'+esc(map[k])+'</b></span>';
    });
    /* 与「半全场预测」同构: 预测主推 + Top3 排名 */
    var predParts=[];
    if(main){
      var mp=tgProbPct(m.tgProb!=null?m.tgProb:m.tgMain);
      predParts.push('<span class="sig-item"><span class="sig-k">预测主推</span><b>'+
        esc(main)+(mp?'('+esc(mp)+')':'')+'</b></span>');
    }
    if(m.tgTop3)predParts.push('<span class="sig-item"><span class="sig-k">Top3</span><b>'+esc(m.tgTop3)+'</b></span>');
    var blocks=[];
    if(predParts.length)blocks.push('<div class="sig-block"><span class="sig-title">总进球预测</span>'+predParts.join('')+'</div>');
    blocks.push('<div class="sig-block"><span class="sig-title">总进球概率</span>'+parts.join('')+'</div>');
    return '<tr class="sig-row tg-row"><td colspan="17"><div class="sig-wrap">'+blocks.join('')+'</div></td></tr>'
  }
  /* 与「半全场预测」同构的比分预测块: 预测主推 + Top3 排名 */
  function scoreRow(m){
    if(!m.scoreMain&&!m.scoreTop3)return '';
    var parts=[],p=scoreProb(m.scoreProb);
    if(m.scoreMain)parts.push('<span class="sig-item"><span class="sig-k">预测主推</span><b>'+
      esc(m.scoreMain)+(p?'('+esc(p)+')':'')+'</b></span>');
    if(m.scoreTop3)parts.push('<span class="sig-item"><span class="sig-k">Top3</span><b>'+esc(m.scoreTop3)+'</b></span>');
    return '<tr class="sig-row score-row"><td colspan="17"><div class="sig-wrap">'+
      '<div class="sig-block"><span class="sig-title">比分预测</span>'+parts.join('')+'</div></div></td></tr>'
  }
  function hcap(v){if(v==null)return '-';var n=Number(v);if(!isFinite(n))return '-';if(n===0)return '平手';return n<0?'主让'+sigNum(-n,2):'主受让'+sigNum(n,2)}
  /* 让球 (HHAD): 方向 + 盘口 + 让球胜/平/负三项概率 (HHAD.p), 与 HAD 概率列同格式 */
  function hhadPred(m){
    var p=String(m.hhadP||'').trim();
    return esc(m.hhadDir||'-')+
      (m.hhadHandicap!=null?' <span class="mini">'+num(m.hhadHandicap,1)+'</span>':'')+
      (p?' <span class="mini">'+esc(p)+'</span>':'');
  }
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
        parts.push('<span class="sig-item"><span class="sig-k">大小球盘口</span><b>'+esc(goalLine(ini.dx_init))+'</b><span class="arrow">→</span><b>'+esc(goalLine(ini.dx_now))+'</b></span>');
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
    return '<tr class="sig-row"><td colspan="17"><div class="sig-wrap">'+blocks.join('')+'</div></td></tr>'
  }
  function hfPred(m){
    if(!m.hfMain)return '<span class="na">—</span>';
    var p=String(m.hfMain).match(/^(.+?)\(([^)]+)\)$/);
    return p?'<span class="hf-pred">'+esc(p[1])+'</span> <span class="mini">'+esc(p[2])+'</span>':esc(m.hfMain);
  }
  function hfResult(v){
    if(!v||!v.hfActual)return '<span class="na">—</span>';
    var half=(v.hh!=null&&v.ah!=null)?'<span class="hf-half">半 '+num(v.hh,0)+':'+num(v.ah,0)+'</span>':'';
    var full=(v.hs!=null&&v.as!=null)?'<span class="score-real">全 '+num(v.hs,0)+':'+num(v.as,0)+'</span>':'';
    var mk=v.hfHit==null?'<span class="mark na">—</span>':
      '<span class="mark '+(v.hfHit>=1?'hit':'miss')+'">'+(v.hfHit>=1?'✓':'✗')+'</span>';
    return '<span class="hf-act">'+esc(v.hfActual)+'</span> '+mk+
      ((half||full)?' <span class="mini">'+half+(half&&full?'<span class="hf-sep"> · </span>':'')+full+'</span>':'');
  }
  function hafuRow(m){
    var v=m.verify||{},blocks=[];
    if(m.hfMain||m.hfTop3){
      var parts=[];
      if(m.hfMain)parts.push('<span class="sig-item"><span class="sig-k">预测主推</span><b>'+esc(m.hfMain)+'</b></span>');
      if(m.hfTop3)parts.push('<span class="sig-item"><span class="sig-k">Top3</span><b>'+esc(m.hfTop3)+'</b></span>');
      var src=[m.hfRecalibrated?'λ重校准':null,m.hfMarketUsed?'市场融合':null,
               m.hfTransitionUsed?'HT→FT转移':null,
               m.hfHtRatioSource?'半场比来源:'+m.hfHtRatioSource:null].filter(Boolean).join(' · ');
      if(src)parts.push('<span class="sig-item mini">'+esc(src)+'</span>');
      blocks.push('<div class="sig-block"><span class="sig-title">半全场预测</span>'+parts.join('')+'</div>');
    }
    if(v.hfActual||(v.hh!=null&&v.ah!=null)){
      var parts2=[];
      if(v.hh!=null&&v.ah!=null)parts2.push('<span class="sig-item"><span class="sig-k">半场比分</span><b>'+num(v.hh,0)+' : '+num(v.ah,0)+'</b></span>');
      if(v.hs!=null&&v.as!=null)parts2.push('<span class="sig-item"><span class="sig-k">全场比分</span><b>'+num(v.hs,0)+' : '+num(v.as,0)+'</b></span>');
      if(v.hfActual)parts2.push('<span class="sig-item"><span class="sig-k">半全场</span><b>'+esc(v.hfActual)+'</b></span>');
      if(v.hfPred)parts2.push('<span class="sig-item"><span class="sig-k">赛前主推</span><b>'+esc(v.hfPred)+'</b></span>');
      if(v.hfHit!=null)parts2.push('<span class="sig-item"><span class="sig-k">命中</span><span class="mark '+(v.hfHit>=1?'hit':'miss')+'">'+(v.hfHit>=1?'✓':'✗')+'</span></span>');
      blocks.push('<div class="sig-block"><span class="sig-title">半全场赛果</span>'+parts2.join('')+'</div>');
    }
    return blocks.length?'<tr class="sig-row hf-row"><td colspan="17"><div class="sig-wrap">'+blocks.join('')+'</div></td></tr>':''
  }
  function matchRows(list,batchId){
    var head='<thead><tr class="th-group"><th colspan="10" class="grp-pred" scope="colgroup">预测结果</th>'+
      '<th colspan="7" class="grp-verify" scope="colgroup">回测验证</th></tr><tr>'+
      COLS.map(function(c,i){return '<th scope="col"'+(i>=10?' class="bt-col"':'')+'>'+c+'</th>'}).join('')+'</tr></thead>';
    function td(i,content,label){return '<td class="'+CLS[i]+'" data-label="'+(label||COLS[i])+'">'+content+'</td>'}
    var body=list.map(function(m){
      var v=m.verify||{};
      var real=(v.hs!=null&&v.as!=null)?'<span class="score-real">'+num(v.hs,0)+' : '+num(v.as,0)+'</span> <span class="mini">'+esc(v.hadResult||'')+'</span>':'<span class="na">—</span>';
      var mhead='<tr class="m-head"><td colspan="17">'+
        '<div class="m-head-top"><span class="m-no">'+esc(m.no)+'</span><span class="m-lg">'+esc(m.league)+'</span>'+
        (m.verify?'<span class="m-vtag">已验证</span>':'')+'</div>'+
        '<div class="m-vs"><b>'+esc(m.home)+'</b> vs '+esc(m.away)+'</div>'+
        '<div class="m-key"><span class="dir '+dirCls(m.hadDir)+'">'+esc(m.hadDir||'-')+'</span>'+
        '<span class="m-odd">'+(m.hadOdds==null?'-':esc(m.hadOdds))+'</span>'+
        '<span class="pill">信心 '+stars(m.conf)+'</span>'+
        (m.hhadDir?'<span class="pill">'+esc(m.hhadDir)+(m.hhadP?' <b>'+esc(m.hhadP)+'</b>':'')+'</span>':'')+
        (m.hhadConf?'<span class="pill">让球信心 '+stars(m.hhadConf)+'</span>':'')+
        scorePill(m)+
        tgPill(m)+
        (m.hfMain?'<span class="pill">半全场 '+esc(m.hfMain)+'</span>':'')+'</div></td></tr>';
      var row='<tr class="m-row'+(m.verify?' verified-row':'')+'">'+
        td(0,esc(m.no))+td(1,esc(m.league))+td(2,'<b class="c-home">'+esc(m.home)+'</b> vs '+esc(m.away))+
        td(3,'<span class="dir '+dirCls(m.hadDir)+'">'+esc(m.hadDir||'-')+'</span>')+
        td(4,esc(m.hadOdds==null?'-':m.hadOdds))+td(5,stars(m.conf))+
        td(6,'<span class="mini">'+esc(m.hadP||'-')+'</span>')+
        td(7,hhadPred(m))+
        td(8,scorePred(m),'比分')+
        td(9,tgPred(m)+(m.totalExpected!=null&&m.totalExpected>0&&m.totalExpected<=15?' <span class="mini">'+num(m.totalExpected,1)+'</span>':''))+
        td(10,hfPred(m))+
        td(11,real,'实际赛果')+
        td(12,'<span class="mark '+(v.hadHit==null?'na':(v.hadHit>=1?'hit':'miss'))+'">'+(v.hadHit==null?'—':(v.hadHit>=1?'✓':'✗'))+'</span>')+
        td(13,'<span class="mark '+(v.hhadHit==null?'na':(v.hhadHit>=1?'hit':'miss'))+'">'+(v.hhadHit==null?'—':(v.hhadHit>=1?'✓':'✗'))+'</span>')+
        td(14,'<span class="mark '+(v.scoreHit==null?'na':(v.scoreHit>=1?'hit':'miss'))+'">'+(v.scoreHit==null?'—':(v.scoreHit>=1?'✓':'✗'))+'</span>')+
        td(15,hfResult(v),'半全场结果')+
        td(16,tgResult(v),'总进球结果')+'</tr>';
      return '<tbody class="match-body">'+mhead+row+scoreRow(m)+tgRow(m)+hafuRow(m)+intentRow(m)+'</tbody>'
    }).join('');
    return '<table><caption class="sr-only">'+esc(batchId||'批次')+' 的逐场预测结果与回测验证明细, 共 '+list.length+' 场, 17 列</caption>'+
      head+body+'</table>'
  }
  function btStrip(bt){
    if(!bt||!bt.verified)return '<div class="bt-empty">该批次暂无逐场验证数据（赛果未回写 / 待验证）</div>';
    function cell(v,cls,k,bar){var bp=bar==null?null:pct(bar);return '<div class="cell"><div class="v '+cls+'">'+(v==null?'-':v)+'</div><div class="k">'+k+'</div>'+
      (bp==null?'':'<div class="mini-bar"><i class="'+cls+'" style="width:'+bp+'%"></i></div>')+'</div>'}
    return '<div class="bt-strip">'+
      cell(bt.verified+'/'+bt.total,'blue','已验证场次',bt.verified/bt.total*100)+
      cell(num(bt.hadRate)+'%','red','HAD命中率',bt.hadRate)+
      cell(num(bt.hhadRate)+'%','red','HHAD命中率',bt.hhadRate)+
      cell(num(bt.scoreRate)+'%','red','比分命中率',bt.scoreRate)+
      cell(num(bt.hfRate)+'%','red','半全场命中率',bt.hfRate)+
      cell(num(bt.tgRate)+'%','red','总进球命中率',bt.tgRate)+
      cell(num(bt.avgRps,3),'blue','平均RPS',Math.max(0,100-(bt.avgRps||0)*160))+'</div>'
  }
  function currentTg(){
    var el=document.getElementById('tg');
    return el?tgBucket(el.value):'';
  }
  function filterTg(list){
    var tg=currentTg();
    if(!tg)return list||[];
    return (list||[]).filter(function(m){return tgBucket(m.tgMain)===tg});
  }
  function renderCard(b){
    var s=b.stats||{},bt=b.backtest||{},done=bt.verified>0;
    var shown=filterTg(b.matches||[]),filtered=shown.length!==(b.matches||[]).length;
    var head='<div class="bcard-head"><div class="bcard-title">'+
      '<span class="bcard-date">'+esc(b.matchDate||b.id)+'</span>'+
      '<span class="bcard-id">批次 '+esc(b.id)+'</span>'+
      (b.id===LATEST_ID?'<span class="pill newest">最新一期</span>':'')+
      '<span class="pill">'+s.count+' 场</span>'+
      (filtered?'<span class="pill">总进球筛选后 '+shown.length+' 场</span>':'')+
      '<span class="pill">'+s.leagues+' 联赛</span>'+
      (s.singles?'<span class="pill">'+s.singles+' 单关</span>':'')+
      '<span class="status '+(done?'done':'wait')+'">'+(done?'已回测 '+bt.verified+' 场':'待验证')+'</span></div>'+
      '<div class="bcard-meta"><span>文件 '+esc(b.file)+'</span>'+
      (b.savedAt?'<span>生成 '+esc(b.savedAt)+'</span>':'')+
      (done?'<span>命中 '+bt.hits+' 场</span>':'')+'</div></div>';
    return '<article class="bcard">'+head+btStrip(bt)+
      '<div class="tbl-wrap" tabindex="0" role="region" aria-label="'+esc(b.id)+' 逐场预测与回测明细, 可横向滚动">'+
      matchRows(shown,b.id)+'</div></article>'
  }
  function currentList(){
    var qEl=document.getElementById('q'),lEl=document.getElementById('league'),
        sEl=document.getElementById('status'),oEl=document.getElementById('order');
    var q=(qEl.value||'').trim().toLowerCase();
    var league=lEl.value,st=sEl.value,order=oEl.value,tg=currentTg();
    var active=Boolean(q||league||st||tg||order!=='newest');
    var btn=document.getElementById('reset');
    if(btn)btn.disabled=!active;
    var arr=batches.filter(function(b){
      if(league&&!(b.matches||[]).some(function(m){return m.league===league}))return false;
      if(tg&&!filterTg(b.matches||[]).length)return false;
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
    }else if(order==='rate'){
      arr=arr.slice().sort(function(a,b){
        var va=(a.backtest&&a.backtest.hadRate!=null?a.backtest.hadRate:-1),
            vb=(b.backtest&&b.backtest.hadRate!=null?b.backtest.hadRate:-1);
        if(vb!==va)return vb-va;
        return (b.matchDate||b.id||'').localeCompare(a.matchDate||a.id||'')
      })
    }
    return arr
  }
  function apply(reset,appendOnly){
    if(!checkTg())return false;
    if(reset)shownCount=PAGE;
    var arr=currentList(),box=document.getElementById('batches');
    if(!arr.length){box.innerHTML='<div class="empty">没有匹配的批次，可调整筛选条件或清空筛选</div>'}
    else if(appendOnly&&box.querySelector('.bcard')){
      var prev=box.querySelectorAll('.bcard').length;
      var add=arr.slice(prev,shownCount).map(renderCard).join('');
      if(add)box.insertAdjacentHTML('beforeend',add)
    }
    else{box.innerHTML=arr.slice(0,shownCount).map(renderCard).join('')}
    var more=document.getElementById('more');
    if(more){more.style.display=shownCount<arr.length?'block':'none';more.textContent='加载更多 ('+Math.min(PAGE,arr.length-shownCount)+' / 剩余 '+(arr.length-shownCount)+')'}
    var cnt=arr.slice(0,shownCount).reduce(function(n,b){return n+filterTg(b.matches||[]).length},0);
    document.getElementById('shown').textContent='显示 '+Math.min(shownCount,arr.length)+' / '+arr.length+' 个批次 · '+cnt+' 场'
    return true
  }
  function trendSvg(trend){
    var W=960,H=250,L=44,R=48,T=26,B=38,pw=W-L-R,ph=H-T-B;
    var maxN=Math.max.apply(null,trend.map(function(v){return v.has_pred||0}).concat([1]));
    var maxRate=Math.min(100,Math.max.apply(null,trend.map(function(v){return v.had_rate||0}).concat([60])));
    var rateTop=Math.min(100,Math.ceil((maxRate+6)/10)*10);
    var x=function(i){return L+(trend.length<2?pw/2:i*pw/(trend.length-1))};
    var bw=Math.max(8,Math.min(26,pw/trend.length*.52));
    var yRate=function(v){var pv=pct(v);return pv==null?T+ph:T+ph-(pv/rateTop)*ph};
    var yN=function(v){return T+ph-(v/maxN)*ph*.65};
    var s='<div class="chart-scroll"><svg class="chart-svg" viewBox="0 0 '+W+' '+H+'" role="img" aria-label="近 '+trend.length+' 个验证日的场次与 HAD 命中率趋势复合图, 具体数值见下方明细表">';
    [0,25,50,75,100].forEach(function(p){
      var yy=T+ph-(p/100)*ph;
      s+='<line class="grid-l" x1="'+L+'" y1="'+yy.toFixed(1)+'" x2="'+(W-R)+'" y2="'+yy.toFixed(1)+'"/>';
      s+='<text class="axis-t" x="'+(L-8)+'" y="'+(yy+4).toFixed(1)+'" text-anchor="end">'+Math.round(p/100*rateTop)+'%</text>';
    });
    var y60=yRate(60);
    s+='<line class="base-l" x1="'+L+'" y1="'+y60.toFixed(1)+'" x2="'+(W-R)+'" y2="'+y60.toFixed(1)+'"/>';
    s+='<text class="axis-t" x="'+(W-R+6)+'" y="'+(y60+4).toFixed(1)+'" fill="var(--warn)">60% 线</text>';
    trend.forEach(function(v,i){
      var cx=x(i),bh=T+ph-yN(v.has_pred||0);
      s+='<rect class="bar-r" x="'+(cx-bw/2).toFixed(1)+'" y="'+(T+ph-bh).toFixed(1)+'" width="'+bw.toFixed(1)+'" height="'+bh.toFixed(1)+'" rx="3"><title>'+esc(v.date)+' · '+v.has_pred+' 场</title></rect>';
      if(i%(Math.ceil(trend.length/9))===0||i===trend.length-1)
        s+='<text class="axis-t" x="'+cx.toFixed(1)+'" y="'+(H-12)+'" text-anchor="middle">'+esc((v.date||'').slice(5))+'</text>';
    });
    s+='<path class="line-rate" d="'+trend.map(function(v,i){return (i?'L':'M')+x(i).toFixed(1)+' '+yRate(v.had_rate||0).toFixed(1)}).join(' ')+'"/>';
    trend.forEach(function(v,i){
      var cx=x(i);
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
      '<div class="bt-kpi"><div class="v">'+num(vs.avg_brier,3)+'</div><div class="k">平均 Brier</div></div>'+
      '</div>';
    var trend=(bt.verify||[]).slice(0,20).reverse();
    if(trend.length){
      h+='<div class="panel"><div class="panel-h"><div class="sub-h">胜平负命中率趋势'+
        '<div class="legend"><span><i class="line" style="background:var(--brand)"></i>HAD 命中率</span>'+
        '<span><i style="background:var(--brand);opacity:.25"></i>验证场次</span></div></div></div>'+
        trendSvg(trend)+'</div>';
      h+='<div class="panel"><div class="panel-h"><div class="sub-h">验证明细<div class="legend">近 20 个验证日</div></div></div>'+
        '<div class="tbl-wrap" tabindex="0" role="region" aria-label="近 20 批验证明细, 可横向滚动">'+
        '<table class="bt-table"><caption class="sr-only">近 20 批验证明细</caption><thead><tr>'+
        '<th scope="col">验证日</th><th scope="col">场次</th><th scope="col">HAD命中</th><th scope="col">HHAD命中</th>'+
        '<th scope="col">RPS</th><th scope="col">主推命中</th></tr></thead><tbody>'+
        (bt.verify||[]).slice(0,20).map(function(v){
          return '<tr><td>'+esc(v.date)+'</td><td>'+v.has_pred+'</td><td>'+num(v.had_rate)+'%</td>'+
            '<td>'+num(v.hhad_rate)+'%</td>'+
            '<td>'+num(v.rps,3)+'</td><td>'+num(v.primary_rate)+'%</td></tr>'
        }).join('')+'</tbody></table></div></div>';
    }
    if((bt.v2||[]).length){
      h+='<div class="panel-h" style="margin:var(--space-6) 0 var(--space-3)"><div class="sub-h">V2 时间外回测'+
        '<div class="legend">市场基线 vs 影子模型</div></div></div><div class="v2-grid">'+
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
      h+='<div class="panel"><div class="panel-h"><div class="sub-h">定期复查'+
        '<div class="legend">'+(bt.recheck_generated?esc(bt.recheck_generated):'')+'</div></div></div>'+
        '<div class="recheck-list">'+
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
      ['维度','场次','HAD命中','HHAD命中','比分命中','平均RPS'].map(function(c){
        return '<th scope="col">'+c+'</th>'}).join('')+'</tr></thead>';
    var body=rows.map(function(r){
      return '<tr><td><b>'+esc(r.dim)+'</b></td><td>'+fmtN(r.n)+'</td>'+
        '<td>'+num(r.had_rate)+'%</td><td>'+num(r.hhad_rate)+'%</td>'+
        '<td>'+num(r.score_rate)+'%</td>'+
        '<td>'+num(r.avg_rps,4)+'</td></tr>'
    }).join('');
    return '<div class="tbl-wrap" tabindex="0" role="region" aria-label="'+esc(d.label||'维度')+' 聚合明细, 可横向滚动">'+
      '<table class="bt-table"><caption class="sr-only">'+esc(d.label||'维度')+
      ' 维度下的命中率与 RPS 聚合, 共 '+rows.length+' 组</caption>'+head+'<tbody>'+body+'</tbody></table></div>'
  }
  function renderAnalytics(a){
    var box=document.getElementById('analytics');
    if(!a||!a.available){box.innerHTML='<div class="empty">暂无 DuckDB 分析数据（可选分析层未运行或 duckdb 未安装，门户与回测数据不受影响）</div>';return}
    var ov=a.overview||{},dims=a.dimensions||{},keys=Object.keys(dims);
    var h='<div class="an-grid">'+
      '<div class="bt-kpi"><div class="v">'+fmtN(ov.n)+'</div><div class="k">关联验证场次</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(ov.had_rate)+'%</div><div class="k">HAD 命中率</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(ov.hhad_rate)+'%</div><div class="k">HHAD 命中率</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(ov.avg_rps,4)+'</div><div class="k">平均 RPS</div></div>'+
      '</div>';
    if(keys.length){
      h+='<div class="panel"><div class="an-bar"><h3 class="sub-h">维度聚合</h3>'+
        '<select id="an-dim" aria-label="选择分析维度">'+keys.map(function(k){
          return '<option value="'+esc(k)+'">'+esc((dims[k]||{}).label||k)+'</option>'}).join('')+
        '</select><span class="tip" id="an-dim-tip"></span></div>'+
        '<div class="an-split"><div id="an-dim-chart"></div><div id="an-dim-body"></div></div></div>';
    }
    var trend=a.trend||[];
    if(trend.length){
      h+='<div class="panel"><div class="an-bar"><h3 class="sub-h">按验证日趋势</h3>'+
        '<span class="tip">近 '+Math.min(trend.length,20)+' 个验证日 · 窗口聚合</span></div>'+
        '<div class="tbl-wrap" tabindex="0" role="region" aria-label="按验证日的多维聚合趋势, 可横向滚动">'+
        '<table class="bt-table"><caption class="sr-only">按验证日的命中率与 RPS 趋势, 共 '+trend.length+' 个日期</caption>'+
        '<thead><tr><th scope="col">验证日</th><th scope="col">场次</th><th scope="col">HAD命中</th>'+
        '<th scope="col">HHAD命中</th><th scope="col">比分命中</th>'+
        '<th scope="col">平均RPS</th></tr></thead><tbody>'+
        trend.slice(0,20).map(function(r){
          return '<tr><td>'+esc(r.date)+'</td><td>'+fmtN(r.n)+'</td><td>'+num(r.had_rate)+'%</td>'+
            '<td>'+num(r.hhad_rate)+'%</td><td>'+num(r.score_rate)+'%</td>'+
            '<td>'+num(r.avg_rps,4)+'</td></tr>'
        }).join('')+'</tbody></table></div></div>';
    }
    h+='<div class="db-note">分析引擎 <b>'+esc(a.engine||'duckdb')+'</b> 只读 '+
      esc(a.source||'portal.db')+' 做多表 JOIN 聚合 (联赛 / 方向 / 难度 / 数据质量 × 命中率 · RPS), '+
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
      batches:'预测批次主表',matches:'全量场次预测明细',
      v2_backtest:'V2 时间外回测结果',recheck:'定期复查四步结论',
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

  /* 字段口径: 全站只渲染一次, 不在每张批次卡片重复 */
  var caliberBox=document.getElementById('caliber-body');
  if(caliberBox)caliberBox.innerHTML=
    '<span>每场含 <b>胜平负 / 让球 / 比分 / 总进球(0~7+) / 半全场</b> 预测；主列比分仅展示 <b>推荐概率最高的 1 组及对应概率</b>（如 1-1 · 11.2%），总进球主推仅允许 <b>0球~6球 / 7+球</b>，越界显示 <b>—</b>；每个 <b>球档旁均显示对应概率</b>（如 3球 · 24.1%），明细行按 0~7+ 逐档列出概率；<b>比分 / 总进球 / 半全场</b> 明细块统一按「预测主推 + Top3」排列</span>'+
    '<span>信心口径: <b>HAD 为 SWOT 融合后 (post_swot), 让球为融合前 (pre_swot)</b></span>'+
    '<span>信号行: <b>初赔(欧赔/亚盘/大小球盘口) → 即时 · 庄家意图档位</b>；半全场预测块来源含 <b>λ重校准</b>（λ 与赔率方向冲突重分配提示）、市场融合、HT→FT转移、半场比来源</span>'+
    '<span>回测列: <b>实际赛果 · HAD/HHAD/比分/半全场/总进球命中</b>, 总进球按 0~7+ 档位判定</span>'+
    '<span>总览口径: <b>让球胜平负(HHAD) / 比分(CRS) / 总进球(TTG) / 半全场(HAFU)</b> 的平均命中率与平均 HAD 命中率同源同口径, 按验证日命中率算术平均, 保留 1 位小数百分比</span>'+
    '<span>让球列: <b>让球方向 · 盘口 · 让球胜/平/负三项概率 (HHAD.p)</b>, 与胜平负概率列同格式</span>';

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

  /* 总进球选择项校验: 0~7+ 八档白名单 + 必填规则 + 非法值拦截与回滚 */
  var TG_VALUES=[''].concat(TG_BUCKETS.map(function(b){return b+'球'})),
      TG_ERROR='总进球取值不合法，仅允许：全部总进球 / 0球 / 1球 / 2球 / 3球 / 4球 / 5球 / 6球 / 7+球；已恢复为上一个有效值。',
      TG_REQUIRED='总进球为必填项，请选择：全部总进球 / 0球 / 1球 / 2球 / 3球 / 4球 / 5球 / 6球 / 7+球。';
  var tgEl=document.getElementById('tg'),tgErr=document.getElementById('tg-error'),lastValidTg='';
  function validateTgValue(v,required){
    if(v==null)return {ok:false,reason:TG_REQUIRED};
    var s=String(v).trim();
    if(s==='')return required?{ok:false,reason:TG_REQUIRED}:{ok:true,value:''};
    return TG_VALUES.indexOf(s)>=0&&validTg(s)?{ok:true,value:s}:{ok:false,reason:TG_ERROR};
  }
  function showTgError(msg){
    if(!tgErr)return;
    if(msg){tgErr.textContent=msg;tgErr.hidden=false;if(tgEl)tgEl.setAttribute('aria-invalid','true')}
    else{tgErr.textContent='';tgErr.hidden=true;if(tgEl)tgEl.removeAttribute('aria-invalid')}
  }
  function checkTg(){
    if(!tgEl)return true;
    var got=validateTgValue(tgEl.value,false);
    if(!got.ok){tgEl.value=lastValidTg;showTgError(got.reason);return false}
    lastValidTg=got.value;showTgError('');return true;
  }
  var leagues={};
  batches.forEach(function(b){(b.matches||[]).forEach(function(m){if(m.league)leagues[m.league]=1})});
  var sel=document.getElementById('league');
  Object.keys(leagues).sort().forEach(function(l){var o=document.createElement('option');o.value=l;o.textContent=l;sel.appendChild(o)});
  document.getElementById('q').addEventListener('input',debounce(function(){apply(true)},150));
  sel.addEventListener('change',function(){apply(true)});
  document.getElementById('status').addEventListener('change',function(){apply(true)});
  document.getElementById('order').addEventListener('change',function(){apply(true)});
  if(tgEl){
    ['input','change'].forEach(function(ev){
      tgEl.addEventListener(ev,function(){if(checkTg())apply(true)});
    });
  }
  document.getElementById('reset').addEventListener('click',function(){
    document.getElementById('q').value='';sel.value='';
    document.getElementById('status').value='';document.getElementById('order').value='newest';
    if(tgEl){tgEl.value='';lastValidTg='';showTgError('')}
    apply(true);
  });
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
