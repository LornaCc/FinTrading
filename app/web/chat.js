/* 对话入口：持久会话、真实数据卡片与可展开执行记录。 */
const $ = (id) => document.getElementById(id);
const ACTIVE = new Set(["waiting", "running", "cancelling"]);
const JOB_LABELS = {
  waiting: "等待处理",
  running: "正在处理",
  cancelling: "正在取消",
  succeeded: "已完成",
  failed: "未完成",
  timed_out: "超时",
  cancelled: "已取消",
  interrupted: "已中断",
};
const state = {
  conversations: [],
  conversation: null,
  workspaceMode: false,
  primaryId: null,
  historyVersion: 0,
  historySelected: null,
  messages: [],
  sources: [],
  selected: new Set(),
  attachmentDirty: false,
  sending: false,
  creating: false,
  opening: false,
  selectionVersion: 0,
  refreshing: false,
  viewVersion: 0,
  pollTimer: null,
  events: new Map(),
  openLogs: new Set(),
  failedDraft: null,
  optimistic: null,
  cancelPending: new Set(),
};
const USER_TIME = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});
const USER_FULL = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});
function esc(v) {
  return String(v ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}
function safeUrl(v) {
  try {
    const u = new URL(v);
    return ["http:", "https:"].includes(u.protocol) &&
      !u.username &&
      !u.password
      ? u.href
      : null;
  } catch (_) {
    return null;
  }
}
function userTime(v, full = false) {
  if (!v) return "";
  if (!/Z$|[+-]\d{2}:?\d{2}$/.test(v)) return String(v);
  const d = new Date(v);
  return Number.isNaN(d.getTime())
    ? String(v)
    : (full ? USER_FULL : USER_TIME).format(d);
}
function marketTime(v) {
  return v
    ? String(v).replace("T", " ").replace(/Z$/, " UTC")
    : "来源未提供行情时刻";
}
function inlineText(v) {
  return esc(v)
    .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
    .replace(/`([^`\n]+)`/g, "<code>$1</code>");
}
function inlineMarkdown(value) {
  const text = String(value ?? "");
  const pattern = /\[([^\]\n]+)\]\(/g;
  const parts = [];
  let consumed = 0;
  let match;
  while ((match = pattern.exec(text))) {
    const start = pattern.lastIndex;
    let depth = 1;
    let end = start;
    for (; end < text.length; end++) {
      const char = text[end];
      if (char === "\n" || char === "\r") break;
      if (char === "(") depth++;
      if (char === ")" && --depth === 0) break;
    }
    if (depth !== 0) continue;
    pattern.lastIndex = end + 1;
    const destination = text.slice(start, end);
    if (destination === "/portfolio") {
      parts.push(inlineText(text.slice(consumed, match.index)));
      parts.push(`<a href="/portfolio">${inlineText(match[1])}</a>`);
      consumed = end + 1;
      continue;
    }
    const url = /\s/.test(destination) ? null : safeUrl(destination);
    if (!url) continue;
    parts.push(inlineText(text.slice(consumed, match.index)));
    parts.push(
      `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${inlineText(match[1])}</a>`,
    );
    consumed = end + 1;
  }
  parts.push(inlineText(text.slice(consumed)));
  return parts.join("");
}
function tableCells(line) {
  let text = line.trim();
  if (text.startsWith("|")) text = text.slice(1);
  if (text.endsWith("|") && !text.endsWith("\\|")) text = text.slice(0, -1);
  const cells = [];
  let cell = "";
  for (let index = 0; index < text.length; index++) {
    if (text[index] === "\\" && text[index + 1] === "|") {
      cell += "|";
      index++;
    } else if (text[index] === "|") {
      cells.push(cell.trim());
      cell = "";
    } else cell += text[index];
  }
  cells.push(cell.trim());
  return cells;
}
function textHtml(value) {
  const lines = String(value ?? "").split("\n");
  const output = [];
  for (let index = 0; index < lines.length; index++) {
    const headers = tableCells(lines[index]);
    const separator =
      index + 1 < lines.length ? tableCells(lines[index + 1]) : [];
    if (
      lines[index].includes("|") &&
      headers.length > 1 &&
      separator.length === headers.length &&
      separator.every((cell) => /^:?-{3,}:?$/.test(cell))
    ) {
      const alignment = separator.map((cell) =>
        cell.startsWith(":") && cell.endsWith(":")
          ? "center"
          : cell.endsWith(":")
            ? "right"
            : "left",
      );
      const rows = [];
      let cursor = index + 2;
      for (
        ;
        cursor < lines.length &&
        lines[cursor].trim() &&
        lines[cursor].includes("|");
        cursor++
      ) {
        const cells = tableCells(lines[cursor]);
        if (cells.length !== headers.length) break;
        rows.push(cells);
      }
      output.push(
        `<div class="message-table-scroll"><table><thead><tr>${headers.map((cell, column) => `<th class="align-${alignment[column]}">${inlineMarkdown(cell)}</th>`).join("")}</tr></thead><tbody>${rows.map((row) => `<tr>${row.map((cell, column) => `<td class="align-${alignment[column]}">${inlineMarkdown(cell)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`,
      );
      index = cursor - 1;
    } else output.push(inlineMarkdown(lines[index]));
  }
  return output.join("\n");
}
function finite(v) {
  return v !== null &&
    v !== undefined &&
    v !== "" &&
    ["number", "string"].includes(typeof v) &&
    Number.isFinite(Number(v))
    ? Number(v)
    : null;
}
function numberText(v, signed = false) {
  const n = finite(v);
  return n === null
    ? ""
    : (signed && n > 0 ? "+" : "") +
        n.toLocaleString("zh-CN", {
          minimumFractionDigits: 2,
          maximumFractionDigits: 6,
        });
}
function requestId() {
  return (
    globalThis.crypto?.randomUUID?.() ||
    "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
      const r = (Math.random() * 16) | 0;
      return (c === "x" ? r : (r & 3) | 8).toString(16);
    })
  );
}
function storageGet(k) {
  try {
    return localStorage.getItem(k);
  } catch (_) {
    return null;
  }
}
function storageSet(k, v) {
  try {
    v === null ? localStorage.removeItem(k) : localStorage.setItem(k, v);
  } catch (_) {}
}
async function api(path, opts = {}) {
  const r = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) {
    const e = new Error(
      typeof d.detail === "string"
        ? d.detail
        : `请求未完成（HTTP ${r.status}）`,
    );
    e.status = r.status;
    throw e;
  }
  return d;
}
function conversationId() {
  return state.conversation?.id;
}
function pendingMessages() {
  return state.messages.filter(
    (m) => m.role === "assistant" && ACTIVE.has(m.job?.status),
  );
}
function hasPending() {
  return (
    pendingMessages().length > 0 ||
    state.messages.some((m) =>
      (m.payload?.research_jobs || []).some((j) => ACTIVE.has(j.status)),
    )
  );
}
function updateControls() {
  const busy = pendingMessages().length > 0;
  $("send-btn").disabled =
    state.sending ||
    state.creating ||
    state.opening ||
    busy || (state.workspaceMode && !state.primaryId) ||
    !$("chat-input").value.trim();
  const mainButton = $("main-workspace-btn");
  if (mainButton) mainButton.disabled = state.sending || state.creating || state.opening;
  $("chat-input").disabled = state.opening;
  $("send-btn").textContent = state.sending ? "发送中…" : "发送 ↑";
  $("composer-status").textContent = state.opening
    ? "正在打开对话…"
    : busy
      ? "正在回答，你可以先写好下一条消息。"
      : "Enter 发送 · Shift + Enter 换行";
  $("attachment-count").textContent = state.selected.size
    ? `已选 ${state.selected.size} 份`
    : "";
  if (typeof CustomEvent === "function" && typeof document.dispatchEvent === "function")
    document.dispatchEvent(new CustomEvent("finance-profile-controls", {detail: {
      disabled: state.sending || state.creating || state.opening || busy,
    }}));
  if (typeof CustomEvent === "function" && typeof document.dispatchEvent === "function")
    document.dispatchEvent(new CustomEvent("finance-memory-controls", {detail: {
      disabled: state.sending || state.creating || state.opening || busy,
    }}));
}
function pageError(message = "") {
  $("conversation-error").hidden = !message;
  $("conversation-error").textContent = message;
}
function closeSidebar() {
  $("sidebar").classList.remove("open");
  $("sidebar-shade").hidden = true;
}
function scrollBottom() {
  const b = $("messages-scroll");
  b.scrollTop = b.scrollHeight;
}
function stopPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}
function schedulePolling() {
  if (hasPending()) {
    if (!state.pollTimer)
      state.pollTimer = setInterval(() => refreshConversation(), 1500);
  } else stopPolling();
}
function renderList() {
  const b = $("research-task-list");
  if (!b) return;
  const tasks = new Map();
  for (const message of state.messages) for (const item of message.payload?.research_jobs || []) {
    if (item?.job_id) tasks.set(item.job_id, item);
  }
  const disclosure = $("research-tasks");
  if (disclosure) disclosure.hidden = !tasks.size;
  b.innerHTML = [...tasks.values()].reverse().map((task) =>
    `<a class="conversation-item" href="/research?job=${encodeURIComponent(task.job_id)}" target="_blank" rel="noopener noreferrer"><span class="title">${esc(task.question || '材料分析')}</span><span class="date">${esc(JOB_LABELS[task.status] || '研究已创建')}</span></a>`).join('');
}
async function loadConversations() {
  const d = await api("/api/conversations");
  state.conversations = d.conversations || [];
  renderList();
}
async function newConversation() {
  return bootstrapWorkspace();
}
async function bootstrapWorkspace(preferredId = null) {
  if (state.sending || state.opening) return false;
  state.workspaceMode = true;
  state.opening = true;
  const selection = ++state.selectionVersion;
  updateControls();
  try {
    const data = await api('/api/workspace/conversation', {method: 'POST', body: JSON.stringify(
      preferredId ? {preferred_conversation_id: preferredId} : {})});
    if (selection !== state.selectionVersion) return false;
    if (!data.conversation?.id || data.workspace?.mode !== 'single_primary'
        || data.workspace.conversation_id !== data.conversation.id) throw new Error('主对话绑定信息不完整');
    state.primaryId = data.conversation.id;
    applyConversation(data, true);
    return true;
  } catch (error) {
    if (selection === state.selectionVersion) pageError('主对话暂未加载，点击左侧主对话重试。' + error.message);
    return false;
  } finally {
    if (selection === state.selectionVersion) {state.opening = false; updateControls();}
  }
}
function closeHistory() {
  state.historyVersion++;
  state.historySelected = null;
  $('history-modal').hidden = true;
}
async function openHistory(selectedId = null) {
  const version = ++state.historyVersion;
  state.historySelected = null;
  $('history-modal').hidden = false;
  $('history-list').innerHTML = '<p class="subtle">正在读取历史记录…</p>';
  $('history-content').innerHTML = '<p class="subtle">选择一条记录，只读查看。</p>';
  try {
    const data = await api('/api/conversations');
    if (version !== state.historyVersion || $('history-modal').hidden) return;
    const rows = (data.conversations || []).filter((item) => item.id !== state.primaryId);
    state.conversations = rows;
    $('history-list').innerHTML = rows.length ? rows.map((item) =>
      `<button class="conversation-item" type="button" data-history-id="${esc(item.id)}"><span class="title">${esc(item.title || '旧记录')}</span><span class="date">${esc(userTime(item.updated_at || item.created_at))}</span></button>`).join('')
      : '<p class="subtle">暂无独立的旧记录，当前内容持续保存在主对话中。</p>';
    $('history-list').querySelectorAll('[data-history-id]').forEach((button) =>
      button.addEventListener('click', () => showHistoricalConversation(button.dataset.historyId)));
    if (selectedId && rows.some((item) => item.id === selectedId)) await showHistoricalConversation(selectedId);
  } catch (error) {
    if (version === state.historyVersion && !$('history-modal').hidden)
      $('history-list').innerHTML = `<p class="subtle">暂时无法读取历史：${esc(error.message)}</p>`;
  }
}
async function showHistoricalConversation(id) {
  const version = ++state.historyVersion;
  state.historySelected = id;
  $('history-content').innerHTML = '<p class="subtle">正在读取…</p>';
  try {
    const data = await api(`/api/conversations/${encodeURIComponent(id)}`);
    if (version !== state.historyVersion || state.historySelected !== id || $('history-modal').hidden) return;
    if (data.conversation?.id !== id) throw new Error('历史记录不匹配');
    const messages = (data.messages || []).map((message) => {
      let content = `<article class="history-message"><strong>${message.role === 'user' ? '你' : '金融助手'}</strong><div class="message-text">${textHtml(message.content || '（该次没有完成回复）')}</div><div class="subtle">${esc(userTime(message.created_at, true))}</div>`;
      if (Array.isArray(message.payload?.quotes) && message.payload.quotes.length)
        content += `<p class="subtle">以下为历史快照，仅代表记录中的时刻。</p><div class="quote-grid">${message.payload.quotes.map(quoteHtml).join('')}</div>`;
      for (const task of message.payload?.research_jobs || [])
        if (typeof task.job_id === 'string') content += `<a href="/research?job=${encodeURIComponent(task.job_id)}" target="_blank" rel="noopener noreferrer">查看当时的研究记录 ↗</a>`;
      return content + '</article>';
    }).join('');
    $('history-content').innerHTML = `<h3>${esc(data.conversation.title || '历史记录')}</h3><p class="subtle">只读记录，当前主对话与记忆保持不变。</p>${messages || '<p class="subtle">这条记录没有消息。</p>'}`;
  } catch (error) {
    if (version === state.historyVersion && state.historySelected === id && !$('history-modal').hidden)
      $('history-content').innerHTML = `<p class="subtle">暂时无法读取：${esc(error.message)}</p>`;
  }
}
function applyConversation(d, switching = false) {
  if (state.workspaceMode && state.primaryId && d.conversation?.id !== state.primaryId) return;
  if (switching) {
    stopPolling();
    state.viewVersion += 1;
    state.attachmentDirty = false;
    state.optimistic = null;
    state.cancelPending.clear();
    state.openLogs.clear();
  }
  state.conversation = d.conversation;
  state.messages = d.messages || [];
  if (typeof CustomEvent === "function" && typeof document.dispatchEvent === "function")
    document.dispatchEvent(new CustomEvent("finance-profile-update", {detail: {
      conversationId: d.conversation?.id, profile: d.investor_profile || null,
    }}));
  if (typeof CustomEvent === "function" && typeof document.dispatchEvent === "function")
    document.dispatchEvent(new CustomEvent("finance-memory-update", {detail: {
      conversationId: d.conversation?.id, memory: d.conversation_memory || null,
    }}));
  if (!state.attachmentDirty)
    state.selected = new Set(d.conversation?.source_ids || []);
  if (
    state.failedDraft?.conversation_id === conversationId() &&
    state.messages.some(
      (m) =>
        m.role === "user" &&
        m.client_request_id === state.failedDraft.request_id,
    )
  ) {
    state.failedDraft = null;
    storageSet("financial-assistant-outbox", null);
  }
  $("conversation-title").textContent = state.workspaceMode ? "主对话" : d.conversation?.title || "主对话";
  storageSet("financial-assistant-conversation", conversationId() || null);
  if (conversationId())
    history.replaceState(
      null,
      "",
      state.workspaceMode ? '/' : `/?conversation=${encodeURIComponent(conversationId())}`,
    );
  renderList();
  renderSources();
  renderMessages(switching);
  schedulePolling();
  updateControls();
  if (switching) closeSidebar();
  pageError();
}
async function openConversation(id) {
  if (state.workspaceMode) return id === state.primaryId ? bootstrapWorkspace() : openHistory(id);
  if (state.sending || state.creating) return;
  stopPolling();
  state.viewVersion += 1;
  state.selectionVersion += 1;
  const version = state.viewVersion;
  const selection = state.selectionVersion;
  state.opening = true;
  updateControls();
  try {
    const d = await api(`/api/conversations/${encodeURIComponent(id)}`);
    if (version !== state.viewVersion || selection !== state.selectionVersion)
      return;
    applyConversation(d, true);
  } catch (e) {
    if (selection !== state.selectionVersion) return;
    pageError("暂时无法打开对话：" + e.message);
    schedulePolling();
  } finally {
    if (selection === state.selectionVersion) {
      state.opening = false;
      updateControls();
    }
  }
}
async function refreshConversation(force = false) {
  const id = conversationId(),
    version = state.viewVersion;
  if (!id || state.opening || (state.sending && !force)) return;
  if (state.refreshing) {
    if (force) setTimeout(() => refreshConversation(), 350);
    return;
  }
  state.refreshing = true;
  try {
    const d = await api(`/api/conversations/${encodeURIComponent(id)}`);
    if (version !== state.viewVersion || id !== conversationId()) return;
    applyConversation(d);
    await refreshOpenLogs(id);
  } catch (e) {
    if (id === conversationId())
      pageError("暂时无法刷新，保留已收到的内容。" + e.message);
  } finally {
    state.refreshing = false;
  }
}
function quoteHtml(q) {
  const kind =
    { price: "价格", index_level: "指数点位", disclosed_nav: "已披露单位净值" }[
      q.kind
    ] || "来源数据";
  const asset =
    { stock: "股票", index: "指数", etf: "场内基金", fund: "基金" }[
      q.asset_type
    ] || "标的";
  const assetLabel = q.market === "US" ? `美股 · ${asset}` : asset;
  const value = finite(q.value),
    change = finite(q.change),
    pct = finite(q.change_percent),
    direction = pct ?? change;
  const cls = direction > 0 ? "positive" : direction < 0 ? "negative" : "";
  const changes = [
    change === null ? "" : numberText(change, true),
    pct === null ? "" : `${numberText(pct, true)}%`,
  ]
    .filter(Boolean)
    .join(" · ");
  const source = safeUrl(q.source_url);
  const asOf = q.as_of
    ? marketTime(q.as_of)
    : q.kind === "disclosed_nav"
      ? "来源未提供净值日期"
      : "来源未提供行情时刻";
  const freshness =
    q.freshness_note ||
    (!q.as_of
      ? "无法确认是否为最新数据。"
      : /^\d{4}-\d{2}-\d{2}$/.test(q.as_of) && q.kind !== "disclosed_nav"
        ? "来源仅提供日期，未提供盘中时刻。"
        : "");
  return `<article class="quote-card"><div class="quote-heading"><div><strong>${esc(q.name || q.code || "行情")}</strong><span class="instrument-code">${esc(q.code || q.instrument_id || "")}</span></div><span class="asset-label">${esc(assetLabel)}</span></div><div class="quote-kind">${esc(kind)}</div><div class="quote-value ${value === null ? "unavailable" : ""}">${value === null ? "暂未取得" : esc(numberText(value))}${value === null ? "" : `<span class="unit">${esc(q.unit || "")}</span>`}</div><div class="quote-change ${cls}">${changes ? esc(changes) : '<span class="subtle">来源未提供涨跌数据</span>'}</div><div class="quote-foot"><div>${q.kind === "disclosed_nav" ? "净值所属日期" : "行情时间"}：${esc(asOf)}</div>${freshness ? `<div class="freshness">${esc(freshness)}</div>` : ""}<div>来源：${source ? `<a href="${esc(source)}" target="_blank" rel="noopener noreferrer">${esc(q.source_name || "查看原始来源")}</a>` : esc(q.source_name || "未提供")}</div>${q.fetched_at ? `<div>采集：${esc(userTime(q.fetched_at, true))}（北京时间）</div>` : ""}</div></article>`;
}
function usageHtml(j) {
  const price = finite(j.estimated_cost);
  const cost =
    price === null
      ? esc(j.cost_note || "费用尚未估算")
      : `费用估算 ${esc(price.toFixed(6))} ${esc(j.cost_currency || "")}`;
  return `工具 ${esc(j.tool_steps || 0)} 次 · 数据请求 ${esc(j.provider_requests || 0)} 次 · 模型 ${esc(j.model_calls || 0)} 次<br>输入 ${esc(j.prompt_tokens || 0)} / 输出 ${esc(j.completion_tokens || 0)} tokens · ${cost}`;
}
function eventsHtml(jobId) {
  const rows = state.events.get(jobId)?.events || [];
  return rows.length
    ? rows
        .map(
          (e) =>
            `<div class="event-row ${e.level === "error" ? "error" : ""}"><span class="event-time">${esc(userTime(e.ts))}</span>${esc(e.message || e.name || "")}${e.duration_ms != null ? ` <span class="subtle">${esc(e.duration_ms)}ms</span>` : ""}</div>`,
        )
        .join("")
    : '<div class="subtle">展开后读取执行记录…</div>';
}
function precedingUserContent(index) {
  for (let i = index - 1; i >= 0; i--)
    if (state.messages[i].role === "user")
      return state.messages[i].content || "";
  return "";
}
function reviewCount(value) {
  return Array.isArray(value) ? value.length : Math.max(0, finite(value) || 0);
}
function researchHtml(research) {
  const active = ACTIVE.has(research.status);
  const verification = research.verification;
  let result = "";
  if (research.status === "succeeded") {
    if (research.summary)
      result += `<div class="research-summary">${textHtml(String(research.summary).slice(0, 420))}${String(research.summary).length > 420 ? "…" : ""}</div>`;
    result += '<div class="research-checks">';
    result +=
      verification?.all_checks_passed === true
        ? '<span class="research-check good">引用与数值核验通过</span>'
        : '<span class="research-check warning">引用或数值核验尚未全部通过</span>';
    const review = verification?.semantic_review;
    if (review) {
      const insufficient = reviewCount(review.insufficient);
      const contradicts = reviewCount(review.contradicts);
      const unreviewed = reviewCount(review.unreviewed);
      if (contradicts)
        result += `<span class="research-check problem">证据矛盾 ${esc(contradicts)} 项</span>`;
      if (insufficient)
        result += `<span class="research-check warning">证据不足 ${esc(insufficient)} 项</span>`;
      if (unreviewed)
        result += `<span class="research-check warning">未复核 ${esc(unreviewed)} 项</span>`;
      if (review.status !== "completed")
        result +=
          '<span class="research-check warning">模型证据复核未完成</span>';
      else if (!contradicts && !insufficient && !unreviewed)
        result += '<span class="research-check good">模型证据复核已完成</span>';
    } else
      result +=
        '<span class="research-check warning">未提供模型证据复核结果</span>';
    result += "</div>";
    const missing = Array.isArray(research.missing) ? research.missing : [];
    const limitations = Array.isArray(research.limitations)
      ? research.limitations
      : [];
    if (missing.length || limitations.length)
      result += `<details class="research-limitations" ${missing.length ? "open" : ""}><summary>缺失材料 ${missing.length} 项 · 研究限制 ${limitations.length} 项</summary>${missing.length ? `<div>缺失材料：</div><ul>${missing.map((item) => `<li>${textHtml(String(item).slice(0, 350))}</li>`).join("")}</ul>` : ""}${limitations.length ? `<div>研究限制：</div><ul>${limitations.map((item) => `<li>${textHtml(String(item).slice(0, 350))}</li>`).join("")}</ul>` : ""}</details>`;
  }
  return `<div class="research-job"><strong>${esc(research.question || "材料分析")}</strong><div class="subtle">${esc(JOB_LABELS[research.status] || "研究已创建")}${research.error ? ` · ${esc(research.error)}` : ""}</div>${result}<a href="/research?job=${encodeURIComponent(research.job_id)}" target="_blank" rel="noopener noreferrer">查看来源与完整分析 ↗</a>${active ? ` <button class="small-button" data-cancel-job="${esc(research.job_id)}" ${state.cancelPending.has(research.job_id) ? "disabled" : ""}>取消研究</button>` : ""}</div>`;
}
function renderMessages(forceScroll = false) {
  const scroll = $("messages-scroll"),
    atBottom =
      scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 110,
    b = $("messages");
  $("welcome").hidden = state.messages.length > 0 || !!state.optimistic;
  b.innerHTML = state.messages
    .map((m, index) => {
      const user = m.role === "user",
        j = m.job,
        pending = !user && ACTIVE.has(j?.status),
        failed =
          !user &&
          j &&
          ["failed", "timed_out", "interrupted", "cancelled"].includes(
            j.status,
          ),
        p = m.payload || {};
      let html = `<article class="message ${user ? "user" : "assistant"}" data-message-id="${esc(m.id)}">${user ? "" : '<div class="assistant-mark">金</div>'}<div class="message-text">${textHtml(m.content || "")}</div>`;
      if (pending)
        html += `<div class="pending-line"><span class="pending-dot"></span>${state.cancelPending.has(j.id) ? "正在取消本次回答…" : j.status === "waiting" ? "已经收到，正在准备回答…" : "正在查询和整理…"}<button class="small-button" data-cancel-job="${esc(j.id)}" ${state.cancelPending.has(j.id) ? "disabled" : ""}>取消</button></div>`;
      if (failed)
        html += `<div class="job-failure">${esc(JOB_LABELS[j.status] || j.status)}${j.error ? `：${esc(j.error)}` : ""}<button class="small-button" data-retry-message="${index}" ${pendingMessages().length ? "disabled" : ""}>再试一次</button></div>`;
      if (!user && !pending && !failed && p.answer_state?.delivery?.status === "degraded")
        html += `<p class="subtle">已返回可核对的记录；本轮完整回答尚未完成。</p>`;
      for (const overview of Array.isArray(p.sector_overviews) ? p.sector_overviews : []) {
        const sector = overview.sector || {};
        html += `<div class="sector-context"><strong>${esc(sector.name || "主题行情")}</strong><p>${esc(sector.scope || "以下按公开来源观察板块及代表性行情")}</p>`;
        for (const note of (overview.limitations || []).slice(0, 3)) html += `<p class="subtle">${esc(note)}</p>`;
        html += `</div>`;
      }
      if (Array.isArray(p.quotes) && p.quotes.length)
        html += `<div class="quote-grid">${p.quotes.map(quoteHtml).join("")}</div>`;
      for (const research of p.research_jobs || []) {
        html += researchHtml(research);
      }
      if (!user && Array.isArray(p.suggestions) && p.suggestions.length)
        html += `<div class="suggestions">${p.suggestions
          .map((s) => {
            const text = typeof s === "string" ? s : s.content || s.label || "";
            return text
              ? `<button class="suggestion" data-suggestion="${esc(text)}">${esc(typeof s === "string" ? s : s.label || text)}</button>`
              : "";
          })
          .join("")}</div>`;
      if (!user && j)
        html += `<details class="execution-details" data-log-job="${esc(j.id)}" ${state.openLogs.has(j.id) ? "open" : ""}><summary>查看来源获取与执行记录</summary><div class="execution-content"><div class="usage">${usageHtml(j)}</div><div class="events">${eventsHtml(j.id)}</div></div></details>`;
      return (
        html +
        `<div class="message-time">${esc(userTime(m.created_at))}</div></article>`
      );
    })
    .join("");
  if (state.optimistic)
    b.innerHTML += `<article class="message user"><div class="message-text">${esc(state.optimistic.content)}</div><div class="message-time">正在发送…</div></article>`;
  b.querySelectorAll("[data-cancel-job]").forEach((button) =>
    button.addEventListener("click", () => cancelJob(button.dataset.cancelJob)),
  );
  b.querySelectorAll("[data-retry-message]").forEach((button) =>
    button.addEventListener("click", () => {
      const content = precedingUserContent(Number(button.dataset.retryMessage));
      if (content) {
        $("chat-input").value = content;
        sendMessage();
      }
    }),
  );
  b.querySelectorAll("[data-suggestion]").forEach((button) =>
    button.addEventListener("click", () => {
      $("chat-input").value = button.dataset.suggestion;
      updateControls();
      $("chat-input").focus();
    }),
  );
  b.querySelectorAll("[data-log-job]").forEach((details) =>
    details.addEventListener("toggle", () => {
      const id = details.dataset.logJob;
      if (details.open) {
        state.openLogs.add(id);
        loadEvents(id);
      } else state.openLogs.delete(id);
    }),
  );
  renderFailedSend();
  if (atBottom || forceScroll) scrollBottom();
}
function renderFailedSend() {
  const d =
    state.failedDraft?.conversation_id === conversationId()
      ? state.failedDraft
      : null;
  $("failed-send").hidden = !d;
  if (!d) return;
  $("failed-send").innerHTML =
    `这条消息的发送结果尚未确认。<button id="retry-send-btn" class="small-button" ${state.sending ? "disabled" : ""}>重试发送</button><button id="discard-send-btn" class="small-button">编辑草稿</button><div class="subtle">重试会沿用同一发送标识，避免重复创建回答。</div>`;
  $("retry-send-btn").addEventListener("click", () => sendMessage(d));
  $("discard-send-btn").addEventListener("click", () => {
    $("chat-input").value = d.content;
    $("chat-input").focus();
    updateControls();
  });
}
async function sendMessage(retryDraft = null) {
  if (state.sending || state.creating || state.opening) return;
  if (retryDraft && retryDraft.conversation_id !== conversationId()) {
    pageError("请先回到这条消息所属的对话");
    return;
  }
  const content = (retryDraft?.content || $("chat-input").value).trim();
  if (!content) return;
  if (pendingMessages().length && !retryDraft) return;
  state.sending = true;
  updateControls();
  pageError();
  let draft = retryDraft;
  let accepted = false;
  const selection = state.selectionVersion;
  let boundId = conversationId();
  const isBound = () =>
    selection === state.selectionVersion && boundId === conversationId();
  try {
    if (!conversationId()) {
      const d = await api('/api/workspace/conversation', {method: 'POST', body: '{}'});
      if (!isBound()) return;
      state.workspaceMode = true;
      if (!d.conversation?.id || d.workspace?.mode !== 'single_primary'
          || d.workspace.conversation_id !== d.conversation.id) throw new Error('主对话绑定信息不完整');
      state.primaryId = d.conversation.id;
      const selected = [...state.selected];
      applyConversation(d, true);
      state.selected = new Set(selected);
      state.attachmentDirty = true;
      boundId = conversationId();
    }
    if (!isBound()) return;
    const id = boundId;
    if (draft && draft.conversation_id !== id)
      throw new Error("请先回到这条消息所属的对话");
    if (
      !draft &&
      state.failedDraft?.conversation_id === id &&
      state.failedDraft.content === content &&
      Array.isArray(state.failedDraft.source_ids) &&
      state.failedDraft.source_ids.length === state.selected.size &&
      state.failedDraft.source_ids.every((sourceId) =>
        state.selected.has(sourceId),
      )
    ) {
      draft = state.failedDraft;
    }
    if (!draft)
      draft = {
        conversation_id: id,
        content,
        source_ids: [...state.selected],
        request_id: requestId(),
      };
    state.failedDraft = null;
    state.optimistic = { content };
    $("chat-input").value = "";
    renderMessages(true);
    updateControls();
    storageSet("financial-assistant-outbox", JSON.stringify(draft));
    const result = await api(
      `/api/conversations/${encodeURIComponent(id)}/messages`,
      {
        method: "POST",
        body: JSON.stringify({
          content: draft.content,
          source_ids: draft.source_ids,
          request_id: draft.request_id,
        }),
      },
    );
    accepted = true;
    if (!isBound()) {
      storageSet("financial-assistant-outbox", null);
      return;
    }
    if (result.conversation_id && result.conversation_id !== boundId)
      throw new Error("回答不属于当前对话");
    if (!state.messages.some((m) => m.id === result.user_message_id))
      state.messages.push({
        id: result.user_message_id,
        role: "user",
        content: draft.content,
        created_at: new Date().toISOString(),
      });
    if (!state.messages.some((m) => m.id === result.message_id))
      state.messages.push({
        id: result.message_id,
        role: "assistant",
        content: "",
        job_id: result.job_id,
        job: { id: result.job_id, status: result.status },
        payload: {},
      });
    state.optimistic = null;
    state.attachmentDirty = false;
    storageSet("financial-assistant-outbox", null);
    renderMessages(true);
    schedulePolling();
    await refreshConversation(true);
    if (!isBound()) return;
    if (!state.workspaceMode) await loadConversations();
  } catch (e) {
    if (!isBound()) return;
    state.optimistic = null;
    if (accepted) {
      state.failedDraft = null;
      pageError("消息已发送，对话列表暂未刷新。" + e.message);
    } else if (e.status === 409) {
      $("chat-input").value = content;
      storageSet("financial-assistant-outbox", null);
      await refreshConversation(true);
      pageError(e.message);
    } else if (e.status >= 400 && e.status < 500) {
      $("chat-input").value = content;
      state.failedDraft = null;
      storageSet("financial-assistant-outbox", null);
      pageError("消息未发送：" + e.message);
      renderMessages();
    } else if (draft) {
      state.failedDraft = draft;
      pageError("发送未确认：" + e.message);
      renderMessages();
    } else {
      $("chat-input").value = content;
      pageError("暂时无法发送：" + e.message);
    }
  } finally {
    state.sending = false;
    if (isBound()) renderFailedSend();
    updateControls();
  }
}
async function cancelJob(id) {
  if (state.cancelPending.has(id)) return;
  state.cancelPending.add(id);
  renderMessages();
  try {
    await api(`/api/jobs/${encodeURIComponent(id)}/cancel`, { method: "POST" });
    await refreshConversation(true);
  } catch (e) {
    state.cancelPending.delete(id);
    pageError("取消未完成：" + e.message);
    renderMessages();
  }
}
async function loadEvents(id) {
  const conversation = conversationId();
  let cache = state.events.get(id);
  if (!cache) {
    cache = { events: [], after: 0, loading: false };
    state.events.set(id, cache);
  }
  if (cache.loading) return;
  cache.loading = true;
  try {
    const d = await api(
      `/api/jobs/${encodeURIComponent(id)}/events?after_id=${cache.after}`,
    );
    for (const e of d.events || [])
      if (e.id > cache.after) {
        cache.events.push(e);
        cache.after = e.id;
      }
    if (conversation === conversationId()) {
      const details = [
        ...$("messages").querySelectorAll("[data-log-job]"),
      ].find((n) => n.dataset.logJob === id);
      if (details) details.querySelector(".events").innerHTML = eventsHtml(id);
    }
  } catch (e) {
    if (conversation === conversationId())
      pageError("执行记录暂时无法读取：" + e.message);
  } finally {
    cache.loading = false;
  }
}
async function refreshOpenLogs(id) {
  if (id !== conversationId()) return;
  await Promise.allSettled([...state.openLogs].map(loadEvents));
}
function renderSources() {
  const b = $("attachment-sources");
  b.innerHTML = state.sources.length
    ? state.sources
        .map(
          (s) =>
            `<div class="attachment-source"><input type="checkbox" id="attach-${esc(s.id)}" data-source-id="${esc(s.id)}" ${state.selected.has(s.id) ? "checked" : ""} ${s.status !== "ready" ? "disabled" : ""}><label for="attach-${esc(s.id)}">${esc(s.name)}${s.status !== "ready" ? ` <span class="subtle">${esc(s.error || "尚不可读")}</span>` : ""}</label></div>`,
        )
        .join("")
    : '<div class="subtle">还没有补充材料。</div>';
  b.querySelectorAll("[data-source-id]").forEach((cb) =>
    cb.addEventListener("change", () => {
      cb.checked
        ? state.selected.add(cb.dataset.sourceId)
        : state.selected.delete(cb.dataset.sourceId);
      state.attachmentDirty = true;
      updateControls();
    }),
  );
  updateControls();
}
async function loadSources() {
  const d = await api("/api/sources");
  state.sources = d.sources || [];
  renderSources();
}
async function uploadMaterials() {
  const files = $("chat-file-input").files;
  if (!files.length) {
    $("attachment-notice").textContent = "请先选择文件。";
    return;
  }
  $("chat-upload-btn").disabled = true;
  $("attachment-notice").textContent = "正在读取材料…";
  try {
    const form = new FormData();
    for (const f of files) form.append("files", f);
    const r = await fetch("/api/sources/upload", {
      method: "POST",
      body: form,
    });
    const d = await r.json();
    if (!r.ok)
      throw new Error(typeof d.detail === "string" ? d.detail : "上传未完成");
    for (const result of d.results || [])
      if (result.status === "ready" && result.source_id)
        state.selected.add(result.source_id);
    state.attachmentDirty = true;
    $("attachment-notice").textContent = (d.results || [])
      .map(
        (result) =>
          `${result.filename}：${result.status === "ready" ? "已添加" : result.message || "未能读取"}`,
      )
      .join("；");
    $("chat-file-input").value = "";
    await loadSources();
  } catch (e) {
    $("attachment-notice").textContent = "上传未完成：" + e.message;
  } finally {
    $("chat-upload-btn").disabled = false;
    updateControls();
  }
}
async function importMaterial() {
  const url = $("chat-url-input").value.trim();
  if (!url) return;
  $("chat-url-btn").disabled = true;
  $("attachment-notice").textContent = "正在读取链接…";
  try {
    const d = await api("/api/sources/import_url", {
      method: "POST",
      body: JSON.stringify({ url }),
    });
    if (d.source_id) state.selected.add(d.source_id);
    state.attachmentDirty = true;
    $("chat-url-input").value = "";
    $("attachment-notice").textContent = "链接内容已添加，可以开始提问。";
    await loadSources();
  } catch (e) {
    $("attachment-notice").textContent = "链接未能读取：" + e.message;
  } finally {
    $("chat-url-btn").disabled = false;
    updateControls();
  }
}
async function loadConfig() {
  const c = await api("/api/config");
  $("connection-status").textContent =
    c.market_provider?.available === false
      ? "服务已连接 · 公开行情暂不可用"
      : "服务已连接 · 数据时间见行情卡片";
}
$("composer-form").addEventListener("submit", (e) => {
  e.preventDefault();
  sendMessage();
});
$("chat-input").addEventListener("input", () => {
  updateControls();
  $("chat-input").style.height = "auto";
  $("chat-input").style.height =
    Math.min($("chat-input").scrollHeight, 170) + "px";
});
$("chat-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    sendMessage();
  }
});
$("main-workspace-btn").addEventListener("click", () => {closeHistory(); bootstrapWorkspace();});
$('history-btn').addEventListener('click', () => {closeSidebar(); openHistory();});
$('history-close').addEventListener('click', closeHistory);
$('history-modal').addEventListener('click', (event) => {if (event.target === $('history-modal')) closeHistory();});
$("chat-upload-btn").addEventListener("click", uploadMaterials);
$("chat-url-btn").addEventListener("click", importMaterial);
$("menu-btn").addEventListener("click", () => {
  $("sidebar").classList.add("open");
  $("sidebar-shade").hidden = false;
});
$("sidebar-shade").addEventListener("click", closeSidebar);
document.querySelectorAll("[data-example]").forEach((b) =>
  b.addEventListener("click", () => {
    $("chat-input").value = b.dataset.example;
    updateControls();
    $("chat-input").focus();
  }),
);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {closeSidebar(); closeHistory();}
});
function draftPortfolioQuestion() {
  const input = $("chat-input");
  if (input.disabled || state.failedDraft || input.value.trim()) {
    input.focus();
    return false;
  }
  input.value = "请读取我的账户和最近保存的投资建议，解释主要依据，以及什么情况下需要调整。";
  updateControls();
  input.focus();
  return true;
}
(async function init() {
  const params = new URLSearchParams(location.search);
  state.workspaceMode = true;
  updateControls();
  try {
    const outbox = storageGet("financial-assistant-outbox");
    if (outbox) state.failedDraft = JSON.parse(outbox);
  } catch (_) {}
  const results = await Promise.allSettled([
    loadSources(),
    loadConfig(),
  ]);
  const failed = results.filter((r) => r.status === "rejected");
  if (failed.length)
    pageError("部分内容暂未加载，可以继续尝试。" + failed[0].reason.message);
  const requestedUrl = params.get('conversation');
  const requested = requestedUrl ||
    storageGet("financial-assistant-conversation");
  const loaded = await bootstrapWorkspace(requested || state.failedDraft?.conversation_id);
  if (loaded && requestedUrl && requestedUrl !== state.primaryId) await openHistory(requestedUrl);
  if (loaded && params.get('portfolio') === 'review') draftPortfolioQuestion();
  updateControls();
})();
