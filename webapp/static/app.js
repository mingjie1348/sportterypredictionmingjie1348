/* 竞彩预测系统 · Web 控制台前端 (无第三方依赖) */
'use strict';

const $ = (id) => document.getElementById(id);

const state = {
  actions: null,
  predictions: null,
  jobs: [],
  selectedJob: null,
  logJobId: null,
  logOffset: 0,
  logLoading: false,
  kind: 'pred_pdf',
  selectedAction: null,
  busy: false,
  readinessLoading: false,
  sched: null,
  modalReturnFocus: null,
  modalResolve: null,
};

const KIND_LABEL = { pred_pdf: '预测 PDF', verify: '验证报告', bet_guide: '投注指南', v2: 'V2 影子报告' };
const STATUS_LABEL = {
  running: '运行中', done: '完成', failed: '失败',
  stopped: '已停止', interrupted: '已中断',
};

/* ---------------- 基础工具 ---------------- */

function el(tag, attrs, children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === 'class') node.className = value;
    else if (key === 'text') node.textContent = value;
    else if (key === 'dataset') Object.assign(node.dataset, value);
    else if (key.startsWith('on') && typeof value === 'function') {
      node.addEventListener(key.slice(2), value);
    } else node.setAttribute(key, value === true ? '' : value);
  }
  for (const child of [].concat(children ?? [])) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return node;
}

function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

function cell(label, content, className) {
  return el('td', { class: className || null, 'data-label': label }, content);
}

function fmtBytes(n) {
  if (n === null || n === undefined) return '—';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}

function fmtNum(n) {
  if (n === null || n === undefined) return '—';
  return Number(n).toLocaleString('zh-CN');
}

function parseTs(text) {
  return text ? new Date(String(text).replace(' ', 'T')) : null;
}

function jobDuration(job) {
  const a = parseTs(job.started_at);
  const b = parseTs(job.finished_at);
  if (!a || !b) return '—';
  const sec = Math.max(0, Math.round((b - a) / 1000));
  if (sec < 60) return `${sec}s`;
  return `${Math.floor(sec / 60)}m${sec % 60}s`;
}

function statusBadge(status) {
  return el('span', { class: `status-badge st-${status}` }, STATUS_LABEL[status] || status);
}

function filePath(url) {
  return decodeURIComponent(url || '').replace(/^\//, '');
}

function downloadHref(relPath) {
  return '/download?path=' + encodeURIComponent(relPath);
}

function viewHref(relPath) {
  return '/view?path=' + encodeURIComponent(relPath);
}

let toastTimer = null;
function toast(message, isError) {
  const node = $('toast');
  node.setAttribute('role', isError ? 'alert' : 'status');
  node.setAttribute('aria-live', isError ? 'assertive' : 'polite');
  node.hidden = false;
  node.textContent = '';
  void node.offsetWidth;
  node.textContent = message;
  node.classList.toggle('error', !!isError);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, 3600);
}

function handleError(error) {
  console.error(error);
  toast(error && error.message ? error.message : String(error), true);
}

/* ---------------- API ---------------- */

function tokenValue() {
  return (localStorage.getItem('st_web_token') || '').trim();
}

async function apiRaw(path, options, retry) {
  const opts = Object.assign({}, options);
  const headers = Object.assign({ Accept: 'application/json' }, opts.headers || {});
  if ((opts.method || 'GET').toUpperCase() !== 'GET') {
    headers['X-Requested-With'] = 'XMLHttpRequest';
  }
  const token = tokenValue();
  if (token) headers['X-Web-Token'] = token;
  if (opts.json !== undefined) {
    headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(opts.json);
  }
  delete opts.json;
  opts.headers = headers;
  const response = await fetch(path, opts);
  let data = null;
  try { data = await response.json(); } catch (e) { data = null; }
  if (response.status === 401 && retry) {
    const supplied = await promptDialog('访问口令', '该服务已启用访问口令，请输入启动时设置的 token：', {
      type: 'password', label: '访问 token', placeholder: '输入 token',
    });
    if (supplied) {
      localStorage.setItem('st_web_token', supplied);
      return apiRaw(path, options, false);
    }
  }
  if (!response.ok) {
    const error = new Error((data && data.error) || `HTTP ${response.status}`);
    error.status = response.status;
    error.payload = data;
    throw error;
  }
  return data;
}

function api(path, options) { return apiRaw(path, options || {}, true); }

/* ---------------- 页签 ---------------- */

function showTab(name) {
  document.querySelectorAll('.tab').forEach((btn) => {
    const active = btn.dataset.tab === name;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', String(active));
    btn.tabIndex = active ? 0 : -1;
  });
  document.querySelectorAll('.view').forEach((view) => {
    view.classList.toggle('active', view.id === `view-${name}`);
  });
  if (name === 'overview') loadOverview();
  if (name === 'auto') loadScheduler();
  if (name === 'jobs') { loadActions().then(() => loadJobs()); }
  if (name === 'artifacts') loadArtifacts();
  if (name === 'data') loadData();
}

