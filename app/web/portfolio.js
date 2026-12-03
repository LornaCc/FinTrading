/* Account figures remain user-entered. A refresh never silently rewrites them. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const currentReviewVersion = 'portfolio-review-v4';
  const state = {account: null, review: null, serverStale: false, refreshFailed: false, dirty: false, busy: false, editing: false};
  const accountFields = ['cash_amount', 'liquidity_reserve', 'horizon_months', 'max_loss_percent', 'purpose', 'band_percent', 'max_daily_trade_amount'];
  const holdingFields = ['code', 'name', 'amount', 'cost_amount', 'shares', 'nav_date', 'index_id', 'target_weight', 'buy_date'];
  const numericFields = new Set(['horizon_months', 'max_loss_percent', 'band_percent', 'target_weight']);
  const money = value => value === null || value === undefined || value === '' || !Number.isFinite(Number(value)) ? '—' : '¥ ' + Number(value).toLocaleString('zh-CN', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const percent = value => value === null || value === undefined || !Number.isFinite(Number(value)) ? '—' : Number(value).toLocaleString('zh-CN', {maximumFractionDigits: 2}) + '%';
  const today = () => {
    const parts = new Intl.DateTimeFormat('en', {timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit'}).formatToParts(new Date());
    const part = type => parts.find(item => item.type === type).value;
    return part('year') + '-' + part('month') + '-' + part('day');
  };
  const displayTime = value => {
    if (!value) return '时间未提供';
    const date = new Date(value);
    return Number.isNaN(date.valueOf()) ? String(value) : date.toLocaleString('zh-CN', {timeZone: 'Asia/Shanghai', hour12: false});
  };
  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }
  async function api(path, options = {}) {
    const response = await fetch(path, {headers: {'Content-Type': 'application/json'}, ...options});
    let data;
    try { data = await response.json(); } catch (_) { throw new Error('服务返回了无法读取的内容，请稍后重试。'); }
    if (!response.ok || data.ok === false) {
      const detail = data.detail || data.error?.message || data.message;
      const message = typeof detail === 'string' ? detail : Array.isArray(detail) ? detail.map(item => item.msg || '请检查填写内容').join('；') : '请求未完成，请稍后重试。';
      const error = new Error(response.status === 409 && message.includes('账户已更新') ? '账户已被其他页面更新。你的输入仍保留，请刷新页面查看最新账户后再修改。' : message);
      error.status = response.status;
      throw error;
    }
    return data;
  }
  function showError(message) {
    $('page-error').textContent = message || '';
    $('page-error').hidden = !message;
  }
  function setBusy(busy) {
    state.busy = busy;
    $('account-form').querySelectorAll('input,button,select').forEach(node => { node.disabled = busy; });
    updateButtons();
  }
  function updateButtons() {
    $('save-account').disabled = state.busy || !state.account || !state.dirty;
    ['edit-account', 'cancel-edit', 'cancel-edit-top'].forEach(id => { $(id).disabled = state.busy || !state.account; });
    $('refresh-review').disabled = state.busy || !state.account || state.dirty || !state.account.holdings.length;
    if (!state.busy) $('refresh-review').textContent = '更新估算与建议';
    $('save-state').textContent = state.dirty ? '有未保存的修改' : state.account?.updated_at ? '账户已保存' : '尚未录入账户';
    $('save-detail').textContent = state.dirty ? '先保存，再按这份持仓刷新建议。' : state.account?.updated_at ? '更新于 ' + displayTime(state.account.updated_at) : '填写后保存，之后可继续补充。';
  }
  function setEditing(editing) {
    state.editing = editing;
    $('account-form').hidden = !editing;
    $('account-dashboard').hidden = editing;
    $('edit-account').hidden = editing;
    $('edit-account').setAttribute('aria-expanded', String(editing));
    document.body.classList.toggle('is-editing', editing);
    updateButtons();
  }
  function cancelEditing() {
    if (state.busy || !state.account) return;
    renderAccount(state.account);
    setEditing(false);
    showError(''); updateStale();
    $('refresh-notice').textContent = '已取消编辑，账户仍使用上次保存的记录。';
    $('edit-account').focus();
  }
  function markDirty() {
    state.dirty = true;
    updateButtons();
    updateStale();
    $('refresh-notice').textContent = '当前有修改未保存，监测仍保留上次结果。';
  }
  function cleanValue(key, raw) {
    const value = String(raw ?? '').trim();
    if (key === 'purpose' || key === 'code' || key === 'name') return value;
    if (!value) return null;
    return numericFields.has(key) ? Number(value) : value;
  }
  function readPayload() {
    const payload = {expected_revision: state.account.revision};
    accountFields.forEach(key => { payload[key] = cleanValue(key, $(key).value); });
    payload.holdings = [...$('holdings-list').children].map(row => {
      const holding = {};
      holdingFields.forEach(key => { holding[key] = cleanValue(key, row.querySelector(`[data-field="${key}"]`).value); });
      if (row.dataset.holdingId && holding.code === row.dataset.originalCode) holding.id = row.dataset.holdingId;
      return holding;
    });
    return payload;
  }
  function inputField(label, field, values, options = {}) {
    const wrapper = el('label', label);
    const input = el('input');
    input.dataset.field = field;
    input.type = options.type || 'text';
    input.value = values[field] ?? '';
    for (const [key, value] of Object.entries(options)) if (key !== 'full') input.setAttribute(key, value);
    if (options.full) wrapper.classList.add('full-width');
    wrapper.append(input);
    return wrapper;
  }
  function updateHoldingEmpty() { $('holdings-empty').hidden = $('holdings-list').children.length > 0; }
  function addHolding(values = {}, dirty = true) {
    const row = el('article', null, 'holding-editor');
    if (values.id) row.dataset.holdingId = values.id;
    row.dataset.originalCode = values.code || '';
    const header = el('div', null, 'holding-heading');
    const title = el('strong', values.name || '新基金');
    const remove = el('button', '移除', 'quiet');
    remove.type = 'button'; remove.setAttribute('aria-label', '移除这笔持仓');
    remove.addEventListener('click', () => { row.remove(); updateHoldingEmpty(); markDirty(); });
    header.append(title, remove); row.append(header);
    const grid = el('div', null, 'field-grid');
    grid.append(inputField('基金代码', 'code', values, {required: '', pattern: '[0-9]{6}', maxlength: '6', inputmode: 'numeric', placeholder: '6 位场外基金代码'}));
    grid.append(inputField('基金名称', 'name', values, {required: '', maxlength: '100', placeholder: '包含 A / C 等份额类别'}));
    const findFund = el('button', '查询代码与名称', 'secondary'); findFund.type = 'button';
    const fundBox = el('div', null, 'full-width'); const fundResults = el('div', null, 'lookup-results');
    fundResults.setAttribute('role', 'status');
    findFund.addEventListener('click', () => lookup(row, 'fund', fundResults, findFund));
    fundBox.append(findFund, fundResults); grid.append(fundBox);
    grid.append(inputField('持有金额（元）', 'amount', values, {type: 'number', required: '', min: '0', step: '0.01', inputmode: 'decimal', placeholder: '当前账面市值'}));
    grid.append(inputField('金额所属日期（按收盘填）', 'nav_date', values, {type: 'date', max: today()}));
    grid.append(inputField('目标仓位（%，可选）', 'target_weight', values, {type: 'number', min: '0', max: '100', step: '0.01', placeholder: '占账户总资产'}));
    const indexBox = el('div', null, 'full-width');
    const indexLabel = el('label', '观察 / 估算指数（可选）');
    const indexAction = el('div', null, 'input-action');
    const query = el('input'); query.dataset.indexQuery = ''; query.placeholder = '搜索指数名称或代码，例如沪深300'; query.maxLength = 100;
    const findIndex = el('button', '查找', 'secondary'); findIndex.type = 'button';
    indexAction.append(query, findIndex); indexLabel.append(indexAction);
    const selected = el('div', null, 'selected-index');
    const selectedText = el('span', values.index_id ? '已选：' + values.index_id : '未选择也可分析持仓与基金净值');
    const clearIndex = el('button', '清除', 'quiet'); clearIndex.type = 'button'; clearIndex.hidden = !values.index_id;
    const indexId = el('input'); indexId.type = 'hidden'; indexId.dataset.field = 'index_id'; indexId.value = values.index_id || '';
    const results = el('div', null, 'lookup-results'); results.setAttribute('role', 'status');
    row.setIndex = (id, name) => { indexId.value = id || ''; selectedText.textContent = id ? '已选：' + (name ? name + ' · ' : '') + id : '未选择也可分析持仓与基金净值'; clearIndex.hidden = !id; };
    clearIndex.addEventListener('click', () => { row.setIndex(null); markDirty(); });
    findIndex.addEventListener('click', () => lookup(row, 'index', results, findIndex));
    selected.append(selectedText, clearIndex); indexBox.append(indexLabel, selected, indexId, results); grid.append(indexBox);
    row.append(grid);
    const optional = el('details', null, 'optional-details'); optional.append(el('summary', '补充成本、份额与买入日期'));
    const extra = el('div', null, 'field-grid');
    extra.append(inputField('持仓成本金额（元）', 'cost_amount', values, {type: 'number', min: '0', step: '0.01', placeholder: '当前持仓的成本合计'}));
    extra.append(inputField('持有份额', 'shares', values, {type: 'number', min: '0', step: '0.000001', placeholder: '用于对照披露净值'}));
    extra.append(inputField('买入日期', 'buy_date', values, {type: 'date', max: today()}));
    extra.append(el('p', '多次买入时，单个日期不足以计算各笔赎回费；以实际交易明细为准。', 'muted small full-width'));
    optional.append(extra); row.append(optional);
    row.querySelector('[data-field="name"]').addEventListener('input', event => { title.textContent = event.target.value || '新基金'; });
    $('holdings-list').append(row); updateHoldingEmpty();
    if (dirty) { markDirty(); row.querySelector('[data-field="code"]').focus(); }
  }
  async function lookup(row, kind, results, button) {
    const query = kind === 'index' ? row.querySelector('[data-index-query]').value.trim() : row.querySelector('[data-field="code"]').value.trim() || row.querySelector('[data-field="name"]').value.trim();
    if (!query) { results.textContent = kind === 'index' ? '请先输入指数名称或代码。' : '请先输入基金代码或名称。'; return; }
    button.disabled = true; results.textContent = '正在查询…';
    try {
      const data = await api('/api/portfolio/instruments?q=' + encodeURIComponent(query) + '&asset_type=' + kind);
      if (!row.isConnected || state.busy) return;
      results.replaceChildren();
      const matches = Array.isArray(data.matches) ? data.matches.filter(item => item.asset_type === kind) : [];
      if (!matches.length) results.append(el('p', '未找到可确认的标的，请检查名称、代码或稍后再试。'));
      for (const match of matches) {
        const choice = el('button', match.name + ' · ' + match.code + '（' + match.exchange + '）'); choice.type = 'button';
        choice.addEventListener('click', () => {
          if (state.busy) return;
          if (kind === 'index') row.setIndex(match.instrument_id, match.name);
          else {
            row.querySelector('[data-field="code"]').value = match.code;
            row.querySelector('[data-field="name"]').value = match.name;
            row.querySelector('.holding-heading strong').textContent = match.name;
          }
          results.replaceChildren(el('span', '已选择 ' + match.name)); markDirty();
        });
        results.append(choice);
      }
      if (data.note) results.append(el('small', data.note));
    } catch (error) { if (row.isConnected) results.textContent = error.message; }
    finally { button.disabled = state.busy; }
  }
  function renderHoldingTable(account) {
    const holdingsValue = account.holdings.reduce((sum, holding) => sum + Number(holding.amount), 0);
    const hasCash = account.cash_amount !== null && account.cash_amount !== undefined && account.cash_amount !== '';
    const total = hasCash ? holdingsValue + Number(account.cash_amount) : null;
    $('metric-holdings').textContent = money(holdingsValue);
    $('metric-cash').textContent = money(account.cash_amount);
    $('metric-total').textContent = hasCash ? money(total) : '现金待补充';
    $('holding-count').textContent = account.holdings.length + ' 只基金';
    $('holdings-table-empty').hidden = account.holdings.length > 0;
    $('holdings-table').hidden = account.holdings.length === 0;
    const missingDate = account.holdings.filter(holding => !holding.nav_date).length;
    const dates = [...new Set(account.holdings.map(holding => holding.nav_date).filter(Boolean))];
    $('holdings-date-note').textContent = !account.holdings.length ? '' : missingDate ? missingDate + ' 笔金额日期未填写；下列为录入快照，并非实时市值。' : dates.length === 1 ? '金额所属日 ' + dates[0] + '，下列为录入快照。' : '金额日期不一致，以各行日期为准；下列为录入快照。';
    $('holdings-table-note').textContent = account.holdings.length ? '盈亏＝录入金额－持仓成本。' + (hasCash ? '占比以持仓＋现金为分母。' : '现金未填，账户占比暂不计算。') : '';
    const body = $('holdings-table-body'); body.replaceChildren();
    const amountText = value => money(value).replace(/^¥\s*/, '');
    account.holdings.forEach(holding => {
      const row = el('tr'); const name = el('td');
      name.append(el('strong', holding.name || holding.code), el('span', holding.code + ' · ' + (holding.nav_date || '日期未填'), 'holding-meta'));
      const amount = el('td', amountText(holding.amount), 'holding-number');
      const hasCost = holding.cost_amount !== null && holding.cost_amount !== undefined && holding.cost_amount !== '';
      const pnl = hasCost ? Number(holding.amount) - Number(holding.cost_amount) : null;
      const profit = el('td', pnl === null ? '—' : (pnl > 0 ? '+' : '') + amountText(pnl), pnl > 0 ? 'positive holding-number' : pnl < 0 ? 'negative holding-number' : 'holding-number');
      row.append(name, amount, profit, el('td', total > 0 ? percent(Number(holding.amount) / total * 100) : '—', 'holding-number'));
      body.append(row);
    });
    const conditions = $('account-conditions'); conditions.replaceChildren();
    if (account.liquidity_reserve !== null && account.liquidity_reserve !== undefined) conditions.append(el('span', '现金预留 ' + money(account.liquidity_reserve)));
    if (account.horizon_months !== null && account.horizon_months !== undefined) conditions.append(el('span', '投资期限 ' + account.horizon_months + ' 个月'));
    if (account.max_loss_percent !== null && account.max_loss_percent !== undefined) conditions.append(el('span', '账户亏损偏好 ' + percent(account.max_loss_percent)));
  }
  function renderAccount(account) {
    state.account = account;
    accountFields.forEach(key => { $(key).value = account[key] ?? ''; });
    $('holdings-list').replaceChildren();
    account.holdings.forEach(holding => addHolding(holding, false));
    updateHoldingEmpty(); renderHoldingTable(account);
    state.dirty = false; updateButtons();
  }
  function noteList(parent, title, entries) {
    if (!Array.isArray(entries) || !entries.length) return;
    const section = el('section', null, 'review-notes'); section.append(el('h3', title));
    const list = el('ul');
    for (const entry of entries) {
      const text = typeof entry === 'string' ? entry : entry?.message || entry?.reason;
      if (text) list.append(el('li', text));
    }
    if (list.children.length) { section.append(list); parent.append(section); }
  }
  function renderQuote(parent, quote, title) {
    const box = el('div', null, 'quote-card');
    const header = el('div', null, 'quote-line'); header.append(el('strong', title));
    if (!quote || ['missing', 'invalid'].includes(quote.status)) {
      header.append(el('span', '暂不可用')); box.append(header);
      if (quote?.error) box.append(el('small', typeof quote.error === 'string' ? quote.error : quote.error.message || '来源未提供可用数据'));
      parent.append(box); return;
    }
    const number = quote.value === null || quote.value === undefined ? '—' : Number(quote.value).toLocaleString('zh-CN', {maximumFractionDigits: 6});
    header.append(el('span', number + (quote.kind === 'disclosed_nav' ? ' 元' : ''))); box.append(header);
    if (quote.name) box.append(el('p', quote.name));
    if (quote.change_percent !== null && quote.change_percent !== undefined) box.append(el('p', '来源涨跌幅 ' + percent(quote.change_percent), Number(quote.change_percent) > 0 ? 'positive' : 'negative'));
    box.append(el('small', (quote.kind === 'disclosed_nav' ? '净值所属日：' : '行情时间：') + (quote.as_of || '未提供')));
    if (quote.status === 'stale') box.append(el('small', '此数据已过时，仅供历史对照。'));
    if (quote.freshness_note) box.append(el('small', quote.freshness_note));
    if (quote.source_name) {
      let url;
      try { url = new URL(quote.source_url); } catch (_) { /* Unknown URL remains plain text. */ }
      if (url && ['http:', 'https:'].includes(url.protocol)) {
        const link = el('a', quote.source_name + ' ↗'); link.href = url.href; link.target = '_blank'; link.rel = 'noopener noreferrer'; box.append(link);
      } else box.append(el('small', quote.source_name));
    }
    parent.append(box);
  }
  function renderPriority(priority, rank) {
    const level = ['high', 'medium', 'low'].includes(priority.priority) ? priority.priority : 'low';
    const card = el('article', null, 'priority-card priority-' + level);
    const heading = el('div', null, 'priority-heading');
    heading.append(el('h3', priority.title || '本次操作建议'), el('span', String(rank).padStart(2, '0') + ' / ' + ({high: '优先建议', medium: '操作建议', low: '其他建议'}[level]), 'priority-rank'));
    card.append(heading);
    if (priority.summary) card.append(el('p', priority.summary, 'priority-summary'));
    const evidence = Array.isArray(priority.evidence) ? priority.evidence : [];
    noteList(card, '原因', evidence.slice(0, 3));
    if (priority.next_step) {
      const next = el('p', null, 'priority-next'); next.append(el('strong', '怎么做：'), el('span', priority.next_step)); card.append(next);
    }
    if (priority.trigger) {
      const trigger = el('p', null, 'decision-trigger'); trigger.append(el('strong', '什么情况下调整：'), el('span', priority.trigger)); card.append(trigger);
    }
    if (evidence.length > 3) {
      const more = el('details', null, 'priority-more');
      more.append(el('summary', '查看其余 ' + (evidence.length - 3) + ' 条依据'));
      noteList(more, '其他依据', evidence.slice(3)); card.append(more);
    }
    if (Array.isArray(priority.scope_codes) && priority.scope_codes.length) {
      const codes = priority.scope_codes;
      const names = codes.map(code => {
        const name = state.account?.holdings.find(holding => holding.code === code)?.name;
        return name ? name + ' · ' + code : code;
      });
      if (codes.length > 3) {
        const scope = el('details', null, 'priority-more priority-scope');
        scope.append(el('summary', '涉及 ' + codes.length + ' 只基金，展开查看全部'));
        const list = el('ul'); names.forEach(name => list.append(el('li', name))); scope.append(list); card.append(scope);
      } else card.append(el('p', '涉及：' + names.join('、'), 'priority-scope'));
    }
    return card;
  }
  function renderTrend(parent, trend) {
    if (!trend) return;
    const box = el('section', null, 'trend-card');
    box.append(el('h3', '已披露净值的历史走势'));
    if (trend.status !== 'available') {
      box.append(el('p', trend.error || trend.reason || '暂未取得可用于判断走势的历史数据。', 'muted small'));
      if (trend.latest_date) box.append(el('p', '最近取得的净值日期：' + trend.latest_date + '；不作为当前走势判断。', 'muted small'));
      parent.append(box); return;
    }
    box.append(el('p', '数据截至 ' + (trend.latest_date || '日期未提供') + '；以下是历史区间指标，不是今日涨跌或盘中价格。', 'muted small'));
    const figures = el('dl');
    const add = (label, value) => { const group = el('div'); group.append(el('dt', label), el('dd', percent(value))); figures.append(group); };
    add('近 20 个披露期变化', trend.return_20d);
    add('近 60 个披露期变化', trend.return_60d);
    add('相对 20 期均线', trend.ma20_gap_percent);
    add('相对 60 期均线', trend.ma60_gap_percent);
    box.append(figures);
    if (trend.source_url) {
      let url;
      try { url = new URL(trend.source_url); } catch (_) { /* A malformed source remains unlinked. */ }
      if (url && ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) {
        const link = el('a', '历史净值来源 ↗'); link.href = url.href; link.target = '_blank'; link.rel = 'noopener noreferrer'; box.append(link);
      }
    }
    parent.append(box);
  }
  function renderReviewItem(item, legacy = false) {
    const card = el('details', null, 'review-item');
    const summary = el('summary'); summary.append(el('strong', (item.name || '基金') + ' · ' + (item.code || '')));
    if (!legacy && item.decision?.title) summary.append(el('small', item.decision.title));
    card.append(summary);
    const body = el('div', null, 'review-item-body'); card.append(body);
    if (!legacy && item.decision) {
      if (item.decision.summary) body.append(el('p', item.decision.summary, 'decision-summary'));
      if (item.decision.next_step) body.append(el('p', '怎么做：' + item.decision.next_step, 'decision-summary'));
      if (item.decision.trigger) body.append(el('p', '什么情况下调整：' + item.decision.trigger, 'decision-trigger'));
      noteList(body, '原因', item.decision.basis);
    }
    if (!legacy) renderTrend(body, item.trend);
    const figures = el('dl');
    const addFigure = (label, value) => { const group = el('div'); group.append(el('dt', label), el('dd', value)); figures.append(group); };
    addFigure('录入市值', money(item.value)); addFigure('账面盈亏', money(item.pnl));
    addFigure('登记账户占比', percent(item.weight)); addFigure('目标仓位', percent(item.target));
    if (item.deviation !== null && item.deviation !== undefined) addFigure('偏离目标', Number(item.deviation).toLocaleString('zh-CN', {maximumFractionDigits: 2}) + ' 个百分点');
    if (item.target_gap_amount !== null && item.target_gap_amount !== undefined) addFigure('距目标金额（算术差值）', money(item.target_gap_amount));
    body.append(figures);
    if (item.target_gap_amount !== null && item.target_gap_amount !== undefined) body.append(el('p', '距目标金额＝目标金额－录入市值；正数表示低于目标，负数表示高于目标，不是交易指令。', 'muted small'));
    body.append(el('p', '录入市值所属日期：' + (item.value_date || '未填写，仅作为登记快照'), 'muted small'));
    if (item.nav_estimated_value !== null && item.nav_estimated_value !== undefined) body.append(el('p', '按已填份额 × 披露净值估算：' + money(item.nav_estimated_value) + (item.nav_estimated_value_date ? '（净值所属日 ' + item.nav_estimated_value_date + '）' : '') + '，未改写你的持仓金额。', 'muted small'));
    if (!legacy) {
      noteList(body, '持仓事实', item.observations);
      if (!item.decision) noteList(body, '本次依据', item.reasons);
    }
    renderQuote(body, item.fund_quote, '基金披露净值');
    if (item.index_quote?.instrument_id) renderQuote(body, item.index_quote, '关联指数快照');
    if (!legacy) {
      noteList(body, '分析限制', item.limitations);
      noteList(body, '实际交易的限制', item.requirements);
    }
    return card;
  }
  function updateStale() {
    let message = '';
    if (state.review) {
      if (state.dirty) message = '当前持仓有未保存修改，下方为上次保存账户的建议。';
      else if (state.review.version !== currentReviewVersion) message = '旧版记录已保留，刷新可查看当前分析；不沿用旧版操作结论。';
      else if (state.review.account_revision !== state.account?.revision) message = '账户已更新，下方为旧持仓的建议，请刷新后再参考。';
      else if (state.refreshFailed) message = '刷新未完成：下方仍为旧监测结果，请勿视为最新建议。';
      else if ((state.review.review_date || String(state.review.as_of || '').slice(0, 10)) !== today()) message = '下方为历史监测结果，请刷新查看本次数据；历史建议不代表今天仍适用。';
      else {
        const age = Date.now() - new Date(state.review.as_of).valueOf();
        if (state.serverStale || !Number.isFinite(age) || age < 0 || age > 900000) message = '上次监测已过时或时效待确认，请刷新后再参考。';
      }
    }
    $('review-stale').textContent = message; $('review-stale').hidden = !message;
  }
  function renderValuation() {
    const holdings = state.account?.holdings || [];
    const valuation = state.review?.account_revision === state.account?.revision ? state.review?.index_valuation : null;
    $('index-valuation').hidden = !holdings.length;
    const date = $('index-valuation-date');
    date.textContent = valuation?.valuation_date || '';
    date.hidden = !date.textContent;
    const totals = $('index-valuation-totals');
    totals.replaceChildren();
    totals.hidden = !valuation?.covered_count;
    const status = $('index-valuation-status');
    if (valuation?.covered_count) {
      const partial = valuation.status === 'partial';
      status.textContent = partial ? `同一收盘日可估算 ${valuation.covered_count}/${holdings.length} 只，合计只包含这些持仓。`
        : valuation.estimated_account_value === null ? '基金估算已覆盖全部持仓。请补充登记现金以查看账户估算合计。'
          : '估算账户合计包含登记现金。';
      for (const [label, value] of [
        [partial ? '已覆盖基金估算小计' : '基金估算合计', valuation.covered_value],
        ['较登记金额变化', valuation.covered_change],
        ['估算账户合计', valuation.estimated_account_value],
      ]) {
        if (value === null || value === undefined) continue;
        const group = el('div'); group.append(el('dt', label), el('dd', money(value))); totals.append(group);
      }
    } else {
      const ready = holdings.some(holding => holding.nav_date && holding.index_id);
      status.textContent = !ready ? '先在编辑持仓里填写金额所属日，并为基金选择估算指数。'
        : valuation ? '这次没有可用的余额估算，请展开查看各只基金缺少什么。'
          : '更新估算与建议，按最新可用的收盘点位计算。';
    }
    const rows = $('index-valuation-rows');
    rows.replaceChildren();
    $('index-valuation-detail').hidden = !valuation?.rows?.length;
    for (const item of valuation?.rows || []) {
      const row = el('div', null, 'index-valuation-row');
      row.append(el('strong', item.name || item.code || '基金'));
      if (item.reason) row.append(el('span', item.reason, 'muted small'));
      else {
        row.append(el('span', money(item.estimated_value) + ' · 指数区间 ' + percent(item.return_percent)));
        row.append(el('small', `${item.index_name} · ${item.base_date} ${item.base_close} → ${item.valuation_date} ${item.close} 点`, 'muted'));
        let source;
        try { source = new URL(item.source_url); } catch (_) { /* Missing or invalid source. */ }
        if (source && ['https:', 'http:'].includes(source.protocol) && !source.username && !source.password) {
          const link = el('a', item.source_name + ' ↗', 'small');
          link.href = source.href; link.target = '_blank'; link.rel = 'noopener noreferrer'; row.append(link);
        }
      }
      rows.append(row);
    }
  }
  function renderReview() {
    renderValuation();
    const review = state.review;
    const legacy = Boolean(review && review.version !== currentReviewVersion);
    document.body.classList.toggle('has-review', Boolean(review));
    $('review-empty').hidden = Boolean(review); $('review-content').hidden = !review;
    const labels = {empty: '待录入持仓', needs_input: '部分数据不足', partial: '部分数据不足', ready: '建议已更新'};
    $('review-status').textContent = legacy ? '旧版监测记录' : review ? labels[review.status] || '已保存结果' : '尚未生成';
    $('review-status').classList.toggle('warning', Boolean(review && (legacy || review.status !== 'ready')));
    $('review-priorities').replaceChildren();
    if (!review) { updateStale(); return; }
    $('review-time').textContent = '生成于 ' + displayTime(review.as_of) + '（北京时间）';
    $('review-summary').textContent = legacy ? '这份旧版监测记录已保留。下方仅展示当时记录的数值与数据时间，刷新后可查看当前分析。' : review.summary || '';
    const priorities = !legacy && Array.isArray(review.priorities) ? review.priorities : [];
    priorities.slice(0, 4).forEach((priority, index) => $('review-priorities').append(renderPriority(priority, index + 1)));
    if (priorities.length > 4) {
      const more = el('details', null, 'review-disclosure'); more.append(el('summary', '其余 ' + (priorities.length - 4) + ' 项建议'));
      priorities.slice(4).forEach((priority, index) => more.append(renderPriority(priority, index + 5))); $('review-priorities').append(more);
    }
    if (!legacy && !priorities.length && review.items?.length) $('review-priorities').append(el('p', '本次未能形成操作建议，具体原因见各基金分析。', 'muted small'));
    const capabilities = $('review-capabilities'); capabilities.replaceChildren();
    const supported = {snapshot_analysis: '持仓金额分析', fund_monitoring: '基金净值监测', fund_trends: '历史走势分析', target_rebalance: '目标仓位分析', account_drawdown: '账户回撤分析', trade_sizing: '交易金额测算'};
    for (const [key, label] of Object.entries(supported)) {
      if (!legacy && review.capabilities?.[key] === true) capabilities.append(el('span', label, 'pill'));
    }
    capabilities.hidden = capabilities.children.length === 0;
    if (!capabilities.hidden) capabilities.prepend(el('p', '本次已有分析', 'small muted'));
    $('account-observations').replaceChildren();
    if (!legacy) noteList($('account-observations'), '账户情况', review.account_observations);
    $('review-items').replaceChildren(); (review.items || []).forEach(item => $('review-items').append(renderReviewItem(item, legacy)));
    $('fund-details-label').textContent = '逐基金分析与数据依据（' + (review.items || []).length + ' 只）';
    $('fund-details').hidden = !(review.items || []).length;
    $('review-context').hidden = legacy || (!review.account_observations?.length && capabilities.hidden);
    $('analysis-notes').hidden = legacy || (!review.missing?.length && !review.warnings?.length);
    $('review-missing').replaceChildren();
    if (!legacy) noteList($('review-missing'), '可选补充信息', review.missing);
    $('review-warnings').replaceChildren();
    if (!legacy) noteList($('review-warnings'), '本次数据说明', review.warnings);
    updateStale();
  }
  async function load() {
    $('loading').hidden = false; $('retry-load').hidden = true; showError('');
    try {
      const data = await api('/api/portfolio'); renderAccount(data.account);
      state.review = data.review; state.serverStale = Boolean(data.review_stale); state.refreshFailed = false; renderReview();
      $('workspace').hidden = false; setEditing(!data.account.holdings.length);
    } catch (error) { showError(error.message); $('retry-load').hidden = false; }
    finally { $('loading').hidden = true; }
  }
  $('account-form').addEventListener('input', event => { if (!event.target.hasAttribute('data-index-query')) markDirty(); });
  $('account-form').addEventListener('change', event => { if (!event.target.hasAttribute('data-index-query')) markDirty(); });
  $('add-holding').addEventListener('click', () => addHolding()); $('empty-add').addEventListener('click', () => addHolding());
  $('holding-base-date').max = today();
  $('apply-base-date').addEventListener('click', () => {
    if (state.busy) return;
    const baseDate = $('holding-base-date').value;
    const notice = $('base-date-notice');
    if (!baseDate || baseDate > today()) { notice.textContent = '请先选择有效的金额日期。'; return; }
    const inputs = [...$('holdings-list').querySelectorAll('[data-field="nav_date"]')].filter(input => !input.value);
    for (const input of inputs) input.value = baseDate;
    if (inputs.length) markDirty();
    notice.textContent = inputs.length ? `已填 ${inputs.length} 只，保存后生效。` : '没有空白日期。';
  });
  $('retry-load').addEventListener('click', load);
  $('edit-account').addEventListener('click', () => { if (!state.busy && state.account) setEditing(true); });
  $('cancel-edit').addEventListener('click', cancelEditing);
  $('cancel-edit-top').addEventListener('click', cancelEditing);
  $('account-form').addEventListener('submit', async event => {
    event.preventDefault(); if (state.busy || !state.account || !state.dirty) return;
    if (!$('account-form').reportValidity()) return;
    const payload = readPayload(); setBusy(true); showError(''); $('save-account').textContent = '保存中…';
    try {
      const data = await api('/api/portfolio', {method: 'PUT', body: JSON.stringify(payload)});
      renderAccount(data.account); state.review = data.review; state.serverStale = Boolean(data.review_stale); renderReview(); setEditing(false);
      $('refresh-notice').textContent = '账户已保存。可以更新估算与建议。';
    } catch (error) { showError(error.message); }
    finally { setBusy(false); $('save-account').textContent = '保存账户'; }
  });
  $('refresh-review').addEventListener('click', async () => {
    if (state.busy || state.dirty || !state.account?.holdings.length) return;
    setBusy(true); showError(''); $('refresh-review').textContent = '正在获取数据并分析…';
    $('refresh-notice').textContent = '正在查询来源，可能需要一些时间。旧结果会保留到本次刷新完成。';
    try {
      const data = await api('/api/portfolio/review', {method: 'POST', body: JSON.stringify({expected_revision: state.account.revision})});
      state.review = data.review; state.serverStale = Boolean(data.review_stale); state.refreshFailed = false; renderReview();
      $('refresh-notice').textContent = '本次估算与建议已更新，请查看数据日期和依据。';
    } catch (error) {
      showError(error.message); $('refresh-notice').textContent = '本次刷新未完成，保留上次结果；它不代表最新监测。';
      state.refreshFailed = true; updateStale();
    } finally { setBusy(false); }
  });
  window.addEventListener('beforeunload', event => { if (state.dirty) { event.preventDefault(); event.returnValue = ''; } });
  window.addEventListener('focus', updateStale);
  setInterval(updateStale, 60000);
  load();
})();
