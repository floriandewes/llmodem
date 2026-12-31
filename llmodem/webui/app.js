/* llmodem web UI — vanilla ES module using the browser-facing /ui/api BFF. */

const state = {
  csrf: null,
  authenticated: false,
  requireToken: false,
  data: null,
  view: "dashboard",
  logsSeq: 0,
  pollTimer: null,
  logsTimer: null,
  settingsDirty: false,
  pendingConfirm: null,
  chatHistory: [],
  chatBusy: false,
  tokenStats: null,
  statsGranularity: "minute",
  statsModelFilter: "",
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function fmtTime(ts) {
  if (!ts) return "—";
  try {
    return new Date(ts * 1000).toLocaleString();
  } catch (_) {
    return "—";
  }
}

function fmtMs(ms) {
  if (ms === null || ms === undefined) return "—";
  return `${Math.round(ms)} ms`;
}

function fmtUptime(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${s % 60}s`;
  return `${s}s`;
}

function showNotice(message, isError = false) {
  const box = $("#notice");
  box.textContent = message;
  box.classList.toggle("error", isError);
  box.hidden = false;
  window.clearTimeout(showNotice._t);
  showNotice._t = window.setTimeout(() => { box.hidden = true; }, 6000);
}

function setConn(text, ok = null) {
  const pill = $("#conn-status");
  pill.textContent = text;
  pill.classList.toggle("ok", ok === true);
  pill.classList.toggle("bad", ok === false);
}

async function api(path, options = {}) {
  const headers = Object.assign({ Accept: "application/json" }, options.headers || {});
  let body = options.body;
  if (body !== undefined && typeof body !== "string") {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const method = (options.method || "GET").toUpperCase();
  if (state.csrf && method !== "GET" && method !== "HEAD") {
    headers["X-CSRF-Token"] = state.csrf;
  }
  const resp = await fetch(path, {
    method,
    headers,
    body,
    credentials: "same-origin",
  });
  const ctype = resp.headers.get("content-type") || "";
  let payload;
  if (ctype.includes("application/json")) {
    payload = await resp.json();
  } else {
    payload = await resp.text();
  }
  if (!resp.ok) {
    const message = payload && payload.error
      ? payload.error.message
      : (typeof payload === "string" && payload) || resp.statusText;
    const err = new Error(message);
    err.status = resp.status;
    throw err;
  }
  return payload;
}

function showLogin() {
  state.authenticated = false;
  $("#login-view").hidden = false;
  $("#app-view").hidden = true;
  $("#logout-btn").hidden = true;
  stopPolling();
  setConn("signed out", false);
}

function showApp() {
  state.authenticated = true;
  $("#login-view").hidden = true;
  $("#app-view").hidden = false;
  $("#logout-btn").hidden = false;
  setConn("connected", true);
  switchView(state.view);
  startPolling();
  refreshState();
}

async function loadSession() {
  const info = await api("/ui/api/session");
  if (info.authenticated) {
    state.csrf = info.csrf_token;
    state.requireToken = !!info.require_token;
    showApp();
    return true;
  }
  state.requireToken = !!info.require_token;
  showLogin();
  return false;
}

function startPolling() {
  stopPolling();
  state.pollTimer = window.setInterval(refreshState, 3000);
  state.logsTimer = window.setInterval(() => {
    if (state.view === "logs") fetchLogs();
  }, 2500);
}

function stopPolling() {
  if (state.pollTimer) window.clearInterval(state.pollTimer);
  if (state.logsTimer) window.clearInterval(state.logsTimer);
  state.pollTimer = null;
  state.logsTimer = null;
}

function findRowByKey(tbody, rowKey) {
  if (!tbody || rowKey === undefined || rowKey === null) return null;
  for (const row of tbody.rows) {
    if (row.dataset && row.dataset.rowKey === rowKey) return row;
  }
  return null;
}

function captureActiveButton(viewRoot) {
  const active = document.activeElement;
  if (!active || !viewRoot || !viewRoot.contains(active)) return null;
  const action = active.dataset && active.dataset.action;
  if (!action) return null;
  return {
    action,
    id: active.dataset.id || null,
    model: active.dataset.model || null,
  };
}

function restoreActiveButton(viewRoot, saved) {
  if (!saved || !viewRoot) return;
  for (const btn of viewRoot.querySelectorAll("button[data-action]")) {
    if (btn.dataset.action !== saved.action) continue;
    if (saved.id && btn.dataset.id !== saved.id) continue;
    if (saved.model && btn.dataset.model !== saved.model) continue;
    btn.focus({ preventScroll: true });
    return;
  }
}

function preserveWorkspaceScroll(renderFn) {
  const ws = $(".workspace-body");
  if (!ws) {
    renderFn();
    return;
  }
  const activeView = $(`#view-${state.view}`);
  const wsTop = ws.scrollTop;
  const wsLeft = ws.scrollLeft;
  const wsRect = ws.getBoundingClientRect();
  const wrapScrolls = activeView
    ? Array.from(activeView.querySelectorAll(".table-wrap")).map((w) => w.scrollLeft)
    : [];
  const savedFocus = captureActiveButton(activeView);

  let anchor = null;
  if (wsTop > 0 && activeView) {
    for (const table of activeView.querySelectorAll("table[id]")) {
      const tbody = table.tBodies[0];
      if (!tbody) continue;
      for (const row of tbody.rows) {
        const key = row.dataset && row.dataset.rowKey;
        if (!key) continue;
        const rect = row.getBoundingClientRect();
        if (rect.bottom > wsRect.top) {
          anchor = { tableId: table.id, rowKey: key, offsetTop: rect.top - wsRect.top };
          break;
        }
      }
      if (anchor) break;
    }
  }

  renderFn();

  if (activeView) {
    const wraps = Array.from(activeView.querySelectorAll(".table-wrap"));
    wrapScrolls.forEach((left, i) => {
      if (wraps[i]) wraps[i].scrollLeft = left;
    });
    restoreActiveButton(activeView, savedFocus);
  }

  if (anchor) {
    const table = $(`#${anchor.tableId}`);
    const row = table && findRowByKey(table.tBodies[0], anchor.rowKey);
    if (row) {
      const newOffset = row.getBoundingClientRect().top - ws.getBoundingClientRect().top;
      ws.scrollTop = Math.max(0, wsTop + (newOffset - anchor.offsetTop));
    } else {
      ws.scrollTop = wsTop;
    }
  } else {
    ws.scrollTop = wsTop;
  }
  ws.scrollLeft = wsLeft;
}

async function refreshState() {
  if (!state.authenticated) return;
  try {
    const data = await api("/ui/api/state?access_limit=200&include_detail=0");
    state.data = data;
    setConn("connected", true);
    preserveWorkspaceScroll(() => {
      renderDashboard();
      renderEndpoints();
      renderModels();
      renderAccess();
    });
    renderChatModels();
    if (state.view === "stats") fetchTokenStats();
    if (!state.settingsDirty) fillSettings(data.registry);
  } catch (err) {
    if (err.status === 401) {
      showLogin();
      return;
    }
    setConn("daemon unreachable", false);
  }
}

const _CTX_TOP_KEYS = [
  "max_model_len",
  "n_ctx",
  "context_length",
  "max_context_length",
  "context_window",
  "max_seq_len",
];
const _CTX_NESTED_KEYS = ["n_ctx", "context_length", "max_model_len", "n_ctx_train"];

function extractContextLength(meta) {
  if (!meta || typeof meta !== "object") return null;
  for (const key of _CTX_TOP_KEYS) {
    const val = meta[key];
    if (typeof val === "number" && Number.isFinite(val) && val > 0) {
      return Math.trunc(val);
    }
  }
  const nested = meta.meta;
  if (nested && typeof nested === "object") {
    for (const key of _CTX_NESTED_KEYS) {
      const val = nested[key];
      if (typeof val === "number" && Number.isFinite(val) && val > 0) {
        return Math.trunc(val);
      }
    }
  }
  return null;
}

function formatContextLength(n) {
  if (typeof n !== "number" || !Number.isFinite(n) || n <= 0) return "—";
  if (n >= 1024 && n % 1024 === 0) return `${n / 1024}k`;
  if (n >= 1000 && n % 1000 === 0) return `${n / 1000}k`;
  return String(n);
}

function formatTokenCount(n) {
  const num = Number(n);
  if (!Number.isFinite(num) || num <= 0) return "0";
  if (num < 1000) return String(Math.floor(num));
  const units = ["", "k", "M", "B", "T", "P"];
  let val = num;
  let idx = 0;
  while (val >= 1000 && idx < units.length - 1) {
    val /= 1000;
    idx += 1;
  }
  if (val < 10) {
    const rounded = Math.round(val * 10) / 10;
    if (rounded >= 10) return `${Math.trunc(rounded)}${units[idx]}`;
    const s = rounded.toFixed(1).replace(/\.0$/, "");
    return `${s}${units[idx]}`;
  }
  const roundedInt = Math.round(val);
  if (roundedInt >= 1000 && idx < units.length - 1) {
    return `1${units[idx + 1]}`;
  }
  return `${roundedInt}${units[idx]}`;
}

function tokenCell(n) {
  const num = Math.max(0, Math.floor(Number(n) || 0));
  const td = el("td", formatTokenCount(num), "num mono");
  td.title = `${num.toLocaleString()} tokens`;
  return td;
}

function modelTokensGenerated(reg, model) {
  let total = 0;
  for (const ep of reg.endpoints || []) {
    const mMap = ep.model_tokens || {};
    const mVal = Number(mMap[model] || 0);
    const models = (ep.runtime || {}).models || [];
    if (models.length === 1 && models[0] === model) {
      total += Math.max(mVal, Number(ep.tokens_generated || 0));
    } else {
      total += mVal;
    }
  }
  return total;
}

function modelContextLength(reg, model) {
  let fallback = null;
  for (const ep of reg.endpoints || []) {
    if (!ep.enabled) continue;
    const runtime = ep.runtime || {};
    if (!(runtime.models || []).includes(model)) continue;
    const n = extractContextLength((runtime.model_meta || {})[model]);
    if (n !== null) {
      if (runtime.online === true) return n;
      if (fallback === null) fallback = n;
    }
  }
  return fallback;
}

function collectModels(reg) {
  const models = new Map();
  for (const ep of reg.endpoints || []) {
    const runtime = ep.runtime || {};
    for (const model of runtime.models || []) {
      if (!models.has(model)) models.set(model, []);
      models.get(model).push(ep.name);
    }
  }
  const ordered = [];
  const seen = new Set();
  for (const model of reg.model_order || []) {
    if (models.has(model) && !seen.has(model)) {
      ordered.push(model);
      seen.add(model);
    }
  }
  for (const model of Array.from(models.keys()).sort()) {
    if (!seen.has(model)) {
      ordered.push(model);
      seen.add(model);
    }
  }
  return ordered.map((model) => ({
    model,
    endpoints: models.get(model),
    service: serviceLabel(reg, model),
    context_length: modelContextLength(reg, model),
    tokens: modelTokensGenerated(reg, model),
    state: modelParkState(reg, model),
  }));
}

function modelParkState(reg, model) {
  if ((reg.disabled_models || []).includes(model)) return "disabled";
  const states = [];
  let listed = false;
  for (const ep of reg.endpoints || []) {
    if (!ep.enabled) continue;
    const runtime = ep.runtime || {};
    if (!(runtime.models || []).includes(model)) continue;
    listed = true;
    // Last-known models stay listed after a failed health check, but a
    // model is not active unless an endpoint that serves it is up.
    if (runtime.online === true) states.push(runtime.park_state || null);
  }
  if (!listed) return null;
  if (!states.length) return "offline";
  const parkedN = states.filter((s) => s === "parked" || s === "loading").length;
  if (parkedN === states.length) return "parked";
  if (parkedN > 0) return `parked (${parkedN}/${states.length})`;
  // Online and not parked: the model is available.
  return "active";
}

function modelStateCell(stateText) {
  const td = el("td");
  if (!stateText) {
    td.textContent = "—";
    return td;
  }
  let label = stateText;
  let cls = "status-up";
  if (stateText === "disabled") {
    label = "Disabled";
    cls = "status-disabled";
  } else if (stateText === "offline") {
    label = "Offline";
    cls = "status-down";
  } else if (stateText.startsWith("parked")) {
    label = stateText === "parked" ? "Parked" : stateText.replace("parked", "Parked");
    cls = "status-parked";
  } else if (stateText === "active") {
    label = "Active";
    cls = "status-up";
  }
  const badge = el("span", null, `badge ${cls}`);
  badge.append(el("span", "", "dot"), document.createTextNode(label));
  td.append(badge);
  return td;
}

function serviceLabel(reg, model) {
  const caps = new Set();
  for (const ep of reg.endpoints || []) {
    const runtime = ep.runtime || {};
    for (const [cap, list] of Object.entries(runtime.capabilities || {})) {
      if ((list || []).includes(model)) caps.add(cap);
    }
  }
  const nonText = ["audio", "image", "embedding"].filter((c) => caps.has(c));
  if (nonText.length) return nonText.join("+");
  if (caps.has("vision")) return "chat (vision)";
  return "chat";
}

function endpointStatus(ep) {
  if (!ep.enabled) return { text: "Disabled", cls: "status-disabled", title: "Excluded from routing" };
  const runtime = ep.runtime || {};
  if (runtime.online === null || runtime.online === undefined) {
    return { text: "Checking", cls: "status-checking", title: "Waiting for the first probe" };
  }
  if (runtime.online) {
    const title = (runtime.metrics || {}).ok ? "Reachable, metrics live" : "Reachable";
    return { text: "Up", cls: "status-up", title };
  }
  return { text: "Down", cls: "status-down", title: runtime.last_error || "Unreachable" };
}

function statusCell(ep) {
  const st = endpointStatus(ep);
  const cell = el("td");
  const badge = el("span", null, `badge ${st.cls}`);
  badge.title = st.title || "";
  badge.append(el("span", "", "dot"), document.createTextNode(st.text));
  cell.append(badge);
  return cell;
}

function httpBadge(status) {
  const n = Number(status);
  let cls = "badge status-checking";
  if (n >= 200 && n < 300) cls = "badge status-up";
  else if (n >= 400) cls = "badge status-down";
  return el("span", String(status), cls);
}

function accessBadge(rec) {
  if (rec.done === false) return el("span", "active", "badge access-active-badge");
  return httpBadge(rec.status);
}

function accessRowClass(rec) {
  return rec.done === false ? "access-active" : "access-done";
}

function emptyRow(body, cols, message) {
  const tr = el("tr", null, "empty-row");
  const td = el("td", message);
  td.colSpan = cols;
  tr.append(td);
  body.append(tr);
}

function loadText(ep) {
  const metrics = ((ep.runtime || {}).metrics || {}).metrics || {};
  const parts = [];
  if (metrics.tokens_s !== undefined && metrics.tokens_s !== null) {
    parts.push(`${Math.round(metrics.tokens_s)} tok/s`);
  }
  if (metrics.queue !== undefined && metrics.queue !== null) parts.push(`queue ${Math.round(metrics.queue)}`);
  if (metrics.running !== undefined && metrics.running !== null) parts.push(`${Math.round(metrics.running)} running`);
  if (metrics.gpu_util !== undefined && metrics.gpu_util !== null) parts.push(`GPU ${Math.round(metrics.gpu_util)}%`);
  return parts.length ? parts.join(" · ") : "—";
}

function hostPortFromUrl(url) {
  try {
    const u = new URL(url);
    return u.host || url;
  } catch {
    return url;
  }
}

function isUnresolvedAutoName(ep) {
  return Boolean(ep && ep.auto_name && ep.name === hostPortFromUrl(ep.base_url));
}

function endpointDisplayName(ep) {
  return isUnresolvedAutoName(ep) ? "—" : ep.name;
}

function setAppVersion(version) {
  if (!version) return;
  const label = `v${version}`;
  for (const node of $$(".app-version")) {
    node.textContent = label;
    node.hidden = false;
  }
  document.title = `llmodem ${label}`;
}

function renderDashboard() {
  if (!state.data) return;
  const health = state.data.health || {};
  setAppVersion(health.version);
  const reg = state.data.registry || {};
  const stats = state.data.stats || {};
  const eps = reg.endpoints || [];
  const online = eps.filter((ep) => ep.enabled && (ep.runtime || {}).online === true).length;
  const models = collectModels(reg);
  const requests = (stats.endpoints || []).reduce((n, s) => n + (s.requests || 0), 0);

  $("#dash-proxy").textContent = (health.proxy || {}).url || "—";
  $("#dash-uptime").textContent = `Up ${fmtUptime(health.uptime_s)}`;
  $("#dash-endpoints").textContent = `${online} / ${eps.length}`;
  $("#dash-models").textContent = String(models.length);
  $("#dash-requests").textContent = String(requests);
  const policy = reg.unavailable_model_policy === "error"
    ? "A missing model returns 404."
    : "A missing model falls back to the default model only.";
  const def = reg.default_model
    ? `Default model is ${reg.default_model}.`
    : "No default model is set.";
  $("#dash-routing").textContent = `${def} ${policy}`;

  const body = $("#dash-endpoints-table tbody");
  clear(body);
  if (!eps.length) {
    emptyRow(body, 7, "No endpoints yet. Add one to start routing.");
  }
  for (const ep of eps) {
    const tr = el("tr");
    tr.dataset.rowKey = ep.id;
    tr.append(
      el("td", endpointDisplayName(ep)),
      el("td", ep.base_url, "mono"),
      statusCell(ep),
      el("td", fmtMs((ep.runtime || {}).latency_ms), "num"),
      el("td", String(((ep.runtime || {}).models || []).length), "num"),
      el("td", loadText(ep)),
      tokenCell(ep.tokens_generated),
    );
    body.append(tr);
  }

  const accessBody = $("#dash-access-table tbody");
  clear(accessBody);
  const recent = (stats.access || []).slice(-8).reverse();
  if (!recent.length) emptyRow(accessBody, 5, "No requests recorded yet.");
  for (const rec of recent) {
    const status = el("td");
    status.append(accessBadge(rec));
    const tr = el("tr", "", accessRowClass(rec));
    tr.dataset.rowKey = rec.id;
    tr.append(
      el("td", fmtTime(rec.ts)),
      el("td", rec.source_ip || "—", "mono"),
      el("td", rec.requested_model || "—", "mono"),
      el("td", rec.served_model || "—", "mono"),
      status,
    );
    accessBody.append(tr);
  }
}

function renderEndpoints() {
  if (!state.data) return;
  const body = $("#endpoints-table tbody");
  clear(body);
  const eps = (state.data.registry || {}).endpoints || [];
  if (!eps.length) {
    emptyRow(body, 8, "No endpoints yet. Add a host to start routing.");
    return;
  }
  eps.forEach((ep, index) => {
    const tr = el("tr");
    tr.dataset.id = ep.id;
    tr.dataset.rowKey = ep.id;
    const actions = el("td");
    const wrap = el("div", null, "row-actions");
    const addBtn = (label, action, className) => {
      const b = el("button", label, className);
      b.type = "button";
      b.dataset.action = action;
      b.dataset.id = ep.id;
      return b;
    };
    const up = addBtn("Up", "up", "btn btn-quiet");
    const down = addBtn("Down", "down", "btn btn-quiet");
    up.title = "Move up";
    down.title = "Move down";
    if (index === 0) up.disabled = true;
    if (index === eps.length - 1) down.disabled = true;
    const resetBtn = addBtn("Reset", "reset-tokens", "btn btn-quiet");
    resetBtn.title = "Reset generated token counter";
    wrap.append(
      addBtn("Edit", "edit", "btn btn-quiet"),
      addBtn(ep.enabled ? "Disable" : "Enable", "toggle", "btn btn-quiet"),
      resetBtn,
      up,
      down,
      addBtn("Delete", "delete", "btn btn-danger"),
    );
    actions.append(wrap);
    tr.append(
      el("td", endpointDisplayName(ep)),
      el("td", ep.base_url, "mono"),
      statusCell(ep),
      el("td", fmtMs((ep.runtime || {}).latency_ms), "num"),
      el("td", String(((ep.runtime || {}).models || []).length), "num"),
      el("td", loadText(ep)),
      tokenCell(ep.tokens_generated),
      actions,
    );
    body.append(tr);
  });
}

function renderModels() {
  if (!state.data) return;
  const reg = state.data.registry || {};
  const models = collectModels(reg);
  $("#default-model-line").textContent = reg.default_model
    ? `Default is ${reg.default_model}. A missing model falls back to this model only.`
    : "No default model. A request is served only by the model the client asked for.";
  const body = $("#models-table tbody");
  clear(body);
  if (!models.length) {
    emptyRow(body, 8, "No models discovered. Endpoints advertise them once they are online.");
    return;
  }
  models.forEach((m, index) => {
    const tr = el("tr");
    tr.dataset.model = m.model;
    tr.dataset.rowKey = m.model;
    if (m.state === "disabled" || m.state === "offline") {
      tr.classList.add("row-inactive");
    }
    const actions = el("td");
    const wrap = el("div", null, "row-actions");
    const addBtn = (label, action, className) => {
      const b = el("button", label, className);
      b.type = "button";
      b.dataset.action = action;
      b.dataset.model = m.model;
      return b;
    };
    if (m.model === reg.default_model) {
      wrap.append(addBtn("Clear default", "clear-default", "btn btn-quiet"));
    } else {
      wrap.append(addBtn("Set default", "default", "btn btn-quiet"));
    }
    if (m.state !== "disabled") {
      const parkBtn = addBtn("Park", "park", "btn btn-quiet");
      if (m.state === "parking" || m.state === "offline") parkBtn.disabled = true;
      wrap.append(parkBtn);
    }
    const resetBtn = addBtn("Reset", "reset-tokens", "btn btn-quiet");
    resetBtn.title = "Reset generated token counter";
    wrap.append(resetBtn);
    const up = addBtn("Up", "up", "btn btn-quiet");
    const down = addBtn("Down", "down", "btn btn-quiet");
    up.title = "Move up";
    down.title = "Move down";
    if (index === 0) up.disabled = true;
    if (index === models.length - 1) down.disabled = true;
    wrap.append(up, down);
    actions.append(wrap);
    const flag = el("td");
    if (m.model === reg.default_model) flag.append(el("span", "Default", "badge status-accent"));
    const service = el("td");
    service.append(el("span", m.service, "tag"));
    tr.append(
      el("td", m.model, "mono"),
      service,
      el("td", formatContextLength(m.context_length), "num mono"),
      tokenCell(m.tokens),
      modelStateCell(m.state),
      el("td", m.endpoints.join(", ")),
      flag,
      actions,
    );
    body.append(tr);
  });
}

function renderAccess() {
  if (!state.data) return;
  const body = $("#access-table tbody");
  clear(body);
  const records = ((state.data.stats || {}).access || []).slice().reverse();
  if (!records.length) {
    emptyRow(body, 9, "No requests recorded yet.");
    return;
  }
  for (const rec of records) {
    const tr = el("tr", "", accessRowClass(rec));
    tr.dataset.id = rec.id;
    tr.dataset.rowKey = rec.id;
    const inspect = el("button", "Open", "btn btn-quiet");
    inspect.type = "button";
    inspect.dataset.action = "inspect";
    inspect.dataset.id = rec.id;
    const actionCell = el("td");
    actionCell.append(inspect);
    const status = el("td");
    status.append(accessBadge(rec));
    tr.append(
      el("td", fmtTime(rec.ts)),
      el("td", rec.source_ip || "—", "mono"),
      el("td", rec.requested_model || "—", "mono"),
      el("td", rec.served_model || "—", "mono"),
      el("td", rec.action || "—"),
      status,
      el("td", fmtMs(rec.duration_ms), "num"),
      el("td", rec.note || "—", "wrap"),
      actionCell,
    );
    body.append(tr);
  }
}

function renderChatModels() {
  if (!state.data) return;
  const select = $("#chat-model");
  const current = select.value;
  const models = collectModels(state.data.registry || {});
  clear(select);
  if (!models.length) {
    const opt = el("option", "(no models)");
    opt.value = "";
    select.append(opt);
    return;
  }
  for (const m of models) {
    const opt = el("option", m.model);
    opt.value = m.model;
    select.append(opt);
  }
  if (current && models.some((m) => m.model === current)) select.value = current;
}

function fillSettings(reg) {
  const proxy = reg.proxy || {};
  const web = reg.web || {};
  for (const radio of $$('input[name="unavailable_model_policy"]')) {
    radio.checked = radio.value === reg.unavailable_model_policy;
  }
  $("#proxy-token-required").checked = !!proxy.require_token;
  $("#proxy-token").value = proxy.token || "";
  $("#body-cap-enabled").checked = !!proxy.body_cap_enabled;
  $("#max-body-mb").value = proxy.max_body_mb ?? 512;
  $("#max-audio").value = proxy.max_concurrent_audio ?? 1;
  $("#sock-read-s").value = proxy.sock_read_s ?? 600;
  $("#total-s").value = proxy.total_s ?? 1800;
  $("#web-token-required").checked = !!web.require_token;
  $("#web-token").value = web.token || "";
  $("#web-secure-cookie").checked = !!web.secure_cookie;
}

function settingsPayload() {
  const policy = $$('input[name="unavailable_model_policy"]')
    .find((r) => r.checked);
  return {
    unavailable_model_policy: policy ? policy.value : "fallback",
    proxy_token: $("#proxy-token").value,
    proxy_token_required: $("#proxy-token-required").checked,
    body_cap_enabled: $("#body-cap-enabled").checked,
    max_body_mb: Number($("#max-body-mb").value || 0),
    max_concurrent_audio: Number($("#max-audio").value || 1),
    proxy_sock_read_s: Number($("#sock-read-s").value || 600),
    proxy_total_s: Number($("#total-s").value || 1800),
    web_token: $("#web-token").value,
    web_token_required: $("#web-token-required").checked,
    web_secure_cookie: $("#web-secure-cookie").checked,
  };
}

async function fetchLogs() {
  if (!state.authenticated) return;
  try {
    const data = await api(`/ui/api/logs?after=${state.logsSeq}&limit=500`);
    const entries = data.entries || [];
    state.logsSeq = data.last_seq || state.logsSeq;
    if (!entries.length) return;
    const pre = $("#logs");
    const prevScrollTop = pre.scrollTop;
    const prevScrollHeight = pre.scrollHeight;
    let chunk = "";
    for (const entry of entries.slice().reverse()) {
      const when = fmtTime(entry.ts);
      chunk += `${when} ${entry.level} ${entry.logger}: ${entry.message}\n`;
    }
    pre.textContent = chunk + pre.textContent;
    if (prevScrollTop > 0) {
      pre.scrollTop = prevScrollTop + (pre.scrollHeight - prevScrollHeight);
    } else {
      pre.scrollTop = 0;
    }
  } catch (err) {
    if (err.status === 401) showLogin();
  }
}

function switchView(name) {
  state.view = name;
  for (const btn of $$(".view-btn")) {
    btn.classList.toggle("active", btn.dataset.view === name);
  }
  for (const view of $$(".view")) view.hidden = true;
  const target = $(`#view-${name}`);
  if (target) target.hidden = false;
  if (name === "settings" && state.data && !state.settingsDirty) {
    fillSettings(state.data.registry);
  }
  if (name === "logs") fetchLogs();
  if (name === "chat") renderChatModels();
  if (name === "stats") fetchTokenStats();
}

const _GRANULARITY_TITLES = {
  minute: "Tokens per minute (last 60m)",
  hour: "Tokens per hour (last 24h)",
  day: "Tokens per day (last 30d)",
  month: "Tokens per month (last 12m)",
};

function fmtLocalBucketLabel(point, granularity) {
  if (!point || !point.ts) return (point && point.label) || "";
  if (granularity === "day" || granularity === "month") return point.label || point.key || "";
  try {
    const d = new Date(point.ts * 1000);
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    return granularity === "minute" ? `${hh}:${mm}` : `${hh}:00`;
  } catch (_) {
    return point.label || "";
  }
}

function renderStatsChart(points, granularity) {
  const host = $("#stats-chart");
  clear(host);
  if (!points || !points.length) {
    host.append(el("p", "No token data yet.", "hint"));
    return;
  }
  const svgNS = "http://www.w3.org/2000/svg";
  const width = 880;
  const height = 220;
  const padL = 48;
  const padR = 14;
  const padT = 16;
  const padB = 34;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;
  const maxVal = Math.max(1, ...points.map((p) => Number(p.tokens || 0)));

  const svg = document.createElementNS(svgNS, "svg");
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("class", "stats-svg");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", _GRANULARITY_TITLES[granularity] || "Token chart");

  // Horizontal grid lines + Y-axis labels
  const ticks = [0, 0.5, 1];
  for (const frac of ticks) {
    const y = padT + plotH * (1 - frac);
    const line = document.createElementNS(svgNS, "line");
    line.setAttribute("x1", String(padL));
    line.setAttribute("x2", String(width - padR));
    line.setAttribute("y1", y.toFixed(1));
    line.setAttribute("y2", y.toFixed(1));
    line.setAttribute("class", "chart-grid");
    svg.appendChild(line);

    const lbl = document.createElementNS(svgNS, "text");
    lbl.setAttribute("x", String(padL - 8));
    lbl.setAttribute("y", (y + 3.5).toFixed(1));
    lbl.setAttribute("text-anchor", "end");
    lbl.setAttribute("class", "chart-axis");
    lbl.textContent = formatTokenCount(Math.round(maxVal * frac));
    svg.appendChild(lbl);
  }

  const n = points.length;
  const step = plotW / n;
  const barW = Math.max(2, Math.min(28, step * 0.72));
  const labelEvery = Math.max(1, Math.ceil(n / 8));

  points.forEach((pt, idx) => {
    const val = Math.max(0, Number(pt.tokens || 0));
    const h = val > 0 ? Math.max(2, (val / maxVal) * plotH) : 0;
    const cx = padL + idx * step + step / 2;
    const x = cx - barW / 2;
    const y = padT + plotH - h;
    const localLabel = fmtLocalBucketLabel(pt, granularity);

    const g = document.createElementNS(svgNS, "g");
    const title = document.createElementNS(svgNS, "title");
    title.textContent = `${localLabel}: ${val.toLocaleString()} tokens (${formatTokenCount(val)})`;
    g.appendChild(title);

    // Invisible hover hit area for zero-height buckets too
    const hit = document.createElementNS(svgNS, "rect");
    hit.setAttribute("x", (padL + idx * step).toFixed(1));
    hit.setAttribute("y", String(padT));
    hit.setAttribute("width", step.toFixed(1));
    hit.setAttribute("height", String(plotH));
    hit.setAttribute("class", "chart-hit");
    g.appendChild(hit);

    if (h > 0) {
      const rect = document.createElementNS(svgNS, "rect");
      rect.setAttribute("x", x.toFixed(1));
      rect.setAttribute("y", y.toFixed(1));
      rect.setAttribute("width", barW.toFixed(1));
      rect.setAttribute("height", h.toFixed(1));
      rect.setAttribute("rx", "2");
      rect.setAttribute("class", "chart-bar");
      g.appendChild(rect);
    }
    svg.appendChild(g);

    if (idx % labelEvery === 0 || idx === n - 1) {
      const tx = document.createElementNS(svgNS, "text");
      tx.setAttribute("x", cx.toFixed(1));
      tx.setAttribute("y", String(height - 10));
      tx.setAttribute("text-anchor", "middle");
      tx.setAttribute("class", "chart-axis");
      tx.textContent = localLabel;
      svg.appendChild(tx);
    }
  });

  host.append(svg);
}

function renderStatsView() {
  const snap = state.tokenStats;
  if (!snap) return;
  const totals = snap.totals || {};
  const setStat = (id, val) => {
    const node = $(id);
    if (!node) return;
    const num = Math.max(0, Math.floor(Number(val) || 0));
    node.textContent = formatTokenCount(num);
    node.title = `${num.toLocaleString()} tokens`;
  };
  setStat("#stat-1m", totals.last_1m);
  setStat("#stat-1h", totals.last_1h);
  setStat("#stat-24h", totals.last_24h);
  setStat("#stat-7d", totals.last_7d);
  setStat("#stat-30d", totals.last_30d);
  setStat("#stat-all", totals.all_time);
  $("#stat-1h-sub").textContent = `${formatTokenCount(Math.round(totals.avg_per_min || 0))} avg / min`;
  $("#stat-24h-sub").textContent = `${formatTokenCount(Math.round(totals.avg_per_hour || 0))} avg / hr`;
  $("#stat-30d-sub").textContent = `${formatTokenCount(Math.round(totals.avg_per_day || 0))} avg / day`;
  $("#stat-all-sub").textContent = `${Math.floor(Number(totals.all_time || 0)).toLocaleString()} total`;

  const gran = state.statsGranularity || "minute";
  const titleBase = _GRANULARITY_TITLES[gran] || "Tokens";
  $("#stats-chart-title").textContent = state.statsModelFilter
    ? `${titleBase} — ${state.statsModelFilter}`
    : titleBase;
  for (const btn of $$(".seg-btn[data-granularity]")) {
    btn.classList.toggle("active", btn.dataset.granularity === gran);
  }
  renderStatsChart((snap.series || {})[gran] || [], gran);

  // Sync model filter options
  const sel = $("#stats-model-filter");
  const curVal = state.statsModelFilter || "";
  const models = snap.models || [];
  clear(sel);
  const allOpt = el("option", "All models");
  allOpt.value = "";
  sel.append(allOpt);
  for (const m of models) {
    const opt = el("option", m.model);
    opt.value = m.model;
    sel.append(opt);
  }
  sel.value = models.some((m) => m.model === curVal) ? curVal : "";

  const tbody = $("#stats-models-table tbody");
  clear(tbody);
  if (!models.length) {
    emptyRow(tbody, 8, "No model token usage recorded yet.");
    return;
  }
  for (const m of models) {
    const tr = el("tr");
    tr.dataset.rowKey = m.model;
    const actions = el("td");
    const wrap = el("div", null, "row-actions");
    const resetBtn = el("button", "Reset", "btn btn-quiet");
    resetBtn.type = "button";
    resetBtn.dataset.action = "reset-tokens";
    resetBtn.dataset.model = m.model;
    resetBtn.title = "Reset generated token counter";
    wrap.append(resetBtn);
    actions.append(wrap);
    tr.append(
      el("td", m.model, "mono"),
      tokenCell(m.last_1m),
      tokenCell(m.last_1h),
      tokenCell(m.last_24h),
      tokenCell(m.last_7d),
      tokenCell(m.last_30d),
      tokenCell(m.total),
      actions,
    );
    tbody.append(tr);
  }
}

async function fetchTokenStats() {
  if (!state.authenticated) return;
  try {
    const qs = state.statsModelFilter
      ? `?model=${encodeURIComponent(state.statsModelFilter)}`
      : "";
    state.tokenStats = await api(`/ui/api/token-stats${qs}`);
    preserveWorkspaceScroll(() => renderStatsView());
  } catch (err) {
    if (err.status === 401) showLogin();
  }
}

function openEndpointDialog(ep) {
  const dlg = $("#endpoint-dialog");
  const initialName = ep ? (isUnresolvedAutoName(ep) ? "" : ep.name) : "";
  dlg.dataset.origName = initialName;
  dlg.dataset.origAuto = ep ? String(Boolean(ep.auto_name)) : "true";
  $("#endpoint-dialog-title").textContent = ep ? `Edit: ${ep.name}` : "Add endpoint";
  $("#endpoint-id").value = ep ? ep.id : "";
  $("#endpoint-url").value = ep ? ep.base_url : "";
  $("#endpoint-name").value = initialName;
  $("#endpoint-key").value = ep ? ep.api_key || "" : "";
  $("#endpoint-park-token").value = ep ? ep.park_token || "" : "";
  $("#endpoint-service").value = ep ? ep.service || "auto" : "auto";
  $("#endpoint-scrape").checked = ep
    ? ep.scrape_metrics !== false
    : true;
  dlg.showModal();
}

function confirmAction(message, action, options = {}) {
  $("#confirm-title").textContent = options.title || "Confirm";
  $("#confirm-message").textContent = message;
  const yes = $("#confirm-yes");
  yes.textContent = options.confirmLabel || "Confirm";
  yes.classList.toggle("btn-danger", !!options.danger);
  yes.classList.toggle("btn-primary", !options.danger);
  state.pendingConfirm = action;
  $("#confirm-dialog").showModal();
}

async function inspectRecord(id) {
  try {
    const rec = await api(`/ui/api/access/${id}`);
    const meta = $("#inspect-meta");
    clear(meta);
    const rows = [
      ["Source", rec.source_ip || "—"],
      ["When", fmtTime(rec.ts)],
      ["Endpoint", rec.endpoint_name || "—"],
      ["Action", rec.action || "—"],
      ["Requested model", rec.requested_model || "—"],
      ["Served model", rec.served_model || "—"],
      ["Status", String(rec.status)],
      ["Latency", fmtMs(rec.duration_ms)],
      ["Tokens in / out", `${rec.tokens_in || 0} / ${rec.tokens_out || 0}`],
      ["Note", rec.note || "—"],
    ];
    for (const [k, v] of rows) {
      meta.append(el("dt", k), el("dd", v));
    }
    $("#inspect-prompt").textContent = rec.prompt || "(none)";
    $("#inspect-reply").textContent = rec.reply || "(none)";
    $("#inspect-dialog").showModal();
  } catch (err) {
    showNotice(`Inspect failed: ${err.message}`, true);
  }
}

function chatMessage(who, text) {
  const role = who === "you" ? "user" : "assistant";
  const box = el("div", null, `chat-message ${role}`);
  box.append(el("div", role === "user" ? "You" : "Model", "who"), el("div", text, "text"));
  $("#chat-messages").append(box);
  $("#chat-messages").scrollTop = $("#chat-messages").scrollHeight;
  return box.querySelector(".text");
}

async function streamChat(payload, onDelta) {
  const headers = {
    "Content-Type": "application/json",
    Accept: "text/event-stream, application/json",
  };
  if (state.csrf) headers["X-CSRF-Token"] = state.csrf;
  const resp = await fetch("/ui/api/chat", {
    method: "POST",
    headers,
    body: JSON.stringify(payload),
    credentials: "same-origin",
  });
  const ctype = resp.headers.get("content-type") || "";
  if (!resp.ok) {
    let message = resp.statusText;
    try {
      const err = await resp.json();
      message = err.error ? err.error.message : message;
    } catch (_) { /* ignore */ }
    throw new Error(message);
  }
  if (!ctype.includes("text/event-stream")) {
    const data = await resp.json();
    const text = ((data.choices || [])[0] || {}).message || {};
    if (text.content) onDelta(text.content);
    return;
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    buffer = buffer.replace(/\r\n/g, "\n");
    let idx;
    while ((idx = buffer.indexOf("\n\n")) >= 0) {
      const event = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      for (const line of event.split("\n")) {
        if (!line.startsWith("data:")) continue;
        const raw = line.slice(5).trim();
        if (raw === "[DONE]") return;
        try {
          const obj = JSON.parse(raw);
          const choice = (obj.choices || [])[0] || {};
          const delta = (choice.delta || {}).content;
          if (typeof delta === "string" && delta) onDelta(delta);
        } catch (_) { /* ignore malformed keepalive */ }
      }
    }
  }
}

async function sendChat(event) {
  event.preventDefault();
  if (state.chatBusy) return;
  const input = $("#chat-input");
  const text = input.value.trim();
  if (!text) return;
  const model = $("#chat-model").value;
  if (!model) {
    showNotice("No model is available yet", true);
    return;
  }
  input.value = "";
  state.chatBusy = true;
  const sendBtn = $("#chat-form button");
  sendBtn.disabled = true;
  state.chatHistory.push({ role: "user", content: text });
  chatMessage("you", text);
  const assistant = chatMessage("llm", "");
  try {
    await streamChat({
      model,
      messages: state.chatHistory,
      stream: true,
    }, (delta) => {
      assistant.textContent += delta;
      $("#chat-messages").scrollTop = $("#chat-messages").scrollHeight;
    });
    state.chatHistory.push({ role: "assistant", content: assistant.textContent });
  } catch (err) {
    assistant.textContent = `(error) ${err.message}`;
  } finally {
    state.chatBusy = false;
    sendBtn.disabled = false;
  }
}

function bindEvents() {
  $("#login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const error = $("#login-error");
    error.hidden = true;
    try {
      const info = await api("/ui/api/login", {
        method: "POST",
        body: { token: $("#login-token").value },
      });
      state.csrf = info.csrf_token;
      state.requireToken = !!info.require_token;
      showApp();
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
    }
  });

  $("#logout-btn").addEventListener("click", async () => {
    try {
      await api("/ui/api/logout", { method: "POST", body: {} });
    } catch (_) { /* ignore */ }
    await loadSession().catch(() => showLogin());
  });

  for (const btn of $$(".view-btn")) {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  }

  $("#add-endpoint-btn").addEventListener("click", () => openEndpointDialog(null));
  $("#endpoint-cancel").addEventListener("click", () => $("#endpoint-dialog").close());
  $("#endpoint-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const dlg = $("#endpoint-dialog");
    const id = $("#endpoint-id").value;
    const rawName = $("#endpoint-name").value.trim();
    let autoName;
    if (!id) {
      autoName = !rawName;
    } else if (!rawName) {
      autoName = true;
    } else if (rawName === (dlg.dataset.origName || "")) {
      autoName = dlg.dataset.origAuto === "true";
    } else {
      autoName = false;
    }
    const payload = {
      url: $("#endpoint-url").value,
      name: rawName,
      auto_name: autoName,
      api_key: $("#endpoint-key").value,
      park_token: $("#endpoint-park-token").value.trim(),
      service: $("#endpoint-service").value,
      scrape_metrics: $("#endpoint-scrape").checked,
    };
    try {
      let notice;
      if (id) {
        await api(`/ui/api/endpoints/${id}`, { method: "PATCH", body: payload });
        notice = "Endpoint updated";
      } else {
        const res = await api("/ui/api/endpoints", { method: "POST", body: payload });
        notice = res && res.count > 1 ? `Added ${res.count} endpoints` : "Endpoint added";
      }
      dlg.close();
      await refreshState();
      showNotice(notice);
    } catch (err) {
      showNotice(`Save failed: ${err.message}`, true);
    }
  });

  $("#endpoints-table tbody").addEventListener("click", async (event) => {
    const btn = event.target.closest("button[data-action]");
    if (!btn) return;
    const id = btn.dataset.id;
    const action = btn.dataset.action;
    const ep = ((state.data || {}).registry || {}).endpoints
      ?.find((e) => e.id === id);
    if (!ep) return;
    try {
      if (action === "edit") {
        openEndpointDialog(ep);
      } else if (action === "toggle") {
        await api(`/ui/api/endpoints/${id}`, {
          method: "PATCH",
          body: { enabled: !ep.enabled },
        });
        await refreshState();
      } else if (action === "up" || action === "down") {
        await api(`/ui/api/endpoints/${id}/move`, {
          method: "POST",
          body: { delta: action === "up" ? -1 : 1 },
        });
        await refreshState();
      } else if (action === "reset-tokens") {
        const cur = Number(ep.tokens_generated || 0);
        confirmAction(
          `Reset generated token counter for ${ep.name} (currently ${cur.toLocaleString()} tokens)?`,
          async () => {
            await api(`/ui/api/endpoints/${id}/reset-tokens`, { method: "POST", body: {} });
            await refreshState();
            showNotice(`Reset tokens for ${ep.name}`);
          },
          { title: "Reset token counter", confirmLabel: "Reset", danger: true },
        );
      } else if (action === "delete") {
        confirmAction(`Delete ${ep.name}? Traffic will stop using it immediately.`, async () => {
          await api(`/ui/api/endpoints/${id}`, { method: "DELETE" });
          await refreshState();
          showNotice(`Removed ${ep.name}`);
        }, { title: "Delete endpoint", confirmLabel: "Delete", danger: true });
      }
    } catch (err) {
      showNotice(`${action} failed: ${err.message}`, true);
    }
  });

  $("#models-table tbody").addEventListener("click", async (event) => {
    const btn = event.target.closest("button[data-action]");
    if (!btn) return;
    const model = btn.dataset.model;
    try {
      if (btn.dataset.action === "default") {
        await api("/ui/api/default-model", {
          method: "POST",
          body: { model },
        });
        await refreshState();
        showNotice(`Default model set to ${model}`);
      } else if (btn.dataset.action === "clear-default") {
        await api("/ui/api/default-model", {
          method: "POST",
          body: { model: null },
        });
        await refreshState();
        showNotice("Default model cleared");
      } else if (btn.dataset.action === "park") {
        btn.disabled = true;
        showNotice(`Parking ${model}…`);
        await api("/ui/api/models/park", {
          method: "POST",
          body: { model },
        });
        await refreshState();
        showNotice(`Parked ${model}`);
      } else if (btn.dataset.action === "reset-tokens") {
        const cur = modelTokensGenerated((state.data || {}).registry || {}, model);
        confirmAction(
          `Reset generated token counter for ${model} (currently ${cur.toLocaleString()} tokens)?`,
          async () => {
            await api("/ui/api/models/reset-tokens", {
              method: "POST",
              body: { model },
            });
            await refreshState();
            showNotice(`Reset tokens for ${model}`);
          },
          { title: "Reset token counter", confirmLabel: "Reset", danger: true },
        );
      } else {
        await api("/ui/api/models/move", {
          method: "POST",
          body: { model, delta: btn.dataset.action === "up" ? -1 : 1 },
        });
        await refreshState();
      }
    } catch (err) {
      showNotice(`Model action failed: ${err.message}`, true);
    }
  });

  $("#access-table tbody").addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-action='inspect']");
    if (btn) inspectRecord(btn.dataset.id);
  });

  $("#copy-proxy").addEventListener("click", async () => {
    const url = ($("#dash-proxy").textContent || "").trim();
    if (!url || url === "—") return;
    try {
      await navigator.clipboard.writeText(url);
      showNotice("Proxy URL copied");
    } catch (_) {
      showNotice("Could not copy the proxy URL", true);
    }
  });

  $("#refresh-btn").addEventListener("click", async () => {
    try {
      await api("/ui/api/check", { method: "POST", body: {} });
      await refreshState();
      showNotice("Probe cycle run");
    } catch (err) {
      showNotice(`Probe failed: ${err.message}`, true);
    }
  });

  $("#access-refresh-btn").addEventListener("click", refreshState);
  $("#stats-refresh-btn").addEventListener("click", fetchTokenStats);
  $("#stats-model-filter").addEventListener("change", (event) => {
    state.statsModelFilter = event.target.value || "";
    fetchTokenStats();
  });
  for (const btn of $$(".seg-btn[data-granularity]")) {
    btn.addEventListener("click", () => {
      state.statsGranularity = btn.dataset.granularity;
      renderStatsView();
    });
  }
  $("#stats-reset-all-btn").addEventListener("click", () => {
    confirmAction(
      "Reset ALL generated token counters and time-series history across every endpoint?",
      async () => {
        await api("/ui/api/token-stats/reset", { method: "POST", body: {} });
        await refreshState();
        await fetchTokenStats();
        showNotice("All token counters reset");
      },
      { title: "Reset all token counters", confirmLabel: "Reset all", danger: true },
    );
  });
  $("#stats-models-table tbody").addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-action='reset-tokens']");
    if (!btn) return;
    const model = btn.dataset.model;
    confirmAction(
      `Reset generated token counter and history for ${model}?`,
      async () => {
        await api("/ui/api/models/reset-tokens", {
          method: "POST",
          body: { model },
        });
        await refreshState();
        await fetchTokenStats();
        showNotice(`Reset tokens for ${model}`);
      },
      { title: "Reset token counter", confirmLabel: "Reset", danger: true },
    );
  });
  $("#logs-clear-btn").addEventListener("click", () => {
    $("#logs").textContent = "";
  });

  $("#settings-form").addEventListener("input", () => {
    state.settingsDirty = true;
  });
  $("#settings-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await api("/ui/api/settings", {
        method: "PATCH",
        body: settingsPayload(),
      });
      state.settingsDirty = false;
      await refreshState();
      const ok = await loadSession().catch(() => false);
      showNotice(ok ? "Settings saved" : "Settings saved — please sign in again");
    } catch (err) {
      showNotice(`Settings save failed: ${err.message}`, true);
    }
  });

  $("#confirm-no").addEventListener("click", () => {
    state.pendingConfirm = null;
    $("#confirm-dialog").close();
  });
  $("#confirm-yes").addEventListener("click", async () => {
    const action = state.pendingConfirm;
    state.pendingConfirm = null;
    $("#confirm-dialog").close();
    if (!action) return;
    try {
      await action();
    } catch (err) {
      showNotice(`Action failed: ${err.message}`, true);
    }
  });

  $("#inspect-close").addEventListener("click", () => $("#inspect-dialog").close());
  $("#chat-form").addEventListener("submit", sendChat);
  $("#chat-model").addEventListener("change", () => {
    state.chatHistory = [];
    clear($("#chat-messages"));
  });
}

async function init() {
  bindEvents();
  api("/ui/health")
    .then((h) => setAppVersion(h && h.version))
    .catch(() => {});
  try {
    const ok = await loadSession();
    if (!ok) setConn("signed out", false);
  } catch (err) {
    showLogin();
    showNotice(`Cannot reach llmodem: ${err.message}`, true);
    setConn("unreachable", false);
  }
}

init();
