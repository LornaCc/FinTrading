/* Session references are visible and clearable; model text never writes this panel. */
(() => {
  const byId = (id) => document.getElementById(id);
  const panel = byId('conversation-memory');
  if (!panel) return;
  let conversationId = null, version = 0, disabled = false, clearing = false;
  const esc = (value) => String(value ?? '').replace(/[&<>"']/g,
    (char) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[char]));
  function controls() {byId('memory-clear').disabled = disabled || clearing || !conversationId;}
  function render(memory) {
    const topic = memory?.current_topic;
    const title = topic?.label || topic?.name || topic?.topic || topic?.subject || '';
    const market = topic?.market || '';
    byId('memory-summary').textContent = title ? [market, title].filter(Boolean).join(' · ')
      + (topic?.status === 'expired' ? '（已过期）' : '') : '从当前话题开始记录';
    const lines = [];
    if (title) lines.push((topic?.status === 'expired' ? '上次话题（已过期）：' : '当前话题：') + [market, title].filter(Boolean).join(' · '));
    const pending = memory?.pending_clarification;
    if (pending && pending.status !== 'expired') lines.push('待补充：' + (['market_scope', 'market'].includes(pending.slot) ? '市场口径'
      : pending.slot === 'instrument' ? '具体产品' : '上一轮问题'));
    const recent = (memory?.recent_topics || []).map((item) => item.label || item.name || item.topic || item.subject).filter(Boolean);
    if (recent.length) lines.push('最近聊过：' + [...new Set(recent)].join('、'));
    const length = memory?.preferences?.answer_length?.value;
    if (length) lines.push('回答偏好：' + (length === 'concise' ? '简洁' : '详细'));
    const instruments = (memory?.last_instruments || []).map((item) => item.name || item.instrument_id).filter(Boolean);
    if (instruments.length) lines.push('最近查询：' + instruments.join('、'));
    byId('memory-details').innerHTML = lines.length ? lines.map((line) => `<p>${esc(line)}</p>`).join('')
      : '<p>暂无需要延续的话题。</p>';
    controls();
  }
  document.addEventListener('finance-memory-update', ({detail}) => {
    if (conversationId !== detail.conversationId) {
      conversationId = detail.conversationId; version++; panel.open = false;
      byId('memory-notice').textContent = '';
    }
    panel.hidden = !conversationId; render(detail.memory);
  });
  document.addEventListener('finance-memory-controls', ({detail}) => {disabled = detail.disabled; controls();});
  byId('memory-clear').addEventListener('click', async () => {
    if (!conversationId || disabled || clearing) return;
    const selectedId = conversationId, selectedVersion = version;
    clearing = true; controls(); byId('memory-notice').textContent = '正在清空…';
    try {
      const response = await fetch(`/api/conversations/${encodeURIComponent(selectedId)}/memory`, {method: 'DELETE'});
      const data = await response.json();
      if (selectedId !== conversationId || selectedVersion !== version) return;
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '暂时无法清空');
      render(data.memory); byId('memory-notice').textContent = '已清空，下一条消息将重新接续话题。';
      if (typeof refreshConversation === 'function') await refreshConversation(true);
    } catch (error) {
      if (selectedId === conversationId && selectedVersion === version) byId('memory-notice').textContent = error.message;
    } finally {clearing = false; controls();}
  });
})();
