/** Single persistent workspace and read-only historical records. Offline DOM fixtures. */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const html = fs.readFileSync(new URL('../app/web/index.html', import.meta.url), 'utf8');
const source = fs.readFileSync(new URL('../app/web/chat.js', import.meta.url), 'utf8');
const ids = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map((match) => match[1]));

function harness({init = false, search = '', storage = new Map(), route} = {}) {
  const elements = new Map(), requests = [], urls = [], dispatched = [];
  let uuid = 0;
  function element(id) {
    // Unlike permissive DOM fakes, a removed page element must actually return null.
    if (!ids.has(id)) return null;
    if (!elements.has(id)) {
      const listeners = new Map(), classes = new Set();
      elements.set(id, {id, value: '', innerHTML: '', textContent: '', disabled: false,
        hidden: ['history-modal', 'sidebar-shade', 'failed-send', 'conversation-error'].includes(id),
        style: {}, files: [], scrollHeight: 500, scrollTop: 500, clientHeight: 500,
        classList: {add(value) {classes.add(value);}, remove(value) {classes.delete(value);}},
        addEventListener(type, fn) {listeners.set(type, fn);},
        querySelectorAll() {return [];}, focus() {},
        click(extra = {}) {return listeners.get('click')?.({target: this, ...extra});},
      });
    }
    return elements.get(id);
  }
  const context = vm.createContext({Intl, URL, URLSearchParams, Date, Math, console,
    crypto: {randomUUID: () => `workspace-request-${++uuid}`},
    document: {getElementById: element, querySelectorAll() {return [];}, addEventListener() {},
      dispatchEvent(event) {dispatched.push(event);}},
    CustomEvent: class {constructor(type, options) {this.type = type; this.detail = options.detail;}},
    localStorage: {getItem: (key) => storage.get(key) || null,
      setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key)},
    history: {replaceState(_state, _title, url) {urls.push(url);}},
    location: {search},
    setInterval() {return 1;}, clearInterval() {}, setTimeout() {},
    fetch: async (path, opts = {}) => {
      const request = {path, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null};
      requests.push(request);
      if (!route) throw new Error(`Real network access is forbidden: ${path}`);
      const data = await route(request);
      return {ok: true, json: async () => data};
    },
  });
  vm.runInContext(init ? source.replace('(async function init() {', 'globalThis.fixtureInit = (async function init() {')
    : source.replace(/\(async function init\(\)[\s\S]*$/, ''), context);
  const run = (code) => vm.runInContext(code, context);
  return {context, element, run, requests, storage, urls, dispatched,
    setApi(fn) {context.fixtureApi = fn; run('api = fixtureApi');},
    async workspace(messages = []) {
      this.setApi(async () => workspaceResponse(messages));
      assert.equal(await run('bootstrapWorkspace()'), true);
    },
  };
}

function workspaceResponse(messages = []) {
  return {conversation: {id: 'PRIMARY', title: '历史上留下的标题', source_ids: ['S-main']}, messages,
    investor_profile: {marker: 'main-profile'}, conversation_memory: {marker: 'main-memory'},
    workspace: {mode: 'single_primary', conversation_id: 'PRIMARY'}};
}
function oldResponse(id, content = `旧记录 ${id}`) {
  return {conversation: {id, title: `历史 ${id}`, source_ids: ['S-old']},
    messages: [{id: 91, role: 'assistant', content, created_at: '2026-10-15T11:00:00Z'}],
    investor_profile: {marker: 'old-profile'}, conversation_memory: {marker: 'old-memory'}};
}
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => {resolve = yes; reject = no;});
  return {promise, resolve, reject};
}
const cases = [];
const test = (name, fn) => cases.push([name, fn]);

test('the page exposes one main conversation, research tasks and a separate read-only archive', () => {
  assert.ok(ids.has('main-workspace-btn'));
  assert.ok(ids.has('research-task-list'));
  assert.ok(ids.has('history-btn'));
  assert.ok(ids.has('history-modal'));
  assert.ok(ids.has('home-investing'));
  assert.doesNotMatch(html, /href="\/research"/);
  assert.ok(!ids.has('new-chat-btn'));
  assert.ok(!ids.has('conversation-list'));
  const archive = html.slice(html.indexOf('<div id="history-modal"'), html.indexOf('<script src='));
  assert.match(archive, /只读查看/);
  assert.doesNotMatch(archive, /<form|<textarea|type="submit"/);
  harness(); // Event bindings must not dereference a button removed from the real HTML.
});

