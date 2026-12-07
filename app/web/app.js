/* Interface Mock Server 管理控制台 —— 原生 JS 单页，无构建链 */
'use strict';

const PROTOCOL_LABELS = {
  http: 'HTTP(S)', ws: 'WebSocket', tcp: 'TCP', soap: 'SOAP',
  dubbo: 'Dubbo', sql: 'SQL (MySQL)', admin: '管理端'
};
const PAGE_TITLES = {
  overview: ['总览', '六种协议，一套规则引擎'],
  http: ['HTTP(S) 规则', 'catch-all 路由 · 双端口共用规则'],
  ws: ['WebSocket 规则', '消息匹配 · 回显 · 定时推送'],
  tcp: ['TCP 规则', '原始字节流 · 三种拆包模式'],
  soap: ['SOAP 规则', 'SOAP 1.1/1.2 · 动态 WSDL'],
  dubbo: ['Dubbo 规则', '直连模式 · Hessian2 序列化'],
  sql: ['SQL 规则', 'MySQL 协议级仿真 · 预设表数据'],
  logs: ['请求日志', '全协议请求留痕 · 筛选与回放'],
  settings: ['设置', '端口 · 证书 · 日志策略']
};

const state = {
  page: 'overview',
  meta: null,
  rules: [],
  logs: [],
  logTotal: 0,
  logFilters: { protocol: '', keyword: '', onlyMissed: false, limit: 50 },
  draft: null,
  drawerKind: null,
  currentRuleId: null
};

const $ = (sel) => document.querySelector(sel);
const esc = (value) => String(value == null ? '' : value)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

function matchSummary(rule) {
  if (!rule.matchers || !rule.matchers.length) return '全部请求';
  return rule.matchers.map((m) => {
    const p = m.params || {};
    return p.pattern || p.keyword || p.hex || p.value || p.name || m.type;
  }).join(' & ');
}

function toast(message, type = 'ok') {
  const wrap = $('#toast-wrap');
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = message;
  wrap.appendChild(el);
  setTimeout(() => el.remove(), 3200);
}

async function api(path, options = {}) {
  const opts = { ...options };
  if (opts.body && typeof opts.body !== 'string') {
    opts.body = JSON.stringify(opts.body);
  }
  opts.headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
  let response;
  try {
    response = await fetch(path, opts);
  } catch (err) {
    throw new Error(`无法连接管理端: ${err.message}`);
  }
  let payload;
  try {
    payload = await response.json();
  } catch (err) {
    throw new Error(`管理端返回非 JSON 内容 (HTTP ${response.status})`);
  }
  if (payload.code !== 0) throw new Error(payload.message || '请求失败');
  return payload.data;
}

/* ------------------------------- 导航 ------------------------------- */

function navigate(page) {
  state.page = page;
  document.querySelectorAll('.nav-item').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.page === page);
  });
  const titles = PAGE_TITLES[page] || [page, ''];
  $('#page-title').textContent = titles[0];
  $('#page-subtitle').textContent = titles[1];
  refresh();
}

function bindNav() {
  document.querySelectorAll('.nav-item').forEach((btn) => {
    btn.addEventListener('click', () => navigate(btn.dataset.page));
  });
  $('#refresh-btn').addEventListener('click', refresh);
  $('#theme-toggle').addEventListener('click', () => {
    const next = document.body.dataset.theme === 'dark' ? 'light' : 'dark';
    document.body.dataset.theme = next;
    localStorage.setItem('mock-theme', next);
  });
  const saved = localStorage.getItem('mock-theme');
  if (saved) document.body.dataset.theme = saved;
}

async function refreshStatusPills() {
  try {
    const data = await api('/api/system/status');
    const parts = Object.entries(data.protocols).map(([key, value]) => {
      const cls = value.running ? 'up' : (value.enabled ? 'down' : 'idle');
      return `<span class="pill ${cls}" title="${esc(PROTOCOL_LABELS[key])} 端口 ${value.ports.join('/')}">
        <i></i>${esc(PROTOCOL_LABELS[key])}</span>`;
    });
    $('#status-pills').innerHTML = parts.join('');
  } catch (err) {
    $('#status-pills').innerHTML = `<span class="pill down"><i></i>管理端离线</span>`;
  }
}