document.querySelectorAll('.tab').forEach((btn) => {
  btn.addEventListener('click', () => showTab(btn.dataset.tab));
});
$('tabs').addEventListener('keydown', (event) => {
  const keys = ['ArrowLeft', 'ArrowRight', 'Home', 'End'];
  if (!keys.includes(event.key)) return;
  const tabs = Array.from(document.querySelectorAll('.tab'));
  const current = tabs.indexOf(document.activeElement);
  if (current < 0) return;
  event.preventDefault();
  let next = current;
  if (event.key === 'ArrowLeft') next = (current - 1 + tabs.length) % tabs.length;
  else if (event.key === 'ArrowRight') next = (current + 1) % tabs.length;
  else if (event.key === 'Home') next = 0;
  else if (event.key === 'End') next = tabs.length - 1;
  tabs[next].focus();
  showTab(tabs[next].dataset.tab);
});
document.querySelectorAll('[data-goto]').forEach((btn) => {
  btn.addEventListener('click', () => showTab(btn.dataset.goto));
});
$('ov-readiness-refresh').addEventListener('click', loadReadiness);

/* ---------------- 总览 ---------------- */

async function loadOverview() {
  try {
    const data = await api('/api/overview');
    setHealth(true);
    $('engine-label').textContent = `引擎 ${data.engine_version || '未知'} · Python ${data.python}`;
    $('top-status').textContent = `服务正常 · ${data.server_time.slice(11, 16)}`;

    const counts = data.counts || {};
    const cards = [
      ['预测文件', fmtNum(counts.predictions), 'predictions/pred_*.json'],
      ['预测 PDF', fmtNum(counts.pred_pdf), 'outputs/pred_pdf'],
      ['验证报告', fmtNum(counts.verify), 'outputs/verify'],
      ['投注指南', fmtNum(counts.bet_guide), 'outputs/bet_guide'],
      ['V2 影子报告', fmtNum(counts.v2), 'outputs/v2'],
      ['运行中任务', fmtNum(data.jobs && data.jobs.running), `累计 ${fmtNum(data.jobs && data.jobs.total)} 个任务`, true],
    ];
    const cardsBox = $('ov-cards');
    clear(cardsBox);
    for (const [label, value, foot, accent] of cards) {
      cardsBox.append(el('div', { class: 'stat-card' }, [
        el('div', { class: 'stat-label' }, label),
        el('div', { class: `stat-value${accent ? ' accent' : ''}` }, value),
        el('div', { class: 'stat-foot' }, foot),
      ]));
    }

    renderPredictionTable($('ov-preds'), data.predictions || []);
    const freshness = data.prediction_freshness || {};
    const hintEl = $('ov-preds-hint');
    if (hintEl) {
      hintEl.textContent = freshness.hint || (freshness.engine_mtime
        ? `已按 ${freshness.engine_mtime} 的引擎版本检查，无过期预测` : '');
      hintEl.classList.toggle('warn-text', !!freshness.stale_count);
    }
    renderLatestOutputs($('ov-outputs'), data.latest || {});
    renderDb($('ov-db'), data.db);
    const reg = data.db && data.db.regression || {};
    $('ov-db-hint').textContent = reg.latest_verify
      ? `最近验证 ${reg.latest_verify.date} · ${reg.latest_verify.matches} 场`
      : '暂无验证记录';
    loadReadiness();
  } catch (error) {
    setHealth(false);
    handleError(error);
  }
}

function renderReadiness(report) {
  const node = $('ov-readiness');
  const summary = report.summary || {};
  const backup = report.backup || {};
  const status = report.overall || 'fail';
  const label = { ok: '就绪', warn: '有警告', fail: '未就绪' }[status] || '未知';
  const backupLabel = { ok: '正常', warn: '需检查', fail: '异常' }[backup.status] || '未知';
  node.textContent = `存储${label} · ${fmtNum(summary.databases)} 个库 · 备份${backupLabel}`;
  node.classList.toggle('warn-text', status !== 'ok');
  const problems = [];
  for (const db of report.databases || []) {
    problems.push(...(db.errors || []).map((text) => `${db.label}: ${text}`));
    problems.push(...(db.warnings || []).map((text) => `${db.label}: ${text}`));
  }
  problems.push(...(backup.errors || []), ...(backup.warnings || []));
  node.title = problems.join('\n').slice(0, 2000);
}

async function loadReadiness() {
  if (state.readinessLoading) return;
  state.readinessLoading = true;
  try {
    renderReadiness(await api('/api/readiness'));
  } catch (error) {
    if (error.payload && error.payload.overall) {
      renderReadiness(error.payload);
    } else {
      const node = $('ov-readiness');
      node.textContent = '存储状态未知';
      node.classList.add('warn-text');
      node.title = error.message || String(error);
    }
  } finally {
    state.readinessLoading = false;
  }
}

function renderPredictionTable(table, items) {
  clear(table);
  table.append(el('thead', {}, el('tr', {}, [
    el('th', {}, '文件'), el('th', {}, '场次'), el('th', {}, '保存时间'), el('th', {}, '操作'),
  ])));
  const tbody = el('tbody', {});
  if (!items.length) {
    tbody.append(el('tr', {}, el('td', { colspan: 4 }, el('div', { class: 'empty' }, '还没有预测文件'))));
  }
  for (const item of items) {
    const actions = el('div', { class: 'head-tools' }, [
      el('button', { class: 'ghost-btn', onclick: () => previewPrediction(item.file) }, '预览'),
      el('a', {
        class: 'ghost-btn', href: downloadHref(`predictions/${item.file}`),
      }, '下载'),
    ]);
    tbody.append(el('tr', {}, [
      cell('文件', item.file, 'mono'),
      cell('场次', [
        el('span', { class: 'tag' }, `${item.n_matches} 场`),
        item.stale ? el('span', { class: 'tag warn', title: '预测生成后引擎代码有更新，建议重跑' }, '引擎已更新') : null,
        item.weekdays && item.weekdays.length ? el('span', { class: 'hint' }, ' ' + item.weekdays.join(' ')) : null,
      ]),
      cell('保存时间', item.saved_at || item.mtime || '—', 'hint'),
      cell('操作', actions),
    ]));
  }
  table.append(tbody);
}

