/** Frontend regression fixtures. Uses Node only; never connects to a server or model. */
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const source = fs
  .readFileSync(new URL("../app/web/chat.js", import.meta.url), "utf8")
  .replace(/\(async function init\(\)[\s\S]*$/, "");
function harness() {
  const elements = new Map();
  const storage = new Map();
  const timers = new Map();
  let timerId = 0;
  let uuid = 0;
  function element(id) {
    if (!elements.has(id))
      elements.set(id, {
        id,
        value: "",
        innerHTML: "",
        textContent: "",
        hidden: false,
        disabled: false,
        style: {},
        files: [],
        scrollHeight: 500,
        scrollTop: 500,
        clientHeight: 500,
        classList: { add() {}, remove() {} },
        listeners: new Map(),
        addEventListener(type, fn) {
          this.listeners.set(type, fn);
        },
        querySelectorAll() {
          return [];
        },
        focus() {},
      });
    return elements.get(id);
  }
  const context = vm.createContext({
    document: {
      getElementById: element,
      querySelectorAll() {
        return [];
      },
      addEventListener() {},
    },
    Intl,
    URL,
    URLSearchParams,
    Date,
    Math,
    console,
    crypto: { randomUUID: () => `fixture-request-${++uuid}` },
    localStorage: {
      getItem: (key) => storage.get(key) || null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
    history: { replaceState() {} },
    location: { search: "" },
    setInterval(fn) {
      const id = ++timerId;
      timers.set(id, fn);
      return id;
    },
    clearInterval(id) {
      timers.delete(id);
    },
    setTimeout() {},
    fetch() {
      throw new Error("Real network access is forbidden in frontend fixtures");
    },
  });
  vm.runInContext(source, context);
  const run = (code) => vm.runInContext(code, context);
  const apply = (id, messages = []) => {
    context.fixture = {
      conversation: { id, title: id, source_ids: [] },
      messages,
    };
    run("applyConversation(fixture,true)");
  };
  return {
    context,
    element,
    storage,
    timers,
    run,
    apply,
    uuidCalls: () => uuid,
  };
}
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}
const cases = [];
function test(name, fn) {
  cases.push([name, fn]);
}

test("opening a conversation blocks sends and binds the next message to the selected conversation", async () => {
  const h = harness();
  h.apply("A");
  const opening = deferred();
  h.context.responseB = opening.promise;
  h.context.posts = [];
  h.run(
    `api=async(path,opts)=>{if(opts?.method==='POST'){posts.push(path);return {conversation_id:'B',user_message_id:1,message_id:2,job_id:'JB',status:'succeeded'};}if(path==='/api/conversations/B')return responseB;if(path==='/api/conversations')return {conversations:[]};throw new Error(path);}`,
  );
  const switching = h.run("openConversation('B')");
  assert.equal(h.run("state.opening"), true);
  assert.equal(h.element("chat-input").disabled, true);
  h.element("chat-input").value = "为什么";
  await h.run("sendMessage()");
  assert.equal(h.context.posts.length, 0);
  opening.resolve({ conversation: { id: "B", source_ids: [] }, messages: [] });
  await switching;
  assert.equal(h.run("conversationId()"), "B");
  assert.equal(h.run("state.opening"), false);
  await h.run("sendMessage()");
  assert.deepEqual(h.context.posts, ["/api/conversations/B/messages"]);
});

test("latest selection wins when conversation GET responses arrive out of order", async () => {
  const h = harness();
  h.apply("A");
  const b = deferred(),
    c = deferred();
  h.context.b = b.promise;
  h.context.c = c.promise;
  h.run("api=async(path)=>path.endsWith('/B')?b:c;");
  const first = h.run("openConversation('B')");
  const second = h.run("openConversation('C')");
  c.resolve({ conversation: { id: "C", source_ids: [] }, messages: [] });
  await second;
  b.resolve({ conversation: { id: "B", source_ids: [] }, messages: [] });
  await first;
  assert.equal(h.run("conversationId()"), "C");
  assert.equal(h.run("state.opening"), false);
});

test("failed navigation restores send controls and keeps the original conversation", async () => {
  const h = harness();
  h.apply("A");
  h.run("api=async()=>{throw new Error('offline');};");
  await h.run("openConversation('B')");
  assert.equal(h.run("conversationId()"), "A");
  assert.equal(h.run("state.opening"), false);
  assert.equal(h.element("chat-input").disabled, false);
  assert.ok(h.element("conversation-error").textContent.includes("offline"));
});

test("late POST success cannot append an A message to a newly selected B conversation", async () => {
  const h = harness();
  h.apply("A");
  const response = deferred();
  h.context.postResponse = response.promise;
  h.context.posts = [];
  h.run(
    `api=async(path,opts)=>{if(opts?.method==='POST'){posts.push(path);return postResponse;}throw new Error('Unexpected stale follow-up '+path);};`,
  );
  h.element("chat-input").value = "给A的消息";
  const sending = h.run("sendMessage()");
  // Defense in depth: simulate a navigation/state replacement even though normal UI prevents it during POST.
  h.apply("B", [{ id: 20, role: "user", content: "B原有内容" }]);
  response.resolve({
    conversation_id: "A",
    user_message_id: 1,
    message_id: 2,
    job_id: "JA",
    status: "waiting",
  });
  await sending;
  assert.equal(h.run("conversationId()"), "B");
  assert.equal(h.run("state.messages.length"), 1);
  assert.equal(h.run("state.messages[0].content"), "B原有内容");
  assert.ok(!h.element("messages").innerHTML.includes("给A的消息"));
  assert.deepEqual(h.context.posts, ["/api/conversations/A/messages"]);
});

test("short messages, pending guard and unchanged-draft retries preserve idempotency", async () => {
  const h = harness();
  h.apply("A");
  h.context.posts = [];
  h.run(
    `api=async(path,opts)=>{if(opts?.method==='POST'){posts.push(JSON.parse(opts.body));throw new Error('connection lost');}throw new Error(path);};`,
  );
  h.element("chat-input").value = "半年";
  await h.run("sendMessage()");
  assert.equal(h.context.posts[0].content, "半年");
  assert.equal(h.uuidCalls(), 1);
  h.run(
    `api=async(path,opts)=>{if(opts?.method==='POST'){posts.push(JSON.parse(opts.body));return {conversation_id:'A',user_message_id:1,message_id:2,job_id:'JA',status:'running',deduplicated:true};}if(path==='/api/conversations')return {conversations:[]};return {conversation:{id:'A',source_ids:[]},messages:[{id:1,role:'user',content:'半年',client_request_id:posts[0].request_id},{id:2,role:'assistant',content:'',job:{id:'JA',status:'running'},payload:{}}]};};`,
  );
  h.element("chat-input").value = "半年";
  await h.run("sendMessage()");
  assert.equal(h.context.posts[0].request_id, h.context.posts[1].request_id);
  assert.equal(h.uuidCalls(), 1);
  h.element("chat-input").value = "为什么";
  await h.run("sendMessage()");
  assert.equal(h.context.posts.length, 2);
  assert.equal(h.element("send-btn").disabled, true);
});

test("research cards show actual conclusions and separate deterministic and semantic warnings", () => {
  const h = harness();
  h.context.research = {
    job_id: "Jresearch",
    status: "succeeded",
    question: "研究",
    summary: "<script>alert(1)</script> 收入上升，利润下降。",
    verification: {
      all_checks_passed: false,
      semantic_review: {
        status: "partial",
        insufficient: 2,
        contradicts: 1,
        unreviewed: 3,
      },
    },
    missing: ["缺少现金流材料"],
    limitations: ["无法确认季度口径"],
  };
  const html = h.run("researchHtml(research)");
  assert.ok(html.includes("收入上升，利润下降"));
  assert.ok(!html.includes("<script>"));
  for (const text of [
    "尚未全部通过",
    "证据矛盾 1 项",
    "证据不足 2 项",
    "未复核 3 项",
    "缺少现金流材料",
    "无法确认季度口径",
  ])
    assert.ok(html.includes(text), text);
  assert.ok(html.includes("/research?job=Jresearch"));
});

test("background research remains cancellable after the parent answer completes", async () => {
  const h = harness();
  h.apply("A", [
    {
      id: 1,
      role: "assistant",
      content: "研究已开始",
      job: { id: "Jparent", status: "succeeded" },
      payload: {
        research_jobs: [
          { job_id: "Jchild", status: "running", question: "深入研究" },
        ],
      },
    },
  ]);
  assert.ok(
    h.element("messages").innerHTML.includes('data-cancel-job="Jchild"'),
  );
  assert.ok(h.element("messages").innerHTML.includes("取消研究"));
  assert.equal(h.run("pendingMessages().length"), 0);
  assert.equal(h.run("hasPending()"), true);
  h.context.paths = [];
  h.run(
    `api=async(path,opts)=>{paths.push(path);if(opts?.method==='POST')return {status:'cancelling'};return {conversation:{id:'A',source_ids:[]},messages:[]};};`,
  );
  await h.run("cancelJob('Jchild')");
  assert.equal(h.context.paths[0], "/api/jobs/Jchild/cancel");
});

test("safe Markdown links handle query strings and balanced parentheses; unsafe schemes stay literal", () => {
  const h = harness();
  h.context.linkText =
    "[新闻](https://news.example/story_(one)?a=1&b=2) [<img src=x>](https://safe.example) [危险](javascript:alert(1)) [数据](data:text/html,x) [登录](https://user:pass@example.com) <script>alert(1)</script>";
  const html = h.run("textHtml(linkText)");
  assert.ok(
    html.includes('href="https://news.example/story_(one)?a=1&amp;b=2"'),
  );
  assert.ok(html.includes('target="_blank" rel="noopener noreferrer"'));
  assert.ok(!html.includes("<img"));
  assert.ok(!html.includes("<script>"));
  assert.ok(!html.includes('href="javascript:'));
  assert.ok(!html.includes('href="data:'));
  assert.ok(!html.includes('href="https://user:pass'));
  assert.ok(html.includes("[危险](javascript:alert(1))"));
});

test("simple GFM tables render escaped cells, safe links and horizontal scrolling", () => {
  const h = harness();
  h.context.tableText =
    "| 标的 | 价格 | 来源 |\n| :--- | ---: | --- |\n| <img src=x onerror=alert(1)> | **123.45** | [来源](https://quote.example?q=1&v=2) |\n| 安全\\|文本 | `<script>x</script>` | [危险](javascript:alert(1)) |\n\n后续解释";
  const html = h.run("textHtml(tableText)");
  assert.ok(html.includes('class="message-table-scroll"'));
  assert.ok(html.includes("<table>"));
  assert.ok(html.includes("<thead>"));
  assert.ok(html.includes("align-right"));
  assert.ok(html.includes("<strong>123.45</strong>"));
  assert.ok(html.includes("安全|文本"));
  assert.ok(html.includes("后续解释"));
  assert.ok(html.includes('href="https://quote.example/?q=1&amp;v=2"'));
  assert.ok(!html.includes("<img"));
  assert.ok(!html.includes("<script>"));
  assert.ok(!html.includes('href="javascript:'));
});

test("quotes preserve source time, percent units and disclosed NAV while user timestamps use Shanghai", () => {
  const h = harness();
  assert.ok(h.run("userTime('2026-10-14T01:00:00Z')").includes("09:00"));
  assert.equal(h.run("marketTime('2026-10-13')"), "2026-10-13");
  const html = h.run(
    "quoteHtml({name:'基金',kind:'disclosed_nav',asset_type:'fund',value:1.2345,unit:'元/份',as_of:'2026-10-13',change_percent:1.25,source_url:'javascript:alert(1)'})",
  );
  assert.ok(html.includes("已披露单位净值"));
  assert.ok(html.includes("净值所属日期"));
  assert.ok(html.includes("1.25%"));
  assert.ok(!html.includes("125.00%"));
  assert.ok(!html.includes('href="javascript:'));
  const unknown = h.run(
    "quoteHtml({kind:'price',value:100,as_of:null,fetched_at:'2026-10-14T01:00:00Z'})",
  );
  assert.ok(unknown.includes("来源未提供行情时刻"));
  assert.ok(unknown.includes("采集："));
  const us = h.run(
    "quoteHtml({name:'英伟达',code:'NVDA',kind:'price',asset_type:'stock',market:'US',unit:'USD',value:150.49,as_of:'2026-11-27T13:00:00-05:00',freshness_note:'此前交易日的公开行情快照。'})",
  );
  assert.ok(us.includes("美股 · 股票"));
  assert.ok(us.includes("USD"));
  assert.ok(us.includes("2026-11-27 13:00:00-05:00"));
  assert.ok(us.includes("此前交易日"));
});

for (const [name, fn] of cases) {
  try {
    await fn();
    console.log(`PASS ${name}`);
  } catch (error) {
    console.error(`FAIL ${name}`);
    throw error;
  }
}
console.log(`${cases.length} frontend chat regressions passed.`);
