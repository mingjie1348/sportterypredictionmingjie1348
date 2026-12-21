#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建静态门户站点 site/ — 供 GitHub Pages 自动部署 (统一存储基础)。

纯标准库实现, 无第三方依赖。所有数据来自统一访问门面 storage.store 背后的
正式主库 predictions/portal.db (由 PortalStore 从结构化源建库), 本脚本只读库
渲染, 不再扫描/复制任何 HTML、PDF 报告文件。站点只产出 index.html / 404.html
/ assets / .nojekyll, 不引用任何外部脚本/字体, 可离线预览。

布局: 每个「批次卡片」单列全宽, 自包含该批次的全量预测结果与对应回测/验证
明细 (逐场命中标记 + 批次命中率/ROI/RPS 摘要), 另有全局回测总览、DuckDB 多维
分析区与数据库档案区。分析区数据来自主库 analytics 表 (可选 OLAP 层快照)。
CSS/JS 采用集中式设计令牌, 满足 WCAG AA 对比度与键盘/屏幕阅读器可达性。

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
  --bg:#eef2f9;--card:#fff;--ink:#17233d;--sub:#55658a;--line:#e6ecf6;--chip:#f1f5fd;
  --brand:#3b5bdb;--brand2:#0ea5e9;
  --up:#c81e4a;--down:#0b7a45;--warn:#b45309;--info:#3b5bdb;
  --up-surface:rgba(200,30,74,.10);--down-surface:rgba(11,122,69,.12);
  --warn-surface:rgba(180,83,9,.12);--info-surface:rgba(59,91,219,.10);
  --space-1:4px;--space-2:8px;--space-3:12px;--space-4:16px;--space-6:24px;--space-8:32px;--space-12:48px;
  --fs-xs:12px;--fs-sm:13px;--fs-base:14px;--fs-md:16px;--fs-lg:19px;--fs-xl:24px;--fs-2xl:30px;
  --radius-sm:6px;--radius-md:10px;--radius-lg:16px;--radius-pill:999px;
  --shadow-sm:0 1px 3px rgba(20,35,70,.06);
  --shadow-md:0 2px 6px rgba(20,35,70,.05),0 14px 40px rgba(20,35,70,.06);
  --t-fast:150ms ease;--t-normal:300ms ease;
}
@media(prefers-color-scheme:dark){:root{
  color-scheme:dark;
  --bg:#0d1322;--card:#17203a;--ink:#e9eefc;--sub:#96a6c8;--line:#293657;--chip:#202c4c;
  --brand:#7c9bff;--brand2:#38bdf8;--up:#fb7185;--down:#34d399;--warn:#fbbf24;--info:#7c9bff;
  --up-surface:rgba(251,113,133,.14);--down-surface:rgba(52,211,153,.14);
  --warn-surface:rgba(251,191,36,.14);--info-surface:rgba(124,155,255,.14);
  --shadow-sm:0 1px 3px rgba(0,0,0,.3);
  --shadow-md:0 2px 6px rgba(0,0,0,.3),0 14px 40px rgba(0,0,0,.28);
}}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;background:var(--bg);color:var(--ink);line-height:1.6;-webkit-font-smoothing:antialiased}
.wrap{max-width:1240px;margin:0 auto;padding:0 var(--space-6)}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.skip{position:absolute;left:-9999px;top:var(--space-2);background:var(--card);color:var(--brand);padding:var(--space-2) var(--space-3);border-radius:var(--radius-md);z-index:10}
.skip:focus{left:var(--space-4)}
:focus-visible{outline:2px solid var(--brand);outline-offset:2px}
header{background:linear-gradient(120deg,#2f4bc4,#3b5bdb 55%,#1d4ed8);color:#fff;padding:var(--space-8) 0 var(--space-6);box-shadow:var(--shadow-md);position:relative;overflow:hidden}
header:after{content:"";position:absolute;right:-60px;top:-80px;width:280px;height:280px;border-radius:50%;background:rgba(255,255,255,.07)}
h1{font-size:var(--fs-xl);font-weight:800;letter-spacing:.5px;display:flex;align-items:center;gap:var(--space-3);flex-wrap:wrap}
.badge{display:inline-block;background:rgba(10,25,80,.3);border:1px solid rgba(255,255,255,.5);border-radius:var(--radius-pill);padding:var(--space-1) var(--space-3);font-size:var(--fs-xs);font-weight:700;vertical-align:middle}
.sub{font-size:var(--fs-sm);margin-top:var(--space-2)}
main{padding:var(--space-6) 0 var(--space-12)}
.kpis{display:grid;grid-template-columns:repeat(6,1fr);gap:var(--space-3);margin-bottom:var(--space-6)}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-4);box-shadow:var(--shadow-md)}
.kpi .v{font-size:var(--fs-xl);font-weight:800;color:var(--brand);line-height:1.2;font-variant-numeric:tabular-nums}
.kpi .v.red{color:var(--up)}.kpi .v.green{color:var(--down)}
.kpi .k{font-size:var(--fs-xs);color:var(--sub);margin-top:var(--space-1)}
.sec{font-size:var(--fs-lg);font-weight:800;margin:var(--space-8) 0 var(--space-4);display:flex;align-items:center;gap:var(--space-2);flex-wrap:wrap}
.sec:before{content:"";width:5px;height:19px;background:linear-gradient(var(--brand),var(--brand2));border-radius:var(--radius-sm)}
.sec small{font-size:var(--fs-xs);font-weight:500;color:var(--sub)}
.toolbar{display:flex;gap:var(--space-3);flex-wrap:wrap;align-items:center;margin-bottom:var(--space-4)}
input,select,button.btn{background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-3) var(--space-4);font-size:var(--fs-base);font-family:inherit;min-height:44px}
input:focus,select:focus{border-color:var(--brand)}
input[type=search]{flex:1;min-width:200px}
button.btn{cursor:pointer;transition:border-color var(--t-fast),color var(--t-fast)}
button.btn:hover{border-color:var(--brand);color:var(--brand)}
.hint{font-size:var(--fs-xs);color:var(--sub);margin-left:auto}
.grid{display:grid;grid-template-columns:1fr;gap:var(--space-4)}
.bcard{background:var(--card);border:1px solid var(--line);border-radius:var(--radius-lg);box-shadow:var(--shadow-md);overflow:hidden;display:flex;flex-direction:column}
.bcard-head{padding:var(--space-4);border-bottom:1px solid var(--line);background:linear-gradient(180deg,rgba(59,91,219,.045),transparent)}
.bcard-top{display:flex;align-items:center;gap:var(--space-3);flex-wrap:wrap}
.bcard-date{font-size:var(--fs-md);font-weight:800;letter-spacing:.3px}
.bcard-id{font-size:var(--fs-sm);color:var(--sub);font-weight:600}
.pill{font-size:var(--fs-xs);background:var(--chip);color:var(--brand);border-radius:var(--radius-pill);padding:2px var(--space-2);font-weight:700}
.pill.g{background:var(--down-surface);color:var(--down)}
.pill.o{background:var(--warn-surface);color:var(--warn)}
.status{margin-left:auto;font-size:var(--fs-xs);font-weight:800;border-radius:var(--radius-pill);padding:3px var(--space-3)}
.status.done{background:var(--info-surface);color:var(--info)}
.status.wait{background:var(--chip);color:var(--sub)}
.bcard-meta{font-size:var(--fs-sm);color:var(--sub);margin-top:var(--space-2);display:flex;gap:var(--space-4);flex-wrap:wrap}
.bt-strip{display:grid;grid-template-columns:repeat(6,1fr);gap:1px;background:var(--line);border-bottom:1px solid var(--line)}
.bt-strip .cell{background:var(--card);padding:var(--space-3) var(--space-2);text-align:center}
.bt-strip .cell .v{font-size:var(--fs-md);font-weight:800;line-height:1.25;font-variant-numeric:tabular-nums}
.bt-strip .cell .v.red{color:var(--up)}.bt-strip .cell .v.green{color:var(--down)}.bt-strip .cell .v.blue{color:var(--brand)}
.bt-strip .cell .k{font-size:var(--fs-xs);color:var(--sub);margin-top:var(--space-1)}
.bt-empty{padding:var(--space-3) var(--space-4);font-size:var(--fs-xs);color:var(--sub);border-bottom:1px solid var(--line);background:var(--chip)}
.tbl-wrap{overflow-x:auto;flex:1}
table{width:100%;border-collapse:collapse;font-size:var(--fs-xs);min-width:0;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:var(--space-2) var(--space-3);border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--sub);font-weight:700;font-size:var(--fs-xs);background:var(--chip);text-transform:uppercase;letter-spacing:.3px}
.th-group th{text-align:center;letter-spacing:1px;text-transform:none}
.th-group .grp-pred{background:var(--chip);color:var(--brand)}
.th-group .grp-verify{background:var(--info-surface);color:var(--info)}
.bt-col{background:var(--chip);border-left:1px solid var(--line)}
tr:last-child td{border-bottom:none}
tbody tr:hover{background:rgba(59,91,219,.05)}
tbody tr.verified-row{background:var(--up-surface)}
.dir{font-weight:800}
.dir.win{color:var(--up)}.dir.lose{color:var(--down)}.dir.draw{color:var(--warn)}
.stars{color:var(--warn);font-size:var(--fs-xs)}
.mini{font-size:var(--fs-xs);color:var(--sub)}
.hit{color:var(--up);font-weight:800}.miss{color:var(--down);font-weight:800}.na{color:var(--sub)}
.score-real{font-weight:800;color:var(--ink)}
.bcard-foot{padding:var(--space-3) var(--space-4);font-size:var(--fs-xs);color:var(--sub);border-top:1px solid var(--line);display:flex;gap:var(--space-3);flex-wrap:wrap}
.bcard-foot b{color:var(--ink)}
.bt-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:var(--space-3);margin-bottom:var(--space-4)}
.bt-kpi{background:var(--card);border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-4);box-shadow:var(--shadow-md)}
.bt-kpi .v{font-size:var(--fs-xl);font-weight:800;color:var(--brand);font-variant-numeric:tabular-nums}
.bt-kpi .v.pos{color:var(--up)}.bt-kpi .v.neg{color:var(--down)}
.bt-kpi .k{font-size:var(--fs-xs);color:var(--sub);margin-top:var(--space-1)}
.bt-panel{background:var(--card);border:1px solid var(--line);border-radius:var(--radius-lg);padding:var(--space-4);box-shadow:var(--shadow-md);margin-bottom:var(--space-4);overflow-x:auto}
.trend{display:flex;align-items:flex-end;gap:var(--space-2);height:150px;padding:var(--space-2) 0 26px;position:relative;min-width:520px}
.trend .bar{flex:1;min-width:14px;background:linear-gradient(180deg,var(--brand2),var(--brand));border-radius:var(--radius-sm) var(--radius-sm) 0 0;position:relative;transition:opacity var(--t-fast)}
.trend .bar:hover{opacity:.72}
.trend .bar span{position:absolute;top:-18px;left:50%;transform:translateX(-50%);font-size:var(--fs-xs);color:var(--sub);white-space:nowrap}
.trend .bar em{position:absolute;bottom:-22px;left:50%;transform:translateX(-50%);font-size:var(--fs-xs);color:var(--sub);font-style:normal;white-space:nowrap}
.trend .axis{position:absolute;left:0;right:0;border-top:1px dashed var(--line)}
.bt-table{width:100%;min-width:560px}
.v2-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:var(--space-3)}
.v2-card{border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-4)}
.v2-card h4{font-size:var(--fs-base);margin-bottom:var(--space-2)}
.v2-row{display:flex;justify-content:space-between;font-size:var(--fs-xs);padding:var(--space-1) 0;border-bottom:1px dashed var(--line)}
.v2-row:last-child{border-bottom:none}
.chip-ok{display:inline-block;font-size:var(--fs-xs);background:var(--down-surface);color:var(--down);border-radius:var(--radius-pill);padding:2px var(--space-2);font-weight:700}
.chip-no{display:inline-block;font-size:var(--fs-xs);background:var(--warn-surface);color:var(--warn);border-radius:var(--radius-pill);padding:2px var(--space-2);font-weight:700}
.db-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:var(--space-3)}
.db-card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-4);box-shadow:var(--shadow-md)}
.db-card .t{font-size:var(--fs-sm);font-weight:700;color:var(--ink);display:flex;align-items:center;gap:var(--space-2)}
.db-card .t code{font-size:var(--fs-xs);background:var(--chip);color:var(--brand);border-radius:var(--radius-sm);padding:1px var(--space-2);font-family:ui-monospace,Menlo,Consolas,monospace}
.db-card .n{font-size:var(--fs-xl);font-weight:800;color:var(--brand);margin-top:var(--space-1);font-variant-numeric:tabular-nums}
.db-card .d{font-size:var(--fs-xs);color:var(--sub);margin-top:2px}
.an-bar{display:flex;align-items:center;gap:var(--space-3);flex-wrap:wrap;margin-bottom:10px;font-weight:700}
.an-bar select{min-height:36px;padding:var(--space-2) var(--space-3);font-size:var(--fs-sm)}
.an-bar .tip{font-size:var(--fs-xs);font-weight:500;color:var(--sub)}
.db-note{font-size:var(--fs-xs);color:var(--sub);margin-top:var(--space-3);line-height:1.7}
.db-layers{display:flex;gap:var(--space-3);flex-wrap:wrap;margin-top:var(--space-4)}
.db-layer{border:1px solid var(--line);border-radius:var(--radius-md);padding:var(--space-2) var(--space-3);background:var(--chip);font-size:var(--fs-sm)}
.db-layer b{font-size:var(--fs-md);color:var(--brand);margin-right:var(--space-2);font-variant-numeric:tabular-nums}
.db-layer span{color:var(--sub)}
.empty{text-align:center;color:var(--sub);padding:var(--space-12);font-size:var(--fs-base)}
.more{display:block;margin:var(--space-6) auto 0;padding:var(--space-3) var(--space-8)}
footer{text-align:center;color:var(--sub);font-size:var(--fs-xs);padding:var(--space-6) 0 var(--space-8);border-top:1px solid var(--line)}
@media(max-width:1000px){.kpis{grid-template-columns:repeat(3,1fr)}}
@media(max-width:760px){.kpis{grid-template-columns:repeat(2,1fr)}h1{font-size:var(--fs-lg)}.bt-grid{grid-template-columns:repeat(2,1fr)}.v2-grid{grid-template-columns:1fr}.db-grid{grid-template-columns:repeat(2,1fr)}.bt-strip{grid-template-columns:repeat(3,1fr)}table{min-width:760px}}
@media(max-width:640px){.wrap{padding:0 var(--space-4)}.trend{min-width:640px}.toolbar{gap:var(--space-2)}.hint{margin-left:0;width:100%}}
@media(max-width:480px){.kpis{grid-template-columns:repeat(2,1fr)}.bt-grid{grid-template-columns:1fr}.db-grid{grid-template-columns:1fr}.sec{font-size:var(--fs-base)}}
@media(prefers-reduced-motion:reduce){*,*:before,*:after{transition:none!important;animation:none!important;scroll-behavior:auto!important}}
'''
    (assets / 'style.css').write_text(css, encoding='utf-8')

    js = r'''(function(){
  var DATA=JSON.parse(document.getElementById('site-data').textContent);
  var batches=DATA.batches||[];
  var PAGE=8,shownCount=PAGE;
  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
  function dirCls(d){return d==='胜'||d==='让胜'?'win':d==='负'||d==='让负'?'lose':d==='平'||d==='让平'?'draw':''}
  function stars(c){return c&&c.indexOf('★')>=0?'<span class="stars">'+esc(c)+'</span>':esc(c||'')}
  function num(v,d){return v==null?'-':Number(v).toFixed(d==null?1:d)}
  function hitMark(v){return v==null?'<span class="na">—</span>':(v>=1?'<span class="hit">✓</span>':'<span class="miss">✗</span>')}
  function fmtN(n){return (n||0).toLocaleString('zh-CN')}
  function debounce(fn,ms){var t;return function(){var a=arguments,c=this;clearTimeout(t);t=setTimeout(function(){fn.apply(c,a)},ms)}}
  var COLS=['编号','联赛','对阵','胜平负','赔率','信心','概率','让球','比分TOP3','大小球',
            '实际赛果','HAD','HHAD','比分','ROI'];
  function matchRows(list,batchId){
    var head='<thead><tr class="th-group"><th colspan="10" class="grp-pred" scope="colgroup">预测结果 · 10 列</th>'+
      '<th colspan="5" class="grp-verify" scope="colgroup">回测验证 · 5 列</th></tr><tr>'+
      COLS.map(function(c,i){return '<th scope="col"'+(i>=10?' class="bt-col"':'')+'>'+c+'</th>'}).join('')+'</tr></thead>';
    var body=list.map(function(m){
      var v=m.verify||{};
      var real=(v.hs!=null&&v.as!=null)?'<span class="score-real">'+num(v.hs,0)+' : '+num(v.as,0)+'</span> <span class="mini">'+esc(v.hadResult||'')+'</span>':'<span class="na">—</span>';
      return '<tr'+(m.verify?' class="verified-row"':'')+'>'+
        '<td>'+esc(m.no)+'</td><td>'+esc(m.league)+'</td><td><b>'+esc(m.home)+'</b> vs '+esc(m.away)+'</td>'+
        '<td><span class="dir '+dirCls(m.hadDir)+'">'+esc(m.hadDir||'-')+'</span></td>'+
        '<td>'+esc(m.hadOdds==null?'-':m.hadOdds)+'</td><td>'+stars(m.conf)+'</td>'+
        '<td class="mini">'+esc(m.hadP||'-')+'</td>'+
        '<td>'+esc(m.hhadDir||'-')+(m.hhadHandicap!=null?' <span class="mini">'+num(m.hhadHandicap,1)+'</span>':'')+'</td>'+
        '<td>'+esc((m.top3||[]).join(' / ')||'-')+'</td><td>'+esc(m.ou||'-')+(m.totalExpected!=null?' <span class="mini">'+num(m.totalExpected,1)+'</span>':'')+'</td>'+
        '<td class="bt-col">'+real+'</td>'+
        '<td class="bt-col">'+hitMark(v.hadHit)+'</td>'+
        '<td class="bt-col">'+hitMark(v.hhadHit)+'</td>'+
        '<td class="bt-col">'+hitMark(v.scoreHit)+'</td>'+
        '<td class="bt-col">'+(v.roi==null?'<span class="na">—</span>':'<span class="'+(v.roi>=0?'hit':'miss')+'">'+num(v.roi,1)+'</span>')+'</td></tr>'
    }).join('');
    return '<table><caption class="sr-only">'+esc(batchId||'批次')+' 的逐场预测结果与回测验证明细, 共 '+list.length+' 场, 15 列</caption>'+
      head+'<tbody>'+body+'</tbody></table>'
  }
  function btStrip(bt){
    if(!bt||!bt.verified)return '<div class="bt-empty">该批次暂无逐场验证数据（赛果未回写 / 待验证）</div>';
    function cell(v,cls,k){return '<div class="cell"><div class="v '+cls+'">'+(v==null?'-':v)+'</div><div class="k">'+k+'</div></div>'}
    return '<div class="bt-strip">'+
      cell(bt.verified+'/'+bt.total,'blue','已验证场次')+
      cell(num(bt.hadRate)+'%','red','HAD命中率')+
      cell(num(bt.hhadRate)+'%','red','HHAD命中率')+
      cell(num(bt.scoreRate)+'%','red','比分命中率')+
      cell((bt.avgRoi==null?'-':(bt.avgRoi>=0?'+':'')+num(bt.avgRoi,1)+'%'),(bt.avgRoi!=null&&bt.avgRoi>=0?'red':'green'),'平均ROI')+
      cell(num(bt.avgRps,3),'blue','平均RPS')+'</div>'
  }
  function renderCard(b){
    var s=b.stats||{},bt=b.backtest||{},done=bt.verified>0;
    var head='<div class="bcard-head"><div class="bcard-top">'+
      '<span class="bcard-date">'+esc(b.matchDate||b.id)+'</span>'+
      '<span class="bcard-id">批次 '+esc(b.id)+'</span>'+
      '<span class="pill">'+s.count+' 场</span>'+
      '<span class="pill">'+s.leagues+' 联赛</span>'+
      (s.singles?'<span class="pill g">'+s.singles+' 单关</span>':'')+
      '<span class="status '+(done?'done':'wait')+'">'+(done?'已回测 '+bt.verified+' 场':'待验证')+'</span></div>'+
      '<div class="bcard-meta"><span>预测文件 '+esc(b.file)+'</span>'+(b.savedAt?'<span>生成 '+esc(b.savedAt)+'</span>':'')+
      (done?'<span>命中 '+bt.hits+' 场</span>':'')+'</div></div>';
    var foot='<div class="bcard-foot"><span>每场含 <b>胜平负/让球/比分/大小球</b> 预测</span>'+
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
    if(order==='backtest'){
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
  function renderBacktest(bt){
    var box=document.getElementById('backtest');
    if(!bt||!bt.available){box.innerHTML='<div class="empty">暂无回测/验证数据</div>';return}
    var vs=bt.verify_summary||{}, h='';
    h+='<div class="bt-grid">'+
      '<div class="bt-kpi"><div class="v">'+num(vs.batches,0)+'</div><div class="k">验证批次</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(vs.matches,0)+'</div><div class="k">验证场次</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(vs.avg_rate)+'%</div><div class="k">平均胜平负命中率</div></div>'+
      '<div class="bt-kpi"><div class="v '+(vs.avg_roi>=0?'pos':'neg')+'">'+num(vs.avg_roi,1)+'%</div><div class="k">平均 ROI</div></div>'+
      '</div>';
    var trend=(bt.verify||[]).slice(0,20).reverse();
    if(trend.length){
      var max=Math.max.apply(null,trend.map(function(v){return v.had_rate||0}).concat([1]));
      h+='<div class="bt-panel"><div class="r-t" style="font-weight:700;margin-bottom:10px">胜平负命中率趋势 (近 '+trend.length+' 批)</div>'+
        '<div class="trend" role="img" aria-label="近 '+trend.length+' 批胜平负命中率趋势柱状图, 具体数值见下方验证明细表">'+
        '<div class="axis" style="top:'+(150-150*0.6)+'px"></div>'+
        trend.map(function(v){
          var hh=Math.max(3,Math.round((v.had_rate||0)/max*130));
          return '<div class="bar" style="height:'+hh+'px" title="'+esc(v.date)+': '+num(v.had_rate)+'%">'+
            '<span>'+num(v.had_rate,0)+'</span><em>'+esc((v.date||'').slice(5))+'</em></div>'
        }).join('')+'</div></div>';
      h+='<div class="bt-panel"><div class="r-t" style="font-weight:700;margin-bottom:10px">验证明细</div><table class="bt-table"><caption class="sr-only">近 20 批验证明细</caption><thead><tr>'+
        '<th scope="col">验证日</th><th scope="col">场次</th><th scope="col">HAD命中</th><th scope="col">HHAD命中</th><th scope="col">ROI</th><th scope="col">RPS</th><th scope="col">主推命中</th></tr></thead><tbody>'+
        (bt.verify||[]).slice(0,20).map(function(v){
          return '<tr><td>'+esc(v.date)+'</td><td>'+v.has_pred+'</td><td>'+num(v.had_rate)+'%</td>'+
            '<td>'+num(v.hhad_rate)+'%</td><td>'+num(v.roi,1)+'%</td><td>'+num(v.rps,3)+'</td>'+
            '<td>'+num(v.primary_rate)+'%</td></tr>'
        }).join('')+'</tbody></table></div>';
    }
    if((bt.v2||[]).length){
      h+='<div style="font-weight:700;font-size:14px;margin:22px 0 10px">V2 时间外回测 (市场基线 vs 影子模型)</div><div class="v2-grid">'+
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
      h+='<div class="bt-panel" style="margin-top:16px"><div class="r-t" style="font-weight:700;margin-bottom:8px">定期复查'+
        (bt.recheck_generated?' · '+esc(bt.recheck_generated):'')+'</div><div style="display:flex;gap:10px;flex-wrap:wrap">'+
        bt.recheck.map(function(r){return '<span class="'+(r.ok?'chip-ok':'chip-no')+'">'+esc(r.label)+'</span>'}).join('')+'</div></div>';
    }
    box.innerHTML=h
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
    var h='<div class="bt-grid">'+
      '<div class="bt-kpi"><div class="v">'+fmtN(ov.n)+'</div><div class="k">关联验证场次</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(ov.had_rate)+'%</div><div class="k">HAD 命中率</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(ov.hhad_rate)+'%</div><div class="k">HHAD 命中率</div></div>'+
      '<div class="bt-kpi"><div class="v '+(ov.avg_roi>=0?'pos':'neg')+'">'+
        (ov.avg_roi==null?'-':(ov.avg_roi>=0?'+':'')+num(ov.avg_roi,2))+'</div><div class="k">平均 ROI</div></div>'+
      '</div>';
    if(keys.length){
      h+='<div class="bt-panel"><div class="an-bar"><span>维度聚合</span>'+
        '<select id="an-dim" aria-label="选择分析维度">'+keys.map(function(k){
          return '<option value="'+esc(k)+'">'+esc((dims[k]||{}).label||k)+'</option>'}).join('')+
        '</select><span class="tip" id="an-dim-tip"></span></div><div id="an-dim-body"></div></div>';
    }
    var trend=a.trend||[];
    if(trend.length){
      h+='<div class="bt-panel"><div class="an-bar"><span>按验证日趋势</span>'+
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
})();
'''
    (assets / 'app.js').write_text(js, encoding='utf-8')


def render_index(out_dir, payload):
    """渲染首页, 数据以转义后的内联 JSON 提供 (兼容 file:// 预览)。"""
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    raw = raw.replace('<', '\\u003c')  # 防止 </script> 提前闭合内联脚本块
    total_matches = sum(b['stats']['count'] for b in payload['batches'])
    total_leagues = len({m['league'] for b in payload['batches'] for m in b['matches'] if m['league']})
    verified_batches = sum(1 for b in payload['batches'] if b['backtest']['verified'] > 0)
    verified_matches = sum(b['backtest']['verified'] for b in payload['batches'])
    vs = payload['backtest'].get('verify_summary') or {}
    avg_rate = vs.get('avg_rate')
    avg_roi = vs.get('avg_roi')

    doc = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="竞彩足球预测数据与回测验证静态门户 (纯数据库设计)">
<title>{html.escape(payload['siteName'])}</title>
<link rel="stylesheet" href="assets/style.css">
</head>
<body>
<a class="skip" href="#main">跳到主要内容</a>
<header><div class="wrap">
  <h1>⚽ {html.escape(payload['siteName'])}<span class="badge">SQLITE + DUCKDB OLAP · PREDICTION + BACKTEST</span></h1>
  <div class="sub">统一存储基础层驱动 (portal.db 正式主库 + DuckDB 可选分析层) · 每个批次卡片自包含全量预测结果与逐场回测验证 — 由 GitHub Actions 全自动生成发布</div>
</div></header>
<main class="wrap" id="main">
  <div class="kpis">
    <div class="kpi"><div class="v">{len(payload['batches'])}</div><div class="k">预测批次</div></div>
    <div class="kpi"><div class="v">{total_matches}</div><div class="k">预测场次</div></div>
    <div class="kpi"><div class="v">{total_leagues}</div><div class="k">覆盖联赛</div></div>
    <div class="kpi"><div class="v red">{verified_batches}</div><div class="k">已回测批次</div></div>
    <div class="kpi"><div class="v">{verified_matches}</div><div class="k">逐场验证</div></div>
    <div class="kpi"><div class="v {'red' if (avg_roi or 0) >= 0 else 'green'}">{(f'{avg_rate}%' if avg_rate is not None else '-')}</div><div class="k">平均 HAD 命中率</div></div>
  </div>

  <div class="sec">批次卡片 <small>预测结果 + 回测验证，逐场对照</small></div>
  <div class="toolbar">
    <input type="search" id="q" placeholder="搜索球队 / 联赛 / 场次编号 / 批次…" aria-label="搜索">
    <select id="league" aria-label="联赛筛选"><option value="">全部联赛</option></select>
    <select id="status" aria-label="回测状态"><option value="">全部状态</option><option value="done">仅已回测</option><option value="wait">仅待验证</option></select>
    <select id="order" aria-label="排序"><option value="backtest">已回测优先</option><option value="newest">最新日期优先</option></select>
    <span class="hint" id="shown" role="status" aria-live="polite"></span>
  </div>
  <div class="grid" id="batches"></div>
  <button class="btn more" id="more">加载更多</button>

  <div class="sec">全局回测与验证 <small>命中率趋势 · 验证明细 · V2 影子 · 定期复查</small></div>
  <div id="backtest"></div>

  <div class="sec">DuckDB 多维分析 <small>可选 OLAP 分析层 · 联赛/方向/难度/数据质量 × 命中率·ROI·RPS</small></div>
  <div id="analytics"></div>

  <div class="sec">统一数据库档案 <small>portal.db 表结构 · 存储分层</small></div>
  <div id="dbinfo"></div>
</main>
<footer class="wrap">生成时间：<span id="gen-time"></span> · 全自动流水线更新 · 统一存储基础 · portal.db 正式主库</footer>
<script type="application/json" id="site-data">{raw}</script>
<script src="assets/app.js"></script>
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