function renderLatestOutputs(box, latest) {
  clear(box);
  for (const kind of Object.keys(KIND_LABEL)) {
    const files = latest[kind] || [];
    const group = el('div', { class: 'output-group' }, el('h4', {}, `${KIND_LABEL[kind]} · ${fmtNum(files.length)}`));
    if (!files.length) {
      group.append(el('div', { class: 'hint' }, '暂无'));
    }
    for (const file of files) {
      const rel = filePath(file.url);
      group.append(el('div', { class: 'output-row' }, [
        el('span', { class: 'output-name mono', title: file.name }, file.name),
        el('span', { class: 'links' }, [
          el('span', { class: 'hint' }, fmtBytes(file.size)),
          el('a', { class: 'link-btn', href: viewHref(rel), target: '_blank', rel: 'noopener' }, '查看'),
          el('a', { class: 'link-btn', href: downloadHref(rel) }, '下载'),
        ]),
      ]));
    }
    box.append(group);
  }
}

function renderDb(box, db) {
  clear(box);
  const entries = [
    [db && db.regression, '回归验证库'],
    [db && db.snapshots, '预测快照库'],
    [db && db.hhad, '让球回测库'],
    [db && db.historical, '历史赔率库'],
  ];
  for (const [info, fallback] of entries) {
    if (!info) continue;
    const card = el('div', { class: 'db-card' }, [el('h4', {}, info.label || fallback)]);
    card.append(el('div', { class: 'db-path' }, info.path || ''));
    if (!info.exists) {
      card.append(el('span', { class: 'tag gray' }, '未创建'));
    } else {
      const tags = el('div', { class: 'db-tables' });
      for (const table of info.tables || []) {
        tags.append(el('span', { class: 'tag' }, `${table.name} ${fmtNum(table.rows)}`));
      }
      if (!(info.tables || []).length) tags.append(el('span', { class: 'hint' }, '无已知表'));
      card.append(tags);
      if (info.latest_verify) {
        card.append(el('div', { class: 'hint mt8' },
          `最近验证 ${info.latest_verify.date} · ${info.latest_verify.matches} 场`));
      }
      const hasSim = (info.sim_status && Object.keys(info.sim_status).length) || info.sim_legacy;
      if (hasSim) {
        const sim = el('div', { class: 'db-tables mt6' });
        for (const [status, count] of Object.entries(info.sim_status)) {
          sim.append(el('span', { class: 'tag blue' }, `${status} ${count}`));
        }
        if (info.sim_legacy) {
          sim.append(el('span', { class: 'tag gray', title: '旧金额口径记录，已排除在统计外' },
            `历史遗留 ${info.sim_legacy}`));
        }
        card.append(sim);
      }
      if (info.error) card.append(el('div', { class: 'hint' }, `读取失败: ${info.error}`));
    }
    box.append(card);
  }
}

/* ---------------- 任务中心 ---------------- */

async function loadActions() {
  if (state.actions) return;
  const data = await api('/api/actions');
  state.actions = data.actions || [];
  renderActionList();
}

function renderActionList() {
  const box = $('action-list');
  clear(box);
  const groups = [];
  for (const action of state.actions || []) {
    let group = groups.find((g) => g.name === action.group);
    if (!group) { group = { name: action.group, items: [] }; groups.push(group); }
    group.items.push(action);
  }
  for (const group of groups) {
    box.append(el('div', { class: 'action-group-title' }, group.name));
    for (const action of group.items) {
      box.append(el('button', {
        class: `action-item${state.selectedAction === action.id ? ' active' : ''}`,
        'aria-pressed': state.selectedAction === action.id ? 'true' : 'false',
        onclick: () => selectAction(action.id),
      }, [el('strong', {}, action.label), el('span', {}, action.desc || '')]));
    }
  }
}

async function loadPredictions(force) {
  if (state.predictions && !force) return state.predictions;
  const data = await api('/api/predictions');
  state.predictions = data.items || [];
  return state.predictions;
}