test('an old URL is only a preferred migration ID; the server primary owns messages, memory and reloads', async () => {
  const storage = new Map([['financial-assistant-conversation', 'CACHED-OLD']]);
  const route = async ({path}) => {
    if (path === '/api/sources') return {sources: []};
    if (path === '/api/config') return {};
    if (path === '/api/workspace/conversation') return workspaceResponse([{id: 1, role: 'user', content: '主对话内容'}]);
    if (path === '/api/conversations') return {conversations: [{id: 'PRIMARY'}, {id: 'URL-OLD', title: '只读旧记录'}]};
    if (path === '/api/conversations/URL-OLD') return oldResponse('URL-OLD');
    throw new Error(path);
  };
  const h = harness({init: true, search: '?conversation=URL-OLD', storage, route});
  await h.context.fixtureInit;
  const binding = h.requests.find((item) => item.path === '/api/workspace/conversation');
  assert.equal(binding.method, 'POST');
  assert.deepEqual(binding.body, {preferred_conversation_id: 'URL-OLD'});
  assert.equal(h.run('conversationId()'), 'PRIMARY');
  assert.equal(h.element('conversation-title').textContent, '主对话');
  assert.equal(h.run('state.messages[0].content'), '主对话内容');
  assert.match(h.element('history-content').innerHTML, /旧记录 URL-OLD/);
  assert.equal(storage.get('financial-assistant-conversation'), 'PRIMARY');
  assert.equal(h.urls.at(-1), '/');
  assert.equal(h.dispatched.filter((item) => item.type === 'finance-memory-update').at(-1).detail.conversationId, 'PRIMARY');
  assert.ok(!h.requests.some((item) => item.method === 'POST' && item.path === '/api/conversations'));

  const reloaded = harness({init: true, storage, route});
  await reloaded.context.fixtureInit;
  assert.equal(reloaded.run('conversationId()'), 'PRIMARY');
  assert.deepEqual(reloaded.requests.find((item) => item.path === '/api/workspace/conversation').body,
    {preferred_conversation_id: 'PRIMARY'});
  assert.ok(!reloaded.requests.some((item) => item.path === '/api/conversations/URL-OLD'));
});

test('failed primary loading disables sending, retries the primary API and never creates a normal conversation', async () => {
  const h = harness();
  const paths = [];
  let available = false;
  h.setApi(async (path, options) => {
    paths.push([path, options?.method]);
    if (path !== '/api/workspace/conversation') throw new Error(`Unexpected API ${path}`);
    if (!available) throw new Error('offline');
    return workspaceResponse();
  });
  h.element('chat-input').value = '创新药怎么样';
  assert.equal(await h.run('bootstrapWorkspace()'), false);
  assert.equal(h.run('conversationId()'), undefined);
  assert.equal(h.element('send-btn').disabled, true);
  assert.match(h.element('conversation-error').textContent, /主对话暂未加载/);
  // Even a direct invocation of the composer must use the primary resolver and keep the draft.
  await h.run('sendMessage()');
  assert.equal(h.element('chat-input').value, '创新药怎么样');
  available = true;
  assert.equal(await h.run('bootstrapWorkspace()'), true);
  assert.equal(h.run('conversationId()'), 'PRIMARY');
  assert.equal(h.element('send-btn').disabled, false);
  assert.ok(paths.length >= 3);
  assert.ok(paths.every(([path, method]) => path === '/api/workspace/conversation' && method === 'POST'));
});

test('invalid workspace bindings cannot unlock sending or adopt an unrelated conversation', async () => {
  const h = harness();
  h.element('chat-input').value = '你好';
  h.setApi(async () => ({...workspaceResponse(), workspace: {mode: 'single_primary', conversation_id: 'OTHER'}}));
  assert.equal(await h.run('bootstrapWorkspace()'), false);
  assert.equal(h.run('conversationId()'), undefined);
  assert.equal(h.element('send-btn').disabled, true);
  assert.match(h.element('conversation-error').textContent, /绑定信息不完整/);
});

