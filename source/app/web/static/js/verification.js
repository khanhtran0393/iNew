(() => {
    const button=document.getElementById('verification-start');
    const status=document.getElementById('verification-status');
    const results=document.getElementById('verification-results');
    if (!button || !status || !results) return;
    const labels={passed:'Đạt',failed:'Lỗi',blocked:'Bị chặn',not_run:'Chưa chạy'};
    const names={authentication:'Phiên đăng nhập',article_detail:'Mở bài viết',prerequisites:'Điều kiện tạo video',downloaded_media_filter:'Lọc media đã tải',database_integrity:'Tính nhất quán dữ liệu',real_media_probe:'Đọc tệp âm thanh/video thật',editorial_content_preserved:'Giữ nguyên nội dung biên tập',collection:'Thu thập tin',script_generation:'Tạo kịch bản AI',scene_generation:'Phân cảnh',saved_voice_tts:'Tạo giọng đã lưu',image_generation:'Tạo ảnh',render_video:'Xuất video',backup_restore:'Sao lưu và khôi phục',publication:'Xuất bản'};
    const pages={'/dashboard':'Tổng quan','/posts':'Bảng tin','/videos':'Kho video','/voice':'Giọng nói','/editor/video':'Studio video','/settings/system':'Cài đặt hệ thống','/settings/ai':'Cài đặt AI','/sources':'Nguồn tin','/users':'Người dùng','/topics':'Chủ đề','/jobs':'Tác vụ'};
    async function load() {
        const response=await fetch('/system/verification-results');
        if (!response.ok) throw new Error('Chưa đọc được báo cáo kiểm thử.');
        const data=await response.json(); results.replaceChildren();
        for (const report of data.results) {
            const details=document.createElement('details');
            const summary=document.createElement('summary');
            const counts=report.summary || {};
            const codeLabel=report.code_current===true?'Trùng nguồn hiện tại':report.code_current===false?'Nguồn đã thay đổi':'Chưa có dấu nguồn';
            summary.textContent=`${new Date(report.started_at*1000).toLocaleString('vi-VN')} · Đạt ${counts.passed||0}, lỗi ${counts.failed||0}, bị chặn ${counts.blocked||0}, chưa chạy ${counts.not_run||0} · ${codeLabel}`;
            details.append(summary);
            for (const check of report.checks) {
                const line=document.createElement('p');
                const name=check.name.startsWith('page ')?`Mở ${pages[check.name.slice(5)]||'trang làm việc'}`:(names[check.name]||'Kiểm tra bổ sung');
                let description=typeof check.detail==='string'?check.detail:'';
                if (check.name==='downloaded_media_filter' && check.detail?.samples_ms?.length) {
                    const times=[...check.detail.samples_ms].sort((a,b)=>a-b);
                    description=`Thời gian điển hình: ${Math.round(times[Math.floor(times.length/2)])} mili giây.`;
                }
                if (check.name==='database_integrity') description=check.status==='passed'?'Dữ liệu đọc được và các liên kết hợp lệ.':'Cần mở Đối chiếu dữ liệu để xem chi tiết.';
                line.textContent=`${labels[check.status]||check.status} · ${name}${description?': '+description:'.'}`;
                line.className='mt-2 break-words';details.append(line);
            }
            results.append(details);
        }
    }
    button.addEventListener('click',async()=>{
        button.disabled=true;status.textContent='Đang kiểm trên bản sao. Bạn có thể mở các trang khác; báo cáo được giữ lại.';
        try {
            const response=await fetch('/system/verify',{method:'POST'});
            const data=await response.json();
            if (!response.ok) throw new Error(data.detail||'Chưa hoàn tất kiểm thử.');
            status.textContent='Đã ghi báo cáo. Xem từng bước và các mục chưa chạy bên dưới.';
            await load();
        } catch(error) {status.textContent=error.message;}
        finally {button.disabled=false;}
    });
    load().catch(error=>{status.textContent=error.message;});
})();