async function selectAction(actionId) {
  const action = (state.actions || []).find((item) => item.id === actionId);
  if (!action) return;
  state.selectedAction = actionId;
  renderActionList();
  const panel = $('action-panel');
  clear(panel);
  panel.append(
    el('div', { class: 'panel-head' }, [
      el('h2', {}, [action.label, ' ', el('span', { class: 'tag' }, action.group)]),
    ]),
    el('p', { class: 'form-desc' }, action.desc || ''),
  );

  const fields = action.fields || [];
  let predictions = [];
  if (fields.some((f) => f.options === 'predictions')) {
    try { predictions = await loadPredictions(); } catch (error) { handleError(error); }
  }

  const form = el('form', { class: 'form' });
  const inline = el('div', { class: 'row-inline' });
  let inlineCount = 0;

  for (const field of fields) {
    if (field.type === 'checkbox') {
      const input = el('input', { type: 'checkbox', name: field.name });
      form.append(el('div', { class: 'check-row' }, [
        input, el('span', {}, field.label || field.name),
      ]));
      continue;
    }
    const label = el('label', {}, field.label || field.name);
    let input;
    if (field.type === 'select') {
      input = el('select', { name: field.name });
      let options = field.options;
      if (options === 'predictions') {
        options = [['', '使用最新预测'], ...predictions.map((p) => [p.file, `${p.file} · ${p.n_matches} 场`])];
      }
      for (const [value, text] of options || []) {
        const option = el('option', { value }, text);
        if (value === (field.default ?? '')) option.selected = true;
        input.append(option);
      }
    } else {
      const maxLength = field.name === 'source' ? 16 : (['canon', 'alias'].includes(field.name) ? 32 : 80);
      input = el('input', {
        type: field.type === 'number' ? 'number' : 'text', name: field.name,
        placeholder: field.placeholder || '', required: !!field.required, maxlength: maxLength,
        min: field.min, step: field.step, value: field.default ?? '',
      });
    }
    label.append(input);
    if (fields.length > 1 && ['text', 'number', 'select'].includes(field.type) && field.name !== 'file') {
      inline.append(label);
      inlineCount += 1;
    } else {
      form.append(label);
    }
  }
  if (inlineCount) form.append(inline);

  if (action.confirm) {
    const input = el('input', { type: 'checkbox', name: 'confirm' });
    form.append(el('div', { class: 'check-row' }, [
      input,
      el('span', {}, action.confirm_message || '我明白该操作会改写标定/参数文件，确认执行。'),
    ]));
  }

  const submit = el('button', { class: 'primary-btn', type: 'submit' }, '启动任务');
  form.append(el('div', { class: 'form-actions' }, [submit, el('span', { class: 'hint' }, '任务在后台运行，可切走页面')]));
  form.addEventListener('submit', (event) => submitAction(event, action, form, submit));
  panel.append(form);
  if (window.innerWidth <= 940) {
    panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
}

async function submitAction(event, action, form, button) {
  event.preventDefault();
  if (state.busy) return;
  const params = {};
  new FormData(form).forEach((value, key) => { params[key] = value; });
  form.querySelectorAll('input[type=checkbox]').forEach((box) => {
    params[box.name] = box.checked;
  });
  state.busy = true;
  button.disabled = true;
  button.textContent = '启动中…';
  try {
    const data = await api('/api/jobs', { method: 'POST', json: { action: action.id, params } });
    toast(`已启动：${data.job.title}`);
    await loadJobs();
    await openLog(data.job.id);
  } catch (error) {
    handleError(error);
  } finally {
    state.busy = false;
    button.disabled = false;
    button.textContent = '启动任务';
  }
}

async function loadJobs(quiet) {
  try {
    const data = await api('/api/jobs');
    state.jobs = data.jobs || [];
    renderJobs();
    const running = data.jobs.filter((job) => job.status === 'running').length;
    $('jobs-hint').textContent = `共 ${data.jobs.length} 个 · 运行中 ${running}`;
    setHealth(true);
  } catch (error) {
    if (!quiet) handleError(error);
    setHealth(false);
  }
}

function renderJobs() {
  const table = $('jobs-table');
  clear(table);
  table.append(el('thead', {}, el('tr', {}, [
    el('th', {}, '开始时间'), el('th', {}, '任务'), el('th', {}, '状态'),
    el('th', {}, '耗时'), el('th', {}, '退出码'), el('th', {}, '操作'),
  ])));
  const tbody = el('tbody', {});
  if (!state.jobs.length) {
    tbody.append(el('tr', {}, el('td', { colspan: 6 }, el('div', { class: 'empty' }, '还没有任务'))));
  }
  for (const job of state.jobs) {
    const tools = el('div', { class: 'head-tools' }, [
      el('button', { class: 'ghost-btn', onclick: () => openLog(job.id) }, '日志'),
    ]);
    if (job.status === 'running') {
      tools.append(el('button', {
        class: 'ghost-btn', onclick: () => stopJob(job.id),
      }, '停止'));
    }
    const row = el('tr', {}, [
      cell('开始时间', job.started_at || job.created_at || '—', 'hint'),
      cell('任务', [el('div', { class: 'mono' }, job.title), el('div', { class: 'hint mono' }, `#${job.id}`)]),
      cell('状态', statusBadge(job.status)),
      cell('耗时', jobDuration(job), 'hint'),
      cell('退出码', job.exit_code === null || job.exit_code === undefined ? '—' : job.exit_code, 'mono'),
      cell('操作', tools),
    ]);
    if (state.selectedJob === job.id) row.className = 'row-selected';
    tbody.append(row);
  }
  table.append(tbody);
}

async function stopJob(jobId) {
  if (!await confirmDialog('停止任务', '确认停止该任务？已产生的输出会保留。', '停止任务', true)) return;
  try {
    await api(`/api/jobs/${encodeURIComponent(jobId)}/stop`, { method: 'POST' });
    toast('已发送停止信号，最多 5 秒后强制结束');
    await loadJobs();
    if (state.logJobId === jobId) await fetchLog(false);
  } catch (error) {
    handleError(error);
  }
}

async function openLog(jobId) {
  state.selectedJob = jobId;
  state.logJobId = jobId;
  state.logOffset = 0;
  $('log-panel').hidden = false;
  $('log-view').textContent = '';
  renderJobs();
  await fetchLog(true);
}

async function fetchLog(reset) {
  const jobId = state.logJobId;
  if (!jobId || state.logLoading) return;
  state.logLoading = true;
  try {
    if (reset) { state.logOffset = 0; $('log-view').textContent = ''; }
    const data = await api(`/api/jobs/${encodeURIComponent(jobId)}/log?offset=${state.logOffset}`);
    if (state.logJobId !== jobId) return;
    const job = data.job;
    $('log-title').textContent = `运行日志 · ${job.title}`;
    if (data.log.text) {
      $('log-view').textContent += data.log.text;
      state.logOffset = data.log.offset;
    }
    const view = $('log-view');
    if ($('log-autoscroll').checked) view.scrollTop = view.scrollHeight;
    if (job.status !== 'running') {
      const button = $('log-refresh');
      button.textContent = `状态: ${STATUS_LABEL[job.status] || job.status}`;
      setTimeout(() => { button.textContent = '刷新'; }, 4000);
    }
  } catch (error) {
    handleError(error);
  } finally {
    state.logLoading = false;
  }
}

$('log-close').addEventListener('click', () => {
  $('log-panel').hidden = true;
  state.logJobId = null;
  state.selectedJob = null;
  renderJobs();
});
$('log-refresh').addEventListener('click', () => fetchLog(false));
$('jobs-refresh').addEventListener('click', () => loadJobs());

/* ---------------- 产物 ---------------- */

document.querySelectorAll('#kind-chips .chip').forEach((chip) => {
  chip.addEventListener('click', () => {
    state.kind = chip.dataset.kind;
    document.querySelectorAll('#kind-chips .chip').forEach((item) => {
      item.classList.toggle('active', item === chip);
      item.setAttribute('aria-pressed', String(item === chip));
    });
    loadArtifacts();
  });
});

async function loadArtifacts() {
  const table = $('art-table');
  clear(table);
  try {
    if (state.kind === 'pred_json') {
      const data = await api('/api/predictions');
      renderArtifactRows(table, data.items || [], (item) => ({
        name: item.file, size: item.size, mtime: item.mtime || item.saved_at,
        view: () => previewPrediction(item.file),
        download: `/download?path=${encodeURIComponent('predictions/' + item.file)}`,
        note: `${item.n_matches} 场`,
      }));
      return;
    }
    const data = await api('/api/outputs?kind=' + encodeURIComponent(state.kind));
    renderArtifactRows(table, data.items || [], (item) => {
      const lower = item.name.toLowerCase();
      const canView = item.viewable || lower.endsWith('.pdf') || lower.endsWith('.html') || lower.endsWith('.htm');
      return {
        name: item.name, size: item.size, mtime: item.mtime,
        view: canView ? () => window.open(viewHref(filePath(item.url)), '_blank', 'noopener') : null,
        download: downloadHref(filePath(item.url)),
        note: '',
      };
    });
  } catch (error) {
    handleError(error);
    table.append(el('tbody', {}, el('tr', {}, el('td', {}, el('div', { class: 'empty' }, error.message)))));
  }
}

function renderArtifactRows(table, items, mapper) {
  clear(table);
  table.append(el('thead', {}, el('tr', {}, [
    el('th', {}, '文件'), el('th', {}, '大小'), el('th', {}, '修改时间'), el('th', {}, '操作'),
  ])));
  const tbody = el('tbody', {});
  if (!items.length) {
    tbody.append(el('tr', {}, el('td', { colspan: 4 }, el('div', { class: 'empty' }, '暂无产物'))));
  }
  for (const item of items) {
    const view = mapper(item);
    const tools = el('div', { class: 'head-tools' });
    if (view.view) {
      tools.append(el('button', { class: 'ghost-btn', onclick: view.view }, '查看'));
    }
    tools.append(el('a', { class: 'ghost-btn', href: view.download }, '下载'));
    tbody.append(el('tr', {}, [
      cell('文件', [
        el('div', { class: 'mono' }, view.name),
        view.note ? el('div', { class: 'hint' }, view.note) : null,
      ]),
      cell('大小', fmtBytes(view.size), 'hint'),
      cell('修改时间', view.mtime || '—', 'hint'),
      cell('操作', tools),
    ]));
  }
  table.append(tbody);
}

/* ---------------- 数据管理 ---------------- */

async function loadData() {
  try {
    const [db, files] = await Promise.all([api('/api/db'), api('/api/datafiles')]);
    renderDb($('data-db'), db);
    renderDataFiles(files.items || []);
  } catch (error) {
    handleError(error);
  }
}

function renderDataFiles(items) {
  const table = $('data-files');
  clear(table);
  table.append(el('thead', {}, el('tr', {}, [
    el('th', {}, '文件名'), el('th', {}, '大小'), el('th', {}, '修改时间'), el('th', {}, '操作'),
  ])));
  const tbody = el('tbody', {});
  if (!items.length) {
    tbody.append(el('tr', {}, el('td', { colspan: 4 }, el('div', { class: 'empty' }, '暂无标定文件'))));
  }
  for (const item of items) {
      tbody.append(el('tr', {}, [
        cell('文件名', item.name, 'mono'),
        cell('大小', fmtBytes(item.size), 'hint'),
        cell('修改时间', item.mtime || '—', 'hint'),
        cell('操作', el('div', { class: 'head-tools' }, [
          el('button', { class: 'ghost-btn', onclick: () => previewDataFile(item.name) }, '预览'),
          el('a', { class: 'ghost-btn', href: downloadHref(`predictions/${item.name}`) }, '下载'),
        ])),
      ]));
  }
  table.append(tbody);
}

$('db-backup').addEventListener('click', async () => {
  const button = $('db-backup');
  button.disabled = true;
  try {
    const data = await api('/api/db/backup', { method: 'POST' });
    toast(`已备份：${data.backup.path}`);
    addEvent(`手动备份回归库 → ${data.backup.path}`);
    await loadData();
  } catch (error) {
    handleError(error);
  } finally {
    button.disabled = false;
  }
});

$('team-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.target;
  const button = form.querySelector('button[type=submit]');
  const params = {};
  new FormData(form).forEach((value, key) => { params[key] = value; });
  button.disabled = true;
  try {
    const data = await api('/api/jobs', { method: 'POST', json: { action: 'teamnames', params } });
    toast(`已提交：${data.job.title}`);
    addEvent(`队名维护任务已启动：#${data.job.id}`);
    form.querySelector('input[name=alias]').value = '';
    await loadJobs(true);
  } catch (error) {
    handleError(error);
  } finally {
    button.disabled = false;
  }
});