async function refresh() {
  await refreshStatusPills();
  const page = state.page;
  if (page === 'overview') return renderOverview();
  if (page === 'logs') return renderLogs();
  if (page === 'settings') return renderSettings();
  return renderRulesPage(page);
}

/* ------------------------------- 总览 ------------------------------- */

async function renderOverview() {
  const content = $('#content');
  content.innerHTML = '<div class="loading">加载总览数据…</div>';
  try {
    const [status, stats, logs] = await Promise.all([
      api('/api/system/status'),
      api('/api/rules/stats'),
      api('/api/logs?limit=5')
    ]);
    const cards = Object.entries(status.protocols).map(([key, info]) => {
      const bucket = stats.by_protocol[key] || { rules: 0, enabled: 0, hits: 0 };
      const cls = info.running ? 'up' : (info.enabled ? 'down' : 'idle');
      return `<article class="card protocol-card">
        <div class="card-head"><span class="proto-badge ${key}">${esc(PROTOCOL_LABELS[key])}</span>
          <span class="status-dot ${cls}">${info.running ? '运行中' : (info.enabled ? '已停止' : '未启用')}</span></div>
        <div class="card-ports">:${info.ports.join(' / :')}</div>
        <div class="card-metrics">
          <div><strong>${bucket.rules}</strong><span>规则</span></div>
          <div><strong>${bucket.enabled}</strong><span>启用</span></div>
          <div><strong>${bucket.hits}</strong><span>命中</span></div>
        </div>
        <button class="text-btn" data-goto="${key}">管理规则 →</button>
      </article>`;
    }).join('');

    const recentRows = (logs.items || []).map((row) => `
      <tr><td>${esc(row.ts)}</td><td><span class="tag">${esc(row.protocol)}</span></td>
      <td>${esc(row.summary)}</td><td>${row.hit ? '<span class="yes">命中</span>' : '<span class="no">未命中</span>'}</td>
      <td>${esc(row.latency_ms)} ms</td></tr>`).join('');

    content.innerHTML = `
      <section class="hero">
        <div><h2>一站式多协议 Mock 服务</h2>
        <p>单进程监听 6 类协议端口，规则保存即生效（≤1 秒），所有请求自动留痕。</p></div>
        <div class="hero-cmd"><code>python main.py start --all</code>
        <button class="ghost-btn" id="copy-cmd">复制命令</button></div>
      </section>
      <div class="section-title">协议状态 <small>共 ${Object.keys(status.protocols).length} 类 · 管理端 :${status.admin.port}</small></div>
      <div class="card-grid">${cards}</div>
      <div class="section-title">最近请求 <button class="link-btn" data-goto="logs">查看全部 →</button></div>
      <div class="table-wrap"><table><thead><tr><th>时间</th><th>协议</th><th>请求摘要</th><th>结果</th><th>耗时</th></tr></thead>
      <tbody>${recentRows || '<tr><td colspan="5" class="empty">暂无请求日志</td></tr>'}</tbody></table></div>
      <div class="hint-box">提示：使用 <code>python main.py start --only http,ws</code> 可只启动指定协议；管理端始终可用。</div>
    `;
    content.querySelectorAll('[data-goto]').forEach((el) => {
      el.addEventListener('click', () => navigate(el.dataset.goto));
    });
    $('#copy-cmd').addEventListener('click', async () => {
      try { await navigator.clipboard.writeText('python main.py start --all'); toast('命令已复制'); }
      catch (err) { toast('复制失败，请手动选择', 'error'); }
    });
  } catch (err) {
    content.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

/* ------------------------------- 规则页 ------------------------------- */

async function renderRulesPage(protocol) {
  const content = $('#content');
  content.innerHTML = '<div class="loading">加载规则…</div>';
  try {
    state.rules = await api(`/api/rules?protocol=${encodeURIComponent(protocol)}`);
    const rows = state.rules.map((rule) => `
      <tr>
        <td><label class="switch"><input type="checkbox" class="rule-toggle" data-id="${rule.id}" ${rule.enabled ? 'checked' : ''}><span></span></label></td>
        <td><strong>${esc(rule.name)}</strong><div class="muted">#${esc(rule.id.slice(0, 8))}</div></td>
        <td><code>${esc(matchSummary(rule))}</code></td>
        <td class="truncate">${esc(rule.action.type)} · ${esc(String(rule.action.params.body_template || rule.action.params.payload || rule.action.params.value || rule.action.params.table || '').slice(0, 40))}</td>
        <td>${esc(rule.action.params.delay_ms || 0)} ms</td>
        <td>${esc(rule.priority)}</td>
        <td><span class="hit-count">${esc(rule.hit_count)}</span></td>
        <td class="actions">
          <button class="mini-btn" data-act="edit" data-id="${rule.id}">编辑</button>
          <button class="mini-btn" data-act="copy" data-id="${rule.id}">复制</button>
          <button class="mini-btn danger" data-act="delete" data-id="${rule.id}">删除</button>
        </td>
      </tr>`).join('');

    content.innerHTML = `
      <div class="toolbar">
        <div class="toolbar-left"><span class="count-badge">${state.rules.length} 条规则</span>
          <span class="muted">优先级数字越小越先匹配，全部条件满足即命中</span></div>
        <div class="toolbar-right">
          <button class="ghost-btn" id="btn-import">⇧ YAML 导入</button>
          <button class="ghost-btn" id="btn-export">⇩ YAML 导出</button>
          <button class="primary-btn" id="btn-new">＋ 新建规则</button>
        </div>
      </div>
      <div class="table-wrap"><table><thead><tr>
        <th>启用</th><th>名称</th><th>匹配摘要</th><th>响应摘要</th><th>延迟</th><th>优先级</th><th>命中</th><th>操作</th>
      </tr></thead><tbody>${rows || `<tr><td colspan="8" class="empty">还没有 ${esc(PROTOCOL_LABELS[protocol])} 规则，点击「新建规则」开始配置</td></tr>`}</tbody></table></div>
      <div class="hint-box">WSDL 地址：<code>http://127.0.0.1:${state.meta ? state.meta.ports.soap : 8001}/MockService?wsdl</code> · 规则变更无需重启</div>
    `;
    $('#btn-new').addEventListener('click', () => openRuleDrawer(protocol, null));
    $('#btn-import').addEventListener('click', openImportDrawer);
    $('#btn-export').addEventListener('click', () => exportYaml(protocol));
    content.querySelectorAll('.rule-toggle').forEach((el) => {
      el.addEventListener('change', async () => {
        try {
          await api(`/api/rules/${el.dataset.id}/toggle`, {
            method: 'POST', body: { enabled: el.checked }
          });
          toast(el.checked ? '规则已启用' : '规则已禁用');
        } catch (err) { toast(err.message, 'error'); el.checked = !el.checked; }
      });
    });
    content.querySelectorAll('[data-act]').forEach((el) => {
      el.addEventListener('click', async () => {
        const id = el.dataset.id;
        const rule = state.rules.find((r) => r.id === id);
        if (!rule) return;
        if (el.dataset.act === 'edit') return openRuleDrawer(protocol, rule);
        if (el.dataset.act === 'copy') {
          const copy = JSON.parse(JSON.stringify(rule));
          delete copy.id; copy.name = `${rule.name} (副本)`;
          return openRuleDrawer(protocol, copy);
        }
        if (el.dataset.act === 'delete') {
          if (!confirm(`确定删除规则「${rule.name}」？`)) return;
          try { await api(`/api/rules/${id}`, { method: 'DELETE' }); toast('已删除'); refresh(); }
          catch (err) { toast(err.message, 'error'); }
        }
      });
    });
  } catch (err) {
    content.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

/* ------------------------------- 抽屉表单 ------------------------------- */

function openDrawer(title, subtitle, bodyHtml, kind) {
  state.drawerKind = kind;
  $('#drawer-title').textContent = title;
  $('#drawer-subtitle').textContent = subtitle;
  $('#drawer-body').innerHTML = bodyHtml;
  $('#drawer').classList.add('open');
  $('#drawer-mask').classList.add('open');
  $('#drawer-save').style.display = kind === 'detail' ? 'none' : '';
}

function closeDrawer() {
  $('#drawer').classList.remove('open');
  $('#drawer-mask').classList.remove('open');
  state.drawerKind = null;
  state.draft = null;
  state.currentRuleId = null;
}

function fieldHtml(field, value) {
  const name = esc(field.name);
  const current = value == null ? field.default : value;
  const common = `data-field="${name}"`;
  if (field.type === 'textarea') {
    return `<label class="form-field wide"><span>${esc(field.label)}</span>
      <textarea ${common} rows="4" placeholder="${esc(field.hint || '')}">${esc(current)}</textarea>
      ${field.hint ? `<small>${esc(field.hint)}</small>` : ''}</label>`;
  }
  if (field.type === 'select') {
    const options = (field.options || []).map((opt) =>
      `<option value="${esc(opt)}" ${String(current) === String(opt) ? 'selected' : ''}>${esc(opt)}</option>`).join('');
    return `<label class="form-field"><span>${esc(field.label)}</span><select ${common}>${options}</select></label>`;
  }
  const type = field.type === 'number' ? 'number' : 'text';
  return `<label class="form-field"><span>${esc(field.label)}</span>
    <input type="${type}" ${common} value="${esc(current)}" placeholder="${esc(field.hint || '')}" />
    ${field.hint ? `<small>${esc(field.hint)}</small>` : ''}</label>`;
}

function matcherHtml(matcher, index, registry) {
  const type = matcher.type in registry ? matcher.type : Object.keys(registry)[0];
  const fields = (registry[type] && registry[type].fields) || [];
  const options = Object.entries(registry).map(([key, value]) =>
    `<option value="${esc(key)}" ${key === type ? 'selected' : ''}>${esc(value.label)}</option>`).join('');
  return `<div class="rule-block" data-matcher="${index}">
    <div class="block-head"><span class="block-index">M${index + 1}</span>
      <select class="matcher-type" data-index="${index}">${options}</select>
      <button class="icon-btn small" data-remove-matcher="${index}" title="删除条件">✕</button></div>
    <div class="form-grid">${fields.map((f) => fieldHtml(f, matcher.params[f.name])).join('')}</div>
  </div>`;
}

function actionHtml(action, registry) {
  const type = action.type in registry ? action.type : Object.keys(registry)[0];
  const fields = (registry[type] && registry[type].fields) || [];
  const options = Object.entries(registry).map(([key, value]) =>
    `<option value="${esc(key)}" ${key === type ? 'selected' : ''}>${esc(value.label)}</option>`).join('');
  return `<div class="rule-block action-block">
    <div class="block-head"><span class="block-index action">A</span>
      <select id="action-type">${options}</select></div>
    <div class="form-grid">${fields.map((f) => fieldHtml(f, action.params[f.name])).join('')}</div>
  </div>`;
}

function renderRuleDrawerBody(draft) {
  const meta = state.meta;
  const matcherRegistry = meta.matchers[draft.protocol] || {};
  const actionRegistry = meta.actions[draft.protocol] || {};
  $('#drawer-body').innerHTML = `
    <div class="form-section">
      <div class="form-row">
        <label class="form-field"><span>规则名称</span><input data-rule="name" value="${esc(draft.name)}" placeholder="例如：用户查询接口 Mock" /></label>
        <label class="form-field small"><span>优先级</span><input type="number" data-rule="priority" value="${esc(draft.priority)}" /></label>
        <label class="form-field small"><span>标签（逗号分隔）</span><input data-rule="tags" value="${esc((draft.tags || []).join(','))}" /></label>
      </div>
      <label class="checkbox-line"><input type="checkbox" data-rule="enabled" ${draft.enabled ? 'checked' : ''} /> 启用该规则</label>
    </div>
    <div class="form-section"><h3>匹配条件 <small>全部满足才命中</small></h3>
      <div id="matchers">${draft.matchers.map((m, i) => matcherHtml(m, i, matcherRegistry)).join('')}</div>
      <button class="ghost-btn small-btn" id="add-matcher">＋ 添加匹配条件</button>
    </div>
    <div class="form-section"><h3>响应动作</h3>${actionHtml(draft.action, actionRegistry)}</div>
    <div class="form-section"><h3>试算（P1-01）</h3>
      <div class="form-row"><label class="form-field wide"><span>样例请求（JSON）</span>
        <textarea id="dry-sample" rows="3" placeholder='{"method":"GET","path":"/api/user/1","query":{},"headers":{}}'></textarea></label></div>
      <button class="ghost-btn small-btn" id="dry-run">试算是否命中</button>
      <pre id="dry-result" class="result-pre" hidden></pre>
    </div>`;

  $('#add-matcher').addEventListener('click', () => {
    collectDrawerForm();
    const firstType = Object.keys(matcherRegistry)[0];
    state.draft.matchers.push({ type: firstType, params: {} });
    renderRuleDrawerBody(state.draft);
  });
  document.querySelectorAll('[data-remove-matcher]').forEach((btn) => {
    btn.addEventListener('click', () => {
      collectDrawerForm();
      state.draft.matchers.splice(Number(btn.dataset.removeMatcher), 1);
      renderRuleDrawerBody(state.draft);
    });
  });
  document.querySelectorAll('.matcher-type').forEach((select) => {
    select.addEventListener('change', () => {
      collectDrawerForm();
      state.draft.matchers[Number(select.dataset.index)] = { type: select.value, params: {} };
      renderRuleDrawerBody(state.draft);
    });
  });
  $('#action-type').addEventListener('change', () => {
    collectDrawerForm();
    state.draft.action = { type: $('#action-type').value, params: {} };
    renderRuleDrawerBody(state.draft);
  });
  $('#dry-run').addEventListener('click', async () => {
    collectDrawerForm();
    let sample = {};
    try { sample = JSON.parse($('#dry-sample').value || '{}'); }
    catch (err) { toast('样例必须是合法 JSON', 'error'); return; }
    try {
      const data = await api('/api/rules/dry-run', { method: 'POST', body: { rule: state.draft, sample } });
      $('#dry-result').hidden = false;
      $('#dry-result').textContent = JSON.stringify(data, null, 2);
    } catch (err) { toast(err.message, 'error'); }
  });
}

function collectDrawerForm() {
  if (!state.draft || state.drawerKind !== 'rule') return;
  const d = state.draft;
  d.name = $('[data-rule="name"]') ? $('[data-rule="name"]').value : d.name;
  d.priority = $('[data-rule="priority"]') ? Number($('[data-rule="priority"]').value || 100) : d.priority;
  d.tags = $('[data-rule="tags"]') ? $('[data-rule="tags"]').value.split(',').map((s) => s.trim()).filter(Boolean) : d.tags;
  d.enabled = $('[data-rule="enabled"]') ? $('[data-rule="enabled"]').checked : d.enabled;
  const matcherRegistry = state.meta.matchers[d.protocol] || {};
  document.querySelectorAll('[data-matcher]').forEach((block) => {
    const index = Number(block.dataset.matcher);
    const matcher = d.matchers[index];
    if (!matcher) return;
    const params = {};
    const fields = (matcherRegistry[matcher.type] && matcherRegistry[matcher.type].fields) || [];
    fields.forEach((field) => {
      const input = block.querySelector(`[data-field="${field.name}"]`);
      if (input) params[field.name] = input.value;
    });
    matcher.params = params;
  });
  const actionRegistry = state.meta.actions[d.protocol] || {};
  const actionType = $('#action-type') ? $('#action-type').value : d.action.type;
  const params = {};
  const fields = (actionRegistry[actionType] && actionRegistry[actionType].fields) || [];
  fields.forEach((field) => {
    const input = document.querySelector(`.action-block [data-field="${field.name}"]`);
    if (input) params[field.name] = input.value;
  });
  d.action = { type: actionType, params };
}

function openRuleDrawer(protocol, rule) {
  const defaults = {
    id: null, protocol, name: '', priority: 100, enabled: true, tags: [],
    matchers: [], action: { type: '', params: {} }
  };
  const draft = rule ? JSON.parse(JSON.stringify(rule)) : defaults;
  if (!draft.action || !draft.action.type) {
    draft.action = { type: Object.keys(state.meta.actions[protocol] || {})[0] || 'response', params: {} };
  }
  if (!draft.matchers.length) {
    const firstType = Object.keys(state.meta.matchers[protocol] || {})[0];
    if (firstType) draft.matchers.push({ type: firstType, params: {} });
  }
  state.currentRuleId = rule && rule.id ? rule.id : null;
  openDrawer(rule && rule.id ? '编辑规则' : '新建规则',
    `${PROTOCOL_LABELS[protocol]} · 保存后立即生效`, '', 'rule');
  state.draft = draft;
  renderRuleDrawerBody(draft);
}

async function saveRuleDrawer() {
  collectDrawerForm();
  const draft = state.draft;
  if (!draft || state.drawerKind !== 'rule') return;
  if (!draft.name.trim()) { toast('请填写规则名称', 'error'); return; }
  try {
    if (state.currentRuleId) {
      await api(`/api/rules/${state.currentRuleId}`, { method: 'PUT', body: draft });
      toast('规则已更新并生效');
    } else {
      await api('/api/rules', { method: 'POST', body: draft });
      toast('规则已创建并生效');
    }
    closeDrawer();
    refresh();
  } catch (err) { toast(err.message, 'error'); }
}

/* ------------------------------- YAML ------------------------------- */

function openImportDrawer() {
  openDrawer('YAML 导入', '逐条校验，错误会标注行号', `
    <div class="form-section">
      <label class="checkbox-line"><input type="checkbox" id="import-overwrite" /> 同名规则覆盖（删除后重建）</label>
      <label class="form-field wide"><span>YAML 内容</span>
        <textarea id="import-yaml" rows="18" placeholder="version: 1&#10;rules:&#10;  - protocol: http&#10;    name: demo&#10;    ..."></textarea></label>
      <button class="ghost-btn small-btn" id="import-file-btn">选择 .yaml 文件</button>
      <input type="file" id="import-file" accept=".yaml,.yml" hidden />
      <pre id="import-result" class="result-pre" hidden></pre>
    </div>`, 'import');
  $('#import-file-btn').addEventListener('click', () => $('#import-file').click());
  $('#import-file').addEventListener('change', async (event) => {
    const file = event.target.files[0];
    if (file) $('#import-yaml').value = await file.text();
  });
  $('#drawer-save').textContent = '导入规则';
}

async function saveImportDrawer() {
  const text = $('#import-yaml').value;
  try {
    const data = await api('/api/yaml/import', {
      method: 'POST',
      body: { yaml: text, overwrite: $('#import-overwrite').checked }
    });
    const result = $('#import-result');
    result.hidden = false;
    result.textContent = `成功导入 ${data.created} 条，共 ${data.total} 条。\n` +
      (data.errors.length ? `错误：\n${data.errors.join('\n')}` : '无错误');
    if (!data.errors.length) { toast(`已导入 ${data.created} 条规则`); setTimeout(() => { closeDrawer(); refresh(); }, 700); }
  } catch (err) { toast(err.message, 'error'); }
}

async function exportYaml(protocol) {
  try {
    const data = await api(`/api/yaml/export?protocol=${encodeURIComponent(protocol || '')}`);
    const blob = new Blob([data.yaml], { type: 'text/yaml;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url; link.download = data.filename;
    link.click();
    URL.revokeObjectURL(url);
    toast('YAML 已导出');
  } catch (err) { toast(err.message, 'error'); }
}

/* ------------------------------- 日志页 ------------------------------- */

async function renderLogs() {
  const content = $('#content');
  const f = state.logFilters;
  content.innerHTML = `
    <div class="toolbar">
      <div class="toolbar-left filters">
        <select id="log-protocol"><option value="">全部协议</option>
          ${Object.keys(PROTOCOL_LABELS).filter((k) => k !== 'admin').map((k) =>
            `<option value="${k}" ${f.protocol === k ? 'selected' : ''}>${esc(PROTOCOL_LABELS[k])}</option>`).join('')}
        </select>
        <input id="log-keyword" type="search" placeholder="关键字搜索…" value="${esc(f.keyword)}" />
        <label class="checkbox-line"><input type="checkbox" id="log-missed" ${f.onlyMissed ? 'checked' : ''} /> 仅看未命中</label>
        <select id="log-limit"><option value="50" ${f.limit === 50 ? 'selected' : ''}>最近 50 条</option>
          <option value="200" ${f.limit === 200 ? 'selected' : ''}>最近 200 条</option></select>
        <button class="primary-btn" id="log-search">筛选</button>
      </div>
      <div class="toolbar-right"><span class="count-badge" id="log-total">加载中…</span></div>
    </div>
    <div class="table-wrap"><table><thead><tr><th>时间</th><th>协议</th><th>来源</th><th>请求摘要</th><th>匹配规则</th><th>结果</th><th>耗时</th></tr></thead>
      <tbody id="log-body"><tr><td colspan="7" class="empty">加载中…</td></tr></tbody></table></div>`;

  const doSearch = () => {
    f.protocol = $('#log-protocol').value;
    f.keyword = $('#log-keyword').value;
    f.onlyMissed = $('#log-missed').checked;
    f.limit = Number($('#log-limit').value);
    loadLogs();
  };
  $('#log-search').addEventListener('click', doSearch);
  $('#log-keyword').addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearch(); });
  await loadLogs();
}

async function loadLogs() {
  const f = state.logFilters;
  try {
    const query = `/api/logs?protocol=${encodeURIComponent(f.protocol)}&keyword=${encodeURIComponent(f.keyword)}` +
      `&only_missed=${f.onlyMissed}&limit=${f.limit}&offset=0`;
    const data = await api(query);
    state.logs = data.items;
    state.logTotal = data.total;
    $('#log-total').textContent = `共 ${data.total} 条`;
    $('#log-body').innerHTML = data.items.map((row) => `
      <tr class="clickable" data-log-id="${row.id}">
        <td>${esc(row.ts)}</td><td><span class="tag">${esc(row.protocol)}</span></td>
        <td>${esc(row.source || '-')}</td><td>${esc(row.summary)}</td>
        <td>${esc(row.rule_name || '-')}</td>
        <td>${row.hit ? '<span class="yes">✓ 命中</span>' : '<span class="no">✗ 未命中</span>'}</td>
        <td>${esc(row.latency_ms)} ms</td>
      </tr>`).join('') || '<tr><td colspan="7" class="empty">暂无符合条件的日志</td></tr>';
    document.querySelectorAll('[data-log-id]').forEach((tr) => {
      tr.addEventListener('click', () => openLogDetail(Number(tr.dataset.logId)));
    });
  } catch (err) { toast(err.message, 'error'); }
}

async function openLogDetail(id) {
  try {
    const detail = await api(`/api/logs/${id}/detail`);
    openDrawer('请求详情', `日志 #${id} · ${esc(detail.protocol || '')}`, `
      <div class="form-section"><h3>请求</h3><pre class="result-pre">${esc(JSON.stringify(detail.request || {}, null, 2))}</pre></div>
      <div class="form-section"><h3>响应</h3><pre class="result-pre">${esc(JSON.stringify(detail.response || {}, null, 2))}</pre></div>
      <div class="form-section"><button class="ghost-btn small-btn" id="replay-btn">↻ 按此请求重放并生成规则草稿</button>
        <pre id="replay-result" class="result-pre" hidden></pre></div>`, 'detail');
    $('#replay-btn').addEventListener('click', async () => {
      try {
        const data = await api(`/api/logs/${id}/replay`, { method: 'POST', body: { send: true } });
        const box = $('#replay-result');
        box.hidden = false;
        box.textContent = JSON.stringify(data, null, 2);
        toast('回放完成');
      } catch (err) { toast(err.message, 'error'); }
    });
  } catch (err) { toast(err.message, 'error'); }
}

/* ------------------------------- 设置页 ------------------------------- */

async function renderSettings() {
  const content = $('#content');
  content.innerHTML = '<div class="loading">加载设置…</div>';
  try {
    const [status, settings] = await Promise.all([api('/api/system/status'), api('/api/system/settings')]);
    const defaults = settings.defaults || {};
    const portRows = Object.entries(status.protocols).map(([key, info]) => `
      <tr><td>${esc(PROTOCOL_LABELS[key])}</td>
      <td>${info.ports.map((p) => `<code>:${p}</code>`).join(' ')}</td>
      <td>${info.running ? '<span class="yes">运行中</span>' : '<span class="no">未运行</span>'}</td></tr>`).join('');
    content.innerHTML = `
      <div class="settings-grid">
        <div class="card">
          <h3>端口配置</h3><p class="muted">修改 config.yaml 后重启生效</p>
          <div class="table-wrap"><table><thead><tr><th>协议</th><th>端口</th><th>状态</th></tr></thead><tbody>${portRows}</tbody></table></div>
          <p class="muted">管理端：<code>:${status.admin.port}</code></p>
        </div>
        <div class="card">
          <h3>HTTPS 自签证书</h3><p class="muted">首次启动自动生成，供 8443 端口使用</p>
          <button class="primary-btn" id="gen-cert">生成 / 复用自签证书</button>
          <pre id="cert-result" class="result-pre" hidden></pre>
        </div>
        <div class="card wide-card">
          <h3>日志与路径策略</h3>
          <div class="form-grid">
            <label class="form-field"><span>日志保留天数</span><input type="number" id="set-retention" value="${esc((defaults.log || {}).retention_days || 7)}" /></label>
            <label class="form-field"><span>单文件上限（字节）</span><input type="number" id="set-maxbytes" value="${esc((defaults.log || {}).max_bytes || 1073741824)}" /></label>
            <label class="form-field"><span>界面默认加载条数</span><input type="number" id="set-limit" value="${esc((defaults.log || {}).recent_limit || 200)}" /></label>
          </div>
          <button class="primary-btn" id="save-settings">保存设置</button>
          <p class="muted">运行时数据：<code>${esc((defaults.paths || {}).db || 'data/mock.db')}</code> · 日志目录：<code>${esc((defaults.paths || {}).logs || 'logs')}</code></p>
        </div>
      </div>`;
    $('#gen-cert').addEventListener('click', async () => {
      try {
        const data = await api('/api/system/certs', { method: 'POST', body: { force: false } });
        const box = $('#cert-result'); box.hidden = false;
        box.textContent = `证书: ${data.cert}\n私钥: ${data.key}`;
        toast('证书已就绪');
      } catch (err) { toast(err.message, 'error'); }
    });
    $('#save-settings').addEventListener('click', async () => {
      try {
        await api('/api/system/settings', {
          method: 'PUT',
          body: { settings: {
            log_retention_days: $('#set-retention').value,
            log_max_bytes: $('#set-maxbytes').value,
            log_recent_limit: $('#set-limit').value
          } }
        });
        toast('设置已保存');
      } catch (err) { toast(err.message, 'error'); }
    });
  } catch (err) { content.innerHTML = `<div class="error-box">${esc(err.message)}</div>`; }
}

/* ------------------------------- 启动 ------------------------------- */

async function init() {
  bindNav();
  $('#drawer-close').addEventListener('click', closeDrawer);
  $('#drawer-cancel').addEventListener('click', closeDrawer);
  $('#drawer-mask').addEventListener('click', closeDrawer);
  $('#drawer-save').addEventListener('click', async () => {
    if (state.drawerKind === 'rule') return saveRuleDrawer();
    if (state.drawerKind === 'import') return saveImportDrawer();
    closeDrawer();
  });
  try {
    state.meta = await api('/api/rules/meta');
    navigate('overview');
  } catch (err) {
    $('#content').innerHTML = `<div class="error-box">管理端初始化失败：${esc(err.message)}<br/>请确认已运行 <code>python main.py start --all</code></div>`;
  }
}

init();
