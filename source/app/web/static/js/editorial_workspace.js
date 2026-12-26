/* Recovery drafts never write the canonical article until an explicit save. */
(() => {
    const cfg = JSON.parse(document.getElementById('editor-config').textContent);
    const form = document.getElementById('editor-form');
    const text = document.getElementById('editor-text');
    const notes = form.elements.editorial_notes;
    const status = document.getElementById('editor-save-status');
    const recovery = document.getElementById('editor-recovery');
    const feedKey = `inew:feed:${cfg.userId}`;
    const safeRead = key => { try { return JSON.parse(localStorage.getItem(key) || 'null'); } catch (_) { return null; } };
    const feed = safeRead(feedKey);
    const returnTo = new URLSearchParams(location.search).get('return_to');
    const validFeed = value => /^\/(feed|posts)(\?|$)/.test(value || '') && !value.startsWith('//');
    document.getElementById('editor-back-feed').href = validFeed(returnTo) ? returnTo : (validFeed(feed?.url) ? feed.url : '/feed');
    let tab;
    try { tab = sessionStorage.getItem('inew:editor-tab'); if (!tab) { tab = crypto.randomUUID(); sessionStorage.setItem('inew:editor-tab', tab); } }
    catch (_) { tab = String(Date.now()); }
    let draftKey = `inew:draft:${cfg.userId}:${cfg.postId}:${tab}`;
    // Browsers clone sessionStorage when duplicating tabs. Give a duplicate its
    // own draft slot while keeping reloads attached to the existing slot.
    if (typeof BroadcastChannel !== 'undefined') {
        const channel = new BroadcastChannel(`inew:editor-tabs:${cfg.userId}`), instance = crypto.randomUUID();
        channel.onmessage = ({data}) => {
            if (data.type === 'probe' && data.tab === tab && data.instance !== instance) channel.postMessage({type: 'occupied', tab, target: data.instance});
            if (data.type === 'occupied' && data.tab === tab && data.target === instance) {
                tab = crypto.randomUUID(); draftKey = `inew:draft:${cfg.userId}:${cfg.postId}:${tab}`;
                try { sessionStorage.setItem('inew:editor-tab', tab); } catch (_) {}
            }
        };
        channel.postMessage({type: 'probe', tab, instance});
        addEventListener('pagehide', () => channel.close(), {once: true});
    }
    const recoveryKey = `inew:recovery:${cfg.userId}:${cfg.postId}`;
    let revision = cfg.revision, baseline = {edited_text: text.value, editorial_notes: notes.value};
    let dirty = false, bypassLeave = false, saving = false, timer, serverDraftVersion = 0, recovered = null;
    const values = () => ({edited_text: text.value, editorial_notes: notes.value, expected_revision: revision});
    const message = value => { status.textContent = value; };
    const setRevision = value => {
        revision = value;
        document.querySelectorAll('input[name="expected_revision"]').forEach(input => { input.value = value; });
    };
    const preserve = () => {
        if (!cfg.canEdit || !dirty) return true;
        try {
            const value = {...values(), saved_at: new Date().toISOString()};
            localStorage.setItem(draftKey, JSON.stringify(value));
            localStorage.setItem(recoveryKey, JSON.stringify({...value, tab}));
            return true;
        } catch (_) { message('Chưa giữ được nháp trên máy. Hãy lưu hoặc sao chép nội dung trước khi rời trang.'); return false; }
    };
    const api = async (url, body) => {
        const response = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json', 'Accept': 'application/json'}, body: JSON.stringify(body)});
        const result = await response.json();
        if (!response.ok || !result.success) throw Object.assign(new Error(result.error || result.detail || 'Không lưu được'), {result, code: response.status});
        return result;
    };
    async function autosave() {
        const version = ++serverDraftVersion, draft = values();
        const local = preserve();
        try {
            await api(`/api/posts/${cfg.postId}/editor-draft?tab=${encodeURIComponent(tab)}`, draft);
            if (version === serverDraftVersion && JSON.stringify(values()) === JSON.stringify(draft)) message('Đã tự lưu nháp riêng trên máy chủ. Bấm Lưu để cập nhật bài; bản duyệt đang giữ nguyên.');
        } catch (error) {
            if (version === serverDraftVersion) message(local ? 'Đã giữ nháp trên máy này; chưa đồng bộ máy chủ: ' + error.message : 'Chưa lưu nháp: ' + error.message);
        }
    }
    function changed() {
        dirty = text.value !== baseline.edited_text || notes.value !== baseline.editorial_notes;
        if (!dirty) { clearTimeout(timer); message('Nội dung đang khớp bản đã lưu.'); return; }
        message('Đã thay đổi, đang giữ nháp riêng. Bấm Lưu để cập nhật bài và yêu cầu duyệt lại nếu cần.');
        preserve(); clearTimeout(timer); timer = setTimeout(autosave, 700);
    }
    text.addEventListener('input', changed); notes.addEventListener('input', changed);
    recovered = safeRead(draftKey) || safeRead(recoveryKey);
    function offerDraft(draft) {
        if (draft && (draft.edited_text !== baseline.edited_text || draft.editorial_notes !== baseline.editorial_notes)) { recovered = draft; recovery.hidden = false; }
    }
    offerDraft(recovered);
    document.getElementById('editor-restore').onclick = () => {
        text.value = recovered.edited_text; notes.value = recovered.editorial_notes || '';
        // Preserve its base revision: a recovered stale draft must still conflict.
        if (recovered.expected_revision) setRevision(recovered.expected_revision);
        recovery.hidden = true; changed();
    };
    document.getElementById('editor-discard').onclick = () => {
        recovery.hidden = true; recovered = null;
        try { localStorage.removeItem(draftKey); localStorage.removeItem(recoveryKey); } catch (_) {}
        // Overwrite this tab's server recovery with the canonical article.
        api(`/api/posts/${cfg.postId}/editor-draft?tab=${encodeURIComponent(tab)}`, {...baseline, expected_revision: cfg.revision}).catch(() => {});
    };
    if (cfg.canEdit && !recovered) fetch(`/api/posts/${cfg.postId}/editor-draft?tab=${encodeURIComponent(tab)}`).then(r => r.json()).then(r => { if (!dirty) offerDraft(r.draft); }).catch(() => {});
    function compareDialog(title, before, after, acceptLabel) {
        return new Promise(resolve => {
            const dialog = document.createElement('dialog'); dialog.className = 'p-5 rounded-xl max-w-5xl w-full';
            const heading = document.createElement('h3'); heading.textContent = title; dialog.append(heading);
            for (const [label, value] of [['Bản đang lưu', before], ['Bản nháp của bạn', after]]) {
                const caption = document.createElement('p'); caption.textContent = label; dialog.append(caption);
                const area = document.createElement('textarea'); area.readOnly = true; area.rows = 7; area.className = 'w-full border p-2 text-xs'; area.value = value; dialog.append(area);
            }
            const finish = value => { dialog.close(); dialog.remove(); resolve(value); };
            const accept = document.createElement('button'); accept.textContent = acceptLabel; accept.className = 'p-3 bg-blue-600 text-white rounded'; accept.onclick = () => finish(true); dialog.append(accept);
            const cancel = document.createElement('button'); cancel.textContent = 'Đóng, giữ nháp'; cancel.className = 'p-3'; cancel.onclick = () => finish(false); dialog.append(cancel);
            dialog.oncancel = event => { event.preventDefault(); finish(false); }; document.body.append(dialog); dialog.showModal();
        });
    }
    async function save(next = false) {
        if (!cfg.canEdit || saving) return false;
        saving = true; clearTimeout(timer); preserve();
        let committed = false, approvalInvalidated = false, navigationStarted = false;
        const submitted = values(); message('Đang lưu nội dung biên tập…');
        try {
            const result = await api(`/api/posts/${cfg.postId}/save-editor`, submitted);
            committed = true; approvalInvalidated = result.approval_invalidated;
            setRevision(result.revision); baseline = {edited_text: submitted.edited_text, editorial_notes: submitted.editorial_notes};
            dirty = text.value !== baseline.edited_text || notes.value !== baseline.editorial_notes;
            if (!dirty) {
                try { localStorage.removeItem(draftKey); const latest = safeRead(recoveryKey); if (latest?.tab === tab) localStorage.removeItem(recoveryKey); } catch (_) {}
                await api(`/api/posts/${cfg.postId}/editor-draft?tab=${encodeURIComponent(tab)}`, {...baseline, expected_revision: revision}).catch(() => {});
            } else preserve();
            message(result.approval_invalidated ? 'Đã lưu bài. Nội dung đã đổi nên cần gửi duyệt lại trước khi đăng.' : 'Đã lưu nội dung biên tập.');
            if (next && !dirty) {
                const position = feed?.postIds?.indexOf(cfg.postId);
                const nextId = position >= 0 ? feed.postIds[position + 1] : null;
                let destination = nextId ? `/posts/${nextId}?return_to=${encodeURIComponent(feed.url)}` : null;
                if (!destination && position >= 0 && feed?.nextPage) {
                    // Continue across a page boundary using the same server-side filters.
                    const response = await fetch(feed.nextPage);
                    if (!response.ok) throw new Error('Bài đã lưu, nhưng chưa tải được trang kế tiếp.');
                    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
                    const nextFeed = JSON.parse(page.getElementById('feed-context-config')?.textContent || 'null');
                    if (nextFeed?.postIds?.length) {
                        const context = {url: feed.nextPage, postIds: nextFeed.postIds, nextPage: nextFeed.nextPage, scroll: 0};
                        try { localStorage.setItem(feedKey, JSON.stringify(context)); } catch (_) {}
                        destination = `/posts/${nextFeed.postIds[0]}?return_to=${encodeURIComponent(context.url)}`;
                    }
                }
                if (destination) { bypassLeave = true; navigationStarted = true; location.assign(destination); }
                else message('Đã lưu bài. Đây là bài cuối trong danh sách đang xem.');
            }
            if (result.approval_invalidated) {
                // Refresh status/publication controls unless navigation already started.
                bypassLeave = true;
                if (!navigationStarted) location.reload();
            }
            return true;
        } catch (error) {
            preserve(); message(committed ? 'Đã lưu bài; chưa chuyển bài kế tiếp: ' + error.message : 'Chưa lưu nội dung: ' + error.message + ' Nháp vẫn được giữ.');
            if (committed && approvalInvalidated) { bypassLeave = true; location.reload(); }
            const current = error.result?.current;
            if (error.code === 409 && current && await compareDialog('Bài đã đổi ở cửa sổ khác. Đối chiếu trước khi tiếp tục.', `${current.edited_text || ''}\n\nGhi chú: ${current.editorial_notes || ''}`, `${text.value}\n\nGhi chú: ${notes.value}`, 'Đã đối chiếu; tiếp tục sửa nháp trên bản mới')) {
                setRevision(current.revision); preserve(); message('Đã đối chiếu bản mới. Hãy hoàn thiện nháp rồi bấm Lưu lần nữa.');
            }
            return false;
        } finally { saving = false; }
    }
    form.addEventListener('submit', event => { event.preventDefault(); save(); });
    document.getElementById('editor-save-next')?.addEventListener('click', () => save(true));
    document.querySelectorAll('form[action*="/status"]').forEach(statusForm => {
        const input = document.createElement('input'); input.type = 'hidden'; input.name = 'expected_revision'; input.value = revision; statusForm.append(input);
        statusForm.addEventListener('submit', event => {
            if (dirty || recovery.hidden === false) { event.preventDefault(); message('Hãy lưu hoặc xử lý bản nháp trước khi đổi trạng thái/duyệt bài.'); text.focus(); }
        });
    });
    addEventListener('keydown', event => { if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') { event.preventDefault(); save(); } });
    addEventListener('beforeunload', event => { preserve(); if (dirty && !bypassLeave) { event.preventDefault(); event.returnValue = ''; } });
    window.editorialWorkspace = {save, preserve, getRevision: () => revision, hasPendingDraft: () => dirty || !recovery.hidden,
                                 reload() { if (preserve()) { bypassLeave = true; location.reload(); } }};
    document.getElementById('editor-preview-narration')?.addEventListener('click', async () => {
        try {
            if (dirty || !recovery.hidden) { message('Hãy lưu hoặc xử lý nháp hiện tại trước khi áp dụng lời bình.'); return; }
            const run = document.getElementById('editor-narration-run').value;
            const response = await fetch(`/api/one-click/${run}/narration-preview`); const result = await response.json();
            if (!response.ok) throw new Error(result.detail || 'Không tải được nháp');
            const accepted = await compareDialog('Áp dụng nháp lời bình sẽ thay nội dung biên tập và yêu cầu duyệt lại.', result.current_edited_text, `${result.narration}\n\nThay đổi:\n${result.diff}`, 'Chấp nhận thay nội dung biên tập');
            if (!accepted) return;
            await api(`/api/one-click/${run}/apply-narration`, {expected_revision: result.expected_revision, narration_hash: result.narration_hash});
            bypassLeave = true; location.reload();
        } catch (error) { message('Chưa áp dụng nháp: ' + error.message); }
    });
})();