function addEvent(text) {
  const list = $('event-log');
  const time = new Date().toLocaleTimeString('zh-CN', { hour12: false });
  list.prepend(el('li', {}, [el('time', {}, time), el('span', {}, text)]));
  while (list.children.length > 30) list.lastChild.remove();
}

/* ---------------- 预览弹窗 ---------------- */

const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function showModalShell(title) {
  const mask = $('modal');
  if (mask.hidden) state.modalReturnFocus = document.activeElement;
  $('modal-title').textContent = title;
  mask.hidden = false;
}

function showModal(title, text, download) {
  state.modalResolve = null;
  const body = $('modal-body');
  clear(body);
  body.append(el('pre', { class: 'modal-code' }, text));
  const link = $('modal-download');
  link.onclick = download ? () => { window.location.href = download; } : null;
  link.hidden = !download;
  $('modal-foot').hidden = true;
  showModalShell(title);
  $('modal-close').focus();
}

function finishModal(value) {
  const resolve = state.modalResolve;
  state.modalResolve = null;
  closeModal();
  if (resolve) resolve(value);
}

function closeModal() {
  const mask = $('modal');
  if (mask.hidden) return;
  const resolve = state.modalResolve;
  state.modalResolve = null;
  mask.hidden = true;
  const back = state.modalReturnFocus;
  state.modalReturnFocus = null;
  if (back && typeof back.focus === 'function' && document.contains(back)) back.focus();
  if (resolve) resolve(null);
}

