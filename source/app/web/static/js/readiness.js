(() => {
    const button = document.getElementById('readiness-refresh');
    const list = document.getElementById('readiness-results');
    if (!button || !list) return;
    const labels = {passed: 'Đạt', blocked: 'Cần xử lý', not_run: 'Chưa chạy'};
    async function refresh() {
        button.disabled = true;
        list.textContent = 'Đang kiểm tra…';
        try {
            const response = await fetch('/api/system/readiness?operation=one_click');
            if (!response.ok) throw new Error('Chưa đọc được kết quả. Hãy đăng nhập lại hoặc thử lại.');
            const result = await response.json();
            list.replaceChildren();
            for (const check of result.checks) {
                const item = document.createElement('li');
                item.textContent = `${labels[check.status] || check.status} · ${check.label}: ${check.message}`;
                if (check.status === 'blocked') item.className = 'text-amber-700';
                list.append(item);
            }
        } catch (error) { list.textContent = error.message; }
        finally { button.disabled = false; }
    }
    button.addEventListener('click', refresh);
    refresh();
})();
