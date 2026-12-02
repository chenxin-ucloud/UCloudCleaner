"use strict";

const state = {
  accounts: [],            // [{id, name, base_url, public_key, private_key}, ...]
  selectedAccount: "",     // 账号 ID
  projects: [],            // [{project_id, name, create_time}, ...]
  selectedProjects: new Set(),
  regions: {},
  resources: [],
  selectedRegions: new Set(),
  selectedResources: new Set(),
  tasks: { running: null, pending: [], history: [] },
  subscriptions: {},
  historyCollapsed: {},    // task_id -> bool；默认收起
  currentLogTaskId: null,
  logCount: 0,
  logLevelFilter: "",     // 日志级别过滤（""=全部 | INFO | WARNING | ERROR），两种清理模式共享
  logWrap: true,          // 日志换行开关（true=换行），两种清理模式共享
  editingAccount: null,    // 正在编辑的账号 ID；null = 新增
  selectedAccountIds: new Set(),  // 批量选择的账号 ID
  timeFilter: "",          // 时间范围下拉值："", "1h", "6h", ..., "custom"
  customStart: "",         // 自定义开始时间（datetime-local 字符串）
  customEnd: "",           // 自定义结束时间（datetime-local 字符串）
  mode: "manual",          // 当前模式：manual | auto（localStorage key ui_mode）
  // 自动清理流程状态（localStorage 仅持久化 auto_* 键）
  auto: {
    accountId: "",
    projectId: "",
    projects: [],
    runId: "",
    scanId: "",
    taskId: "",
    phase: "",              // scanning | scanned | cleaning | done | cancelled | failed
    hitCounts: null,        // {regions: {region: {resource: count}}, resources: {resource: count}}
    seq: 0,                 // 防竞态序号
    source: null,           // 扫描 SSE
    taskSource: null,       // 清理任务 SSE
    scanLogsSeen: false,
    progress: null,         // {done, total}
    logCount: 0,
    autoLocked: false,      // 手动模式繁忙 → 自动面板锁定（refreshModeStatus 驱动）
  },
};

let projectsFetchSeq = 0;  // 项目请求序号，防竞态

const $ = (sel) => document.querySelector(sel);

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function showToast(message, type = "success") {
  const container = $("#toast-container");
  if (!container) return;
  const el = document.createElement("div");
  el.className = `toast ${type === "error" ? "error" : ""}`;
  el.textContent = message;
  container.appendChild(el);
  requestAnimationFrame(() => el.classList.add("show"));
  setTimeout(() => {
    el.classList.remove("show");
    setTimeout(() => el.remove(), 200);
  }, 2500);
}

// ---------- localStorage ----------
const STORAGE_KEY = "ucc-web-config";

function saveConfig() {
  const data = {
    selectedAccount: state.selectedAccount,
    selectedProjects: [...state.selectedProjects],
    selectedRegions: [...state.selectedRegions],
    selectedResources: [...state.selectedResources],
    timeFilter: state.timeFilter,
    customStart: state.customStart,
    customEnd: state.customEnd,
    cleanupMode: getCleanupMode(),
    // 公私钥不持久化，存于服务端 accounts.json
  };
  localStorage.setItem(STORAGE_KEY, JSON.stringify(data));
}

function loadConfig() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return;
    const data = JSON.parse(raw);
    state.selectedAccount = data.selectedAccount || "";
    state.selectedProjects = new Set(data.selectedProjects || []);
    state.selectedRegions = new Set(data.selectedRegions || []);
    state.selectedResources = new Set(data.selectedResources || []);
    state.timeFilter = data.timeFilter || "";
    state.customStart = data.customStart || "";
    state.customEnd = data.customEnd || "";
    state.cleanupMode = data.cleanupMode || "parallel";
  } catch (e) {
    console.warn("loadConfig failed", e);
  }
}

// ---------- API ----------
async function api(path, opts = {}) {
  const resp = await fetch(path, opts);
  const ct = resp.headers.get("content-type") || "";
  const body = ct.includes("application/json") ? await resp.json() : await resp.text();
  if (!resp.ok) throw new Error((body && body.error) || `HTTP ${resp.status}`);
  return body;
}

async function loadAccounts() {
  const body = await api("/api/accounts");
  state.accounts = body.accounts || [];
  renderAccounts();
  renderAccountTable();
}

async function loadRegions() {
  if (!state.selectedAccount) {
    state.regions = {};
    renderRegions();
    return;
  }
  try {
    state.regions = await api(`/api/regions?account_id=${encodeURIComponent(state.selectedAccount)}`);
  } catch (e) {
    state.regions = {};
  }
  // 清理已失效的勾选
  const valid = new Set(Object.keys(state.regions));
  state.selectedRegions = new Set([...state.selectedRegions].filter((r) => valid.has(r)));
  saveConfig();
  renderRegions();
}

async function loadResources() {
  state.resources = await api("/api/resources");
  renderResources();
}

async function loadSnapshot() {
  const snap = await api("/api/snapshot");
  state.tasks = snap;
  renderTasks();
}

async function fetchProjects() {
  const msg = $("#projects-msg");
  if (!state.selectedAccount) {
    msg.textContent = "请先选择账号";
    return;
  }
  const seq = ++projectsFetchSeq;
  const accountId = state.selectedAccount;
  msg.textContent = "加载中...";
  try {
    const body = await api("/api/projects", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ account_id: accountId }),
    });
    if (seq !== projectsFetchSeq) return; // 账号已切换，丢弃过期响应
    state.projects = body.projects || [];
    // 自动保留之前已选且仍存在的项目
    const valid = new Set();
    for (const pid of state.selectedProjects) {
      if (state.projects.some((p) => p.project_id === pid)) valid.add(pid);
    }
    state.selectedProjects = valid;
    renderProjects();
    msg.textContent = state.projects.length
      ? `已加载 ${state.projects.length} 个项目`
      : "未获取到项目（请检查账号密钥）";
  } catch (e) {
    if (seq !== projectsFetchSeq) return;
    msg.textContent = e.message;
  }
}

// ---------- 账号选择渲染 ----------
function renderAccounts() {
  const sel = $("#account-select");
  sel.innerHTML = "";
  if (!state.accounts.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "请先添加账号";
    sel.appendChild(opt);
    sel.value = "";
    state.selectedAccount = "";
    return;
  }
  for (const a of state.accounts) {
    const opt = document.createElement("option");
    opt.value = a.id;
    opt.textContent = a.name;
    sel.appendChild(opt);
  }
  if (state.selectedAccount && state.accounts.some((a) => a.id === state.selectedAccount)) {
    sel.value = state.selectedAccount;
  } else {
    state.selectedAccount = state.accounts[0].id;
    sel.value = state.selectedAccount;
  }
}

// ---------- 渲染 ----------
function renderProjects() {
  const root = $("#projects");
  root.innerHTML = "";
  if (!state.projects.length) {
    root.innerHTML = '<p class="empty-hint">请先点击「获取项目」</p>';
    return;
  }
  for (const p of state.projects) {
    const label = document.createElement("label");
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = state.selectedProjects.has(p.project_id);
    cb.addEventListener("change", () => {
      cb.checked ? state.selectedProjects.add(p.project_id) : state.selectedProjects.delete(p.project_id);
      saveConfig();
    });
    label.appendChild(cb);
    label.appendChild(document.createTextNode(`${p.name} (${p.project_id})`));
    root.appendChild(label);
  }
}

