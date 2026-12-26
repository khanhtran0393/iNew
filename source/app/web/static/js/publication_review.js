/* Human publication review. Preflight never uploads; only the final button sends. */
(() => {
    const status = document.getElementById('publish-review-status');
    const message = value => { status.textContent = value; };
    const selected = () => Array.from(document.querySelectorAll('input[name="publish_target_cb"]:checked')).map(item => Number(item.value));
    let groups = {}, opening = false;
    async function post(url, body) {
        const response = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
        const data = await response.json();
        if (!response.ok || !data.ok) throw new Error(data.detail || data.error || 'Không hoàn tất được yêu cầu.');
        return data;
    }
    function showGroups() {
        const select = document.getElementById('publish-target-group');
        select.replaceChildren(new Option('Chọn nhóm kênh đã lưu…', ''));
        for (const name of Object.keys(groups)) select.add(new Option(name, name));
    }
    fetch('/api/publish-target-groups').then(r => r.json()).then(data => { groups = data.groups || {}; showGroups(); }).catch(() => message('Chưa tải được nhóm kênh; bạn vẫn có thể chọn từng kênh.'));
    document.getElementById('publish-apply-group').onclick = () => {
        const name = document.getElementById('publish-target-group').value;
        if (!name || !Array.isArray(groups[name])) { message('Hãy chọn một nhóm để áp dụng.'); return; }
        const available = Array.from(document.querySelectorAll('input[name="publish_target_cb"]'));
        if (groups[name].some(id => !available.some(input => Number(input.value) === id))) { message('Nhóm có kênh không còn hoạt động. Hãy chọn lại và lưu nhóm.'); return; }
        available.forEach(input => { input.checked = groups[name].includes(Number(input.value)); });
        message(`Đã áp dụng nhóm ${name}. Hãy kiểm tra các đích trước khi xem lại.`);
    };
    document.getElementById('publish-save-group').onclick = async () => {
        try {
            const name = document.getElementById('publish-group-name').value.trim(), ids = selected();
            if (!name || !ids.length) throw new Error('Nhập tên nhóm và chủ động chọn các kênh cần lưu.');
            const data = await post('/api/publish-target-groups', {name, target_ids: ids});
            groups = data.groups; showGroups(); message('Đã lưu nhóm. Nhóm chỉ được chọn khi bạn bấm Áp dụng nhóm.');
        } catch (error) { message(error.message); }
    };
    function element(tag, text, className) {
        const item = document.createElement(tag); if (text !== undefined) item.textContent = text;
        if (className) item.className = className; return item;
    }
    function reviewDialog(data, submit) {
        const review = data.review, dialog = element('dialog', undefined, 'p-5 rounded-2xl max-w-4xl w-full bg-white');
        dialog.id = 'publication-review-dialog';
        const heading = element('h3', 'Xem lại trước khi gửi', 'font-bold text-lg'); dialog.append(heading);
        dialog.append(element('p', `Bài #${review.post_id} · Video trong Kho #${review.video.id} · ${review.video.filename} · ${review.video.duration || '?'} giây`, 'text-xs my-2'));
        const video = element('video'); video.controls = true; video.preload = 'metadata'; video.src = review.video.preview_url; video.className = 'w-full max-h-72 bg-black'; dialog.append(video);
        dialog.append(element('p', `Mã bản dựng: ${review.video.sha256}`, 'text-xs break-all my-2'));
        dialog.append(element('p', data.notice, 'text-xs p-2 bg-amber-50'));
        const content = element('div', undefined, 'space-y-3 max-h-72 overflow-y-auto my-3');
        for (const target of review.targets) {
            const card = element('section', undefined, 'p-3 border rounded-xl text-xs');
            card.append(element('h4', `${target.display_name} · ${target.name}`, 'font-bold'));
            card.append(element('p', `Tài khoản/kênh đích: ${target.account_id}`));
            card.append(element('p', target.publish_mode === 'manual' ? 'Gói đăng thủ công · chưa đăng lên nền tảng' : 'Qua API · đã lưu cấu hình, kết nối chưa xác minh'));
            card.append(element('p', `Quyền xem: ${target.privacy}`, 'font-semibold mt-1'));
            if (target.previous_status) card.append(element('p', `Lượt trước: ${target.previous_status}. Cơ chế chống đăng trùng vẫn áp dụng.`));
            card.append(element('p', 'Tiêu đề: ' + target.title, 'mt-2'));
            card.append(element('p', 'Nội dung gửi (' + target.caption_format + '):'));
            card.append(element('pre', target.caption, 'whitespace-pre-wrap break-words p-2 bg-gray-50 max-h-40 overflow-y-auto'));
            content.append(card);
        }
        dialog.append(content);
        const label = element('label', undefined, 'block text-sm my-3');
        const confirmed = element('input'); confirmed.type = 'checkbox'; confirmed.id = 'publication-review-confirm';
        label.append(confirmed, document.createTextNode(' Tôi đã kiểm tra đúng video, nội dung, tài khoản/kênh và quyền xem ở trên.')); dialog.append(label);
        const result = element('p', '', 'text-sm text-rose-700'); result.setAttribute('role', 'status'); dialog.append(result);
        const send = element('button', review.targets.every(t => t.publish_mode === 'manual') ? 'Xác nhận tạo gói đăng thủ công' : 'Xác nhận gửi đến các kênh đã xem lại', 'p-3 bg-emerald-600 text-white rounded-xl disabled:opacity-50');
        send.id = 'publication-review-submit'; send.disabled = true;
        const cancel = element('button', 'Đóng, chưa gửi', 'p-3'); cancel.id = 'publication-review-cancel';
        let sending = false;
        const close = () => { if (!sending) { dialog.close(); dialog.remove(); } };
        confirmed.onchange = () => { send.disabled = !confirmed.checked; };
        cancel.onclick = close;
        dialog.oncancel = event => { event.preventDefault(); close(); };
        send.onclick = async () => {
            if (!confirmed.checked || sending) return;
            sending = true; send.disabled = true; cancel.disabled = true; result.textContent = 'Đang gửi yêu cầu đã xác nhận…';
            try { await submit(data.review_token); dialog.close(); dialog.remove(); }
            catch (error) { result.textContent = 'Chưa xác nhận gửi thành công: ' + error.message + ' Đóng bảng và xem lại trước khi thử tiếp.'; }
            finally { sending = false; cancel.disabled = false; /* A new review is required before another send. */ }
        };
        dialog.append(send, cancel); document.body.append(dialog); dialog.showModal();
    }
    window.publicationReview = {async open(options) {
        if (opening || document.getElementById('publication-review-dialog')) return;
        opening = true;
        const button = document.getElementById('btn-publish-channels'); button.disabled = true;
        try {
            if (window.editorialWorkspace?.hasPendingDraft()) throw new Error('Hãy lưu hoặc xử lý nháp biên tập trước khi xem lại xuất bản.');
            const ids = selected();
            if (!ids.length) throw new Error('Chưa chọn đích đăng. Hãy chọn từng kênh hoặc áp dụng một nhóm đã lưu.');
            if (!options.videoId || !options.videoPath) throw new Error('Cần chọn một video đã lưu trong Kho video trước khi xem lại.');
            const platformOptions = {...(options.script.platform_options || {})};
            for (const id of ids) {
                const target = options.targets[id];
                if (target?.configured_mode !== 'manual' && target?.has_credentials && target?.platform === 'tiktok') {
                    const choice = await options.collectTikTokOptions(target); if (!choice) return; platformOptions[String(id)] = choice;
                } else if (target?.configured_mode !== 'manual' && target?.has_credentials && target?.platform === 'douyin') {
                    platformOptions[String(id)] = {consent: true}; // consent is exercised by the final review confirmation.
                } else if (target?.configured_mode !== 'manual' && target?.has_credentials && target?.platform === 'youtube') {
                    const privacy = document.querySelector(`[data-publish-privacy="${id}"]`)?.value;
                    if (!privacy) throw new Error('Hãy chọn quyền xem YouTube cho kênh ' + target.name + '.');
                    platformOptions[String(id)] = {...platformOptions[String(id)], privacy_status: privacy};
                }
            }
            const payload = {post_id: options.postId, video_id: options.videoId, video_path: options.videoPath,
                             target_ids: ids, script: {...options.script, platform_options: platformOptions},
                             editorial_revision: window.editorialWorkspace.getRevision()};
            message('Đang kiểm bản dựng, nội dung và cấu hình các kênh…');
            const data = await post('/api/publish-video/preflight', payload);
            message('Đã mở bản xem lại. Chưa có video nào được gửi.');
            reviewDialog(data, async reviewToken => {
                const result = await post('/api/publish-video', {...payload, review_token: reviewToken});
                options.renderResults(result.results);
                message(`Nền tảng đã xác nhận ${result.confirmed_count || 0}/${result.results.length} đích. Đang xử lý và gói thủ công chưa tính là đã đăng.`);
            });
        } catch (error) { message(error.message); }
        finally { opening = false; button.disabled = false; }
    }};
})();
