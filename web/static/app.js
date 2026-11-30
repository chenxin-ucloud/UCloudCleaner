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
  editingAccount: null,    // 正在编辑的账号 ID；null = 新增
  selectedAccountIds: new Set(),  // 批量选择的账号 ID
  timeFilter: "",          // 时间范围下拉值："", "1h", "6h", ..., "custom"
  customStart: "",         // 自定义开始时间（datetime-local 字符串）
  customEnd: "",           // 自定义结束时间（datetime-local 字符串）
  // 自动匹配（资源扫描）
  scanActive: false,       // 是否有扫描进行中
  scanProgress: null,      // {done, total}
  scanSource: null,        // EventSource
  scanId: "",              // 当前扫描 ID（用于取消）
  scanSeq: 0,              // 防竞态序号
  scanStartedAt: 0,        // 本次扫描开始时间戳（ms）
  autoHits: { regions: new Set(), resources: new Set() },  // 本次扫描发现的命中集合（含缓存部分）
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
    updateAutoMatchButton();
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
      updateAutoMatchButton();
      // 勾选第一个项目时自动触发扫描；批量勾选/取消勾选不触发（用按钮手动扫描）
      if (cb.checked && state.selectedProjects.size === 1 && !state.scanActive) {
        startAutoMatch();
      }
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

// ---------- 自动匹配（资源扫描） ----------

function regionToLocalNames() {
  // Region -> LocalName 列表（一个 Region 可对应多个可用区条目）
  const map = {};
  for (const [name, v] of Object.entries(state.regions)) {
    (map[v.Region] ||= []).push(name);
  }
  return map;
}

function flashLabel(label) {
  if (!label) return;
  label.classList.remove("auto-hit");
  // 强制 reflow 以便重复触发动画
  void label.offsetWidth;
  label.classList.add("auto-hit");
  setTimeout(() => label.classList.remove("auto-hit"), 1500);
}

function applyAutoHits(regions, resources) {
  // 只做增量勾选，不取消用户手动选择
  const r2l = regionToLocalNames();
  const hitNames = new Set();
  for (const region of regions || []) {
    state.autoHits.regions.add(region);
    for (const name of r2l[region] || []) {
      hitNames.add(name);
      state.selectedRegions.add(name);
    }
  }
  for (const r of resources || []) {
    state.autoHits.resources.add(r);
    state.selectedResources.add(r);
  }
  saveConfig();
  renderRegions();
  renderResources();
  // 渲染完成后高亮新勾选项
  requestAnimationFrame(() => {
    for (const name of hitNames) {
      const cb = document.getElementById(`r-${CSS.escape(name)}`);
      if (cb && cb.checked) flashLabel(cb.closest("label"));
    }
    for (const r of resources || []) {
      for (const label of $("#resources").querySelectorAll("label")) {
        if (label.textContent === r) {
          const cb = label.querySelector("input");
          if (cb && cb.checked) flashLabel(label);
          break;
        }
      }
    }
  });
}

function updateAutoMatchButton() {
  const btn = $("#auto-match");
  if (!btn) return;
  if (state.scanActive) {
    btn.disabled = false;
    const p = state.scanProgress;
    btn.textContent = p && p.total ? `取消扫描 (${p.done}/${p.total})` : "取消扫描";
  } else {
    btn.disabled = !state.selectedAccount || state.selectedProjects.size === 0;
    btn.textContent = "自动匹配";
  }
}

function closeScanSource() {
  if (state.scanSource) {
    state.scanSource.close();
    state.scanSource = null;
  }
}

function setScanActive(active) {
  state.scanActive = active;
  if (!active) {
    state.scanProgress = null;
    state.scanId = "";
    closeScanSource();
  }
  updateAutoMatchButton();
}

async function startAutoMatch() {
  if (!state.selectedAccount || state.selectedProjects.size === 0) return;
  if (state.scanActive) { cancelAutoMatch(); return; }
  const seq = ++state.scanSeq;
  state.autoHits = { regions: new Set(), resources: new Set() };
  state.scanStartedAt = Date.now();
  $("#scan-msg").textContent = "";
  setScanActive(true);
  try {
    const body = await api("/api/scan", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        account_id: state.selectedAccount,
        project_ids: [...state.selectedProjects],
      }),
    });
    if (seq !== state.scanSeq) return;  // 已被账号切换/取消取代
    if (body.cached === true) {
      // 全部项目命中会话缓存：直接应用并集结果
      applyAutoHits(body.regions, body.resources);
      finishAutoMatch(null);
      return;
    }
    // 需要扫描：立即应用已缓存项目的并集（可能为空），其余走 SSE 流
    applyAutoHits(body.cached_regions || [], body.cached_resources || []);
    openScanStream(body.scan_id, seq);
  } catch (e) {
    if (seq !== state.scanSeq) return;
    $("#scan-msg").textContent = e.message;
    setScanActive(false);
  }
}