function visibleRegionNames() {
  const q = ($("#region-search").value || "").trim().toLowerCase();
  return Object.keys(state.regions).filter((n) => !q || n.toLowerCase().includes(q));
}

function renderRegions() {
  const root = $("#regions");
  root.innerHTML = "";
  if (!state.selectedAccount) {
    root.innerHTML = '<p class="empty-hint">请先添加并选择账号</p>';
    return;
  }
  if (!Object.keys(state.regions).length) {
    root.innerHTML = '<p class="empty-hint">未获取到地域</p>';
    return;
  }
  const names = visibleRegionNames();
  if (!names.length) {
    root.innerHTML = '<p class="empty-hint">无匹配区域</p>';
    return;
  }
  for (const name of names) {
    const id = `r-${name}`;
    const label = document.createElement("label");
    const cb = document.createElement("input");
    cb.type = "checkbox"; cb.id = id; cb.checked = state.selectedRegions.has(name);
    cb.addEventListener("change", () => {
      cb.checked ? state.selectedRegions.add(name) : state.selectedRegions.delete(name);
      saveConfig();
    });
    label.appendChild(cb);
    label.appendChild(document.createTextNode(name));
    root.appendChild(label);
  }
}

function renderResources() {
  const root = $("#resources");
  root.innerHTML = "";
  for (const name of state.resources) {
    const label = document.createElement("label");
    const cb = document.createElement("input");
    cb.type = "checkbox"; cb.checked = state.selectedResources.has(name);
    cb.addEventListener("change", () => {
      cb.checked ? state.selectedResources.add(name) : state.selectedResources.delete(name);
      saveConfig();
    });
    label.appendChild(cb);
    label.appendChild(document.createTextNode(name));
    root.appendChild(label);
  }
}

// ---------- 自动匹配已移除（由独立「自动清理」模式取代，见 auto 面板） ----------

function renderTasks() {
  renderRunning();
  renderPending();
  renderHistory();
  const pendCount = (state.tasks.pending || []).length;
  $("#queue-badge").textContent = `队列: ${pendCount + (state.tasks.running ? 1 : 0)}`;
  $("#pending-count").textContent = `(${pendCount})`;
  $("#history-count").textContent = `(${(state.tasks.history || []).length})`;
}

function statusTag(state_) {
  return `<span class="status-tag status-${state_}">${state_}</span>`;
}

function updateLogBadge() {
  const badge = $("#log-count");
  if (badge) badge.textContent = `${state.logCount} 条`;
}

function resetLogPanel(taskId) {
  const panel = $("#log-panel");
  if (panel) panel.innerHTML = "";
  state.currentLogTaskId = taskId;
  state.logCount = 0;
  updateLogBadge();
}

function renderRunning() {
  const root = $("#running-block");
  const t = state.tasks.running;
  if (!t) {
    root.innerHTML = '<p class="empty-hint">暂无运行中的任务</p>';
    return;
  }
  if (state.currentLogTaskId !== t.task_id) {
    resetLogPanel(t.task_id);
  }
  root.innerHTML = `
    <div class="task-card" data-task="${t.task_id}">
      <div class="meta">
        ${statusTag(t.state)} <code>${t.task_id}</code> · ${t.selected_regions.length} 区域 · ${t.selected_resources.length} 资源
      </div>
      <div class="actions">
        <button class="btn btn-danger" data-action="stop" data-task="${t.task_id}">停止</button>
      </div>
    </div>`;
  ensureSubscribed(t.task_id);
}

function renderPending() {
  const root = $("#pending-list");
  if (!state.tasks.pending.length) { root.innerHTML = '<p class="empty-hint">无</p>'; return; }
  root.innerHTML = state.tasks.pending.map((t, i) => `
    <div class="task-card">
      <div class="meta">
        ${statusTag(t.state)} <code>${t.task_id}</code> · 位置 ${i + (state.tasks.running ? 1 : 0)}
      </div>
      <div class="actions">
        <button class="btn btn-danger" data-action="stop" data-task="${t.task_id}">取消</button>
      </div>
    </div>`).join("");
}

function renderHistory() {
  const root = $("#history-list");
  if (!state.tasks.history.length) { root.innerHTML = '<p class="empty-hint">无</p>'; return; }
  root.innerHTML = state.tasks.history.slice().reverse().map(t => {
    // 默认收起（state.historyCollapsed[task_id] 默认未设置，未设置即视为收起 true）
    const collapsed = state.historyCollapsed[t.task_id] !== false;
    const projectNames = t.project_ids.map(pid => {
      const info = state.projects.find(p => p.project_id === pid);
      const name = info ? info.name : pid;
      return `${name} (${pid})`;
    });
    const projectLabel = projectLabels(projectNames);
    const finishedAt = t.finished_at ? new Date(t.finished_at * 1000).toLocaleString() : '';
    return `
    <div class="task-card history-card ${collapsed ? 'collapsed' : ''}" data-task="${t.task_id}">
      <div class="history-header" data-action="toggle-history" data-task="${t.task_id}">
        <span class="log-caret">${collapsed ? '▸' : '▾'}</span>
        ${statusTag(t.state)}
        <span class="history-title">${projectLabel}</span>
        <span class="history-time">${finishedAt}</span>
      </div>
      <div class="details">
        <dl>
          <dt>Task ID</dt><dd><code>${t.task_id}</code></dd>
          <dt>账号</dt><dd>${escapeHtml(t.account_name || "")} <code>${escapeHtml(t.account_id || "")}</code></dd>
          <dt>环境</dt><dd>${escapeHtml(t.env_name)}</dd>
          <dt>项目</dt><dd><div class="tag-list">${projectNames.map(s => `<span class="tag">${escapeHtml(s)}</span>`).join('')}</div></dd>
          <dt>区域</dt><dd><div class="tag-list">${t.selected_regions.map(r => `<span class="tag">${escapeHtml(r)}</span>`).join('')}</div></dd>
          <dt>资源</dt><dd><div class="tag-list">${t.selected_resources.map(r => `<span class="tag">${escapeHtml(r)}</span>`).join('')}</div></dd>
          <dt>时间范围</dt><dd>${escapeHtml(t.time_filter_label || "全部")}</dd>
          <dt>公钥</dt><dd>${escapeHtml(t.public_key)}</dd>
        </dl>
      </div>
    </div>`;
  }).join("");
}

// 项目名称列表的简短展示：1 个全显示，多个显示第一个 + 等 N 个
function projectLabels(names) {
  if (!names.length) return '无项目';
  if (names.length === 1) return names[0];
  return `${names[0]} 等 ${names.length} 个项目`;
}

// ---------- 账号管理 ----------
function envLabel(baseUrl) {
  return /test/i.test(baseUrl || "") ? "测试环境" : "正式环境";
}

function openAccountModal() {
  $("#account-modal").classList.remove("hidden");
  showAccountList();
}

function closeAccountModal() {
  $("#account-modal").classList.add("hidden");
}

function showAccountList() {
  $("#account-list-view").classList.remove("hidden");
  $("#account-form-view").classList.add("hidden");
}

function showAccountForm(account) {
  // account: null => 新增，否则编辑
  state.editingAccount = account ? account.id : null;
  $("#account-form").reset();
  if (account) {
    $("#account-form-title").textContent = "编辑账号";
    $("#acc-name").value = account.name;
    $("#acc-base-url").value = account.base_url;
    $("#acc-public-key").value = account.public_key;
    $("#acc-private-key").value = account.private_key;
  } else {
    $("#account-form-title").textContent = "新增账号";
  }
  $("#account-list-view").classList.add("hidden");
  $("#account-form-view").classList.remove("hidden");
}

