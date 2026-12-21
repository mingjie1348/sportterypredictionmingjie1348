// 多源概率融合现状报告 · 图表 (数据由 presentation/consistency.py 计算后固化)
(function () {
  var style = getComputedStyle(document.documentElement);
  var accent = style.getPropertyValue('--accent').trim();
  var accent2 = style.getPropertyValue('--accent2').trim();
  var ink = style.getPropertyValue('--ink').trim();
  var muted = style.getPropertyValue('--muted').trim();
  var rule = style.getPropertyValue('--rule').trim();
  var bg2 = style.getPropertyValue('--bg2').trim();

  var KEYS = ["006", "007", "008", "009", "010", "011", "012", "013", "014", "015", "016", "017", "018", "019", "020", "021", "022", "023", "024", "025", "026", "027", "028", "029", "030"];
  var WDL = [21.9, 5.9, 3.7, 3.5, 16.4, 6.5, 13.5, 7.8, 8.7, 14.6, 7.7, 4.1, 8.1, 19.0, 11.4, 0.7, 12.1, 4.5, 14.0, 2.9, 9.7, 7.2, 5.0, 5.7, 7.7];
  var HHAD = [24.5, 7.6, 12.8, 10.5, 13.9, 13.0, 18.4, 8.8, 15.4, 21.5, 4.6, 11.0, 6.3, 16.3, 20.0, 15.7, 10.1, 7.1, 10.1, 8.8, 6.2, 16.3, 5.8, 16.2, 4.8];

  // --- 图1: 逐场跨玩法偏差 ---
  var c1 = echarts.init(document.getElementById('chart-cross'), null, {renderer: 'svg'});
  c1.setOption({
    animation: false,
    grid: {left: 48, right: 24, top: 40, bottom: 72},
    legend: {top: 4, textStyle: {color: muted, fontSize: 12},
             data: ['HAD vs 比分wdl', 'HHAD vs 自身矩阵']},
    tooltip: {trigger: 'axis', appendToBody: true, axisPointer: {type: 'shadow'}},
    xAxis: {type: 'category', data: KEYS,
            axisLabel: {color: muted, fontSize: 10, rotate: 60},
            axisLine: {lineStyle: {color: rule}}, axisTick: {show: false}},
    yAxis: {type: 'value', name: '百分点(pp)', nameTextStyle: {color: muted},
            max: 30, axisLabel: {color: muted}, splitLine: {lineStyle: {color: rule}}},
    series: [
      {name: 'HAD vs 比分wdl', type: 'bar', data: WDL, barMaxWidth: 12,
       itemStyle: {color: accent2}},
      {name: 'HHAD vs 自身矩阵', type: 'bar', data: HHAD, barMaxWidth: 12,
       itemStyle: {color: accent},
       markLine: {silent: true, symbol: 'none',
                  lineStyle: {color: accent, type: 'dashed', width: 1},
                  label: {color: accent, formatter: '10pp 关注线'},
                  data: [{yAxis: 10}]}}
    ]
  });
  window.addEventListener('resize', function () { c1.resize(); });

  // --- 图2: xG 来源占比 ---
  var c2 = echarts.init(document.getElementById('chart-xg'), null, {renderer: 'svg'});
  c2.setOption({
    animation: false,
    tooltip: {trigger: 'item', appendToBody: true},
    legend: {bottom: 0, textStyle: {color: muted, fontSize: 12}},
    series: [{
      type: 'pie', radius: ['46%', '70%'], center: ['50%', '44%'],
      itemStyle: {borderColor: bg2, borderWidth: 2},
      label: {color: ink, fontSize: 12, formatter: '{b}\n{c} 场'},
      data: [
        {name: 'proxy 代理值', value: 17, itemStyle: {color: accent}},
        {name: '无 xG 数据', value: 8, itemStyle: {color: muted}},
        {name: '真实 xG', value: 0, itemStyle: {color: accent2}}
      ]
    }]
  });
  window.addEventListener('resize', function () { c2.resize(); });

  // --- 图3: 历史验证命中率 ---
  var c3 = echarts.init(document.getElementById('chart-hit'), null, {renderer: 'svg'});
  var HIT = [54.5, 43.1, 35.3, 32.4, 30.4];
  var HITLAB = ['HAD', 'HHAD', '比分Top3', '半全场', '总进球'];
  c3.setOption({
    animation: false,
    grid: {left: 84, right: 48, top: 16, bottom: 32},
    tooltip: {trigger: 'axis', appendToBody: true, axisPointer: {type: 'shadow'},
              valueFormatter: function (v) { return v + '%'; }},
    xAxis: {type: 'value', max: 70, axisLabel: {color: muted, formatter: '{value}%'},
            splitLine: {lineStyle: {color: rule}}},
    yAxis: {type: 'category', data: HITLAB, inverse: true,
            axisLabel: {color: ink, fontSize: 12},
            axisLine: {lineStyle: {color: rule}}, axisTick: {show: false}},
    series: [{type: 'bar', data: HIT, barMaxWidth: 18,
              itemStyle: {color: function (p) { return p.value >= 50 ? accent2 : accent; }},
              label: {show: true, position: 'right', color: ink, fontSize: 12,
                      formatter: '{c}%'}}]
  });
  window.addEventListener('resize', function () { c3.resize(); });
})();
