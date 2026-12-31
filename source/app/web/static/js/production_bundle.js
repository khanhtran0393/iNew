(() => {
    'use strict';
    const byId = id => document.getElementById(id);
    const root = byId('production-bundle');
    if (!root) return;
    if (location.hash === '#production-bundle') root.open = true;
    const {postId, userId} = JSON.parse(byId('editor-config').textContent);
    const source = JSON.parse(byId('bundle-source').textContent);
    const transferKey='inew.transfer.'+userId+'.'+postId;
    let transferred='';
    try {
        transferred=sessionStorage.getItem(transferKey)||'';
        sessionStorage.removeItem(transferKey);
    } catch {}
    const useTransfer=document.createElement('select');
    if(transferred){
        useTransfer.add(new Option('Dùng văn bản của bài','post'));
        useTransfer.add(new Option('Dùng bản nháp từ Tòa soạn cho sản phẩm tại máy','draft'));
        useTransfer.setAttribute('aria-label','Văn bản sản xuất');
        useTransfer.className='rounded border p-2 w-full';
        root.querySelector('fieldset').prepend(useTransfer);
    }
    const products = [...root.querySelectorAll('input[type=checkbox]')];
    const status = byId('bundle-status'), output = byId('bundle-output');
    const presets = byId('bundle-presets'), remove = byId('bundle-remove');
    const key = 'inew.bundle.v1.' + userId;
    const steps = byId('bundle-steps');
    let order = products.map(p => p.value);
    const selected = () => order.map(id => products.find(p => p.value === id)).filter(p => p?.checked);
    function moveStep(a,b) {
        const list=selected().map(p=>p.value);
        if(!list.includes(a)||!list.includes(b)) return;
        const i=list.indexOf(b);
        list.splice(list.indexOf(a),1);
        list.splice(i,0,a);
        order=list.concat(order.filter(id=>!list.includes(id)));
        drawSteps();
        steps.children[i].focus();
    }
    function drawSteps() {
        steps.replaceChildren();
        const active=selected();
        active.forEach((p,i)=>{
            const li=document.createElement('li');
            li.textContent=(i+1)+' · '+p.parentElement.textContent.trim();
            li.className='rounded border p-2 cursor-pointer';
            li.tabIndex=0;
            li.draggable=true;
            li.ondragstart=e=>e.dataTransfer.setData('text/plain',p.value);
            li.ondragover=e=>e.preventDefault();
            li.ondrop=e=>{e.preventDefault();moveStep(e.dataTransfer.getData('text/plain'),p.value)};
            li.onkeydown=e=>{
                if(!['ArrowUp','ArrowDown'].includes(e.key))return;
                e.preventDefault();
                moveStep(p.value,active[i+(e.key==='ArrowUp'?-1:1)]?.value);
            };
            steps.append(li);
        });
    }
    products.forEach(p=>p.onchange=drawSteps);
    drawSteps();
    const saved = new Map();
    try {
        for (const [name, values] of JSON.parse(localStorage.getItem(key) || '[]')) {
            if (typeof name === 'string' && Array.isArray(values)) saved.set(name, values);
        }
    } catch { status.textContent = 'Không đọc được cấu hình trên máy.'; }

    function showPresets(name = '') {
        presets.length = 1;
        for (const id of saved.keys()) presets.add(new Option(id, id));
        presets.value = name;
        remove.disabled = !name;
    }
    function persist(name) {
        showPresets(name);
        try {
            localStorage.setItem(key, JSON.stringify([...saved]));
            status.textContent = 'Đã cập nhật cấu hình trên trình duyệt này.';
        } catch { status.textContent = 'Chỉ giữ cấu hình trong phiên này vì không ghi được bộ nhớ.'; }
    }
    showPresets();
    presets.onchange = () => {
        remove.disabled = !presets.value;
        if (!presets.value) return;
        const ids=[...new Set(saved.get(presets.value))].filter(id=>products.some(p=>p.value===id));
        order=ids.concat(order.filter(id=>!ids.includes(id)));
        for (const p of products) p.checked=ids.includes(p.value);
        drawSteps();
    };
    byId('bundle-save').onclick = () => {
        if (!selected().length) return status.textContent = 'Hãy chọn sản phẩm.';
        const name = prompt('Tên cấu hình', presets.value)?.trim().slice(0, 60);
        if (!name || (saved.has(name) && !confirm('Ghi đè cấu hình ' + name + '?'))) return;
        saved.set(name, selected().map(p => p.value));
        persist(name);
    };
    remove.onclick = () => {
        if (!confirm('Xóa cấu hình ' + presets.value + '?')) return;
        saved.delete(presets.value);
        persist('');
    };

    function limit(text, count) {
        const chars = Array.from(text);
        if (chars.length <= count) return text;
        const head = chars.slice(0, count - 1).join('');
        return (head.replace(/\s+\S*$/, '').trim() || head) + '…';
    }
    function subtitles(text) {
        const stamp = words => {
            const ms = Math.round(words * 1000 / 3);
            return [Math.floor(ms / 3600000), Math.floor(ms / 60000) % 60, Math.floor(ms / 1000) % 60]
                .map(n => String(n).padStart(2, '0')).join(':') + ',' + String(ms % 1000).padStart(3, '0');
        };
        const words = text.split(/\s+/), rows = [];
        for (let i = 0; i < words.length; i += 9) {
            const cue = words.slice(i, i + 9);
            rows.push([rows.length + 1, stamp(i) + ' --> ' + stamp(i + cue.length), cue.join(' ')].join('\n'));
        }
        return rows.join('\n\n') + '\n';
    }

    const sizes = {cover:[1200,630], thumb:[1280,720], square:[1080,1080]};
    function makeCard(type, title, url) {
        const canvas = document.createElement('canvas');
        [canvas.width, canvas.height] = sizes[type];
        canvas.className = 'rounded-xl w-full';
        const {width:w,height:h} = canvas, ctx = canvas.getContext('2d');
        const gradient = ctx.createLinearGradient(0, 0, w, h);
        gradient.addColorStop(0, '#10182f');
        gradient.addColorStop(1, '#243d88');
        ctx.fillStyle = gradient;
        ctx.fillRect(0, 0, w, h);
        ctx.fillStyle = '#58e6d7';
        ctx.fillRect(72, 68, 52, 8);
        ctx.font = 'bold 28px Arial';
        ctx.fillText('iNew', 145, 82);
        const lines = [];
        let size = 82;
        do {
            lines.length = 0;
            ctx.font = 'bold ' + size + 'px Arial';
            for (const word of title.split(/\s+/)) {
                const last = lines.length - 1;
                if (last >= 0 && ctx.measureText(lines[last] + ' ' + word).width <= w - 144) lines[last] += ' ' + word;
                else lines.push(word);
            }
            if (lines.length * size * 1.23 <= h - 235 || size <= 30) break;
            size -= 4;
        } while (true);
        ctx.fillStyle = 'white';
        const top = h / 2 - (lines.length - 1) * size * .615 + size / 3;
        lines.forEach((line, i) => ctx.fillText(line, 72, top + i * size * 1.23, w - 144));
        if (url) {
            ctx.font = '28px Arial';
            ctx.fillStyle = '#c1d8ff';
            ctx.fillText(new URL(url).hostname, 72, h - 58, w - 144);
        }
        return canvas;
    }

    function render(product, content) {
        const row = document.createElement('div');
        row.className = 'space-y-2 border rounded-xl p-3';
        const label = document.createElement('b'), save = document.createElement('button');
        label.textContent = product.parentElement.textContent.trim();
        save.type = 'button';
        save.textContent = 'Tải xuống';
        save.className = 'ml-3 text-blue-700 underline';
        const image = content instanceof HTMLCanvasElement;
        const ext = image ? 'png' : ({web:'md', srt:'srt'}[product.value] || 'txt');
        const preview = image ? content : document.createElement('textarea');
        if (!image) {
            preview.value = content;
            preview.rows = 5;
            preview.className = 'w-full p-2 rounded border';
            preview.setAttribute('aria-label', label.textContent);
        }
        save.onclick = () => {
            const a = document.createElement('a');
            a.download = 'inew-' + postId + '-' + product.value + '.' + ext;
            a.href = image ? content.toDataURL('image/png') : URL.createObjectURL(new Blob([preview.value], {type:'text/plain;charset=utf-8'}));
            a.click();
            if (!image) setTimeout(() => URL.revokeObjectURL(a.href), 30000);
        };
        row.append(label, save, preview);
        output.append(row);
    }

    let stop = false;
    byId('bundle-stop').onclick = () => { stop = true; };
    byId('bundle-start').onclick = async () => {
        const queue = selected(), aiCount = queue.filter(p => p.hasAttribute('data-ai')).length;
        if (!queue.length) return status.textContent = 'Hãy chọn ít nhất một sản phẩm.';
        const edited = useTransfer.value==='draft' ? transferred.trim() : byId('editor-text')?.value.trim();
        const text = edited || source.text.trim() || source.title.trim();
        if (!text && aiCount < queue.length) return status.textContent = 'Cần nhập văn bản để tạo sản phẩm tại máy.';
        if (output.childElementCount && !confirm('Thay các bản nháp bên dưới? Hãy tải về trước nếu cần giữ lại.')) return;
        if (aiCount && !confirm('Gọi ' + aiCount + ' tác vụ AI có thể tính phí. Tiếp tục?')) return;
        let url = '';
        try { if (/^https?:\/\//i.test(source.url)) url = new URL(source.url).href; } catch {}
        const ref = url ? '\n\nNguồn: ' + url : '';
        const title = limit((!edited && source.title.trim()) || text.split(/\n|(?<=[.!?])\s/)[0], 140);
        const local = {
            facebook: () => limit(text, 900) + ref,
            telegram: () => limit(text, 550) + (url ? '\n\n↗ ' + url : ''),
            tiktok: () => limit(text.replace(/\s+/g, ' '), 200) + ref,
            youtube: () => limit(title, 100),
            web: () => '# ' + title + '\n\n' + (text.startsWith(title) ? text.slice(title.length).trim() : text) + ref,
            srt: () => subtitles(text),
        };
        output.replaceChildren();
        stop = false;
        let done = 0, failed = 0;
        root.querySelector('fieldset').disabled = true;
        byId('bundle-stop').hidden = !aiCount;
        try {
            for (const p of queue) {
                if (stop) break;
                const label = p.parentElement.textContent.trim();
                status.textContent = 'Đang tạo ' + label + ' · ' + (done + failed + 1) + '/' + queue.length;
                try {
                    if (p.hasAttribute('data-ai')) {
                        const data = await postJson('/api/ai-assist', {post_id:postId, action:p.value});
                        if (data.usage) showAiUsage(data.usage);
                        if (!data.success || !data.result || /^(Lỗi kết nối tới nhà cung cấp AI|Chưa cấu hình API key AI)/.test(data.result)) throw new Error(data.error || 'AI chưa trả nội dung.');
                        render(p, data.result);
                    } else {
                        render(p, sizes[p.value] ? makeCard(p.value, title, url) : local[p.value]());
                    }
                    done++;
                } catch (err) {
                    failed++;
                    const warning = document.createElement('p');
                    warning.className = 'text-rose-700';
                    warning.textContent = label + ' · ' + err.message;
                    output.append(warning);
                    if (p.hasAttribute('data-ai')) break;
                }
            }
        } finally {
            root.querySelector('fieldset').disabled = false;
            byId('bundle-stop').hidden = true;
            status.textContent = 'Đã tạo ' + done + '/' + queue.length + ' · Lỗi ' + failed + ' · Chưa chạy ' +
                (queue.length - done - failed) + '. Tải về để giữ bản nháp trước khi rời trang.';
        }
    };
})();