function renderAccountTable() {
  const body = $("#account-table-body");
  body.innerHTML = "";
  const empty = $("#account-empty");
  if (!state.accounts.length) {
    empty.classList.remove("hidden");
    updateBatchUI();
    return;
  }
  empty.classList.add("hidden");
  for (const a of state.accounts) {
    const tr = document.createElement("tr");

    const checkTd = document.createElement("td");
    checkTd.className = "col-check";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.className = "account-check";
    cb.value = a.id;
    cb.checked = state.selectedAccountIds.has(a.id);
    cb.addEventListener("change", () => {
      cb.checked ? state.selectedAccountIds.add(a.id) : state.selectedAccountIds.delete(a.id);
      updateBatchUI();
    });
    checkTd.appendChild(cb);

    const idTd = document.createElement("td");
    idTd.className = "account-id";
    idTd.title = a.id;
    idTd.textContent = a.id.slice(0, 4) + "...";

    const nameTd = document.createElement("td");
    nameTd.textContent = a.name;

    const envTd = document.createElement("td");
    envTd.textContent = envLabel(a.base_url);

    const keyTd = document.createElement("td");
    keyTd.className = "ellipsis";
    keyTd.title = a.public_key;
    keyTd.textContent = a.public_key;

    const actTd = document.createElement("td");
    actTd.className = "actions";
    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "btn btn-sm btn-primary";
    editBtn.textContent = "编辑";
    editBtn.addEventListener("click", () => showAccountForm(a));
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn btn-sm btn-danger";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", () => deleteAccount(a));
    actTd.appendChild(editBtn);
    actTd.appendChild(delBtn);

    tr.appendChild(checkTd);
    tr.appendChild(idTd);
    tr.appendChild(nameTd);
    tr.appendChild(envTd);
    tr.appendChild(keyTd);
    tr.appendChild(actTd);
    body.appendChild(tr);
  }
  updateBatchUI();
}

function updateBatchUI() {
  const btn = $("#account-batch-delete");
  const count = state.selectedAccountIds.size;
  if (btn) {
    btn.disabled = count === 0;
    btn.textContent = count ? `批量删除 (${count})` : "批量删除";
  }
  const selectAll = $("#account-select-all");
  if (selectAll) {
    const ids = state.accounts.map((a) => a.id);
    selectAll.checked = ids.length > 0 && ids.every((id) => state.selectedAccountIds.has(id));
  }
}

async function batchDeleteAccounts() {
  const ids = [...state.selectedAccountIds];
  if (!ids.length) return;
  if (!confirm(`确认删除选中的 ${ids.length} 个账号？`)) return;
  const wasSelected = ids.includes(state.selectedAccount);
  let ok = 0;
  let fail = 0;
  for (const id of ids) {
    try {
      await api(`/api/accounts?id=${encodeURIComponent(id)}`, { method: "DELETE" });
      ok++;
    } catch (e) {
      fail++;
    }
  }
  state.selectedAccountIds = new Set();
  await loadAccounts();
  if (wasSelected) {
    state.selectedRegions = new Set();
    state.projects = [];
    state.selectedProjects = new Set();
    renderProjects();
    renderRegions();
    $("#projects-msg").textContent = "";
    saveConfig();
    await loadRegions();
  }
  if (fail) {
    showToast(`已删除 ${ok} 个账号，${fail} 个失败`, "error");
  } else {
    showToast(`已删除 ${ok} 个账号`);
  }
}

async function deleteAccount(account) {
  if (!confirm(`确认删除账号「${account.name}」？`)) return;
  try {
    await api(`/api/accounts?id=${encodeURIComponent(account.id)}`, { method: "DELETE" });
    const wasSelected = state.selectedAccount === account.id;
    state.selectedAccountIds.delete(account.id);
    await loadAccounts();
    if (wasSelected) {
      state.selectedAccount = state.accounts.length ? state.accounts[0].id : "";
      renderAccounts();
      state.selectedRegions = new Set();
      state.projects = [];
      state.selectedProjects = new Set();
      renderProjects();
      renderRegions();
      $("#projects-msg").textContent = "";
      saveConfig();
      await loadRegions();
    }
    showToast("账号已删除");
  } catch (e) {
    showToast(e.message, "error");
  }
}

// ---------- 事件：全局日志面板 ----------
$("#log-header").addEventListener("click", (e) => {
  if (e.target.closest(".log-header-actions")) return;
  const section = $("#log-section");
  section.classList.toggle("collapsed");
  const caret = $("#log-caret");
  if (caret) caret.textContent = section.classList.contains("collapsed") ? "▸" : "▾";
});

$("#clear-logs").addEventListener("click", () => {
  const pane = $("#log-panel");
  if (pane) pane.innerHTML = "";
  state.logCount = 0;
  updateLogBadge();
});

// ---------- 事件委托 ----------
document.addEventListener("click", async (e) => {
  // 历史任务卡片展开/收起
  const histToggle = e.target.closest("[data-action='toggle-history']");
  if (histToggle) {
    const taskId = histToggle.dataset.task;
    const card = histToggle.closest(".history-card");
    if (card) {
      const collapsed = card.classList.toggle("collapsed");
      state.historyCollapsed[taskId] = !collapsed;
      const caret = card.querySelector(".log-caret");
      if (caret) caret.textContent = collapsed ? "▸" : "▾";
    }
    return;
  }

  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const action = btn.dataset.action;

  if (action === "stop") {
    const taskId = btn.dataset.task;
    try {
      await api(`/api/tasks/${taskId}/stop`, { method: "POST" });
      await loadSnapshot();
    } catch (err) {
      alert(err.message);
    }
    return;
  }

  if (action === "select-all" || action === "select-none") {
    const target = btn.dataset.target;
    const checked = action === "select-all";
    if (target === "regions") {
      const names = visibleRegionNames();
      if (checked) {
        for (const n of names) state.selectedRegions.add(n);
      } else {
        for (const n of names) state.selectedRegions.delete(n);
      }
      saveConfig();
      renderRegions();
    } else if (target === "resources") {
      state.selectedResources = checked ? new Set(state.resources) : new Set();
      saveConfig();
      renderResources();
    } else if (target === "projects") {
      state.selectedProjects = checked ? new Set(state.projects.map((p) => p.project_id)) : new Set();
      saveConfig();
      renderProjects();
    }
  }
});

// ---------- SSE ----------
// 通用任务流消费：手动与自动清理任务共用（行为不变）
function connectTaskStream(taskId, { onLog, onState, onEnd }) {
  const es = new EventSource(`/api/tasks/${encodeURIComponent(taskId)}/stream`);
  es.addEventListener("log", (ev) => onLog(JSON.parse(ev.data)));
  es.addEventListener("state", (ev) => onState(JSON.parse(ev.data)));
  es.addEventListener("end", (ev) => {
    es.close();
    onEnd(JSON.parse(ev.data) || {});
  });
  es.addEventListener("heartbeat", () => { /* noop */ });
  es.onerror = () => console.warn(`SSE error for ${taskId}; 浏览器将自动重连`);
  return es;
}

