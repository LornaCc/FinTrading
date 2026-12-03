/** Visible session memory and conversation-bound clearing. Offline DOM fixtures. */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../app/web/memory.js', import.meta.url), 'utf8');

function harness() {
  const elements = new Map(), events = new Map(), requests = [], refreshes = [];
  let selectedId = null;
  const element = (id) => {
    if (!elements.has(id)) {
      const listeners = new Map();
      elements.set(id, {hidden: false, open: false, disabled: false, textContent: '', innerHTML: '',
        addEventListener(type, listener) {listeners.set(type, listener);},
        click() {return listeners.get('click')?.({target: this});}});
    }
    return elements.get(id);
  };
  const context = vm.createContext({console, encodeURIComponent,
    document: {getElementById: element, addEventListener(type, listener) {events.set(type, listener);}},
    fetch(url, options) {
      // A manually settled fixture, never an HTTP request.
      return new Promise((resolve, reject) => requests.push({url, options, resolve, reject}));
    },
    refreshConversation(force) {refreshes.push({force, conversationId: selectedId});},
  });
  vm.runInContext(source, context);
  return {element, requests, refreshes,
    update(conversationId, memory) {
      selectedId = conversationId;
      events.get('finance-memory-update')({detail: {conversationId, memory}});
    },
    busy(disabled) {events.get('finance-memory-controls')({detail: {disabled}});},
    clear: () => element('memory-clear').click(),
    respond(index, memory = {}, extra = {}) {
      requests[index].resolve({ok: true, json: async () => ({memory}), ...extra});
    },
  };
}

