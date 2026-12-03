/** Offline UI behavior regression: no browser, model, market or real account calls. */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const html = fs.readFileSync(new URL('../app/web/portfolio.html', import.meta.url), 'utf8');
const source = fs.readFileSync(new URL('../app/web/portfolio.js', import.meta.url), 'utf8');
const ids = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]));
class Node {
  constructor(tag = 'div') {
    this.tagName = tag; this.children = []; this.text = ''; this.hidden = false; this.value = '';
    this.disabled = false; this.dataset = {}; this.listeners = new Map(); this.attributes = new Map(); this.parentNode = null; this.root = false;
    this.classes = new Set(); this.classList = {toggle: (name, enabled) => enabled ? this.classes.add(name) : this.classes.delete(name), add: name => this.classes.add(name)};
  }
  set className(value) {this.classes = new Set(value.split(/\s+/));}
  get className() {return [...this.classes].join(' ');}
  set textContent(value) {this.replaceChildren(); this.text = String(value);}
  get textContent() {return this.text + this.children.map(child => child.textContent).join('');}
  set innerHTML(_value) {throw new Error('Untrusted portfolio data must not be parsed as HTML');}
  get isConnected() {return this.root || Boolean(this.parentNode?.isConnected);}
  append(...nodes) {for (const node of nodes) {node.parentNode = this; this.children.push(node);}}
  prepend(...nodes) {for (const node of nodes) node.parentNode = this; this.children.unshift(...nodes);}
  replaceChildren(...nodes) {for (const node of this.children) node.parentNode = null; this.text = ''; this.children = []; this.append(...nodes);}
  remove() {if (this.parentNode) this.parentNode.children = this.parentNode.children.filter(node => node !== this); this.parentNode = null;}
  addEventListener(type, callback) {this.listeners.set(type, callback);}
  setAttribute(name, value) {this.attributes.set(name, String(value)); this[name] = String(value);}
  hasAttribute(name) {return this.attributes.has(name) || (name.startsWith('data-') && name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase()) in this.dataset);}
  focus() {this.focused = true;}
  reportValidity() {return true;}
  matches(selector) {
    if (selector.startsWith('.')) return this.classes.has(selector.slice(1));
    const field = selector.match(/^\[data-([a-z-]+)(?:="([^"]+)")?\]$/);
    if (field) {const key = field[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase()); return field[2] === undefined ? key in this.dataset : this.dataset[key] === field[2];}
    return this.tagName === selector;
  }
  querySelectorAll(selector) {
    const selectors = selector.split(',').map(s => s.trim());
    const all = this.children.flatMap(child => [child, ...child.querySelectorAll('*')]);
    return all.filter(node => selectors.some(s => {
      if (s === '*') return true;
      const parts = s.split(' '); if (!node.matches(parts.at(-1))) return false;
      if (parts.length === 1) return true;
      let ancestor = node.parentNode; while (ancestor && !ancestor.matches(parts[0])) ancestor = ancestor.parentNode;
      return Boolean(ancestor);
    }));
  }
  querySelector(selector) {return this.querySelectorAll(selector)[0] || null;}
}
const account = {
  revision: 3, updated_at: '2026-10-30T10:00:00Z', cash_amount: null, liquidity_reserve: null,
  horizon_months: null, max_loss_percent: null, purpose: '', band_percent: 5, max_daily_trade_amount: null,
  holdings: [{id: 'held-1', code: '000001', name: '测试基金', amount: '1000.00', cost_amount: '800.00', shares: null,
    nav_date: null, index_id: null, target_weight: null, buy_date: null}],
};
const snapshot = {
  version: 'portfolio-review-v4', account_revision: 3, as_of: new Date().toISOString(), status: 'partial',
  summary: '今天暂不加仓，等待走势明朗。', decision_scope: 'daily_action_guidance',
  priorities: [{id: 'position', kind: 'concentration', priority: 'medium', title: '今天暂不加仓', summary: '近期走势尚未形成一致方向。', evidence: ['近 20 个披露期变化 1.2%。'], next_step: '本次不追加买入。', trigger: '走势出现持续改善时重新分析。', scope_codes: ['000001']}],
  account_observations: ['已录入持仓1000元；现金未知时不计算账户总资产。'],
  capabilities: {snapshot_analysis: true, fund_monitoring: true, fund_trends: true, target_rebalance: false, account_drawdown: false, trade_sizing: false},
  items: [{code: '000001', name: '测试基金', value: '1000.00', pnl: '200.00', weight: null, target: null,
    action: 'watch', action_label: '不应大字展示的旧通用建议',
    decision: {action: 'pause_additions', title: '暂不加仓', summary: '短期与较长期走势尚未一致。', next_step: '本次不追加买入。', trigger: '短期和较长期走势转为一致改善。', basis: ['近 20 个披露期变化 1.2%。']},
    trend: {status: 'available', latest_date: '2026-10-29', return_20d: 1.2, return_60d: -2.4, ma20_gap_percent: 0.35, ma60_gap_percent: -1.2, source_url: 'https://fund.eastmoney.com/000001.html'},
    observations: ['基金已有披露净值，可对照记录时间。'], reasons: ['先核对本次净值与录入市值。'],
    limitations: ['未填目标仓位，本次不判断仓位偏离。'], requirements: ['实际申赎前仍需核对费用。'],
    fund_quote: {status: 'disclosed', kind: 'disclosed_nav', value: 1.23, as_of: '2026-10-29'},
    index_quote: {status: 'missing', instrument_id: null}}],
  missing: ['补充目标比例后可增加再平衡分析。'], warnings: ['成本盈亏不等于最大回撤。'],
};
function harness(review = snapshot, saved = account) {
  const elements = new Map([...ids].map(id => [id, new Node()]));
  const body = new Node('body'); body.root = true; for (const element of elements.values()) body.append(element);
  const calls = []; let respond = () => {throw new Error('Unexpected network request in offline fixture');};
  const context = vm.createContext({Intl, Date, URL, console, encodeURIComponent, setInterval() {},
    window: {addEventListener() {}}, document: {body, createElement: tag => new Node(tag), getElementById: id => elements.get(id) || null},
    fetch: async (path, options) => {calls.push({path, options}); return respond(path, options);},
  });
  vm.runInContext(source.replace('  load();\n})();', '  globalThis.fixture = {state, renderAccount, renderReview, updateButtons, setEditing, cancelEditing, markDirty, readPayload, load};\n})();'), context);
  const fixture = context.fixture;
  fixture.renderAccount(structuredClone(saved)); fixture.state.review = structuredClone(review); fixture.renderReview(); fixture.setEditing(!saved.holdings.length);
  return {elements, fixture, calls, text: id => elements.get(id).textContent,
    response(data, status = 200) {respond = async () => ({ok: status < 400, status, json: async () => data});},
    click(id) {return elements.get(id).listeners.get('click')?.({preventDefault() {}});},
    submit() {return elements.get('account-form').listeners.get('submit')({preventDefault() {}});},
  };
}
{
  const h = harness();
  assert.match(h.text('review-priorities'), /今天暂不加仓.*近期走势尚未形成一致方向.*原因.*近 20 个披露期变化 1.2%.*怎么做：本次不追加买入.*什么情况下调整：走势出现持续改善/);
  assert.match(h.text('review-items'), /暂不加仓.*怎么做：本次不追加买入.*什么情况下调整：短期和较长期走势转为一致改善/);
  assert.doesNotMatch(h.text('review-items'), /不应大字展示的旧通用建议/);
  assert.equal(h.elements.get('review-items').children[0].tagName, 'details');
  assert.notEqual(h.elements.get('review-items').children[0].open, true);
  assert.match(h.text('account-observations'), /现金未知/);
  assert.match(h.text('review-missing'), /可选补充信息/);
  assert.equal(h.elements.get('refresh-review').disabled, false);
  assert.doesNotMatch(h.text('review-capabilities'), /账户回撤分析|交易金额测算/);
  assert.match(h.text('review-capabilities'), /历史走势分析/);
  assert.equal(h.elements.get('account-form').hidden, true);
  assert.equal(h.elements.get('account-dashboard').hidden, false);
  assert.equal(h.text('review-status'), '部分数据不足');
  assert.match(html, /<h2 id="review-heading">持仓建议<\/h2>/);
  assert.match(html, /href="\/\?portfolio=review"/);
  assert.doesNotMatch(html, /href="\/research"/);
  assert.doesNotMatch(html + source, /复核|已有观察已完成|随后复核/);
  console.log('PASS priorities lead with concrete evidence and next step; fund details collapse, optional fields do not gate review');
}
{
  const evidence = Array.from({length: 11}, (_, index) => '依据 ' + (index + 1));
  const codes = Array.from({length: 11}, (_, index) => String(index + 1).padStart(6, '0'));
  const h = harness({...snapshot, priorities: [{...snapshot.priorities[0], evidence, scope_codes: codes}]});
  const card = h.elements.get('review-priorities').children[0];
  const visibleEvidence = card.children.find(node => node.classList && node.classes.has('review-notes'));
  assert.equal(visibleEvidence.querySelectorAll('li').length, 3);
  assert.doesNotMatch(visibleEvidence.textContent, /依据 4/);
  const disclosures = card.querySelectorAll('details');
  assert.equal(disclosures.length, 2);
  assert.match(disclosures[0].textContent, /查看其余 8 条依据.*依据 4.*依据 11/);
  assert.notEqual(disclosures[0].open, true);
  const nextIndex = card.children.findIndex(node => node.classes.has('priority-next'));
  const triggerIndex = card.children.findIndex(node => node.classes.has('decision-trigger'));
  assert.ok(nextIndex < card.children.indexOf(disclosures[0]));
  assert.ok(triggerIndex < card.children.indexOf(disclosures[0]));
  assert.match(disclosures[1].textContent, /涉及 11 只基金/);
  codes.forEach(code => assert.ok(disclosures[1].textContent.includes(code)));
  assert.equal(disclosures[1].querySelectorAll('li').length, 11);
  assert.notEqual(disclosures[1].open, true);
  assert.equal(harness().elements.get('review-priorities').querySelectorAll('details').length, 0);
  console.log('PASS long evidence lists collapse after three facts, actions remain ahead, and every affected fund remains accessible');
}
{
  const h = harness();
  assert.match(h.text('review-items'), /数据截至 2026-10-29.*历史区间指标，不是今日涨跌或盘中价格/);
  assert.match(h.text('review-items'), /近 20 个披露期变化1.2%近 60 个披露期变化-2.4%相对 20 期均线0.35%相对 60 期均线-1.2%/);
  const link = h.elements.get('review-items').querySelector('a');
  assert.equal(link.href, 'https://fund.eastmoney.com/000001.html');
  assert.equal(link.rel, 'noopener noreferrer');
  const missing = harness({...snapshot, items: [{...snapshot.items[0], trend: {status: 'available', latest_date: '2026-10-29', return_20d: null, return_60d: null}}]});
  assert.match(missing.text('review-items'), /近 20 个披露期变化—近 60 个披露期变化—/);
  console.log('PASS historical trend metrics carry actual dates, preserve missing values and link the data source');
}
{
  for (const status of ['stale', 'missing', 'invalid']) {
    const h = harness({...snapshot, items: [{...snapshot.items[0], trend: {...snapshot.items[0].trend, status, error: '历史序列尚不满足分析要求。'}}]});
    assert.match(h.text('review-items'), /历史序列尚不满足分析要求.*不作为当前走势判断/);
    assert.doesNotMatch(h.text('review-items'), /近 60 个披露期变化|相对 20 期均线|历史净值来源/);
  }
  for (const source_url of ['javascript:alert(1)', 'https://secret@example.com/fund', 'data:text/html,test']) {
    const h = harness({...snapshot, items: [{...snapshot.items[0], trend: {...snapshot.items[0].trend, source_url}}]});
    assert.equal(h.elements.get('review-items').querySelector('a'), null);
  }
  console.log('PASS unavailable or stale history is not presented as a current signal; unsafe source URLs are unlinked');
}
{
  for (const version of ['portfolio-review-v1', 'portfolio-review-v2', 'portfolio-review-v3']) {
    const h = harness({...snapshot, version, summary: '旧错误操作总结', priorities: [{title: '旧错误优先项'}],
      items: snapshot.items.map(item => ({...item, action_label: '旧错误暂停加仓', reasons: ['旧错误单基金止损'], decision: {title: '旧错误判断'}}))});
    assert.equal(h.text('review-status'), '旧版监测记录');
    assert.match(h.text('review-items'), /测试基金.*1.23/);
    assert.doesNotMatch(h.text('review-items'), /旧错误/);
    assert.doesNotMatch(h.text('review-summary'), /旧错误/);
    assert.doesNotMatch(h.text('review-priorities'), /旧错误/);
    assert.match(h.text('review-stale'), /旧版记录已保留/);
  }
  console.log('PASS v1/v2/v3 snapshots retain figures but suppress superseded conclusions and priorities');
}
{
  const unsafe = '<img src=x onerror="unexpected()">';
  const h = harness({...snapshot, priorities: [{...snapshot.priorities[0], title: unsafe, next_step: unsafe}], account_observations: [unsafe],
    items: [{...snapshot.items[0], decision: {title: unsafe}, observations: [unsafe], limitations: [unsafe]}]});
  assert.ok(h.text('review-priorities').includes(unsafe));
  assert.ok(h.text('account-observations').includes(unsafe));
  assert.ok(h.text('review-items').includes(unsafe));
  console.log('PASS priority, account, and fund content renders as literal text');
}
{
  const h = harness({...snapshot, as_of: '2020-01-01T01:00:00Z', review_date: '2020-01-01'});
  assert.match(h.text('review-priorities'), /今天暂不加仓/);
  assert.match(h.text('review-stale'), /历史监测结果/);
  assert.doesNotMatch(h.text('review-stale'), /旧版记录/);
  console.log('PASS stale v4 keeps historical priorities with an explicit time warning');
}
{
  const thirteen = {...account, holdings: Array.from({length: 13}, (_, i) => ({...account.holdings[0], id: 'held-' + i, code: String(i + 1).padStart(6, '0'), name: '基金' + i}))};
  const h = harness(snapshot, thirteen);
  assert.equal(h.elements.get('holdings-table-body').children.length, 13);
  assert.equal(h.text('holding-count'), '13 只基金');
  assert.match(h.text('holdings-date-note'), /13 笔金额日期未填写/);
  assert.match(h.text('holdings-table-note'), /现金未填，账户占比暂不计算/);
  assert.match(h.text('holdings-table-body'), /1,000.00\+200.00—/);
  h.fixture.renderAccount({...account, cash_amount: '1000.00'});
  assert.match(h.text('holdings-table-body'), /50%/);
  assert.match(h.text('holdings-table-note'), /持仓＋现金为分母/);
  console.log('PASS compact table renders all 13 saved holdings, known P&L and honest amount dates/account weights');
}
{
  const h = harness(); h.click('edit-account');
  assert.equal(h.elements.get('account-form').hidden, false);
  const row = h.elements.get('holdings-list').children[0];
  row.querySelector('[data-field="amount"]').value = '9999.00';
  row.querySelector('[data-field="name"]').value = '未保存名称'; h.elements.get('cash_amount').value = '999'; h.fixture.markDirty();
  assert.equal(h.elements.get('refresh-review').disabled, true);
  h.click('cancel-edit');
  assert.equal(h.calls.length, 0);
  assert.equal(h.fixture.state.dirty, false);
  assert.equal(h.elements.get('account-form').hidden, true);
  assert.equal(h.elements.get('cash_amount').value, '');
  assert.equal(h.elements.get('holdings-list').children[0].querySelector('[data-field="amount"]').value, '1000.00');
  assert.doesNotMatch(h.text('holdings-table-body'), /9999|未保存名称/);
  h.click('edit-account');
  assert.equal(h.fixture.readPayload().holdings[0].name, '测试基金');
  console.log('PASS cancel restores the complete saved draft locally without API calls');
}
{
  const h = harness(); h.click('edit-account'); h.elements.get('cash_amount').value = '250.00'; h.fixture.markDirty();
  h.response({detail: '账户已更新，请重新加载'}, 409); await h.submit();
  assert.equal(h.fixture.state.dirty, true); assert.equal(h.fixture.state.editing, true);
  assert.equal(h.elements.get('cash_amount').value, '250.00');
  assert.equal(h.elements.get('account-form').hidden, false);
  assert.equal(h.elements.get('save-account').disabled, false);
  assert.match(h.text('page-error'), /输入仍保留/);
  assert.equal(h.calls.length, 1);
  h.response({account: {...account, revision: 4, cash_amount: '250.00'}, review: snapshot, review_stale: true}); await h.submit();
  assert.equal(h.fixture.state.dirty, false); assert.equal(h.fixture.state.editing, false);
  assert.equal(h.elements.get('account-form').hidden, true);
  assert.equal(h.text('metric-cash'), '¥ 250.00');
  assert.equal(h.calls[1].options.method, 'PUT');
  const sent = JSON.parse(h.calls[1].options.body);
  assert.equal(sent.expected_revision, 3); assert.equal(sent.holdings[0].id, 'held-1'); assert.equal(sent.cash_amount, '250.00');
  assert.equal('updated_at' in sent, false); assert.equal('revision' in sent, false);
  console.log('PASS failed save preserves dirty input; only successful save updates the read view and closes editing');
}
{
  const h = harness(null, {...account, revision: 0, holdings: []});
  assert.equal(h.fixture.state.editing, true);
  assert.equal(h.elements.get('account-form').hidden, false);
  h.click('empty-add'); assert.equal(h.elements.get('holdings-list').children.length, 1);
  h.click('cancel-edit-top'); assert.equal(h.elements.get('holdings-list').children.length, 0);
  assert.equal(h.elements.get('holdings-table-empty').hidden, false);
  assert.equal(h.calls.length, 0);
  assert.match(html, /资金用途（可选）/);
  assert.match(html, /账户风险偏好，不是每只基金的止损线/);
  console.log('PASS empty accounts begin in editing; cancel restores an empty saved account without requests');
}
{
  const valuation = {status: 'partial', valuation_date: '2026-10-30', covered_count: 1,
    covered_value: '980.00', covered_change: '-20.00', estimated_account_value: null,
    rows: [{name: '测试基金', estimated_value: '980.00', return_percent: -2, index_name: '沪深300',
      base_date: '2026-10-29', valuation_date: '2026-10-30', base_close: '4000', close: '3920'}]};
  const saved = {...account, holdings: [...account.holdings, {...account.holdings[0], id: 'held-2', code: '000002', nav_date: '2026-10-28'}]};
  const h = harness({...snapshot, index_valuation: valuation}, saved);
  assert.equal(h.text('index-valuation-date'), '2026-10-30');
  assert.match(h.text('index-valuation-status'), /1\/2 只/);
  assert.match(h.text('index-valuation-totals'), /已覆盖基金估算小计¥ 980.00/);
  assert.doesNotMatch(h.text('index-valuation-totals'), /估算账户合计/);
  assert.match(h.text('index-valuation-rows'), /2026-10-29 4000 → 2026-10-30 3920 点/);
  h.click('edit-account');
  h.elements.get('holding-base-date').value = '2026-10-29'; h.click('apply-base-date');
  assert.deepEqual(Array.from(h.fixture.readPayload().holdings, item => item.nav_date), ['2026-10-29', '2026-10-28']);
  assert.equal(h.calls.length, 0);
  const newer = harness({...snapshot, index_valuation: valuation}, {...saved, revision: 4});
  assert.equal(newer.elements.get('index-valuation-totals').hidden, true);
  console.log('PASS proxy valuation stays dated and partial; batch setup only fills blank days and old revisions are hidden');
}