function ensureSubscribed(taskId) {
  if (state.subscriptions[taskId]) return;
  const es = connectTaskStream(taskId, {
    onLog: (item) => appendLog(taskId, item),
    onState: (data) => {
      console.log(`[${taskId}] state →`, data);
      // 任务状态变化可能释放/占据模式锁（如运行结束）
      refreshModeStatus();
    },
    onEnd: async () => {
      delete state.subscriptions[taskId];
      await loadSnapshot();
      refreshModeStatus();
    },
  });
  state.subscriptions[taskId] = es;
}

function appendLog(taskId, item) {
  if (taskId !== state.currentLogTaskId) return;
  const pane = $("#log-panel");
  if (!pane) return;
  const div = document.createElement("div");
  div.className = `line ${item.level || "INFO"}`;
  if (!lineMatchesFilter(div)) div.hidden = true;
  const ts = new Date((item.ts || 0) * 1000).toLocaleTimeString();
  div.textContent = `${ts} [${item.level}] ${item.line}`;
  pane.appendChild(div);
  state.logCount += 1;
  updateLogBadge();
  const auto = $("#autoscroll");
  if (auto && auto.checked) pane.scrollTop = pane.scrollHeight;
}

// ---------- 日志级别过滤（两种清理模式共享同一设置） ----------
const LOG_FILTER_KEY = "log_level_filter";

// 行是否匹配当前级别过滤：按级别类名精确匹配（phase-line 归 INFO 处理）
function lineMatchesFilter(el) {
  const filter = state.logLevelFilter || "";
  if (!filter) return true;
  return el.classList.contains(filter);
}

// 将过滤应用到两个日志面板的既有行
function applyLogLevelFilter() {
  ["#log-panel", "#auto-log"].forEach((sel) => {
    const pane = $(sel);
    if (!pane) return;
    pane.querySelectorAll(".line").forEach((el) => {
      el.hidden = !lineMatchesFilter(el);
    });
  });
}

// 设置过滤级别：更新共享状态、持久化、同步两个下拉、应用
function setLogLevelFilter(value) {
  state.logLevelFilter = value || "";
  localStorage.setItem(LOG_FILTER_KEY, state.logLevelFilter);
  const sel1 = $("#log-level-filter");
  const sel2 = $("#auto-log-level-filter");
  if (sel1) sel1.value = state.logLevelFilter;
  if (sel2) sel2.value = state.logLevelFilter;
  applyLogLevelFilter();
}

// ---------- 日志换行开关（两种清理模式共享同一设置） ----------
const LOG_WRAP_KEY = "log_wrap";

// 设置换行开关：更新共享状态、持久化、同步两个按钮与两个面板
function setLogWrap(on) {
  state.logWrap = !!on;
  localStorage.setItem(LOG_WRAP_KEY, state.logWrap ? "1" : "0");
  ["#log-panel", "#auto-log"].forEach((sel) => {
    const pane = $(sel);
    if (pane) pane.classList.toggle("nowrap", !state.logWrap);
  });
  ["#log-wrap-toggle", "#auto-log-wrap-toggle"].forEach((sel) => {
    const btn = $(sel);
    if (btn) {
      btn.classList.toggle("on", state.logWrap);
      btn.setAttribute("aria-pressed", state.logWrap ? "true" : "false");
    }
  });
}

// ---------- 表单 ----------
function bindForm() {
  // 清理模式变化时持久化
  document.querySelectorAll('input[name="cleanup-mode"]').forEach((radio) => {
    radio.addEventListener("change", saveConfig);
  });

  $("#account-select").addEventListener("change", async (e) => {
    state.selectedAccount = e.target.value;
    state.selectedRegions = new Set();
    state.projects = [];
    state.selectedProjects = new Set();
    renderProjects();
    renderRegions();
    $("#projects-msg").textContent = "";
    saveConfig();
    await loadRegions();
    if (state.selectedAccount) fetchProjects();
  });

  $("#manage-accounts").addEventListener("click", openAccountModal);
  $("#account-modal-close").addEventListener("click", closeAccountModal);
  $("#account-add").addEventListener("click", () => showAccountForm(null));
  $("#acc-form-cancel").addEventListener("click", showAccountList);
  $("#account-select-all").addEventListener("change", (e) => {
    state.selectedAccountIds = e.target.checked ? new Set(state.accounts.map((a) => a.id)) : new Set();
    renderAccountTable();
  });
  $("#account-batch-delete").addEventListener("click", batchDeleteAccounts);

  // 点击遮罩关闭弹窗
  $("#account-modal").addEventListener("click", (e) => {
    if (e.target === $("#account-modal")) closeAccountModal();
  });

  $("#account-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      name: $("#acc-name").value.trim(),
      base_url: $("#acc-base-url").value.trim(),
      public_key: $("#acc-public-key").value.trim(),
      private_key: $("#acc-private-key").value.trim(),
    };
    if (!payload.name) return alert("请填写账号名称");
    if (!payload.base_url) return alert("请填写环境地址");
    if (!payload.public_key) return alert("请填写公钥");
    if (!payload.private_key) return alert("请填写私钥");

    const editingId = state.editingAccount;
    const affectsSelection = editingId == null || editingId === state.selectedAccount;
    const submitBtn = e.submitter;
    if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = "校验中..."; }
    try {
      const body = { ...payload };
      if (editingId != null) body.id = editingId;
      const res = await api("/api/accounts", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(body),
      });
      await loadAccounts();
      if (affectsSelection) state.selectedAccount = res.account.id;
      renderAccounts();
      showAccountList();
      saveConfig();
      if (affectsSelection) {
        state.selectedRegions = new Set();
        state.projects = [];
        state.selectedProjects = new Set();
        renderProjects();
        $("#projects-msg").textContent = "";
        await loadRegions();
      }
      showToast("账号已保存");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = "保存账号"; }
    }
  });

  $("#region-search").addEventListener("input", renderRegions);
  $("#region-search-clear").addEventListener("click", () => {
    $("#region-search").value = "";
    renderRegions();
  });
  $("#fetch-projects").addEventListener("click", fetchProjects);
  $("#submit-btn").addEventListener("click", onSubmit);

  $("#tab-manual").addEventListener("click", () => switchMode("manual"));
  $("#tab-auto").addEventListener("click", () => switchMode("auto"));

  // ---------- 自动清理绑定 ----------
  $("#auto-account").addEventListener("change", async (e) => {
    state.auto.accountId = e.target.value;
    state.auto.projectId = "";
    state.auto.projects = [];
    state.auto.runId = "";
    state.auto.scanId = "";
    state.auto.taskId = "";
    state.auto.phase = "";
    state.auto.hitCounts = null;
    state.auto.seq++;  // 作废进行中的扫描回调
    closeAutoScanSource();
    renderAutoProjects();
    updateAutoSteps(1);
    updateAutoControls();
    $("#auto-projects-msg").textContent = "";
    saveAutoPrefs();
    // 复用手动清理模式操作逻辑：选择账号后自动获取项目列表
    if (state.auto.accountId) fetchAutoProjects();
  });
  $("#auto-fetch-projects").addEventListener("click", fetchAutoProjects);
  $("#auto-scan-btn").addEventListener("click", startAutoScan);
  $("#auto-cleanup-btn").addEventListener("click", startAutoCleanup);
  $("#auto-confirm-yes").addEventListener("click", confirmAutoCleanup);
  $("#auto-confirm-no").addEventListener("click", () => $("#auto-confirm").classList.add("hidden"));
  $("#auto-confirm-close").addEventListener("click", () => $("#auto-confirm").classList.add("hidden"));
  $("#auto-confirm").addEventListener("click", (e) => {
    if (e.target === $("#auto-confirm")) $("#auto-confirm").classList.add("hidden");
  });
  document.querySelectorAll('input[name="auto-mode"]').forEach((r) => {
    r.addEventListener("change", saveAutoPrefs);
  });
  $("#auto-time").addEventListener("change", () => { toggleAutoCustomTimeRange(); });
  $("#auto-clear-logs").addEventListener("click", resetAutoLog);

  // 日志级别过滤：两个下拉共享同一设置（任一变化即同步另一侧）
  $("#log-level-filter").addEventListener("change", (e) => setLogLevelFilter(e.target.value));
  $("#auto-log-level-filter").addEventListener("change", (e) => setLogLevelFilter(e.target.value));

  // 日志换行开关：两个按钮共享同一设置（任一变化即同步另一侧）
  $("#log-wrap-toggle").addEventListener("click", () => setLogWrap(!state.logWrap));
  $("#auto-log-wrap-toggle").addEventListener("click", () => setLogWrap(!state.logWrap));
  $("#auto-log-header").addEventListener("click", (e) => {
    if (e.target.closest(".log-header-actions")) return;
    const section = $("#auto-log-section");
    section.classList.toggle("collapsed");
    const caret = $("#auto-log-caret");
    if (caret) caret.textContent = section.classList.contains("collapsed") ? "▸" : "▾";
  });

  $("#time-filter").addEventListener("change", (e) => {
    state.timeFilter = e.target.value;
    toggleCustomTimeRange();
    saveConfig();
  });
  $("#custom-start").addEventListener("change", (e) => { state.customStart = e.target.value; saveConfig(); });
  $("#custom-end").addEventListener("change", (e) => { state.customEnd = e.target.value; saveConfig(); });
}