/* 统一 Dialog: 替换原生 prompt / confirm */
function openDialog({ title, message, input, confirmText = '确认', cancelText = '取消', danger = false }) {
  const body = $('modal-body');
  clear(body);
  body.append(el('p', { class: 'dialog-msg' }, message));
  let field = null;
  if (input) {
    field = el('input', {
      class: 'dialog-input',
      type: input.type || 'text',
      placeholder: input.placeholder || '',
      value: input.value || '',
      'aria-label': input.label || title,
    });
    body.append(field);
  }
  const foot = $('modal-foot');
  clear(foot);
  const cancel = el('button', {
    class: 'ghost-btn', type: 'button', onclick: () => closeModal(),
  }, cancelText);
  const confirmBtn = el('button', {
    class: 'primary-btn small' + (danger ? ' danger' : ''), type: 'button',
    onclick: () => finishModal(field ? field.value.trim() : true),
  }, confirmText);
  foot.append(cancel, confirmBtn);
  foot.hidden = false;
  const link = $('modal-download');
  link.hidden = true;
  link.onclick = null;
  showModalShell(title);
  if (field) {
    field.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        finishModal(field.value.trim());
      }
    });
  }
  return new Promise((resolve) => {
    state.modalResolve = resolve;
    (field || (danger ? cancel : confirmBtn)).focus();
  });
}

function confirmDialog(title, message, confirmText, danger) {
  return openDialog({ title, message, confirmText, danger: !!danger })
    .then((value) => value === true);
}

function promptDialog(title, message, input) {
  return openDialog({ title, message, input, confirmText: '验证' });
}

$('modal-close').addEventListener('click', closeModal);
$('modal').addEventListener('click', (event) => {
  if (event.target === $('modal')) closeModal();
});
document.addEventListener('keydown', (event) => {
  const mask = $('modal');
  if (mask.hidden) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    closeModal();
    return;
  }
  if (event.key !== 'Tab') return;
  const items = Array.from(mask.querySelectorAll(FOCUSABLE)).filter(
    (node) => !node.hidden && !node.closest('[hidden]')
  );
  if (!items.length) {
    event.preventDefault();
    mask.querySelector('.modal').focus();
    return;
  }
  const first = items[0];
  const last = items[items.length - 1];
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  } else if (!mask.contains(document.activeElement)) {
    event.preventDefault();
    first.focus();
  }
});

