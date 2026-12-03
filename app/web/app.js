/* 多源研究分析 Agent 前端：问题入口、证据与执行底座分别呈现。 */
const $ = (id) => document.getElementById(id);
const state = { sources: [], selected: new Set(), jobId: null, pollTimer: null, lastEventId: 0, refreshing: false };
const STATUS_LABEL = { waiting: "等待", running: "运行中", succeeded: "成功", failed: "失败", cancelled: "取消", timed_out: "超时", interrupted: "中断", cancelling: "取消中", ready: "就绪", processing: "处理中", unavailable: "不可用", available: "可用", reserved: "预留" };
const TYPE_LABEL = { fact: "事实", calculation: "计算", inference: "推断" };

function esc(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
function textValue(value) {
  return value != null && typeof value === "object" ? JSON.stringify(value) : String(value ?? "");
}
function classToken(value) { return /^[a-z_]+$/.test(value || "") ? value : "unknown"; }
function statusPill(s) { return `<span class="status-pill st-${classToken(s)}">${esc(STATUS_LABEL[s] || s)}</span>`; }
function safeUrl(value) {
  try { const url = new URL(value); return ["http:", "https:"].includes(url.protocol) ? url.href : null; }
  catch (_) { return null; }
}
function sourceLink(value, label) {
  const url = safeUrl(value);
  return url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(label || value)}</a>` : esc(label || value || "未知");
}
async function api(path, opts = {}) {
  const response = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(textValue(data.detail || `HTTP ${response.status}`));
  return data;
}
function collection(value) {
  if (Array.isArray(value)) return value.map(v => typeof v === "string" ? { id: v, name: v } : v);
  if (value && typeof value === "object") return Object.entries(value).map(([id, v]) => v && typeof v === "object" ? { id, ...v } : { id, name: id, enabled: v });
  return [];
}

async function loadConfig() {
  const cfg = await api("/api/config");
  $("model-badge").className = `badge ${cfg.model_configured ? "ok" : "bad"}`;
  $("model-badge").textContent = cfg.model_configured ? `模型已配置：${cfg.model_name}` : "模型未配置";
  const providers = collection(cfg.providers || cfg.data_providers);
  $("providers").innerHTML = providers.map(p => {
    const status = p.status || ((p.available ?? p.enabled ?? p.configured) === true ? "available" : "unavailable");
    const name = {sec_edgar: "SEC EDGAR", tavily: "Tavily 搜索", wind: "Wind", domestic_data: "AKShare / BaoStock 国内数据"}[p.provider || p.id] || p.name || p.id || p.provider;
    const description = p.provider === "sec_edgar" && status === "available" ? "美国公司年度财务指标和官方申报；已配置请求身份。" : p.description || p.reason || p.message || "";
    return `<div class="provider"><strong>${esc(name)}</strong>${statusPill(status)}<p class="hint">${esc(description)}</p>${p.markets ? `<div class="hint">市场：${esc(Array.isArray(p.markets) ? p.markets.join("、") : textValue(p.markets))}</div>` : ""}${p.tools?.length ? `<div class="hint">工具：${esc(p.tools.join("、"))}</div>` : ""}</div>`;
  }).join("");
  const capabilities = collection(cfg.capabilities);
  $("capabilities").innerHTML = capabilities.map(c => {
    const enabled = c.available ?? c.enabled;
    const label = { research_scope: "研究范围", research_available: "主动研究", web_search: "网页搜索", requires_sources: "材料必选", citation_verification: "证据程序核验", cost_estimation_configured: "费用估算", public_research: "公开数据研究", pdf_acquisition: "公开 PDF 获取", financial_metrics: "金融指标", dynamic_sources: "动态来源" }[c.id] || c.name || c.id;
    const valueLabel = {public_sources_and_materials: "公开来源与补充材料", location_excerpt_structured_data_and_calculations: "原文、数据和计算"}[enabled] || enabled;
    const detail = typeof enabled === "string" ? `：${valueLabel}` : enabled === false ? "（未启用）" : enabled === true ? "（已启用）" : "";
    return `<span class="capability${enabled === false ? " disabled" : ""}" title="${esc(c.description || c.reason || "")}">${esc(label + detail)}</span>`;
  }).join("");
  $("capability-note").textContent = cfg.research_note || cfg.capability_note || (providers.length ? "以下信息来自当前服务配置；实际来源以任务获取记录为准。" : "服务端尚未提供数据源能力清单，请检查后端版本。");
}

async function loadSources() {
  const data = await api("/api/sources");
  state.sources = data.sources || [];
  const readyIds = new Set(state.sources.filter(s => s.status === "ready").map(s => s.id));
  state.selected.forEach(id => { if (!readyIds.has(id)) state.selected.delete(id); });
  const tb = document.querySelector("#sources-table tbody");
  tb.innerHTML = state.sources.map(s => `<tr>
    <td><input type="checkbox" aria-label="选择 ${esc(s.name)}" data-sid="${esc(s.id)}" ${state.selected.has(s.id) ? "checked" : ""} ${s.status !== "ready" ? "disabled" : ""}></td>
    <td>${esc(s.id)}</td><td title="${esc(s.url || s.name)}">${esc(String(s.name || "").slice(0, 60))}</td>
    <td>${s.kind === "url" ? "URL" : "上传"}</td><td>${esc(s.publish_date || "未知")}</td><td>${esc(s.chunk_count)}</td>
    <td>${statusPill(s.status)}${s.error ? `<div class="hint">${esc(s.error)}</div>` : ""}</td>
    <td><button class="danger" data-del="${esc(s.id)}">删除</button></td></tr>`).join("");
  tb.querySelectorAll("input[type=checkbox]").forEach(cb => cb.addEventListener("change", () => {
    cb.checked ? state.selected.add(cb.dataset.sid) : state.selected.delete(cb.dataset.sid);
    $("selected-count").textContent = state.selected.size;
  }));
  tb.querySelectorAll("button[data-del]").forEach(btn => btn.addEventListener("click", async () => {
    if (!confirm("删除这份材料及其索引？")) return;
    try {
      await api(`/api/sources/${encodeURIComponent(btn.dataset.del)}`, { method: "DELETE" });
      state.selected.delete(btn.dataset.del);
      await loadSources();
    } catch (error) { alert("删除失败：" + error.message); }
  }));
  $("selected-count").textContent = state.selected.size;
}
async function uploadFiles() {
  const files = $("file-input").files;
  if (!files.length) return alert("请先选择文件");
  try {
    const form = new FormData();
    for (const file of files) form.append("files", file);
    const response = await fetch("/api/sources/upload", { method: "POST", body: form });
    const data = await response.json();
    if (!response.ok) throw new Error(textValue(data.detail || `HTTP ${response.status}`));
    alert((data.results || []).map(r => `${r.filename}: ${r.status === "ready" ? "✓ " + (r.message || "已就绪") : "✗ " + (r.message || "失败")}`).join("\n"));
    $("file-input").value = "";
    await loadSources();
  } catch (error) { alert("上传失败：" + error.message); }
}
async function importUrl() {
  const url = $("url-input").value.trim();
  if (!url) return;
  try {
    const result = await api("/api/sources/import_url", { method: "POST", body: JSON.stringify({ url }) });
    alert(`导入成功：${result.source_id}${result.deduplicated ? "（内容重复，复用已有来源）" : ""}`);
    $("url-input").value = "";
    await loadSources();
  } catch (error) { alert("导入失败：" + error.message); }
}

async function createJob() {
  const question = $("question").value.trim();
  if (question.length < 4) return alert("请输入研究问题");
  const mode = $("mode").value;
  if (mode === "materials" && !state.selected.size) return alert("材料分析模式需要至少一份所选材料");
  const periodStart = $("period-start").value || null;
  const periodEnd = $("period-end").value || null;
  if (periodStart && periodEnd && periodStart > periodEnd) return alert("研究期间起始日期不能晚于结束日期");
  const button = $("create-job-btn");
  button.disabled = true;
  try {
    const result = await api("/api/jobs", { method: "POST", body: JSON.stringify({
      question, mode,
      subjects: $("subjects").value.split(/[,，\n]+/).map(s => s.trim()).filter(Boolean),
      period_start: periodStart, period_end: periodEnd,
      dimensions: $("dimensions").value.trim() || null,
      cutoff_date: $("cutoff").value || null,
      source_ids: [...state.selected], autostart: true,
    }) });
    openJob(result.job_id);
    await loadJobs();
  } catch (error) { alert("创建失败：" + error.message); }
  finally { button.disabled = false; }
}
async function loadJobs() {
  const data = await api("/api/jobs");
  const box = $("job-list");
  box.innerHTML = "";
  for (const job of (data.jobs || []).filter(job => job.mode !== 'chat').slice(0, 30)) {
    const div = document.createElement("div");
    div.className = "job-item";
    div.innerHTML = `<div>${esc(String(job.question || "").slice(0, 90))}<div class="hint">${esc(job.id)} · ${esc(String(job.created_at || "").replace("T", " ").slice(0, 16))} · 工具步数 ${esc(job.tool_steps ?? 0)}</div></div><div>${statusPill(job.status)}</div>`;
    div.addEventListener("click", () => openJob(job.id));
    box.appendChild(div);
  }
  if (!box.children.length) box.innerHTML = '<p class="hint">还没有研究任务。</p>';
}
function openJob(jobId) {
  state.jobId = jobId;
  state.lastEventId = 0;
  $("job-detail").hidden = false;
  $("events").innerHTML = "";
  $("report-area").innerHTML = '<p class="hint">报告生成后会显示在这里。</p>';
  $("job-sources").innerHTML = "";
  $("job-financial-records").innerHTML = "";
  stopPolling();
  refreshJob();
  state.pollTimer = setInterval(refreshJob, 2000);
  $("job-detail").scrollIntoView({ behavior: "smooth" });
}
function stopPolling() { if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; } }
async function refreshJob() {
  const jobId = state.jobId;
  if (!jobId || state.refreshing) return;
  state.refreshing = true;
  try {
    const data = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
    if (jobId !== state.jobId) return;
    const job = data.job;
    $("job-question").textContent = job.question;
    $("job-meta").textContent = `${job.id} · ${STATUS_LABEL[job.status] || job.status} · 创建 ${String(job.created_at || "").replace("T", " ")}${job.mode ? ` · ${job.mode === "research" ? "公开来源研究" : "材料分析"}` : ""}`;
    const cost = job.estimated_cost != null ? `费用估算 ${Number(job.estimated_cost).toFixed(6)} ${job.cost_currency || ""}（配置价目）` : job.cost_note || "费用未估算：未配置价目";
    $("execution-meta").textContent = `工具步数 ${job.tool_steps || 0} · 数据请求 ${job.provider_requests || 0} 次 · 搜索 credits ${job.search_credits || 0}（费用未估算） · 模型 ${job.model_name || "未记录"} · 模型调用 ${job.model_calls || 0} 次 · tokens: ${job.prompt_tokens || 0}+${job.completion_tokens || 0}（API 实报值） · ${cost}`;
    $("job-error").hidden = !job.error;
    $("job-error").textContent = job.error || "";
    $("cancel-btn").disabled = !["waiting", "running"].includes(job.status);
    renderEvidence(data.sources || [], data.financial_records || [], data.source_acquisitions || []);
    await loadEvents(jobId);
    if (jobId !== state.jobId) return;
    if (data.report) renderReport(data.report, data.verification);
    if (["succeeded", "failed", "cancelled", "timed_out", "interrupted"].includes(job.status)) {
      stopPolling();
      await loadJobs();
    }
  } catch (error) {
    if (jobId === state.jobId) {
      $("job-error").hidden = false;
      $("job-error").textContent = "刷新失败：" + error.message;
    }
  } finally { state.refreshing = false; }
}
async function loadEvents(jobId) {
  const data = await api(`/api/jobs/${encodeURIComponent(jobId)}/events?after_id=${encodeURIComponent(state.lastEventId)}`);
  if (jobId !== state.jobId) return;
  const box = $("events");
  for (const event of data.events || []) {
    state.lastEventId = event.id;
    const div = document.createElement("div");
    div.className = `event lv-${classToken(event.level)}`;
    const phase = { job: "任务", model: "模型", tool: "工具", report: "报告", acquisition: "获取", research: "研究", provider: "数据请求", source: "来源" }[event.phase] || event.phase;
    div.innerHTML = `<span class="t">${esc(String(event.ts || "").slice(11, 19))}</span><span class="p">${esc(phase)}</span><span class="n">${esc(event.name || "")}</span><span class="m">${esc(event.message)}${event.duration_ms != null ? ` <span class="hint">(${esc(event.duration_ms)}ms)</span>` : ""}</span>`;
    box.appendChild(div);
  }
  if (data.events?.length) box.scrollTop = box.scrollHeight;
}
async function cancelJob() {
  if (!state.jobId || !confirm("取消该任务？当前调用结束后停止。")) return;
  try { await api(`/api/jobs/${encodeURIComponent(state.jobId)}/cancel`, { method: "POST" }); await refreshJob(); }
  catch (error) { alert("取消失败：" + error.message); }
}

function dataId(citation) { return typeof citation === "string" ? citation : citation?.data_id; }
function dataChip(citation, verificationStatus) {
  const id = dataId(citation);
  const cls = verificationStatus ? ` v-${classToken(verificationStatus)}` : "";
  return id ? `<button class="cite data-cite${cls}" data-data-id="${esc(id)}" title="回查金融数据">[数据 ${esc(id)}]</button>` : "";
}
function calculationChip(calcId) {
  return calcId ? `<button class="cite calculation-cite" data-calc-id="${esc(calcId)}" title="查看公式、计算输入与输入证据">[计算 ${esc(calcId)}]</button>` : "";
}
function factChip(id) {
  return typeof id === "string" && id ? `<button class="cite" data-fact-id="${esc(id)}" title="回查文档数字、期间和原文位置">[文档事实 ${esc(id)}]</button>` : "";
}
function claimChip(id) {
  return typeof id === "string" && id ? `<button class="cite" data-claim-id="${esc(id)}" title="查看主张与事实、数据和计算的关联">[主张 ${esc(id)}]</button>` : "";
}
function renderEvidence(sources, records, acquisitions = []) {
  const sourceMap = new Map(sources.map(source => [source.source_id || source.id, source]));
  const acquiredIds = new Set(acquisitions.map(acquisition => acquisition.source_id));
  const evidenceSources = [
    ...sources.filter(source => !acquiredIds.has(source.source_id || source.id)),
    ...acquisitions.map(acquisition => ({
      ...(sourceMap.get(acquisition.source_id) || {}), ...acquisition,
      name: (sourceMap.get(acquisition.source_id) || {}).name || acquisition.final_url || acquisition.requested_url,
    })),
  ];
  $("job-source-count").textContent = evidenceSources.length;
  $("job-data-count").textContent = records.length;
  $("job-sources").innerHTML = evidenceSources.length ? `<table><thead><tr><th>来源</th><th>名称／获取 URL</th><th>发布／获取时间</th><th>供应商</th></tr></thead><tbody>${evidenceSources.map(source => `<tr><td>${esc(source.source_id || source.id)}${source.requested_url ? `<div class="hint">获取 ${esc(source.id)}</div>` : ""}</td><td>${sourceLink(source.fetched_url || source.final_url || source.url, source.name || source.title || source.source_id || source.id)}<div class="hint">${esc(source.fetched_url || source.final_url || source.url || "")}</div>${source.eligibility === "excluded" ? '<div class="error-text">晚于信息截止日期，已排除</div>' : ""}${source.error ? `<div class="error-text">${esc(source.error)}</div>` : ""}</td><td>${esc(source.publish_date || "发布日期未知")}<div class="hint">获取 ${esc(source.fetched_at || source.acquired_at || "未记录")}</div></td><td>${esc(source.provider || source.origin_provider || source.publisher || source.kind || "补充材料")}</td></tr>`).join("")}</tbody></table>` : '<p class="hint">来源获取记录会显示在这里。</p>';
  $("job-financial-records").innerHTML = records.length ? `<table><thead><tr><th>公司</th><th>指标</th><th>期间</th><th>值／单位</th><th>证据</th></tr></thead><tbody>${records.map(record => `<tr><td>${esc(record.company_name || record.name || record.company || record.subject || record.symbol || record.entity || record.entity_id)}</td><td>${esc(record.metric_label || record.metric || record.concept || record.metric_name)}</td><td>${esc(record.period_end || record.period || record.end || "")}<div class="hint">${esc(record.period_start || record.start || "")}</div></td><td>${esc(textValue(record.value))} ${esc(record.unit || record.currency || "")}</td><td>${dataChip(record.data_id || record.id)}<div class="hint">${esc(record.provider || "")} · ${esc(record.publish_date || record.filed || "发布日期未知")}</div></td></tr>`).join("")}</tbody></table>` : '<p class="hint">尚未获取结构化金融数据。</p>';
  bindDataCitations($("job-financial-records"));
}
function citeChip(citation, verificationStatus) {
  const page = citation.page != null ? `第${citation.page}页·` : "";
  const cls = verificationStatus ? ` v-${classToken(verificationStatus)}` : "";
  return `<button class="cite${cls}" data-source-id="${esc(citation.source_id)}" data-chunk-id="${esc(citation.chunk_id)}" title="${esc(citation.excerpt)}">[${esc(citation.source_id)}·${esc(page)}块${esc(citation.chunk_id)}]</button>`;
}
function citationStatus(verification) {
  const map = Object.create(null);
  for (const problem of verification?.problems || []) {
    const key = problem.data_id ? `data:${problem.data_id}` : `${problem.source_id}|${problem.chunk_id}`;
    map[key] = problem.status;
  }
  return map;
}
function renderCitations(item, vmap) {
  const ids = [...new Set([...(Array.isArray(item.claim_ids) ? item.claim_ids : []), ...(item.claim_id ? [item.claim_id] : [])])];
  const definitions = ids.slice(0, 20).map(id => vmap.claims?.get(id)).filter(Boolean);
  const evidence = [item, ...definitions];
  return [...new Set(evidence.flatMap(value => [
    ...(value.citations || []).map(c => citeChip(c, vmap[`${c.source_id}|${c.chunk_id}`])),
    ...(value.data_citations || []).map(c => dataChip(c, vmap[`data:${dataId(c)}`])),
    ...(value.data_id ? [dataChip(value.data_id)] : []),
    factChip(value.fact_id), ...(value !== item && value.calc_id ? [calculationChip(value.calc_id)] : []),
  ]).filter(Boolean))].join("") + ids.map(claimChip).join("");
}
function comparisonCell(cell, vmap) {
  if (cell && typeof cell === "object" && !Array.isArray(cell)) return `<td>${esc(textValue(cell.value))} ${esc(cell.unit || "")}<div>${renderCitations(cell, vmap)}${calculationChip(cell.calc_id)}</div></td>`;
  return `<td>${esc(textValue(cell))}</td>`;
}
function semanticReviewHtml(review) {
  if (!review || typeof review !== "object") return "";
  const statuses = { completed: "已完成", partial: "部分完成", failed: "失败", skipped: "未执行", unavailable: "不可用" };
  const labels = { supports: "支持", contradicts: "矛盾", insufficient: "证据不足" };
  const checks = Array.isArray(review.checks) ? review.checks : [];
  return `<details class="semantic-review evidence-section" open><summary>模型证据复核：${esc(statuses[review.status] || review.status || "未记录")}</summary>${review.review_scope === "all_visible_claims" ? '<p class="hint">覆盖摘要、发现、表格与说明中的可见主张；未覆盖项单独列示。</p>' : ""}${review.note ? `<p class="hint">${esc(review.note)}</p>` : ""}${review.error ? `<p class="error-text">${esc(review.error)}</p>` : ""}${checks.length ? `<ul>${checks.map(check => `<li><span class="review-state review-${classToken(check.status)}">${esc(labels[check.status] || check.status)}</span> ${esc(check.where || `发现 ${check.finding_index}`)}：${esc(check.reason)}</li>`).join("")}</ul>` : '<p class="hint">暂无逐条复核结果。</p>'}${review.missing_indices?.length ? `<p class="hint">尚未复核的项目：${esc(review.missing_indices.join("、"))}</p>` : ""}</details>`;
}
function renderReport(report, verification) {
  const area = $("report-area");
  const vmap = citationStatus(verification);
  state.report = report;
  vmap.claims = new Map((report.claims || []).filter(item => item && typeof item.claim_id === "string").map(item => [item.claim_id, item]));
  let html = '<div class="report-section"><h3>研究报告</h3>';
  if (verification) {
    const citations = verification.citations || {};
    const calculations = verification.calculations || {};
    const financial = verification.data_citations || verification.financial_data;
    const noCite = verification.findings_without_citations || 0;
    const good = verification.all_checks_passed ?? false;
    if (verification.legacy_note) html += `<p class="hint">${esc(verification.legacy_note)}</p>`;
    if (verification.financial_facts) html += `<p class="hint">文档财务事实：${esc(verification.financial_facts.verified || 0)} 项通过；核验版本：${esc(verification.verification_version || "历史版本")}</p>`;
    html += `<div class="verify-summary ${good ? "good" : "warn"}">引用定位：${esc(citations.verified || 0)}/${esc(citations.total || 0)} 通过${citations.partial ? `，${esc(citations.partial)} 近似` : ""}${citations.failed ? `，${esc(citations.failed)} 未通过` : ""}${noCite ? `；${esc(noCite)} 条发现缺少证据引用` : ""}；计算记录：${esc(calculations.ok || 0)}/${esc(calculations.total || 0)}${financial ? `；数据引用：${esc(financial.verified ?? financial.ok ?? 0)}/${esc(financial.total || 0)}` : ""}。<div>核验确认引用与记录可回查，分析结论仍需结合证据判断。</div></div>`;
    if (verification.problems?.length) html += `<details class="verification-problems"><summary>查看核验未通过项（${esc(verification.problems.length)}）</summary><ul>${verification.problems.map(problem => `<li>${esc(problem.where)}：${esc(problem.reason)}</li>`).join("")}</ul></details>`;
  }
  html += semanticReviewHtml(verification?.semantic_review || report.semantic_review);
  const comparisonWarnings = verification?.comparison_warnings || report.comparison_warnings;
  if (comparisonWarnings?.length) html += `<details class="comparison-warnings evidence-section" open><summary>比较口径提示（${esc(comparisonWarnings.length)}）</summary><ul>${comparisonWarnings.map(warning => `<li>${esc(typeof warning === "string" ? warning : warning.message || warning.reason || textValue(warning))}</li>`).join("")}</ul></details>`;
  const summaryRefs = renderCitations({claim_ids: report.summary_claim_ids || []}, vmap);
  html += `<h4>问题与范围</h4><ul><li>${esc(report.question_scope?.question || "")}</li>${(report.question_scope?.scope_notes || []).map(n => `<li class="hint">${esc(n)}</li>`).join("")}</ul><h4>摘要</h4><p>${esc(report.summary)}</p>${summaryRefs ? `<div class="hint">摘要主张与证据：${summaryRefs}</div>` : ""}<h4>关键发现</h4>`;
  for (const [index, finding] of (report.key_findings || []).entries()) {
    html += `<div class="finding"><div class="hint">发现 ${index + 1}</div><span class="tag tag-${classToken(finding.type)}">${esc(TYPE_LABEL[finding.type] || finding.type)}</span>${esc(finding.text)}<div>${renderCitations(finding, vmap)}</div>`;
    if (finding.type === "calculation") html += finding.calc_id ? `<div>${calculationChip(finding.calc_id)}</div>` : '<div class="hint">计算 ID 缺失，结果未获工具支持</div>';
    if (finding.type === "inference") html += `<div class="hint">依据：${esc(finding.basis || "未说明")}</div>${finding.assumptions?.length ? `<div class="hint">假设：${finding.assumptions.map(esc).join("；")}</div>` : ""}`;
    html += "</div>";
  }
  if (report.comparison?.headers?.length) {
    html += `<h4>比较结果：${esc(report.comparison.title)}</h4><div class="table-scroll"><table class="cmp"><thead><tr>${report.comparison.headers.map(h => `<th>${esc(h)}</th>`).join("")}</tr></thead><tbody>${(report.comparison.rows || []).map(row => `<tr>${row.map(cell => comparisonCell(cell, vmap)).join("")}</tr>`).join("")}</tbody></table></div>`;
    for (const note of report.comparison.notes || []) html += `<div class="hint">注：${esc(note)}</div>`;
  }
  if (report.conflicts?.length) html += `<h4>信息冲突</h4><ul>${report.conflicts.map(conflict => `<li><b>${esc(conflict.topic)}</b>：${esc(conflict.description)}${renderCitations(conflict, vmap)}</li>`).join("")}</ul>`;
  for (const [title, items] of [["缺失材料", report.missing], ["限制", report.limitations]]) {
    if (items?.length) html += `<h4>${title}</h4><ul>${items.map(item => `<li>${esc(item)}</li>`).join("")}</ul>`;
  }
  const jobPath = encodeURIComponent(state.jobId);
  html += `<div class="export-row"><a href="/api/jobs/${jobPath}/report.md">导出 Markdown</a><a href="/api/jobs/${jobPath}/report.json">导出 JSON</a></div></div>`;
  area.innerHTML = html;
  area.querySelectorAll("[data-chunk-id]").forEach(chip => chip.addEventListener("click", () => showChunk(chip.dataset.sourceId, chip.dataset.chunkId)));
  bindDataCitations(area);
  area.querySelectorAll("[data-calc-id]").forEach(chip => chip.addEventListener("click", () => showCalculation(chip.dataset.calcId)));
  bindFactAndClaimCitations(area);
}
function bindFactAndClaimCitations(element) {
  element.querySelectorAll("[data-fact-id]").forEach(chip => chip.addEventListener("click", () => showFact(chip.dataset.factId)));
  element.querySelectorAll("[data-claim-id]").forEach(chip => chip.addEventListener("click", () => showClaim(chip.dataset.claimId)));
}
async function showFact(factId) {
  const jobId = state.jobId;
  if (!jobId) return;
  try {
    const data = await api(`/api/jobs/${encodeURIComponent(jobId)}/facts/${encodeURIComponent(factId)}`);
    if (jobId !== state.jobId) return;
    const fact = data.fact;
    $("modal-title").textContent = `文档财务事实｜${factId}`;
    $("modal-content").textContent = JSON.stringify({
      entity: fact.entity, metric: fact.metric, period_start: fact.period_start, period_end: fact.period_end,
      raw_number: fact.raw_number, value: fact.value_text, unit: fact.unit, currency: fact.currency,
      source_id: fact.source_id, chunk_id: fact.chunk_id, page: fact.page, excerpt: fact.excerpt,
      registered_status: fact.status, current_check: data.current_check,
    }, null, 2);
    modalDataLinks([], [], [], [{source_id: fact.source_id, chunk_id: fact.chunk_id, page: fact.page, excerpt: fact.excerpt}]);
    $("modal").hidden = false;
  } catch (error) { alert("读取文档事实失败：" + error.message); }
}
function showClaim(claimId) {
  const claim = (state.report?.claims || []).find(item => item.claim_id === claimId);
  if (!claim) return;
  $("modal-title").textContent = `报告主张｜${claimId}`;
  $("modal-content").textContent = JSON.stringify(claim, null, 2);
  modalDataLinks([...(claim.data_citations || []), ...(claim.data_id ? [{data_id: claim.data_id}] : [])],
    claim.fact_id ? [{fact_id: claim.fact_id}] : [], claim.calc_id ? [claim.calc_id] : [], claim.citations || []);
  $("modal").hidden = false;
}
function bindDataCitations(element) {
  element.querySelectorAll("[data-data-id]").forEach(chip => chip.addEventListener("click", () => showData(chip.dataset.dataId)));
}
async function showChunk(sourceId, chunkId) {
  try {
    const jobId = state.jobId;
    const data = await api(`/api/jobs/${encodeURIComponent(jobId)}/chunks/${encodeURIComponent(chunkId)}`);
    if (state.jobId !== jobId) return;
    const chunk = data.chunk;
    $("modal-title").textContent = `${chunk.source_name}｜${sourceId}·块${chunkId}${chunk.page ? `·第${chunk.page}页` : ""}·第${chunk.para_start}-${chunk.para_end}段·${chunk.publish_date ? `发布 ${chunk.publish_date}` : "发布日期未知"}`;
    $("modal-content").textContent = chunkEvidenceText(chunk);
    modalDataLinks([]);
    $("modal").hidden = false;
  } catch (error) { alert("读取原文失败：" + error.message); }
}
function chunkEvidenceText(chunk) {
  const metadata = chunk.metadata || {};
  const notes = [];
  if (chunk.url) notes.push(`本任务来源 URL：${chunk.url}`);
  if (metadata.format === "pdf") {
    notes.push(`PDF 物理第 ${chunk.page} 页（可能与报告印刷页码不同）`);
    if ((metadata.tables || []).some(table => table.structure_status !== "parsed")) {
      notes.push("此表的行列关系存在歧义，数字需要进一步核查。");
    }
    if ((metadata.warnings || []).some(warning => /ocr|unreadable|unconfirmed|rotated|multiple_column|geometry_budget/.test(warning))) {
      notes.push("此页存在未完整识别的内容，请结合原始 PDF 核查。");
    }
    if ((metadata.document_warnings || []).some(warning => /image_without_text|empty_or_unreadable/.test(warning))) {
      notes.push("文档另有空白或未识别出文本的页面；扫描内容尚未识别。");
    }
  }
  return [...notes, chunk.text].join("\n\n");
}
async function showData(dataIdValue) {
  if (!state.jobId) return;
  try {
    const data = await api(`/api/jobs/${encodeURIComponent(state.jobId)}/data/${encodeURIComponent(dataIdValue)}`);
    const record = data.record || data.financial_record || data.data || data;
    $("modal-title").textContent = `金融数据证据｜${dataIdValue}`;
    $("modal-content").textContent = JSON.stringify(record, null, 2);
    modalDataLinks([]);
    $("modal").hidden = false;
  } catch (error) { alert("读取数据证据失败：" + error.message); }
}
function modalDataLinks(records, facts = [], calculations = [], citations = []) {
  let links = $("modal-evidence-links");
  const chips = [...records.map(record => dataChip(record.data_id)), ...facts.map(record => factChip(record.fact_id)),
    ...calculations.map(calculationChip), ...citations.map(citation => citeChip(citation))].join("");
  if (!links && !chips) return;
  if (!links) {
    links = document.createElement("div");
    links.id = "modal-evidence-links";
    links.className = "modal-evidence-links";
    $("modal-content").parentNode.insertBefore(links, $("modal-content"));
  }
  links.hidden = !chips;
  links.innerHTML = chips ? `<span class="hint">回查关联证据：</span>${chips}` : "";
  bindDataCitations(links);
  bindFactAndClaimCitations(links);
  links.querySelectorAll("[data-calc-id]").forEach(chip => chip.addEventListener("click", () => showCalculation(chip.dataset.calcId)));
  links.querySelectorAll("[data-chunk-id]").forEach(chip => chip.addEventListener("click", () => showChunk(chip.dataset.sourceId, chip.dataset.chunkId)));
}
async function showCalculation(calcId) {
  const jobId = state.jobId;
  if (!jobId) return;
  try {
    const data = await api(`/api/jobs/${encodeURIComponent(jobId)}/calculations/${encodeURIComponent(calcId)}`);
    if (jobId !== state.jobId) return;
    const calculation = data.calculation;
    if (!calculation || typeof calculation !== "object") throw new Error("没有可回查的计算记录");
    $("modal-title").textContent = `计算证据｜${calculation.id || calcId}`;
    $("modal-content").textContent = JSON.stringify({
      id: calculation.id, expression: calculation.expression,
      result: calculation.result, unit: calculation.unit,
      inputs: calculation.inputs, input_evidence: calculation.input_evidence,
    }, null, 2);
    modalDataLinks(Array.isArray(data.input_records) ? data.input_records : [], Array.isArray(data.input_facts) ? data.input_facts : []);
    $("modal").hidden = false;
  } catch (error) { alert("读取计算证据失败：" + error.message); }
}

$("upload-btn").addEventListener("click", uploadFiles);
$("url-btn").addEventListener("click", importUrl);
$("create-job-btn").addEventListener("click", createJob);
$("cancel-btn").addEventListener("click", cancelJob);
$("refresh-btn").addEventListener("click", refreshJob);
$("modal-close").addEventListener("click", () => { $("modal").hidden = true; });
$("modal-backdrop").addEventListener("click", () => { $("modal").hidden = true; });
document.addEventListener("keydown", event => { if (event.key === "Escape") $("modal").hidden = true; });
(async function init() {
  const results = await Promise.allSettled([loadConfig(), loadSources(), loadJobs()]);
  results.forEach(result => { if (result.status === "rejected") console.error("加载失败：", result.reason.message); });
  const requestedJob = new URLSearchParams(window.location.search).get("job");
  if (requestedJob) openJob(requestedJob);
})();