function buildTimeFilter() {
  const v = state.timeFilter;
  if (!v) return null;
  if (v === "custom") {
    const start = Date.parse($("#custom-start").value) / 1000;
    const end = Date.parse($("#custom-end").value) / 1000;
    return { mode: "custom", start_ts: Math.floor(start), end_ts: Math.floor(end) };
  }
  const m = v.match(/^(\d+)([hd])$/);
  if (!m) return null;
  return { mode: "preset", value: parseInt(m[1], 10), unit: m[2] === "h" ? "hour" : "day" };
}

function toggleCustomTimeRange() {
  const div = $("#custom-time-range");
  if (div) div.classList.toggle("hidden", state.timeFilter !== "custom");
}

function getCleanupMode() {
  const sel = document.querySelector('input[name="cleanup-mode"]:checked');
  return sel ? sel.value : "parallel";
}

function restoreCleanupMode() {
  const mode = state.cleanupMode || "parallel";
  const sel = document.querySelector(`input[name="cleanup-mode"][value="${mode}"]`);
  if (sel) sel.checked = true;
}

async function onSubmit() {
  const err = $("#submit-error"); err.textContent = "";
  if (!state.selectedAccount) return err.textContent = "请选择账号";
  // 只提交当前项目列表中真实存在的项目，避免刷新后残留的勾选误导删除
  const validProjectIds = new Set(state.projects.map((p) => p.project_id));
  const timeFilter = buildTimeFilter();
  if (state.timeFilter === "custom") {
    if (!timeFilter || !isFinite(timeFilter.start_ts) || !isFinite(timeFilter.end_ts)) {
      return err.textContent = "请填写自定义起止时间";
    }
    if (timeFilter.start_ts > timeFilter.end_ts) {
      return err.textContent = "结束时间不能早于开始时间";
    }
  }
  const payload = {
    account_id: state.selectedAccount,
    project_ids: [...state.selectedProjects].filter((id) => validProjectIds.has(id)),
    selected_regions: [...state.selectedRegions],
    selected_resources: [...state.selectedResources],
    time_filter: timeFilter,
    cleanup_mode: getCleanupMode(),
  };
  if (!payload.project_ids.length) return err.textContent = "请至少选择 1 个项目";
  if (!payload.selected_regions.length) return err.textContent = "请至少勾选 1 个区域";
  if (!payload.selected_resources.length) return err.textContent = "请至少勾选 1 个资源类型";

  try {
    const res = await api("/api/tasks", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    ensureSubscribed(res.task_id);
    await loadSnapshot();
  } catch (e) {
    err.textContent = e.message;
  }
}

// ---------- 模式互斥（手动 / 自动清理） ----------
const MODE_BANNER_TEXTS = {
  auto: "自动清理进行中，手动模式已禁用",
  manual: "手动清理进行中，自动清理已禁用",
};

function setManualDisabled(flag) {
  const panel = $("#manual-panel");
  if (!panel) return;
  panel.classList.toggle("panel-disabled", flag);
  panel.querySelectorAll("input, select, button").forEach((el) => {
    el.disabled = flag;
  });
}

function renderModeBanner(status) {
  const banner = $("#mode-banner");
  if (!banner) return;
  if (status.auto_active) {
    banner.textContent = MODE_BANNER_TEXTS.auto;
    banner.hidden = false;
  } else if (status.manual_busy) {
    banner.textContent = MODE_BANNER_TEXTS.manual;
    banner.hidden = false;
  } else {
    banner.hidden = true;
  }
}

function setTabLocks(autoRunning, manualBusy) {
  // 互斥升级到 Tab 切换层：一种模式运行时，另一模式 Tab 直接禁用
  const tabManual = $("#tab-manual");
  const tabAuto = $("#tab-auto");
  if (tabManual) tabManual.disabled = autoRunning;   // 自动运行中 → 手动 Tab 禁用
  if (tabAuto) tabAuto.disabled = manualBusy;        // 手动繁忙 → 自动 Tab 禁用
}

async function refreshModeStatus() {
  try {
    const status = await api("/api/mode-status");
    renderModeBanner(status);
    setManualDisabled(status.auto_active);
    setTabLocks(status.auto_active, status.manual_busy);
    // 自动侧：锁标志交给 updateAutoControls 合并进各控件禁用态——
    // 不能在这里盲设 disabled，否则会覆盖相位规则（清理中账号/项目被重新启用）
    state.autoLocked = status.manual_busy;
    const autoPanel = $("#auto-panel");
    if (autoPanel) autoPanel.classList.toggle("panel-disabled", state.autoLocked);
    updateAutoControls();
    // 页面加载恢复的 Tab 恰被禁用（互斥进行中）时，自动切到可用 Tab
    if (state.mode === "auto" && status.manual_busy) switchMode("manual");
    else if (state.mode === "manual" && status.auto_active) switchMode("auto");
  } catch (e) {
    console.warn("refreshModeStatus failed", e);
  }
}

function switchMode(mode) {
  state.mode = mode === "auto" ? "auto" : "manual";
  localStorage.setItem("ui_mode", state.mode);
  const tabManual = $("#tab-manual");
  const tabAuto = $("#tab-auto");
  if (tabManual) tabManual.classList.toggle("active", state.mode === "manual");
  if (tabAuto) tabAuto.classList.toggle("active", state.mode === "auto");
  const manualPanel = $("#manual-panel");
  const autoPanel = $("#auto-panel");
  if (manualPanel) manualPanel.hidden = state.mode !== "manual";
  if (autoPanel) autoPanel.hidden = state.mode !== "auto";
  refreshModeStatus();
  if (state.mode === "auto") refreshAutoHistory();
}

// ---------- 自动清理流程 ----------
const AUTO_KEYS = {
  accountId: "auto_account_id",
  projectId: "auto_project_id",
  cleanupMode: "auto_cleanup_mode",
};

function getAutoCleanupMode() {
  const checked = document.querySelector('input[name="auto-mode"]:checked');
  return checked ? checked.value : "parallel";
}

function saveAutoPrefs() {
  localStorage.setItem(AUTO_KEYS.accountId, state.auto.accountId || "");
  localStorage.setItem(AUTO_KEYS.projectId, state.auto.projectId || "");
  localStorage.setItem(AUTO_KEYS.cleanupMode, getAutoCleanupMode());
}

function loadAutoPrefs() {
  state.auto.accountId = localStorage.getItem(AUTO_KEYS.accountId) || "";
  state.auto.projectId = localStorage.getItem(AUTO_KEYS.projectId) || "";
  const modes = ["parallel", "zone_parallel", "serial"];
  const mode = localStorage.getItem(AUTO_KEYS.cleanupMode) || "parallel";
  const radio = document.querySelector(`input[name="auto-mode"][value="${modes.includes(mode) ? mode : "parallel"}"]`);
  if (radio) radio.checked = true;
}

// ---------- 自动清理：日志 ----------
function resetAutoLog() {
  const pane = $("#auto-log");
  if (pane) pane.innerHTML = "";
  state.auto.logCount = 0;
  updateAutoLogBadge();
}

function updateAutoLogBadge() {
  const badge = $("#auto-log-count");
  if (badge) badge.textContent = `${state.auto.logCount} 条`;
}

function appendAutoLogItem(item) {
  const pane = $("#auto-log");
  if (!pane) return;
  const div = document.createElement("div");
  div.className = `line ${item.level || "INFO"}`;
  if (!lineMatchesFilter(div)) div.hidden = true;
  const ts = new Date((item.ts || 0) * 1000).toLocaleTimeString();
  div.textContent = `${ts} [${item.level}] ${item.line}`;
  pane.appendChild(div);
  state.auto.logCount += 1;
  updateAutoLogBadge();
  scrollAutoLog();
}

function appendAutoLogText(text) {
  const pane = $("#auto-log");
  if (!pane) return;
  const div = document.createElement("div");
  div.className = "line INFO phase-line";  // 阶段行归 INFO，参与级别过滤
  if (!lineMatchesFilter(div)) div.hidden = true;
  div.textContent = text;
  pane.appendChild(div);
  state.auto.logCount += 1;
  updateAutoLogBadge();
  scrollAutoLog();
}

function scrollAutoLog() {
  const pane = $("#auto-log");
  const auto = $("#auto-autoscroll");
  if (pane && auto && auto.checked) pane.scrollTop = pane.scrollHeight;
}

// ---------- 自动清理：步骤与控件 ----------
function updateAutoSteps(step) {
  const root = $("#auto-steps");
  if (!root) return;
  root.querySelectorAll(".auto-step").forEach((el) => {
    el.classList.toggle("active", parseInt(el.dataset.step, 10) === step);
  });
}

function phaseToStep(phase) {
  if (phase === "scanning") return 2;
  if (phase === "scanned") return 3;
  if (phase === "cleaning") return 3;
  return 0;  // 终态不改变当前步
}

function updateAutoControls() {
  const phase = state.auto.phase;
  const busy = phase === "scanning" || phase === "cleaning";
  const lock = state.autoLocked || false;  // 手动模式繁忙 → 自动面板整体锁定
  const acct = $("#auto-account");
  const fetchBtn = $("#auto-fetch-projects");
  if (acct) acct.disabled = lock || busy;
  if (fetchBtn) fetchBtn.disabled = lock || busy;
  document.querySelectorAll("#auto-projects input").forEach((el) => { el.disabled = lock || busy; });
  document.querySelectorAll("#auto-mode input").forEach((el) => { el.disabled = lock || busy; });
  ["#auto-time", "#auto-custom-start", "#auto-custom-end"].forEach((sel) => {
    const el = $(sel);
    if (el) el.disabled = lock || busy;
  });
  ["#auto-clear-logs", "#auto-autoscroll"].forEach((sel) => {
    const el = $(sel);
    if (el) el.disabled = lock;
  });

  const btn = $("#auto-scan-btn");
  if (btn) {
    if (lock) {
      btn.disabled = true;
    } else if (phase === "scanning") {
      btn.disabled = false;
      const p = state.auto.progress;
      btn.textContent = p && p.total ? `取消扫描 (${p.done}/${p.total})` : "取消扫描";
    } else if (phase === "cleaning") {
      btn.disabled = true;
      btn.textContent = "清理进行中";
    } else {
      btn.disabled = !state.auto.accountId || !state.auto.projectId;
      btn.textContent = state.auto.runId ? "重新扫描" : "开始扫描";
    }
  }
  const cleanup = $("#auto-cleanup-btn");
  if (cleanup) {
    const hitTypes = state.auto.hitCounts ? Object.keys(state.auto.hitCounts.resources || {}) : [];
    cleanup.disabled = lock || !(phase === "scanned" && hitTypes.length > 0);
  }
}

// ---------- 自动清理：账号与项目 ----------
let autoProjectsSeq = 0;  // 项目请求序号，防竞态

function renderAutoAccounts() {
  const sel = $("#auto-account");
  if (!sel) return;
  sel.innerHTML = "";
  if (!state.accounts.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "请先添加账号";
    sel.appendChild(opt);
    sel.value = "";
    state.auto.accountId = "";
    return;
  }
  for (const a of state.accounts) {
    const opt = document.createElement("option");
    opt.value = a.id;
    opt.textContent = a.name;
    sel.appendChild(opt);
  }
  if (state.auto.accountId && state.accounts.some((a) => a.id === state.auto.accountId)) {
    sel.value = state.auto.accountId;
  } else {
    state.auto.accountId = state.accounts[0].id;
    sel.value = state.auto.accountId;
  }
  saveAutoPrefs();
}

async function fetchAutoProjects() {
  const msg = $("#auto-projects-msg");
  if (!state.auto.accountId) { msg.textContent = "请先选择账号"; return; }
  const seq = ++autoProjectsSeq;
  const accountId = state.auto.accountId;
  msg.textContent = "加载中...";
  try {
    const body = await api("/api/projects", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ account_id: accountId }),
    });
    if (seq !== autoProjectsSeq) return;
    state.auto.projects = body.projects || [];
    const valid = new Set(state.auto.projects.map((p) => p.project_id));
    if (!valid.has(state.auto.projectId)) state.auto.projectId = "";
    saveAutoPrefs();
    renderAutoProjects();
    updateAutoControls();
    msg.textContent = state.auto.projects.length
      ? `已加载 ${state.auto.projects.length} 个项目`
      : "未获取到项目（请检查账号密钥）";
  } catch (e) {
    if (seq !== autoProjectsSeq) return;
    msg.textContent = e.message;
  }
}