function prettyJson(text) {
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch (error) { return text; }
}

async function previewPrediction(name) {
  showModal(name, '加载中…', null);
  try {
    const data = await api('/api/prediction?file=' + encodeURIComponent(name));
    showModal(name, prettyJson(data.content), downloadHref(`predictions/${name}`));
  } catch (error) {
    showModal(name, `加载失败：${error.message}`, null);
  }
}

async function previewDataFile(name) {
  showModal(name, '加载中…', null);
  try {
    const data = await api('/api/datafile?name=' + encodeURIComponent(name));
    showModal(name, prettyJson(data.content), downloadHref(`predictions/${name}`));
  } catch (error) {
    showModal(name, `加载失败：${error.message}`, null);
  }
}

/* ---------------- 健康度 & 轮询 ---------------- */

function setHealth(ok) {
  const dot = $('health-dot');
  dot.classList.toggle('ok', !!ok);
  dot.classList.toggle('bad', !ok);
  if (!ok) $('top-status').textContent = '服务异常';
}

setInterval(() => { $('footer-time').textContent = new Date().toLocaleString('zh-CN', { hour12: false }); }, 1000);

setInterval(async () => {
  if (!document.getElementById('view-jobs').classList.contains('active')) return;
  await loadJobs(true);
  if (!$('log-panel').hidden && state.logJobId) await fetchLog(false);
}, 2500);

setInterval(async () => {
  try {
    await api('/api/health');
    setHealth(true);
    if ($('top-status').textContent === '服务异常') $('top-status').textContent = '服务正常';
  } catch (error) {
    setHealth(false);
  }
}, 20000);

setInterval(async () => {
  if (!document.getElementById('view-overview').classList.contains('active')) return;
  await loadReadiness();
}, 60000);

/* ---------------- 自动化调度 ---------------- */

function renderScheduler(st) {
  state.sched = st;
  const on = !!st.enabled;
  const stateEl = $('sched-state');
  stateEl.textContent = on ? '全自动已启用' : '全自动已关闭';
  stateEl.className = 'big ' + (on ? 'on' : 'off');
  const toggle = $('sched-toggle');
  toggle.classList.toggle('on', on);
  toggle.setAttribute('aria-pressed', String(on));
  toggle.textContent = on ? '关闭全自动' : '启用全自动';

  const running = !!st.running;
  $('sched-sub').textContent = running
    ? `流水线运行中: ${st.active_task || ''} (${st.active_run_id || ''})`
    : (on ? '调度器运行中, 按计划自动执行' : '开启后将按计划自动执行预测与回测');

  const last = st.last_run || {};
  const nextBits = [];
  for (const [tid, t] of Object.entries(st.next_run || {})) {
    if (t) nextBits.push(`${tid}: ${t}`);
  }
  $('sched-next').textContent = nextBits.length ? '下次: ' + nextBits.join(' | ') : '暂无计划';

  // 任务卡片
  const box = $('sched-tasks');
  clear(box);
  const tasks = st.tasks || [];
  if (!tasks.length) {
    box.append(el('div', { class: 'empty' }, '暂无任务配置'));
  }
  for (const t of tasks) {
    const isDaily = t.mode !== 'interval';
    const timeInput = el('input', {
      type: isDaily ? 'time' : 'number',
      value: isDaily ? (t.time || '12:00') : String(t.interval_hours || 12),
      min: isDaily ? null : '1', max: isDaily ? null : '168',
      step: isDaily ? null : '1',
      title: isDaily ? '每日执行时间' : '间隔小时数',
      dataset: { field: isDaily ? 'time' : 'interval_hours', id: t.id },
    });
    const modeSel = el('select', {
      title: '执行模式', dataset: { field: 'mode', id: t.id },
      onchange: () => loadScheduler(), // 模式变更需重渲染输入类型
    }, [
      el('option', { value: 'daily', text: '每日', selected: isDaily }),
      el('option', { value: 'interval', text: '间隔', selected: !isDaily }),
    ]);
    const enSel = el('select', {
      title: '任务开关', dataset: { field: 'enabled', id: t.id },
    }, [
      el('option', { value: '1', text: '启用', selected: !!t.enabled }),
      el('option', { value: '0', text: '停用', selected: !t.enabled }),
    ]);
    const runBtn = el('button', {
      class: 'ghost-btn small', text: '立即运行',
      onclick: async () => {
        try {
          const r = await api('/api/scheduler/run', {
            method: 'POST', json: { task_id: t.id },
          });
          toast(`已启动 ${r.stage} (${r.run_id})`);
          setTimeout(loadScheduler, 800);
        } catch (e) { handleError(e); }
      },
    });
    const card = el('div', { class: 'sched-task' }, [
      el('div', {}, [
        el('div', { class: 't-name' }, t.label || t.id),
        el('div', { class: 't-meta' },
          `阶段: ${t.stage} · ${t.dry_run ? '试运行(不推送)' : '自动发布到 Pages'}`),
      ]),
      el('div', {}, [el('div', { class: 't-meta' }, '执行模式'), modeSel]),
      el('div', {}, [
        el('div', { class: 't-meta' }, isDaily ? '每日时间' : '间隔(小时)'),
        timeInput,
      ]),
      el('div', { class: 't-actions' }, [enSel, runBtn]),
    ]);
    box.append(card);
  }

  // 保存按钮 (收集变更)
  box.append(el('div', { style: 'padding:2px 15px 14px' },
    el('button', { class: 'primary-btn', text: '保存任务配置', onclick: saveSchedulerConfig })));

  // 运行历史
  renderSchedulerRuns();
}

