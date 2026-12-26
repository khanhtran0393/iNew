(() => {
    'use strict';
    const library = document.getElementById('video-library');
    if (!library) return;
    const tab = library.dataset.tab;
    const notice = document.getElementById('library-notice');
    const noticeKey = 'inew-video-library-notice:' + tab;
    const showNotice = (message, error = false) => {
        notice.textContent = message;
        notice.style.color = error ? '#e11d48' : '';
        notice.hidden = false;
    };
    try {
        const saved = sessionStorage.getItem(noticeKey);
        if (saved) {
            sessionStorage.removeItem(noticeKey);
            showNotice(saved);
        }
    } catch (_) { /* Notifications still work when browser storage is disabled. */ }

    library.querySelectorAll('[data-library-preview]').forEach((video) => {
        const showMediaError = () => {
            video.hidden = true;
            const error = video.nextElementSibling;
            if (error) error.hidden = false;
        };
        video.addEventListener('error', showMediaError);
        if (video.error) showMediaError();
    });

    const all = document.getElementById('library-select-all');
    if (!all) return;
    const selectedButton = document.getElementById('library-delete-selected');
    const allButton = document.getElementById('library-delete-all');
    const count = document.getElementById('library-selection-count');
    const boxes = Array.from(library.querySelectorAll('[data-library-item]:not(:disabled)'));
    const selected = () => boxes.filter((box) => box.checked).map((box) => Number(box.value));
    let busy = false;
    const updateSelection = () => {
        const length = selected().length;
        count.textContent = 'Đã chọn ' + length + ' mục';
        selectedButton.disabled = busy || !length;
        all.disabled = busy || !boxes.length;
        all.checked = !!boxes.length && length === boxes.length;
        all.indeterminate = length > 0 && length < boxes.length;
        boxes.forEach((box) => box.closest('[data-library-card]').classList.toggle('library-selected', box.checked));
    };
    boxes.forEach((box) => box.addEventListener('change', updateSelection));
    all.addEventListener('change', () => {
        boxes.forEach((box) => { box.checked = all.checked; });
        updateSelection();
    });

    const deleteItems = async (ids, deleteAll) => {
        if (busy || (!deleteAll && !ids.length)) return;
        const total = deleteAll ? Number(library.dataset.total) : ids.length;
        const noun = tab === 'generated' ? 'video đã tạo' : 'media nguồn (ảnh/video)';
        const question = deleteAll
            ? 'Xóa TOÀN BỘ ' + total + ' ' + noun + ' trên mọi trang, kể cả ngoài bộ lọc?'
            : 'Xóa ' + total + ' ' + noun + ' đã chọn?';
        if (!window.confirm(question + '\n\nTệp không còn được sử dụng sẽ bị xóa khỏi máy chủ. Thao tác không thể hoàn tác. Bài viết gốc được giữ lại; mục đang dựng hoặc đang đăng sẽ được bỏ qua.')) return;
        busy = true;
        const controls = Array.from(library.querySelectorAll('button, input[type="checkbox"]'));
        const previous = controls.map((control) => control.disabled);
        controls.forEach((control) => { control.disabled = true; });
        showNotice('Đang xóa, vui lòng đợi...');
        let completed = false;
        try {
            const response = await fetch('/api/videos/delete', {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                body: JSON.stringify({tab, ids: deleteAll ? [] : ids, delete_all: deleteAll, confirm: true}),
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok || !data.success) {
                const detail = typeof data.detail === 'string' ? data.detail : '';
                throw new Error(data.error || detail || 'Không xóa được. Hãy kiểm tra phiên đăng nhập và thử lại.');
            }
            const message = data.message || ('Đã xóa ' + data.deleted + ' mục.');
            showNotice(message);
            if (data.deleted > 0) {
                try { sessionStorage.setItem(noticeKey, message); } catch (_) { /* optional persistence */ }
                completed = true;
                window.location.reload();
            }
        } catch (error) {
            showNotice(error.message || 'Lỗi kết nối máy chủ. Vui lòng thử lại.', true);
        } finally {
            if (!completed) {
                busy = false;
                controls.forEach((control, index) => { control.disabled = previous[index]; });
                updateSelection();
            }
        }
    };
    selectedButton.addEventListener('click', () => deleteItems(selected(), false));
    allButton.addEventListener('click', () => deleteItems([], true));
    library.querySelectorAll('[data-delete-item]').forEach((button) => {
        button.addEventListener('click', () => deleteItems([Number(button.dataset.deleteItem)], false));
    });
    updateSelection();
})();