test('main navigation refreshes the same primary and direct old-data application cannot replace it', async () => {
  const h = harness();
  await h.workspace([{id: 1, role: 'user', content: '主内容'}]);
  h.context.oldData = oldResponse('OLD');
  h.run('applyConversation(oldData, true)');
  assert.equal(h.run('conversationId()'), 'PRIMARY');
  assert.equal(h.run('state.messages[0].content'), '主内容');
  const paths = [];
  h.setApi(async (path) => {paths.push(path); return workspaceResponse();});
  await h.element('main-workspace-btn').click();
  // The event does not return the async bootstrap promise; let its continuation settle.
  await Promise.resolve();
  assert.deepEqual(paths, ['/api/workspace/conversation']);
  assert.equal(h.run('conversationId()'), 'PRIMARY');
  assert.equal(h.element('history-modal').hidden, true);
});

test('historical reading keeps the primary messages, selected sources and profile/memory bindings', async () => {
  const h = harness();
  await h.workspace([{id: 1, role: 'user', content: '主内容'}]);
  const initialEvents = h.dispatched.length;
  h.setApi(async (path) => path === '/api/conversations'
    ? {conversations: [{id: 'PRIMARY', title: '主'}, {id: 'OLD', title: '旧记录'}]}
    : oldResponse('OLD'));
  await h.run("openHistory('OLD')");
  assert.equal(h.run('conversationId()'), 'PRIMARY');
  assert.equal(h.run('state.messages[0].content'), '主内容');
  assert.deepEqual(JSON.parse(h.run('JSON.stringify([...state.selected])')), ['S-main']);
  assert.equal(h.dispatched.length, initialEvents);
  assert.match(h.element('history-content').innerHTML, /旧记录 OLD/);
  assert.doesNotMatch(h.element('history-list').innerHTML, /data-history-id="PRIMARY"/);
  h.run('closeHistory()');
  assert.equal(h.run('conversationId()'), 'PRIMARY');
  assert.equal(h.element('history-modal').hidden, true);
});

test('a send invoked while inspecting history remains bound to the primary', async () => {
  const h = harness();
  await h.workspace();
  const posts = [];
  h.setApi(async (path, options) => {
    if (options?.method === 'POST') {
      posts.push(path);
      return {conversation_id: 'PRIMARY', user_message_id: 1, message_id: 2, job_id: 'J-main', status: 'succeeded'};
    }
    if (path === '/api/conversations') return {conversations: [{id: 'OLD'}]};
    if (path === '/api/conversations/OLD') return oldResponse('OLD');
    if (path === '/api/conversations/PRIMARY') return workspaceResponse();
    throw new Error(path);
  });
  await h.run("openHistory('OLD')");
  h.element('chat-input').value = '那创新药呢';
  await h.run('sendMessage()');
  assert.deepEqual(posts, ['/api/conversations/PRIMARY/messages']);
  assert.equal(h.run('conversationId()'), 'PRIMARY');
});

test('late historical detail cannot replace a newer selection, including a return to the same ID', async () => {
  const h = harness();
  await h.workspace();
  h.element('history-modal').hidden = false;
  const a = deferred(), b = deferred(), again = deferred();
  let aCalls = 0;
  h.setApi((path) => path.endsWith('/A') ? (++aCalls === 1 ? a.promise : again.promise) : b.promise);
  const first = h.run("showHistoricalConversation('A')");
  const second = h.run("showHistoricalConversation('B')");
  b.resolve(oldResponse('B', 'B 的新内容'));
  await second;
  const third = h.run("showHistoricalConversation('A')");
  again.resolve(oldResponse('A', 'A 的第二次内容'));
  await third;
  a.resolve(oldResponse('A', 'A 的过期内容'));
  await first;
  assert.match(h.element('history-content').innerHTML, /A 的第二次内容/);
  assert.doesNotMatch(h.element('history-content').innerHTML, /过期|B 的新内容/);
  assert.equal(h.run('conversationId()'), 'PRIMARY');
});

test('closing history ignores both late lists and late detail errors without reopening the archive', async () => {
  const h = harness();
  await h.workspace();
  const list = deferred();
  h.setApi(() => list.promise);
  const opening = h.run('openHistory()');
  h.run('closeHistory()');
  list.resolve({conversations: [{id: 'LATE', title: '不可见迟到列表'}]});
  await opening;
  assert.equal(h.element('history-modal').hidden, true);
  assert.doesNotMatch(h.element('history-list').innerHTML, /不可见迟到列表/);
  const detail = deferred();
  h.setApi(() => detail.promise);
  h.element('history-modal').hidden = false;
  const loading = h.run("showHistoricalConversation('A')");
  h.run('closeHistory()');
  detail.reject(new Error('旧请求失败不得显示'));
  await loading;
  assert.equal(h.element('history-modal').hidden, true);
  assert.doesNotMatch(h.element('history-content').innerHTML, /旧请求失败不得显示/);
  assert.equal(h.run('conversationId()'), 'PRIMARY');
});