function renderAutoProjects() {
  const root = $("#auto-projects");
  if (!root) return;
  root.innerHTML = "";
  if (!state.auto.projects.length) {
    root.innerHTML = '<p class="empty-hint">暂无项目</p>';
    return;
  }
  for (const p of state.auto.projects) {
    const label = document.createElement("label");
    const rb = document.createElement("input");
    rb.type = "radio";
    rb.name = "auto-project";
    rb.value = p.project_id;
    rb.checked = state.auto.projectId === p.project_id;
    rb.addEventListener("change", () => {
      if (!rb.checked) return;
      // 切换项目：作废旧流程（流程进行中时 radio 已被禁用，不会走到这里）
      state.auto.projectId = p.project_id;
      state.auto.runId = "";
      state.auto.scanId = "";
      state.auto.taskId = "";
      state.auto.phase = "";
      state.auto.hitCounts = null;
      state.auto.seq++;
      closeAutoScanSource();
      updateAutoSteps(1);
      updateAutoControls();
      saveAutoPrefs();
    });
    label.appendChild(rb);
    label.appendChild(document.createTextNode(`${p.name} (${p.project_id})`));
    root.appendChild(label);
  }
}

// ---------- 自动清理：扫描流程 ----------
function closeAutoScanSource() {
  if (state.auto.source) {
    state.auto.source.close();
    state.auto.source = null;
  }
}

