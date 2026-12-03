/* 用户确认的投资条件；独立于模型对话窗口，不把模型推测标为用户确认。 */
(() => {
  const byId = (id) => document.getElementById(id);
  const panel = byId("investor-profile");
  if (!panel) return;
  let conversationId = null, version = 0, dirty = false, saving = false, disabled = false;
  const ids = {funding_purpose: "profile-purpose", horizon_months: "profile-horizon",
    liquidity_need: "profile-liquidity", max_loss_percent: "profile-loss",
    concentration_percent: "profile-concentration"};
  const esc = (text) => String(text ?? "").replace(/[&<>"']/g,
    (char) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[char]));
  function controls() {
    byId("profile-form").querySelectorAll("input, select, textarea, button")
      .forEach((element) => {element.disabled = disabled || saving;});
  }
  function holdingRow(holding = {}) {
    const row = document.createElement("div");
    row.className = "profile-holding-row";
    row.innerHTML = `<label>持仓名称<input class="holding-name" maxlength="100" value="${esc(holding.instrument)}" /></label><label>占比（%）<input class="holding-weight" type="number" min="0" max="100" step="0.1" value="${esc(holding.weight_percent)}" /></label><button type="button" class="small-button">移除持仓</button>`;
    row.querySelector("button").addEventListener("click", () => {row.remove(); dirty = true;});
    byId("profile-holding-rows").append(row);
  }
  function holdingsVisibility() {
    byId("profile-holdings").hidden = byId("profile-holdings-state").value !== "specified";
  }
  function render(profile) {
    const fields = profile?.fields || {};
    byId("profile-summary").textContent = profile?.constraints?.short_term_essential_cash
      ? "已记录：短期刚需资金" : profile?.constraints?.no_loss
        ? "已记录：不能承受本金亏损" : profile?.can_personalize
      ? "已确认，可作有条件的类别比较" : profile?.conflicts?.length
        ? "条件有冲突，请核对" : profile?.unknowns?.length
          ? "尚有未解决的信息" : !Object.keys(fields).length ? "可直接查询和讨论"
            : "可继续讨论，资料按需补充";
    const confirmed = Object.values(fields).filter((field) => field.status === "confirmed")
      .map((field) => field.confirmed_at).filter(Boolean).sort().pop();
    byId("profile-status").textContent = confirmed
      ? `最近确认：${new Date(confirmed).toLocaleString("zh-CN", {timeZone: "Asia/Shanghai"})}（北京时间）。条件变化时请更新。`
      : "可直接讨论机制与风险；个性化类别比较会结合已确认条件。";
    if (dirty) return;
    for (const [name, id] of Object.entries(ids)) byId(id).value =
      name === "horizon_months" ? fields[name]?.effective_value ?? fields[name]?.value ?? "" : fields[name]?.value ?? "";
    const holdings = fields.holdings?.value;
    byId("profile-holdings-state").value = Array.isArray(holdings) ? (holdings.length ? "specified" : "none") : "unknown";
    byId("profile-holding-rows").replaceChildren();
    for (const holding of Array.isArray(holdings) ? holdings : []) holdingRow(holding);
    const restrictions = fields.restrictions?.value;
    byId("profile-restrictions").value = Array.isArray(restrictions) ? restrictions.join("\n") : "";
    byId("profile-no-restrictions").checked = Array.isArray(restrictions) && restrictions.length === 0;
    holdingsVisibility(); controls();
  }
  document.addEventListener("finance-profile-update", ({detail}) => {
    if (conversationId !== detail.conversationId) {
      conversationId = detail.conversationId; version++; dirty = false;
      byId("profile-notice").textContent = ""; panel.open = false;
    }
    panel.hidden = !conversationId;
    render(detail.profile);
  });
  document.addEventListener("finance-profile-controls", ({detail}) => {disabled = detail.disabled; controls();});
  byId("profile-form").addEventListener("input", () => {dirty = true;});
  byId("profile-holdings-state").addEventListener("change", () => {
    dirty = true;
    if (byId("profile-holdings-state").value === "specified" && !byId("profile-holding-rows").children.length) holdingRow();
    holdingsVisibility();
  });
  byId("profile-add-holding").addEventListener("click", () => {
    if (byId("profile-holding-rows").children.length < 20) {holdingRow(); dirty = true;}
  });
  byId("profile-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!conversationId || saving || disabled) return;
    const id = conversationId, selected = version;
    const notice = byId("profile-notice");
    try {
      const fields = {};
      for (const [name, elementId] of Object.entries(ids)) {
        const raw = byId(elementId).value.trim();
        fields[name] = !raw ? null : ["funding_purpose", "liquidity_need"].includes(name) ? raw : Number(raw);
        if (typeof fields[name] === "number" && !Number.isFinite(fields[name])) throw new Error("请填写有效数字");
      }
      const holdingState = byId("profile-holdings-state").value;
      fields.holdings = holdingState === "none" ? [] : null;
      if (holdingState === "specified") {
        fields.holdings = [...byId("profile-holding-rows").children].map((row) => {
          const instrument = row.querySelector(".holding-name").value.trim();
          const raw = row.querySelector(".holding-weight").value.trim();
          if (!instrument || !raw || !Number.isFinite(Number(raw))) throw new Error("每项持仓都需要名称和已确认占比");
          return {instrument, weight_percent: Number(raw)};
        });
        if (!fields.holdings.length) throw new Error("请填写持仓，或选择没有投资持仓");
      }
      const notes = byId("profile-restrictions").value.split("\n").map((item) => item.trim()).filter(Boolean);
      if (notes.length && byId("profile-no-restrictions").checked) throw new Error("已填写限制条件，请取消‘没有额外限制’");
      fields.restrictions = notes.length ? notes : byId("profile-no-restrictions").checked ? [] : null;
      saving = true; controls(); notice.textContent = "正在保存…";
      const response = await fetch(`/api/conversations/${encodeURIComponent(id)}/investor-profile`, {
        method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify({fields}),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "条件尚未保存，请检查填写内容");
      if (id !== conversationId || selected !== version) return;
      dirty = false; render(data.profile); notice.textContent = "已确认并保存";
      if (typeof refreshConversation === "function") await refreshConversation(true);
    } catch (error) {
      if (id === conversationId && selected === version) notice.textContent = error.message;
    } finally {saving = false; controls();}
  });
})();
