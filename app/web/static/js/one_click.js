/* Real stage progress and persisted output links for both the newsroom and Studio. */
(() => {
    'use strict';
    const $ = (id) => document.getElementById(id);
    let preferencesReady = Promise.resolve();
    let preferenceWrite = Promise.resolve();
    let watching = false;
    const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    async function request(url, body) {
        const limit = body === undefined ? 3 : 1;
        for (let attempt = 1; attempt <= limit; attempt++) {
            try {
                const response = await fetch(url, body === undefined ? {} : {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
                });
                const data = await response.json();
                if (!response.ok || data.success === false) {
                    const detail = data.error ?? data.detail;
                    const message = typeof detail === 'string' ? detail : (detail && typeof detail === 'object'
                        ? (detail.message || detail.error || JSON.stringify(detail)) : `HTTP ${response.status}`);
                    const error = new Error(message);
                    error.status = response.status; throw error;
                }
                return data;
            } catch (error) {
                if (attempt === limit || (error.status && error.status < 500)) throw error;
                await pause(750 * attempt);
            }
        }
    }
    const fieldNames = { language: 'ai-lang', script_length: 'ai-script-length', custom_minutes: 'ai-custom-minutes',
        headline_style: 'ai-headline-style', aspect_ratio: 'ai-aspect-ratio' };
    const outputNames = { script: 'Xem kịch bản', narration: 'Lời bình', audio: 'Nghe giọng đọc',
        srt: 'Phụ đề SRT', scenes: 'Xem phân cảnh', provider_response: 'Phản hồi AI',
        project: 'Dự án Studio', video: 'Xem video' };
    function options() {
        return Object.fromEntries(Object.entries(fieldNames).filter(([, id]) => $(id)).map(([key, id]) =>
            [key, key === 'custom_minutes' ? Number($(id).value) : $(id).value]));
    }
    function saveOptions() {
        const snapshot = options();
        // Keep server writes in order when several controls change quickly.
        preferenceWrite = preferenceWrite.catch(() => {}).then(() => request('/api/one-click/preferences', snapshot));
        return preferenceWrite;
    }
    window.savedCopilotOptions = async () => {
        await preferencesReady;
        return (await saveOptions()).options;
    };
    function selectedImageSource() { return $('one-click-image-source')?.value || 'saved'; }
    async function refreshOneClickPreflight(postId, updateButton = true) {
        const status = $('one-click-preflight-status');
        const list = $('one-click-preflight-results');
        const button = $('btn-full-auto');
        if (!status || !list || !postId) return null;
        if (button && updateButton) button.disabled = true;
        status.textContent = 'Đang kiểm tra điều kiện của bài viết…';
        status.className = 'text-[11px] text-[#3C3C43]';
        list.replaceChildren();
        try {
            const requestOptions = await window.savedCopilotOptions();
            const imageSource = selectedImageSource();
            const result = await request('/api/one-click/preflight', {
                post_id: Number(postId), options: requestOptions, image_source: imageSource,
            });
            for (const check of result.checks || []) {
                const item = document.createElement('li');
                const description = document.createElement('span');
                description.textContent = `${check.status === 'passed' ? '✓' : check.status === 'not_run' ? '○' : '!'} ${check.label}: ${check.message}`;
                item.append(description);
                item.className = check.status === 'blocked' ? 'text-amber-700' : 'text-[#3C3C43]';
                if (check.status === 'blocked' && check.action && check.action_label) {
                    item.append(document.createTextNode(' '));
                    const fix = document.createElement('a');
                    fix.href = check.action;
                    fix.textContent = check.action_label;
                    fix.className = 'ml-1 font-semibold underline';
                    item.append(fix);
                }
                for (const alternative of check.alternatives || []) {
                    const option = document.createElement('p');
                    option.className = 'ml-4 mt-1';
                    option.textContent = `• ${alternative.label}`;
                    if (alternative.href) {
                        const link = document.createElement('a');
                        link.href = alternative.href;
                        link.textContent = ' Mở';
                        link.className = 'font-semibold underline';
                        option.append(link);
                    }
                    item.append(option);
                }
                list.append(item);
            }
            status.textContent = result.ok ? 'Đã đủ điều kiện để bắt đầu lượt này.' : 'Cần xử lý các mục bên dưới trước khi bắt đầu.';
            status.className = result.ok ? 'text-[11px] font-semibold text-emerald-700' : 'text-[11px] font-semibold text-amber-700';
            window.oneClickPreflightReady = !!result.ok;
            if (button && updateButton) button.disabled = !result.ok;
            result.requestOptions = requestOptions;
            result.requestImageSource = imageSource;
            return result;
        } catch (error) {
            status.textContent = error.message || 'Chưa kiểm tra được điều kiện của lượt chạy.';
            status.className = 'text-[11px] font-semibold text-red-700';
            window.oneClickPreflightReady = false;
            if (button && updateButton) button.disabled = true;
            return null;
        }
    }
    function output(run) {
        const box = $('one-click-output');
        if (!box) return;
        box.classList.remove('hidden');
        box.replaceChildren();
        for (const stage of run.stages) {
            const row = document.createElement('div');
            row.className = 'p-2 border-b text-xs';
            const icon = stage.status === 'done' && stage.recoveries?.length ? '⚠️'
                : { done: '✅', failed: '❌', running: '⏳', pending: '○' }[stage.status];
            const label = document.createElement('p');
            label.textContent = `${icon} ${stage.label}${stage.message ? ' — ' + stage.message : ''}`;
            row.append(label);
            if (stage.recoveries?.length) {
                const details = document.createElement('details');
                const summary = document.createElement('summary');
                summary.className = 'text-amber-700 cursor-pointer';
                summary.textContent = `Đã dùng phương án dự phòng (${stage.recoveries.length})`;
                details.append(summary);
                for (const message of stage.recoveries) {
                    const note = document.createElement('p');
                    note.className = 'mt-1 text-amber-800'; note.textContent = message;
                    details.append(note);
                }
                row.append(details);
            }
            for (const [name, href] of Object.entries(stage.links || {})) {
                const link = document.createElement('a');
                link.href = href; link.target = '_blank'; link.rel = 'noopener';
                link.className = 'inline-block mr-3 mt-1 text-blue-700 underline';
                link.style.marginRight = '12px';
                link.textContent = outputNames[name] || name.replace(/^scene_(\d+)$/, 'Ảnh cảnh $1')
                    .replace(/^provider_batch_(\d+)$/, 'Phản hồi AI lượt $1');
                row.append(link);
            }
            box.append(row);
        }
        if (run.status === 'done') {
            const renderError = $('render-error');
            if (renderError) { renderError.textContent = ''; renderError.classList.add('hidden'); }
            if (run.result?.needs_review) {
                const note = document.createElement('p');
                note.className = 'p-2 text-amber-800';
                note.textContent = 'Video đã lưu. Có bước dùng dự phòng; hãy kiểm tra giọng đọc, ảnh, phụ đề và bố cục trước khi duyệt.';
                box.append(note);
            }
            const library = document.createElement('a');
            library.href = '/videos'; library.className = 'block p-2 text-blue-700 underline';
            library.textContent = 'Mở Kho video để xem và duyệt';
            box.append(library);
            if (run.export_availability?.available === false) {
                const missing = document.createElement('p');
                missing.className = 'p-2 text-amber-800';
                missing.textContent = run.export_availability.note || 'Tệp video không còn trên máy; cần xuất lại từ thiết kế đã lưu.';
                box.append(missing);
                if (run.capabilities?.rerender_missing_export === true) {
                    const rerender = document.createElement('button');
                    rerender.type = 'button';
                    rerender.className = 'px-3 py-2 rounded border text-blue-700';
                    rerender.textContent = 'Xuất lại từ thiết kế đã lưu';
                    rerender.addEventListener('click', async () => {
                        rerender.disabled = true;
                        try {
                            const result = await request(`/api/one-click/${run.id}/rerender`, {});
                            if (result.studio_url) location.href = result.studio_url;
                        } catch (error) { rerender.textContent = error.message; rerender.disabled = false; }
                    });
                    box.append(rerender);
                }
            }
        }
        if (run.error) {
            const error = document.createElement('p');
            error.className = 'text-red-700 p-2'; error.textContent = run.error;
            box.append(error);
            const retry = document.createElement('button');
            retry.className = 'px-3 py-2 rounded border text-blue-700';
            retry.textContent = '↻ Thử lại từ các đầu ra đã lưu';
            retry.addEventListener('click', async () => {
                retry.disabled = true;
                try { await request(`/api/one-click/${run.id}/retry`, {}); await watch(); }
                catch (error) { retry.textContent = error.message; retry.disabled = false; }
            });
            box.append(retry);
            if (run.stages.some((stage) => stage.key === 'images' && stage.status === 'failed')
                && run.capabilities?.source_photo_retry === true) {
                const skip = document.createElement('button');
                skip.className = 'px-3 py-2 ml-2 rounded border text-blue-700';
                skip.textContent = 'Bỏ qua Flow · dùng ảnh gốc của bài';
                skip.addEventListener('click', async () => {
                    skip.disabled = true; retry.disabled = true;
                    try { await request(`/api/one-click/${run.id}/retry`, { image_source: 'source_photo' }); await watch(); }
                    catch (error) { skip.textContent = error.message; skip.disabled = false; retry.disabled = false; }
                });
                box.append(skip);
            }
        }
    }
    window.startOneClick = async (postId) => {
        const preflight = await refreshOneClickPreflight(postId, false);
        if (!preflight?.ok) throw new Error($('one-click-preflight-status')?.textContent || 'Cần hoàn tất kiểm tra trước khi bắt đầu.');
        if (preflight.requestImageSource !== selectedImageSource()
            || JSON.stringify(preflight.requestOptions) !== JSON.stringify(options())) {
            throw new Error('Cài đặt lượt chạy vừa thay đổi; hãy kiểm tra lại trước khi bắt đầu.');
        }
        const result = await request('/api/one-click/start', {
            post_id: postId, options: preflight.requestOptions, image_source: preflight.requestImageSource,
        });
        location.href = result.studio_url;
    };
    async function watch() {
        const runId = new URLSearchParams(location.search).get('run');
        if (!runId || !$('one-click-output') || watching) return;
        watching = true;
        const studioDeadline = Date.now() + 30000;
        const renderButton = $('btn-render');
        if (renderButton) renderButton.disabled = true;
        try {
            while (true) {
                const { run } = await request(`/api/one-click/${encodeURIComponent(runId)}`);
                output(run);
                if (run.status === 'failed') break;
                if (run.status === 'done') {
                    if (window.inewStudio?.ready) window.inewStudio.showResult(run.result.video_url, run.result.duration);
                    break;
                }
                if (run.status === 'prepared') {
                    const canRecover = run.settings?.allow_fallbacks !== false;
                    if (!window.inewStudio?.ready) {
                        if (Date.now() < studioDeadline) { await pause(1500); continue; }
                        if (!canRecover) throw new Error('Studio chưa sẵn sàng; hãy tải lại trang để giữ nguyên thiết kế đã lưu');
                        await request(`/api/one-click/${runId}/recover-render`, {});
                        continue;
                    }
                    try {
                        await window.inewStudio.applyAutoProject(run.prepared);
                        await request(`/api/one-click/${runId}/applied`, {});
                    } catch (error) {
                        const current = (await request(`/api/one-click/${encodeURIComponent(runId)}`)).run;
                        if (['rendering', 'done'].includes(current.status)) continue;
                        if (current.status !== 'prepared') throw error;
                        if (!canRecover) throw error;
                        await request(`/api/one-click/${runId}/recover-render`, {});
                        continue;
                    }
                    let outcome;
                    const rendering = window.inewStudio.renderVideo({ runId, throwOnError: true })
                        .then((data) => { outcome = { data }; }, (error) => { outcome = { error }; });
                    while (!outcome) {
                        await pause(1500);
                        const progress = (await request(`/api/one-click/${encodeURIComponent(runId)}`)).run;
                        output(progress);
                        if (progress.status === 'failed') throw new Error(progress.error || 'Studio không xuất được video');
                    }
                    await rendering;
                    if (outcome.error) {
                        const current = (await request(`/api/one-click/${encodeURIComponent(runId)}`)).run;
                        if (current.status === 'prepared') {
                            if (!canRecover) throw outcome.error;
                            await request(`/api/one-click/${runId}/recover-render`, {});
                            continue;
                        }
                        if (current.status === 'rendering') continue;
                        if (current.status !== 'done') throw outcome.error;
                    }
                    output((await request(`/api/one-click/${encodeURIComponent(runId)}`)).run);
                    break;
                }
                await pause(1500);
            }
        } catch (error) {
            const box = $('render-error');
            box.textContent = `Quy trình dừng: ${error.message}. Các đầu ra đã hoàn thành vẫn được giữ lại.`;
            box.classList.remove('hidden');
            const retry = document.createElement('button');
            retry.textContent = '↻ Tiếp tục trong Studio';
            retry.className = 'block p-2 underline text-blue-700';
            retry.onclick = () => { retry.remove(); watch(); };
            box.append(retry);
        } finally { watching = false; if (renderButton) renderButton.disabled = false; }
    }
    document.addEventListener('DOMContentLoaded', () => { preferencesReady = (async () => {
        if ($('ai-lang')) {
            const fields = Object.values(fieldNames).map($).filter(Boolean);
            fields.forEach((field) => { field.disabled = true; });
            try {
                const saved = (await request('/api/one-click/preferences')).options;
                for (const [name, id] of Object.entries(fieldNames)) if ($(id)) $(id).value = saved[name];
                for (const id of Object.values(fieldNames)) $(id)?.addEventListener('change', async () => {
                    try {
                        await saveOptions(); $('copilot-settings-status').textContent = '';
                        await refreshOneClickPreflight(window.oneClickPostId);
                    }
                    catch (error) { $('copilot-settings-status').textContent = error.message; }
                });
            } catch (error) {
                $('copilot-settings-status').textContent = error.message;
                throw error;
            } finally { fields.forEach((field) => { field.disabled = false; }); }
        }
    })(); preferencesReady.then(() => refreshOneClickPreflight(window.oneClickPostId)).catch(() => {}); watch(); });
    $('one-click-image-source')?.addEventListener('change', () => refreshOneClickPreflight(window.oneClickPostId));
    window.addEventListener('inew-studio-ready', watch, { once: true });
    window.oneClickRequest = request;
})();
