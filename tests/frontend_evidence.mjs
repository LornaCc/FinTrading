/** Evidence links and late task responses. Offline browser fixtures; no model/network. */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../app/web/app.js', import.meta.url), 'utf8')
  .split('$("upload-btn").addEventListener')[0];
function harness() {
  const elements = new Map();
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, {hidden: true, textContent: '', innerHTML: '',
      querySelectorAll: () => [], addEventListener() {}, parentNode: {insertBefore() {}}});
    return elements.get(id);
  };
  const context = vm.createContext({document: {getElementById: element, createElement: () => element('new')},
    console, URL, URLSearchParams, setInterval() {}, clearInterval() {}, alert(message) {throw new Error(message);},
    fetch() {throw new Error('No network allowed');}});
  vm.runInContext(source, context);
  return {context, element, run: (code) => vm.runInContext(code, context)};
}

{
  const h = harness();
  const html = h.run(`renderCitations({claim_ids:['revenue']}, {claims:new Map([['revenue', {
    claim_id:'revenue', fact_id:'F100', calc_id:'C20', data_id:'Dsource'}]])})`);
  assert.match(html, /data-fact-id="F100"/);
  assert.match(html, /data-calc-id="C20"/);
  assert.match(html, /data-data-id="Dsource"/);
  assert.match(html, /data-claim-id="revenue"/);
  assert.doesNotMatch(h.run(`factChip('<img src=x onerror=1>')`), /<img/);
  console.log('PASS shared claim links resolve to real fact, calculation and data IDs with escaped labels');
}
{
  const h = harness();
  const html = h.run(`semanticReviewHtml({status:'partial',review_scope:'all_visible_claims',checks:[
    {where:'summary',finding_index:1,status:'insufficient',reason:'摘要数字缺少依据'}],missing_indices:[2]})`);
  assert.match(html, /summary/);
  assert.match(html, /摘要、发现、表格/);
  assert.match(html, /尚未复核的项目/);
  assert.match(html, /部分完成/);
  console.log('PASS all-visible review locations and unreviewed items remain explicit');
}
{
  const h = harness();
  let resolve;
  h.context.response = new Promise((yes) => {resolve = yes;});
  h.run(`state.jobId='JA'; api=async()=>response;`);
  const opening = h.run(`showFact('FA')`);
  h.run(`state.jobId='JB'`);
  resolve({fact: {entity:'A', metric:'收入'}, current_check:{status:'verified'}});
  await opening;
  assert.equal(h.element('modal').hidden, true);
  assert.equal(h.element('modal-title').textContent, '');
  console.log('PASS late fact lookup cannot open evidence inside a different task');
}
{
  const h = harness();
  const text = h.run(`chunkEvidenceText({page:9,text:'营业收入 | 407,149,600',metadata:{format:'pdf',
    tables:[{structure_status:'unknown'}],warnings:['multiple_column_text_order_not_resolved']}})`);
  assert.match(text, /物理第 9 页/);
  assert.match(text, /印刷页码/);
  assert.match(text, /行列关系存在歧义/);
  assert.match(text, /未完整识别/);
  assert.match(text, /407,149,600/);
  console.log('PASS PDF evidence preserves physical page, original text and parsing limits');
}
{
  const h = harness();
  let resolve;
  h.context.response = new Promise((yes) => {resolve = yes;});
  h.run(`state.jobId='JA'; api=async()=>response;`);
  const opening = h.run(`showChunk('SA', 1)`);
  h.run(`state.jobId='JB'`);
  resolve({chunk:{source_name:'A',text:'Old PDF evidence'}});
  await opening;
  assert.equal(h.element('modal').hidden, true);
  console.log('PASS late PDF chunk lookup cannot open evidence in a different task');
}
console.log('5 frontend evidence regressions passed.');
