(() => {
    'use strict';

    const showMessage = (element, text, isError = false) => {
        element.textContent = text;
        element.dataset.error = String(isError);
        element.hidden = false;
    };

    const serverError = (payload) => {
        const detail = payload && (payload.detail || payload.message);
        if (typeof detail === 'string') return detail;
        if (Array.isArray(detail)) {
            return detail.map((item) => item.msg || '').filter(Boolean).join(' ');
        }
        return 'Chưa lưu được thay đổi. Vui lòng thử lại.';
    };

    document.querySelectorAll('[data-automation-feature]').forEach((button) => {
        if (button.disabled) return;
        const message = button.closest('[data-automation-row]').querySelector('[data-automation-message]');
        const state = button.querySelector('[data-automation-state]');

        button.addEventListener('click', async () => {
            if (button.disabled) return;
            const enabled = button.getAttribute('aria-checked') !== 'true';
            const previousText = state.textContent;
            const controller = new AbortController();
            const timeout = setTimeout(() => controller.abort(), 20000);
            button.disabled = true;
            button.setAttribute('aria-busy', 'true');
            state.textContent = 'Đang lưu…';
            showMessage(message, 'Đang lưu cài đặt…');

            try {
                const response = await fetch(`/dashboard/automation/${button.dataset.automationFeature}`, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
                    body: JSON.stringify({ enabled }),
                    signal: controller.signal,
                });
                if (response.redirected) {
                    throw new Error('Phiên đăng nhập đã hết hạn. Vui lòng tải lại trang và đăng nhập.');
                }
                const contentType = response.headers.get('content-type') || '';
                if (!contentType.includes('application/json')) {
                    throw new Error('Máy chủ chưa trả về trạng thái cài đặt. Vui lòng tải lại trang.');
                }
                const payload = await response.json();
                if (!response.ok || !payload || payload.ok !== true) {
                    throw new Error(serverError(payload));
                }
                if (typeof payload.enabled !== 'boolean') {
                    throw new Error('Chưa xác nhận được trạng thái đã lưu. Vui lòng tải lại trang.');
                }

                button.setAttribute('aria-checked', String(payload.enabled));
                state.textContent = payload.enabled ? 'Bật' : 'Tắt';
                showMessage(message, payload.message || (payload.enabled ? 'Đã bật chế độ tự động.' : 'Đã tắt chế độ tự động.'));
            } catch (error) {
                state.textContent = previousText;
                showMessage(message, error.name === 'AbortError'
                    ? 'Máy chủ phản hồi chậm. Vui lòng tải lại trang để kiểm tra trạng thái đã lưu.'
                    : error.message || 'Mất kết nối. Vui lòng thử lại.', true);
            } finally {
                clearTimeout(timeout);
                button.disabled = false;
                button.removeAttribute('aria-busy');
            }
        });
    });
})();