function renderAutoRunningBlock() {
  const root = $("#auto-running-block");
  if (!root) return;
  const phase = state.auto.phase;
  // 仅真正运行中的相位（scanning/cleaning）占「运行中」区块；
  // scanned（待确认）与终态（done/cancelled/failed）不再显示任务卡
  if (phase !== "scanning" && phase !== "cleaning") {
    root.innerHTML = '<p class="empty-hint">暂无运行中的自动流程</p>';
    return;
  }
  const actions = phase === "cleaning"
    ? '<div class="actions"><button class="btn btn-danger" id="auto-stop-btn">停止</button></div>'
    : "";
  root.innerHTML = `
    <div class="task-card">
      <div class="meta">${statusTag(phase)} <code>${escapeHtml(state.auto.runId || "")}</code> · 项目 ${escapeHtml(state.auto.projectId || "")}</div>
      ${actions}
    </div>`;
  if (phase === "cleaning") {
    $("#auto-stop-btn").addEventListener("click", cancelAutoCleanup);
  }
}

async function refreshAutoHistory() {
  try {
    const body = await api("/api/auto/history");
    renderAutoHistory(body.history || []);
  } catch (e) {
    console.warn("refreshAutoHistory failed", e);
  }
}

function renderAutoHistory(runs) {
  const root = $("#auto-history-list");
  const count = $("#auto-history-count");
  if (count) count.textContent = `(${runs.length})`;
  if (!root) return;
  if (!runs.length) { root.innerHTML = '<p class="empty-hint">无</p>'; return; }
  root.innerHTML = runs.slice().reverse().map((r) => {
    const finishedAt = r.finished_at ? new Date(r.finished_at * 1000).toLocaleString() : "";
    return `
    <div class="task-card">
      <div class="meta">${statusTag(r.phase)} <code>${escapeHtml(r.run_id)}</code> · 项目 ${escapeHtml(r.project_id)} · ${escapeHtml(finishedAt)}</div>
    </div>`;
  }).join("");
}

async function startAutoScan() {
  const err = $("#auto-error"); err.textContent = "";
  if (state.auto.phase === "scanning") { cancelAutoScan(); return; }
  if (state.auto.phase === "cleaning") return;
  if (!state.auto.accountId) return err.textContent = "请选择账号";
  if (!state.auto.projectId) return err.textContent = "请选择项目";
  const seq = ++state.auto.seq;
  closeAutoScanSource();
  state.auto.scanLogsSeen = false;
  state.auto.progress = null;
  state.auto.hitCounts = null;
  state.auto.taskId = "";
  state.auto.phase = "scanning";
  resetAutoLog();
  appendAutoLogText("── ① 扫描阶段 ──");
  updateAutoSteps(2);
  updateAutoControls();
  renderAutoRunningBlock();
  try {
    const proj = state.auto.projects.find((p) => p.project_id === state.auto.projectId);
    const body = await api("/api/auto/scan", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        account_id: state.auto.accountId,
        project_id: state.auto.projectId,
        project_name: proj ? proj.name : "",
      }),
    });
    if (seq !== state.auto.seq) return;
    state.auto.runId = body.run_id;
    state.auto.scanId = body.scan_id;
    state.auto.phase = body.phase;
    openAutoScanStream(body.scan_id, seq);
    // 扫描进入 running：立即刷新互斥横幅与 Tab 禁用，无需切换 Tab 触发
    refreshModeStatus();
  } catch (e) {
    if (seq !== state.auto.seq) return;
    state.auto.phase = "";
    appendAutoLogItem({ level: "ERROR", line: e.message, ts: Date.now() / 1000 });
    updateAutoControls();
    renderAutoRunningBlock();
    refreshModeStatus();
  }
}

function openAutoScanStream(scanId, seq) {
  const es = new EventSource(`/api/scan/${encodeURIComponent(scanId)}/stream`);
  state.auto.source = es;
  es.addEventListener("snapshot", (ev) => {
    if (seq !== state.auto.seq) return;
    const d = JSON.parse(ev.data);
    state.auto.progress = { done: d.done, total: d.total };
    // 首帧回放最近日志（重连时不重复回放，避免刷屏）
    if (!state.auto.scanLogsSeen) {
      state.auto.scanLogsSeen = true;
      for (const l of d.logs || []) appendAutoLogItem({ level: "INFO", line: l.line, ts: l.ts });
    }
    updateAutoControls();
  });
  es.addEventListener("progress", (ev) => {
    if (seq !== state.auto.seq) return;
    const d = JSON.parse(ev.data);
    state.auto.progress = { done: d.done, total: d.total };
    updateAutoControls();
  });
  es.addEventListener("log", (ev) => {
    if (seq !== state.auto.seq) return;
    const d = JSON.parse(ev.data);
    appendAutoLogItem({ level: "INFO", line: d.line, ts: d.ts });
  });
  es.addEventListener("end", async () => {
    if (seq !== state.auto.seq) return;
    state.auto.source = null;
    es.close();
    await finalizeAutoScan();
  });
  es.onerror = () => {
    if (seq !== state.auto.seq) return;
    // 断连后查询一次终态，防止漏掉 end
    fetch(`/api/scan/${encodeURIComponent(scanId)}`)
      .then((r) => r.json())
      .then((d) => {
        if (seq !== state.auto.seq) return;
        if (d.state !== "running") finalizeAutoScan();
      })
      .catch(() => {});
  };
}

async function finalizeAutoScan() {
  closeAutoScanSource();
  try {
    const run = await api(`/api/auto/run/${encodeURIComponent(state.auto.runId)}`);
    state.auto.phase = run.phase;
    state.auto.hitCounts = run.hit_counts || null;
    state.auto.taskId = run.task_id || "";
    const step = phaseToStep(run.phase);
    if (step) updateAutoSteps(step);
    // 命中清单区域已移除：命中详情通过运行日志查看，无命中时在错误行提示
    const hitResources = Object.keys((run.hit_counts && run.hit_counts.resources) || {});
    if (run.phase === "scanned" && hitResources.length === 0) {
      $("#auto-error").textContent = "该项目没有可清理的资源，可点击「重新扫描」重试";
    }
    updateAutoControls();
    renderAutoRunningBlock();
    refreshModeStatus();
    refreshAutoHistory();
    if (run.phase === "cancelled") {
      showToast("扫描已取消");
    }
  } catch (e) {
    state.auto.phase = "";
    appendAutoLogItem({ level: "ERROR", line: `获取流程状态失败: ${e.message}`, ts: Date.now() / 1000 });
    updateAutoControls();
  }
}

