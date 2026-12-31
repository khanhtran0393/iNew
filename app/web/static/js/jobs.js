(() => {
  'use strict';
  const list = document.getElementById('jobs-list'), message = document.getElementById('jobs-message');
  const filter = document.getElementById('jobs-status');
  const pageSize = 50;
  let offset = 0, busy = false, total = 0, cursor = null, cursorKey = '', interval = null, delay = 3000;
  let jobs = [];
  const labels = {running:'Đang xử lý', queued:'Đang chờ', pending:'Đang chờ', processing:'Đang xử lý',
    rendering:'Đang xuất video', prepared:'Chờ mở Studio', done:'Hoàn tất', completed:'Hoàn tất', ready:'Sẵn sàng',
    failed:'Thất bại', interrupted:'Bị gián đoạn', cancelled:'Đã dừng', cancel_requested:'Đang dừng'};
  const active = new Set(['queued','pending','processing','running','rendering','cancel_requested']);
  function element(tag, text, className) {
    const node = document.createElement(tag); node.textContent = text || '';
    if (className) node.className = className; return node;
  }
  async function action(job, verb, button) {
    button.disabled = true;
    try {
      const response = await fetch(`/api/jobs/${encodeURIComponent(job.key)}/${verb}`, {method:'POST', headers:{Accept:'application/json'}});
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Thao tác chưa hoàn tất');
      message.textContent = data.message || 'Đã tiếp tục từ đầu ra được giữ lại. Mở Studio để kiểm tra.';
      await refresh({full:false});
    } catch (error) { message.textContent = error.message; }
    finally { button.disabled = false; }
  }
  function render() {
    const fragment = document.createDocumentFragment();
    for (const job of jobs) {
      const card = element('article', '', 'bg-white border rounded-2xl p-4');
      card.append(element('h2', `${job.title}${job.post_id ? ` · Bài ${job.post_id}` : ''}`, 'font-semibold'));
      const statusText = `${labels[job.status] || job.status} · ${job.created_label}`;
      card.append(element('p', statusText, 'text-sm text-gray-500 mt-1'));
      if (job.queue_position) card.append(element('p', `Vị trí trong hàng đợi: ${job.queue_position} · ${job.queue_depth} đang chờ`, 'text-sm text-indigo-700 mt-1'));
      if (active.has(job.status)) card.append(element('p', `Cập nhật gần nhất: ${job.updated_label || job.created_label}`, 'text-xs text-gray-500 mt-1'));
      if (job.current_status === 'output_unavailable') {
        card.append(element('p', 'Đã hoàn tất trong lịch sử · Đầu ra hiện không còn khả dụng', 'text-sm text-amber-700 mt-2'));
        card.append(element('p', job.availability_note, 'text-sm text-gray-500 mt-1'));
      }
      if (job.checkpoint) card.append(element('p', job.checkpoint, 'text-sm mt-2'));
      if (job.error) card.append(element('p', job.error, 'text-sm text-red-600 mt-2 break-words'));
      if (job.ownership === 'unknown' && active.has(job.status))
        card.append(element('p', 'Tác vụ cũ chưa có thông tin tiến trình. Kiểm tra tại trang gốc; hệ thống giữ nguyên trạng thái.', 'text-sm text-amber-700 mt-2'));
      const actions = element('div', '', 'flex flex-wrap gap-3 mt-3 text-sm');
      const open = element('a', job.kind === 'one_click' ? 'Mở Studio' : 'Xem tại trang gốc', 'text-blue-600 font-medium');
      open.href = job.detail_url; actions.append(open);
      for (const [enabled, verb, title] of [[job.can_cancel, 'cancel', 'Dừng'], [job.can_resume, 'resume', job.kind==='voice'?'Dựng lại bằng VieNeu':'Tiếp tục từ checkpoint']]) {
        if (!enabled) continue;
        const button = element('button', title, 'text-blue-600 font-medium'); button.type = 'button';
        button.addEventListener('click', () => action(job, verb, button)); actions.append(button);
      }
      card.append(actions); fragment.append(card);
    }
    if (!jobs.length) fragment.append(element('p', 'Chưa có tác vụ trong bộ lọc này.', 'text-gray-500'));
    list.replaceChildren(fragment);
    document.getElementById('jobs-count').textContent = `${total} tác vụ · ${queueDepth} đang chờ`;
    document.getElementById('jobs-previous').disabled = offset === 0;
    document.getElementById('jobs-next').disabled = offset + pageSize >= total;
  }
  let queueDepth = 0;
  function schedulePoll() {
    clearTimeout(interval);
    interval = setTimeout(() => { if (!document.hidden) refresh({full:false}); else schedulePoll(); }, delay);
  }
  async function refresh({full=true} = {}) {
    if (busy) return; busy = true;
    try {
      const params = new URLSearchParams({limit:String(pageSize), offset:String(offset)});
      if (filter.value) params.set('status', filter.value);
      if (!full && cursor !== null && offset === 0) {
        params.set('since', String(cursor)); if (cursorKey) params.set('since_key', cursorKey);
      }
      const response = await fetch(`/api/jobs?${params}`, {headers:{Accept:'application/json'}});
      if (!response.ok) throw new Error('Chưa tải được danh sách tác vụ. Hãy đăng nhập và thử lại.');
      const data = await response.json(); total = data.total; queueDepth = data.queue_depth || 0;
      if (!full && cursor !== null && offset === 0) {
        const byKey = new Map(jobs.map(job => [job.key, job]));
        for (const job of data.jobs) {
          if (filter.value && job.status !== filter.value) byKey.delete(job.key);
          else byKey.set(job.key, job);
        }
        jobs = [...byKey.values()].sort((a, b) => b.updated_at - a.updated_at || a.key.localeCompare(b.key)).slice(0, pageSize);
        delay = data.jobs.length || jobs.some(job => active.has(job.status)) ? 3000 : 15000;
      } else {
        jobs = data.jobs;
        delay = jobs.some(job => active.has(job.status)) ? 5000 : 15000;
      }
      if (cursor === null || data.cursor > cursor) { cursor = data.cursor; cursorKey = data.cursor_key || ''; }
      else if (data.cursor === cursor && data.cursor_key > cursorKey) cursorKey = data.cursor_key;
      render();
      if (data.jobs.length) message.textContent = '';
    } catch (error) { message.textContent = error.message; delay = 30000; }
    finally { busy = false; schedulePoll(); }
  }
  document.getElementById('jobs-refresh').addEventListener('click', () => refresh({full:true}));
  filter.addEventListener('change', () => {offset = 0; cursor = null; jobs = []; refresh({full:true});});
  document.getElementById('jobs-previous').addEventListener('click', () => {offset = Math.max(0, offset-pageSize); cursor = null; refresh({full:true});});
  document.getElementById('jobs-next').addEventListener('click', () => {if (offset+pageSize < total) {offset += pageSize; cursor = null; refresh({full:true});}});
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh({full:false}); });
  refresh({full:true});
})();