test('history escapes hostile titles and content, filters unsafe links, and exposes no chat/task actions', async () => {
  const h = harness();
  await h.workspace();
  const maliciousId = 'OLD\" onclick=\"evil()';
  const record = oldResponse(maliciousId, '<script>evil()</script> [坏链接](javascript:alert(1))');
  record.conversation.title = '<img src=x onerror=evil()>';
  record.messages[0].job = {id: 'J-old', status: 'failed'};
  record.messages[0].payload = {suggestions: ['旧的推荐操作'],
    quotes: [{name: '<svg onload=evil()>', value: 100, kind: 'price', source_url: 'javascript:evil()'}],
    research_jobs: [{job_id: 'J/old?x="', status: 'running', question: '旧研究'}]};
  const paths = [];
  h.setApi(async (path) => {
    paths.push(path);
    return path === '/api/conversations'
      ? {conversations: [{id: maliciousId, title: '<img src=x onerror=evil()>'}]} : record;
  });
  h.context.historyId = maliciousId;
  await h.run('openHistory(historyId)');
  const list = h.element('history-list').innerHTML, detail = h.element('history-content').innerHTML;
  assert.match(list, /&lt;img/);
  assert.match(list, /OLD&quot; onclick=&quot;evil/);
  assert.doesNotMatch(list, /<img|data-history-id="OLD"/);
  assert.match(detail, /&lt;script&gt;|&lt;img/);
  assert.match(detail, /历史快照/);
  assert.doesNotMatch(detail, /<script|<img|<svg|href="javascript:|data-cancel-job|data-retry-message|data-suggestion|<form|<textarea/);
  assert.ok(detail.includes('/research?job=J%2Fold%3Fx%3D%22'));
  assert.equal(paths.at(-1), `/api/conversations/${encodeURIComponent(maliciousId)}`);
});

test('a mismatched history response is rejected and the current record stays read-only', async () => {
  const h = harness();
  await h.workspace();
  h.element('history-modal').hidden = false;
  h.setApi(async () => oldResponse('UNRELATED', '不得显示的别条记录'));
  await h.run("showHistoricalConversation('REQUESTED')");
  assert.match(h.element('history-content').innerHTML, /历史记录不匹配/);
  assert.doesNotMatch(h.element('history-content').innerHTML, /不得显示/);
  assert.equal(h.run('conversationId()'), 'PRIMARY');
});

test('the research sidebar contains only jobs from the primary and safely encodes record links', async () => {
  const h = harness();
  await h.workspace();
  assert.equal(h.element('research-tasks').hidden, true);
  await h.workspace([{id: 1, role: 'assistant', content: '已开始', payload: {research_jobs: [
    {job_id: 'J-main/"?', question: '<img src=x> 主研究', status: 'running'},
  ]}}]);
  h.setApi(async () => ({conversations: [{id: 'OLD', title: '不应成为侧栏导航'}]}));
  await h.run('loadConversations()');
  const rendered = h.element('research-task-list').innerHTML;
  assert.equal(h.element('research-tasks').hidden, false);
  assert.match(rendered, /主研究/);
  assert.match(rendered, /&lt;img/);
  assert.ok(rendered.includes('/research?job=J-main%2F%22%3F'));
  assert.doesNotMatch(rendered, /<img|不应成为侧栏导航/);
});

test('account advice links to the local account and opens an unsent draft without overwriting typed input', async () => {
  const h = harness();
  await h.workspace();
  assert.equal(h.run('inlineMarkdown("[我的账户](/portfolio)")'), '<a href="/portfolio">我的账户</a>');
  assert.doesNotMatch(h.run('inlineMarkdown("[账户](//example.com/portfolio)")'), /<a /);
  assert.equal(h.run('draftPortfolioQuestion()'), true);
  assert.match(h.element('chat-input').value, /账户.*建议.*依据/);
  h.element('chat-input').value = '我已写了一条问题';
  assert.equal(h.run('draftPortfolioQuestion()'), false);
  assert.equal(h.element('chat-input').value, '我已写了一条问题');
  assert.equal(h.requests.length, 0);
});

for (const [name, fn] of cases) {
  try {await fn(); console.log(`PASS ${name}`);}
  catch (error) {console.error(`FAIL ${name}`); throw error;}
}
console.log(`${cases.length} frontend workspace regressions passed.`);