async function cancelAutoScan() {
  const runId = state.auto.runId;
  if (!runId) return;
  const btn = $("#auto-scan-btn");
  if (btn) { btn.disabled = true; btn.textContent = "取消中..."; }
  try {
    await api(`/api/auto/run/${encodeURIComponent(runId)}/cancel`, { method: "POST" });
    // 终态由扫描 SSE 的 end 事件带回（finalizeAutoScan）
  } catch (e) {
    if (btn) { btn.disabled = false; btn.textContent = "取消扫描"; }
  }
}

async function cancelAutoCleanup() {
  const runId = state.auto.runId;
  if (!runId) return;
  const btn = $("#auto-stop-btn");
  if (btn) { btn.disabled = true; btn.textContent = "停止中..."; }
  try {
    await api(`/api/auto/run/${encodeURIComponent(runId)}/cancel`, { method: "POST" });
    // 终态由清理任务 SSE 的 end 事件带回（finalizeAutoCleanup）
  } catch (e) {
    if (btn) { btn.disabled = false; btn.textContent = "停止"; }
  }
}

// ---------- 自动清理：清理流程 ----------
function buildAutoTimeFilter() {
  const v = $("#auto-time").value;
  if (!v) return null;
  if (v === "custom") {
    const start = Date.parse($("#auto-custom-start").value) / 1000;
    const end = Date.parse($("#auto-custom-end").value) / 1000;
    return { mode: "custom", start_ts: Math.floor(start), end_ts: Math.floor(end) };
  }
  const m = v.match(/^(\d+)([hd])$/);
  if (!m) return null;
  return { mode: "preset", value: parseInt(m[1], 10), unit: m[2] === "h" ? "hour" : "day" };
}

function toggleAutoCustomTimeRange() {
  const div = $("#auto-custom-time-range");
  if (div) div.classList.toggle("hidden", $("#auto-time").value !== "custom");
}

function startAutoCleanup() {
  const err = $("#auto-error"); err.textContent = "";
  if (state.auto.phase !== "scanned") return;
  const counts = state.auto.hitCounts || { regions: {}, resources: {} };
  const names = Object.keys(counts.resources || {});
  if (!names.length) return err.textContent = "该项目没有可清理的资源";
  const regionCount = Object.keys(counts.regions || {}).length;
  const proj = state.auto.projects.find((p) => p.project_id === state.auto.projectId);
  $("#auto-confirm-summary").textContent = `将清理项目「${proj ? proj.name : state.auto.projectId}」：${regionCount} 个地域、${names.length} 种资源类型`;
  $("#auto-confirm").classList.remove("hidden");
}

async function confirmAutoCleanup() {
  const err = $("#auto-error"); err.textContent = "";
  $("#auto-confirm").classList.add("hidden");
  const runId = state.auto.runId;
  const timeFilter = buildAutoTimeFilter();
  if ($("#auto-time").value === "custom") {
    if (!timeFilter || !isFinite(timeFilter.start_ts) || !isFinite(timeFilter.end_ts)) {
      return err.textContent = "请填写自定义起止时间";
    }
    if (timeFilter.start_ts > timeFilter.end_ts) {
      return err.textContent = "结束时间不能早于开始时间";
    }
  }
  try {
    const body = await api(`/api/auto/run/${encodeURIComponent(runId)}/cleanup`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        selected_resources: Object.keys((state.auto.hitCounts && state.auto.hitCounts.resources) || {}),
        cleanup_mode: getAutoCleanupMode(),
        time_filter: timeFilter,
      }),
    });
    state.auto.taskId = body.task_id;
    state.auto.phase = "cleaning";
    appendAutoLogText("── ② 清理阶段 ──");
    updateAutoSteps(3);
    updateAutoControls();
    renderAutoRunningBlock();
    connectAutoTaskStream(body.task_id);
    refreshModeStatus();
  } catch (e) {
    err.textContent = e.message;
    // 409 模式冲突等：刷新禁用状态
    refreshModeStatus();
  }
}

function connectAutoTaskStream(taskId) {
  const es = connectTaskStream(taskId, {
    onLog: (item) => appendAutoLogItem(item),
    onState: () => refreshModeStatus(),
    onEnd: async () => {
      state.auto.taskSource = null;
      await finalizeAutoCleanup();
    },
  });
  state.auto.taskSource = es;
}

async function finalizeAutoCleanup() {
  try {
    const run = await api(`/api/auto/run/${encodeURIComponent(state.auto.runId)}`);
    state.auto.phase = run.phase;
    if (run.phase === "done") {
      const regionCount = Object.keys(run.hit_counts.regions).length;
      const typeCount = Object.keys(run.hit_counts.resources).length;
      showToast(`自动清理完成：${regionCount} 个地域、${typeCount} 种资源，可点击「重新扫描」验证`);
      appendAutoLogText("清理完成 ✓");
    } else if (run.phase === "failed") {
      showToast(`自动清理失败：${run.error || "未知错误"}`, "error");
      appendAutoLogText(`清理失败: ${run.error || ""}`);
    } else {
      showToast("清理已取消");
      appendAutoLogText("清理已取消");
    }
  } catch (e) {
    appendAutoLogItem({ level: "ERROR", line: `获取流程状态失败: ${e.message}`, ts: Date.now() / 1000 });
  }
  updateAutoControls();
  renderAutoRunningBlock();
  refreshModeStatus();
  refreshAutoHistory();
}

// ---------- 启动 ----------
async function main() {
  loadConfig();
  bindForm();
  // 恢复模式（默认手动）
  state.mode = localStorage.getItem("ui_mode") === "auto" ? "auto" : "manual";
  switchMode(state.mode);
  // 恢复时间范围选择
  const tfSel = $("#time-filter");
  if (tfSel) tfSel.value = state.timeFilter || "";
  const cs = $("#custom-start"); if (cs) cs.value = state.customStart || "";
  const ce = $("#custom-end"); if (ce) ce.value = state.customEnd || "";
  toggleCustomTimeRange();
  // 恢复清理模式选择
  restoreCleanupMode();
  // 恢复日志级别过滤（两种清理模式共享）
  state.logLevelFilter = localStorage.getItem(LOG_FILTER_KEY) || "";
  const lf1 = $("#log-level-filter");
  if (lf1) lf1.value = state.logLevelFilter;
  const lf2 = $("#auto-log-level-filter");
  if (lf2) lf2.value = state.logLevelFilter;
  // 恢复日志换行开关（两种清理模式共享；setLogWrap 同步两个按钮与面板）
  setLogWrap(localStorage.getItem(LOG_WRAP_KEY) !== "0");
  // 自动清理面板初始化
  loadAutoPrefs();
  await loadAccounts();
  renderAutoAccounts();
  renderAutoProjects();
  updateAutoSteps(1);
  updateAutoControls();
  // 复用手动清理模式操作逻辑：恢复账号后自动加载项目列表
  if (state.auto.accountId) fetchAutoProjects();
  refreshAutoHistory();
  await Promise.all([loadResources(), loadSnapshot()]);
  await loadRegions();
  if (state.selectedAccount) fetchProjects();
  if (state.tasks.running) ensureSubscribed(state.tasks.running.task_id);
}

main();