{
  const h = harness();
  h.update('A', {
    current_topic: {label: '创新药<img src=x onerror="bad()">', market: 'A股&港股'},
    pending_clarification: {slot: 'market_scope'},
    recent_topics: [{label: '机器人ETF'}, {name: '机器人ETF'}, {subject: '茅台<script>bad()</script>'}],
    preferences: {answer_length: {value: 'concise'}},
    last_instruments: [{name: '证券"名称\'&<>'}, {instrument_id: '159992'}],
  });
  assert.equal(h.element('conversation-memory').hidden, false);
  assert.equal(h.element('memory-summary').textContent, 'A股&港股 · 创新药<img src=x onerror="bad()">');
  const html = h.element('memory-details').innerHTML;
  assert.match(html, /当前话题：A股&amp;港股/);
  assert.match(html, /创新药&lt;img src=x onerror=&quot;bad\(\)&quot;&gt;/);
  assert.match(html, /待补充：市场口径/);
  assert.match(html, /最近聊过：机器人ETF、茅台&lt;script&gt;bad\(\)&lt;\/script&gt;/);
  assert.match(html, /回答偏好：简洁/);
  assert.match(html, /证券&quot;名称&#39;&amp;&lt;&gt;、159992/);
  assert.doesNotMatch(html, /<img|<script|机器人ETF、机器人ETF/);
  console.log('PASS session topic, market, clarification and preferences render with escaped text');
}

{
  const h = harness();
  h.update('A/带空 格', {current_topic: {name: '创新药'}, pending_clarification: {slot: 'instrument'},
    preferences: {answer_length: {value: 'detailed'}}});
  assert.match(h.element('memory-details').innerHTML, /待补充：具体产品/);
  assert.match(h.element('memory-details').innerHTML, /回答偏好：详细/);
  const clearing = h.clear();
  assert.equal(h.requests.length, 1);
  assert.equal(h.requests[0].url, '/api/conversations/A%2F%E5%B8%A6%E7%A9%BA%20%E6%A0%BC/memory');
  assert.equal(h.requests[0].options.method, 'DELETE');
  assert.equal(h.element('memory-clear').disabled, true);
  assert.equal(h.element('memory-notice').textContent, '正在清空…');
  h.respond(0, {current_topic: null, pending_clarification: null, recent_topics: [], preferences: {}, last_instruments: []});
  await clearing;
  assert.equal(h.element('memory-summary').textContent, '从当前话题开始记录');
  assert.equal(h.element('memory-details').innerHTML, '<p>暂无需要延续的话题。</p>');
  assert.equal(h.element('memory-notice').textContent, '已清空，下一条消息将重新接续话题。');
  assert.equal(h.element('memory-clear').disabled, false);
  assert.deepEqual(h.refreshes, [{force: true, conversationId: 'A/带空 格'}]);
  console.log('PASS clear uses encoded conversation DELETE, clears topic and refreshes the same session');
}

{
  const h = harness();
  h.update('A', {current_topic: {label: 'A话题', market: 'A股'}});
  const clearing = h.clear();
  h.element('conversation-memory').open = true;
  h.update('B', {current_topic: {label: 'B话题', market: '港股'}});
  assert.equal(h.element('conversation-memory').open, false);
  assert.equal(h.element('memory-notice').textContent, '');
  h.respond(0, {});
  await clearing;
  assert.equal(h.element('memory-summary').textContent, '港股 · B话题');
  assert.match(h.element('memory-details').innerHTML, /B话题/);
  assert.equal(h.element('memory-notice').textContent, '');
  assert.equal(h.element('memory-clear').disabled, false);
  assert.deepEqual(h.refreshes, []);
  console.log('PASS late A clear cannot change B memory, show A notice or refresh B');
}

{
  const h = harness();
  h.update('A', {current_topic: {label: '原A话题'}});
  const clearing = h.clear();
  h.update('B', {current_topic: {label: 'B话题'}});
  h.update('A', {current_topic: {label: '再次进入A的新话题'}});
  h.respond(0, {});
  await clearing;
  assert.equal(h.element('memory-summary').textContent, '再次进入A的新话题');
  assert.equal(h.element('memory-notice').textContent, '');
  assert.deepEqual(h.refreshes, []);
  console.log('PASS selection version rejects a response from an earlier visit to the same conversation');
}

{
  const h = harness();
  h.update('A', {current_topic: {label: 'A话题'}});
  const clearing = h.clear();
  h.update('B', {current_topic: {label: 'B话题'}});
  h.requests[0].reject(new Error('A请求失败'));
  await clearing;
  assert.equal(h.element('memory-summary').textContent, 'B话题');
  assert.equal(h.element('memory-notice').textContent, '');
  assert.deepEqual(h.refreshes, []);
  console.log('PASS errors from a departed conversation cannot surface in the current session');
}

{
  const h = harness();
  h.update(null, null);
  assert.equal(h.element('conversation-memory').hidden, true);
  assert.equal(h.element('memory-clear').disabled, true);
  await h.clear();
  h.update('A', {current_topic: {label: 'A话题'}});
  h.busy(true);
  assert.equal(h.element('memory-clear').disabled, true);
  await h.clear();
  assert.equal(h.requests.length, 0);
  h.busy(false);
  assert.equal(h.element('memory-clear').disabled, false);
  const clearing = h.clear();
  h.busy(true);
  h.respond(0, {});
  await clearing;
  assert.equal(h.element('memory-clear').disabled, true);
  h.busy(false);
  assert.equal(h.element('memory-clear').disabled, false);
  console.log('PASS busy or unselected sessions cannot delete, including busy changes during clearing');
}

{
  const h = harness();
  h.update('A', {current_topic: {label: '仍在的话题'}});
  const clearing = h.clear();
  await h.clear();
  assert.equal(h.requests.length, 1);
  h.respond(0, {}, {ok: false, json: async () => ({detail: '暂时无法清空 <img src=x>'})});
  await clearing;
  assert.equal(h.element('memory-summary').textContent, '仍在的话题');
  assert.equal(h.element('memory-notice').textContent, '暂时无法清空 <img src=x>');
  assert.equal(h.element('memory-notice').innerHTML, '');
  assert.equal(h.element('memory-clear').disabled, false);
  assert.deepEqual(h.refreshes, []);
  console.log('PASS duplicate clears are suppressed and current-session errors use text without losing memory');
}

console.log('7 frontend memory regressions passed.');