async function loadScheduler() {
  try {
    const st = await api('/api/scheduler');
    renderScheduler(st);
  } catch (e) { handleError(e); }
}

async function saveSchedulerConfig() {
  const tasks = [];
  document.querySelectorAll('#sched-tasks [data-field]').forEach((node) => {
    const { field, id } = node.dataset;
    let task = tasks.find((t) => t.id === id);
    if (!task) { task = { id }; tasks.push(task); }
    let v = node.value;
    if (field === 'enabled') v = v === '1';
    else if (field === 'interval_hours') v = Number(v);
    task[field] = v;
  });
  try {
    await api('/api/scheduler/config', { method: 'POST', json: { tasks } });
    toast('任务配置已保存');
    await loadScheduler();
  } catch (e) { handleError(e); }
}

async function renderSchedulerRuns() {
  let runs = [];
  try {
    const data = await api('/api/scheduler/runs');
    runs = data.runs || [];
  } catch (e) { /* 表格留空 */ }
  const table = $('sched-runs');
  clear(table);
  $('sched-runs-hint').textContent = `共 ${runs.length} 条`;
  const thead = el('thead', {}, el('tr', {}, [
    el('th', { text: '运行ID' }), el('th', { text: '阶段' }),
    el('th', { text: '状态' }), el('th', { text: '开始时间' }),
    el('th', { text: '步骤' }),
  ]));
  const tbody = el('tbody', {});
  if (!runs.length) {
    tbody.append(el('tr', {}, el('td', { colspan: '5', class: 'empty' }, '暂无运行记录')));
  }
  for (const run of runs) {
    const steps = (run.steps || []).map((s) =>
      `${s.label}:${s.status === 'done' ? '✓' : '✗'}`).join(' ');
    tbody.append(el('tr', {}, [
      cell('运行ID', run.run_id || '—', 'mono'),
      cell('阶段', run.stage || '—'),
      cell('状态', el('span', {
        class: 'run-badge run-' + (run.status || 'failed'),
        text: run.status === 'done' ? '成功' : run.status === 'failed' ? '失败' : run.status,
      })),
      cell('开始时间', run.started_at || '—'),
      cell('步骤', steps || '—', 'run-steps'),
    ]));
  }
  table.append(thead, tbody);
}

$('sched-toggle').addEventListener('click', async () => {
  const on = !!(state.sched && state.sched.enabled);
  try {
    await api('/api/scheduler/config', { method: 'POST', json: { enabled: !on } });
    toast(on ? '全自动已关闭' : '全自动已启用');
    await loadScheduler();
  } catch (e) { handleError(e); }
});
$('sched-run-new').addEventListener('click', async () => {
  try {
    const r = await api('/api/scheduler/run', {
      method: 'POST', json: { stage: 'forecast' },
    });
    toast(`已启动赛前预测 (${r.run_id})`);
    setTimeout(loadScheduler, 800);
  } catch (e) { handleError(e); }
});
$('sched-run-review').addEventListener('click', async () => {
  try {
    const r = await api('/api/scheduler/run', {
      method: 'POST', json: { stage: 'review' },
    });
    toast(`已启动赛后回测 (${r.run_id})`);
    setTimeout(loadScheduler, 800);
  } catch (e) { handleError(e); }
});
$('sched-refresh').addEventListener('click', loadScheduler);

/* ---------------- 主题切换 ---------------- */
const THEME_ICONS = {
  dark: '<svg class="ico" aria-hidden="true" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2.5M12 19.5V22M4.9 4.9l1.8 1.8M17.3 17.3l1.8 1.8M2 12h2.5M19.5 12H22M4.9 19.1l1.8-1.8M17.3 6.7l1.8-1.8"/></svg>',
  light: '<svg class="ico" aria-hidden="true" viewBox="0 0 24 24"><path d="M20 14.5A8 8 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z"/></svg>',
};
function setConsoleTheme(theme) {
  const dark = theme === 'dark';
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  const btn = $('theme-toggle');
  if (btn) {
    btn.innerHTML = THEME_ICONS[dark ? 'light' : 'dark'] + `<span class="theme-label">${dark ? '浅色' : '深色'}</span>`;
    btn.setAttribute('aria-label', dark ? '切换到浅色主题' : '切换到深色主题');
    btn.setAttribute('aria-pressed', dark ? 'true' : 'false');
  }
  try { localStorage.setItem('console-theme', dark ? 'dark' : 'light'); } catch (e) {}
}
setConsoleTheme(document.documentElement.dataset.theme || 'light');
$('theme-toggle').addEventListener('click', () => {
  setConsoleTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
});

/* ---------------- 启动 ---------------- */
loadOverview();