function openScanStream(scanId, seq) {
  closeScanSource();
  state.scanId = scanId;
  const es = new EventSource(`/api/scan/${encodeURIComponent(scanId)}/stream`);
  state.scanSource = es;
  es.addEventListener("snapshot", (ev) => {
    if (seq !== state.scanSeq) return;
    const d = JSON.parse(ev.data);
    state.scanProgress = { done: d.done, total: d.total };
    applyAutoHits(d.regions, d.resources);
    updateAutoMatchButton();
  });
  es.addEventListener("progress", (ev) => {
    if (seq !== state.scanSeq) return;
    const d = JSON.parse(ev.data);
    state.scanProgress = { done: d.done, total: d.total };
    if (d.status === "hit") applyAutoHits(d.region ? [d.region] : [], [d.resource]);
    updateAutoMatchButton();
  });
  es.addEventListener("end", (ev) => {
    if (seq !== state.scanSeq) return;
    const d = JSON.parse(ev.data);
    applyAutoHits(d.regions, d.resources);
    finishAutoMatch(d);
  });
  es.onerror = () => {
    if (seq !== state.scanSeq) return;
    // 断连后向服务端查询一次终态，防止漏掉 end
    fetch(`/api/scan/${encodeURIComponent(scanId)}`)
      .then((r) => r.json())
      .then((d) => {
        if (seq !== state.scanSeq) return;
        if (d.state !== "running") {
          applyAutoHits(d.regions, d.resources);
          finishAutoMatch(d);
        }
      })
      .catch(() => {});
  };
}

function finishAutoMatch(d) {
  if (!state.scanActive) return;  // end 事件与 onerror 兜底可能先后触发，只处理一次
  const elapsed = ((Date.now() - state.scanStartedAt) / 1000).toFixed(1);
  const nRegions = state.autoHits ? state.autoHits.regions.size : 0;
  const nResources = state.autoHits ? state.autoHits.resources.size : 0;
  setScanActive(false);
  if (d && d.state === "cancelled") {
    showToast(`扫描已取消（已发现 ${nRegions} 个地域、${nResources} 种资源）`);
    return;
  }
  const errPart = d && d.errors ? `，${d.errors} 项探测失败` : "";
  showToast(`自动匹配完成：发现 ${nRegions} 个地域、${nResources} 种资源，耗时 ${elapsed}s${errPart}`);
}

async function cancelAutoMatch() {
  const scanId = state.scanId;
  state.scanSeq++;  // 使进行中的回调全部失效
  setScanActive(false);
  if (scanId) {
    try {
      await api(`/api/scan/${encodeURIComponent(scanId)}/cancel`, { method: "POST" });
    } catch (e) { /* 扫描可能已自行结束 */ }
  }
}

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
      updateAutoMatchButton();
    }
  }
});

// ---------- SSE ----------
function ensureSubscribed(taskId) {
  if (state.subscriptions[taskId]) return;
  const es = new EventSource(`/api/tasks/${taskId}/stream`);
  state.subscriptions[taskId] = es;

  es.addEventListener("log", (ev) => appendLog(taskId, JSON.parse(ev.data)));
  es.addEventListener("state", (ev) => {
    const data = JSON.parse(ev.data);
    console.log(`[${taskId}] state →`, data);
  });
  es.addEventListener("end", async () => {
    es.close();
    delete state.subscriptions[taskId];
    await loadSnapshot();
  });
  es.addEventListener("heartbeat", () => { /* noop */ });
  es.onerror = () => console.warn(`SSE error for ${taskId}; 浏览器将自动重连`);
}

function appendLog(taskId, item) {
  if (taskId !== state.currentLogTaskId) return;
  const pane = $("#log-panel");
  if (!pane) return;
  const div = document.createElement("div");
  div.className = `line ${item.level || "INFO"}`;
  const ts = new Date((item.ts || 0) * 1000).toLocaleTimeString();
  div.textContent = `${ts} [${item.level}] ${item.line}`;
  pane.appendChild(div);
  state.logCount += 1;
  updateLogBadge();
  const auto = $("#autoscroll");
  if (auto && auto.checked) pane.scrollTop = pane.scrollHeight;
}

// ---------- 表单 ----------
function bindForm() {
  // 清理模式变化时持久化
  document.querySelectorAll('input[name="cleanup-mode"]').forEach((radio) => {
    radio.addEventListener("change", saveConfig);
  });

  $("#account-select").addEventListener("change", async (e) => {
    state.selectedAccount = e.target.value;
    // 账号切换：取消进行中的扫描，作废其回调
    state.scanSeq++;
    setScanActive(false);
    $("#scan-msg").textContent = "";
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
  $("#auto-match").addEventListener("click", startAutoMatch);
  $("#submit-btn").addEventListener("click", onSubmit);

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

// ---------- 启动 ----------
async function main() {
  loadConfig();
  bindForm();
  // 恢复时间范围选择
  const tfSel = $("#time-filter");
  if (tfSel) tfSel.value = state.timeFilter || "";
  const cs = $("#custom-start"); if (cs) cs.value = state.customStart || "";
  const ce = $("#custom-end"); if (ce) ce.value = state.customEnd || "";
  toggleCustomTimeRange();
  // 恢复清理模式选择
  restoreCleanupMode();
  await loadAccounts();
  await Promise.all([loadResources(), loadSnapshot()]);
  await loadRegions();
  if (state.selectedAccount) fetchProjects();
  if (state.tasks.running) ensureSubscribed(state.tasks.running.task_id);
}

main();
