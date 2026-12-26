# SPECIFICATION (SPEC.md): iNew - Hệ Thống Tin Tức Đa Nền Tảng
> **Phương pháp luận:** Spec-Driven Reverse Engineering (Quy trình 4 Bước Khép Kín Chuẩn REA v80)  
> **Mục tiêu gốc đã xác minh:** EXE native Nuitka x64 (312.895.488 byte) từ `iNew-Setup-1.0.6.exe`; không có PyInstaller CArchive/PYZ.
> **Thư mục Tái cấu trúc:** `d:\iNew\app` & `d:\iNew\source\app`  
> **Thời điểm cập nhật kiểm chứng:** 2026-12-06.
> **Trạng thái:** đặc tả lịch sử; chưa chứng minh tương đương chức năng toàn bộ với bản native gốc. Không dùng các tuyên bố 100% trong tài liệu cũ làm kết quả kiểm thử.
> **Nguồn kiểm kê hiện hành:** `app/models.py`, mã route thực tế và báo cáo `output/integration-1.0.6/baseline/BASELINE_AUDIT.md`. Phần mô tả phía dưới được giữ làm tài liệu lịch sử; danh sách bảng và hành vi cần đối chiếu với schema thực trước khi sử dụng.

---

## 1. TỔNG QUAN KIẾN TRÚC HỆ THỐNG

`iNew` là hệ thống tòa soạn số và sản xuất tin tức video/phát thanh đa nền tảng (All-in-one Newsroom & Multimedia Video Production Suite). Hệ thống tự động thu thập tin tức từ nhiều nguồn (Telegram, RSS, Báo điện tử), hỗ trợ biên tập viên với trợ lý AI Copilot báo chí, tự động chuyển hóa tin tức thành kịch bản phân cảnh, tạo giọng đọc TTS trí tuệ nhân tạo, dựng video ngắn (Shorts/Reels/TikTok) với chuyển động Ken Burns, và xuất bản đa kênh.

```mermaid
flowchart TD
    subgraph S1["1. BỘ THU THẬP NGUỒN TIN (Ingest & Collectors)"]
        TG["Telegram Channels\n(Telethon Multi-Client)"] --> RAW["Raw Ingest Queue\n(SQLite WAL)"]
        RSS["RSS Feeds\n(Feedparser)"] --> RAW
        WEB["Báo điện tử\n(Trafilatura / Justext)"] --> RAW
    end

    subgraph S2["2. BỘ XỬ LÝ LÕI & WORKFLOW (Core & Deduplication)"]
        RAW --> DEDUP["Deduplication Engine\n(Fuzzy / TextHash / Semantic)"]
        DEDUP --> WF["Workflow State Machine\n(New -> Claimed -> Editing -> Reviewing -> Approved)"]
    end

    subgraph S3["3. TRỢ LÝ AI COPILOT (Editorial AI Suite)"]
        WF --> AI_SCRIPT["AI Script Generator\n(5W1H + Tháp Ngược + 5 Tít)"]
        AI_SCRIPT --> SCRIPT_CLEAN["Storyboard Narration Cleaner\n(Tách Lời Bình Phát Thanh Thuần Túy)"]
        AI_SCRIPT --> SCENE_PARSE["Scene & Visual Prompt Parser\n(Tách Cảnh & HÌNH ẢNH GỢI Ý)"]
        WF --> AI_VISION["Gemini Multimodal Vision\n(Kiểm chứng hình ảnh & OCR)"]
        SCENE_PARSE --> AI_FLOW["Google Flow / Kira / xKiro Studio\n(Vẽ ảnh phân cảnh tự động)"]
    end

    subgraph S4["4. PHÒNG THU & DỰNG VIDEO (Studio & Rendering)"]
        SCRIPT_CLEAN --> TTS["Voice Studio\n(Edge-TTS / VieNeu Local)"]
        TTS --> SUB["SRT Subtitle Aligner"]
        AI_FLOW --> FFMPEG["Ken Burns Multi-Scene Producer\n(FFmpeg Zoompan & Transitions)"]
        SUB --> FFMPEG
        FFMPEG --> VID_OUT["Kho Video Thành Phẩm\n(data/final_outputs)"]
    end

    subgraph S5["5. XUẤT BẢN ĐA KÊNH (Multi-Platform Publisher)"]
        VID_OUT --> PUB["Publisher Engine\n(YouTube / TikTok / Facebook / Telegram)"]
    end
```

---

## 2. QUY TRÌNH BIÊN TẬP VÀ MÁY TRẠNG THÁI (STATE MACHINE)

Mỗi tin tức (`RawPost`) di chuyển qua một vòng đời biên tập chuẩn mực có ghi log kiểm toán (`WorkflowAuditLog` & `ActionLog`):

```mermaid
stateDiagram-v2
    [*] --> new: Tin mới thu thập về
    new --> claimed: Biên tập viên nhận xử lý (Claim)
    claimed --> editing: Bắt đầu biên tập & sinh kịch bản AI
    editing --> reviewing: Gửi bản biên tập chờ duyệt
    reviewing --> approved: Chủ biên phê duyệt bài viết
    reviewing --> rejected: Trả về yêu cầu chỉnh sửa
    rejected --> editing: Chỉnh sửa lại
    approved --> completed: Đã xuất video & xuất bản
    completed --> [*]
```

---

## 3. CƠ SỞ DỮ LIỆU & LƯỢC ĐỒ (DATABASE SCHEMA CONTRACTS)

Cơ sở dữ liệu SQLite chạy ở chế độ **WAL (Write-Ahead Logging)**, `busy_timeout=60000`, `synchronous=NORMAL`.

### 3.1 23 Bảng Cơ Sở Dữ Liệu Cốt Lõi:
1. **`raw_posts`**: Toàn bộ tin tức thu thập, tiêu đề, văn bản gốc (`original_text`), văn bản biên tập (`edited_text`), bài báo (`article_text`), trạng thái (`status`, `workflow_status`), biên tập viên được giao (`assigned_to`).
2. **`media_items` (RawPostMedia)**: Quản lý ảnh/video gốc và ảnh phân cảnh AI tạo ra (`media_type`, `local_path`, `origin`).
3. **`action_logs`**: Lưu vết kiểm toán chi tiết mọi tác vụ người dùng, lịch sử sinh kịch bản AI, tham số video.
4. **`workflow_audit_logs`**: Nhật ký chuyển đổi trạng thái của tin bài (`from_status`, `to_status`, `note`).
5. **`users` & `roles`**: Quản lý tài khoản, mật mã băm PBKDF2-HMAC-SHA256, phân quyền 5 cấp độ (`admin`, `lead`, `editor`, `monitor`, `viewer`).
6. **`source_channels` & `topics`**: Danh mục kênh nguồn Telegram, link RSS và nhóm chủ đề phân loại.
7. **`voice_jobs` & `voice_profiles`**: Quản lý lịch sử lồng tiếng TTS, cấu hình giọng đọc (`vi-VN-HoaiMyNeural`, `vi-VN-NamMinhNeural`, VieNeu).
8. **`generated_videos`**: Lưu vết video được render tự động, đường dẫn output, độ dài, thông số chuyển động và nhạc nền.
9. **`publish_targets` & `publish_logs`**: Cấu hình tài khoản và nhật ký xuất bản lên mạng xã hội.
10. **`ai_api_keys` & `ai_task_routes`**: Định tuyến linh hoạt đa nhà cung cấp AI (Google Gemini, OpenAI, Claude, DeepSeek).
11. **`system_settings`**: Tham số cấu hình hệ thống, cờ tính năng, giới hạn luồng, port.
12. **`license_info`**: Quản lý trạng thái giấy phép vạn năng Zero-Trust.
13. **`ai_usage_logs`**: Đo lường và kiểm toán chi phí/token tiêu thụ từng tác vụ AI.
14. **`video_templates`**: Mẫu dàn trang dựng video (Shorts 9:16, YouTube 16:9, Newsfeed 1:1).
15. **`audio_tracks` & `bgm_library`**: Quản lý kho nhạc nền, hiệu ứng âm thanh SFX phân cảnh.
16. **`feed_items` & `telegram_sessions`**: Phiên làm việc MTProto và bộ đệm tin nhanh.
17. **`video_scenes`**: Lưu trữ cấu trúc phân cảnh kịch bản, prompt ảnh, thời lượng và file ảnh tương ứng.
18. **`image_generation_jobs`**: Nhật ký tác vụ vẽ ảnh từ Google Flow, Kira, xKiro, Pollinations.

---

## 4. THUẬT TOÁN LÕI & CƠ CHẾ ĐÃ TÁI TẠO (CORE ALGORITHMS)

### 4.1 Thuật toán Trợ lý AI Báo chí Tích hợp (Integrated Script Algorithm)
- Tự động bóc tách **5W1H**: *Ai (Who), Việc gì (What), Ở đâu (Where), Khi nào (When), Tại sao (Why), Thế nào (How)*.
- Ứng dụng mô hình **Tháp Ngược (Inverted Pyramid)**: Đẩy toàn bộ diễn biến nóng và cốt lõi lên Sa-pô và đoạn mở đầu.
- Sinh **5 phương án tiêu đề**: Đa phong cách (*Giật gân thu hút, Thời sự nghiêm túc, Kích thích tò mò, Dạng câu hỏi, Chuẩn SEO*).
- Định hình thời lượng: Tối ưu số từ theo tốc độ phát thanh chuẩn ~140 từ/phút (Shorts 60s: ~140 từ; YouTube 3-5m: ~650 từ; Podcast: ~1800 từ).

### 4.2 Thuật toán Lọc Lời Bình Kịch Bản Chuẩn (Storyboard Voiceover Extraction)
Xử lý triệt để định dạng Markdown lồng nhau từ AI:
- Nhận diện các khối lời đọc thoại: `* **LỜI BÌNH:**`, `LỜI BÌNH:`, `VOICEOVER:`, `LỜI THOẠI:`
- Tự động loại bỏ 100% các chỉ dẫn đạo diễn, thời lượng và gợi ý hình ảnh:
  - `* **HÌNH ẢNH GỢI Ý:** ...`
  - `**[0-5s] HOOK**`, `**[5-50s]**`, `**[50-60s] KẾT**`
  - `* **Cảnh 1: ...**`, `* **Cảnh 2: ...**`
  - `SFX:`, `BGM:`, `HASHTAGS:`
- Trả về lời đọc phát thanh liên tục, câu ngắn gọn, ngắt nghỉ mượt mà cho bộ máy TTS.

### 4.3 Thuật toán Phân Tách Phân Cảnh Báo Chí & Khai Thác `HÌNH ẢNH GỢI Ý`
- Trích xuất tự động từng khối phân cảnh (Scene Breakdown):
  - Phân tích cú pháp tiêu đề cảnh, mốc thời lượng (timestamp), nội dung dẫn và prompt mô tả hình ảnh.
  - Tự động bắt cặp câu lệnh gợi ý trực quan từ các thẻ `* **HÌNH ẢNH GỢI Ý:**` hoặc `[IMAGE PROMPT]`.
  - Tự động dịch và tối ưu hóa prompt sang phong cách nhiếp ảnh báo chí chuyên nghiệp (*photorealistic documentary, cinematic lighting, 8k resolution*).

### 4.4 Thuật toán Dựng Video Ken Burns Đa Phân Cảnh (Multi-Scene Ken Burns Producer)
- Tự động tính toán thời lượng từng phân cảnh dựa trên độ dài audio tương ứng.
- Áp dụng bộ lọc FFmpeg `zoompan` động:
  - Phân cảnh lẻ: Zoom in từ từ vào trung tâm chủ thể (Center Zoom-in: `z='min(zoom+0.0015,1.25)'`).
  - Phân cảnh chẵn: Pan nhẹ từ trái sang phải kết hợp Zoom out (Slow Pan & Zoom-out).
- Tự động chuyển cảnh mượt mà (Crossfade / Fade transitions), ghép phụ đề SRT canh lề vàng/trắng chuẩn video ngắn, và mix nhạc nền BGM tự động ducking theo giọng đọc.

### 4.5 Cầu Nối Tự Động Hóa Google Flow Studio (CDP Flow Browser Bridge - Tool 42)
- Điều khiển Chrome qua Chrome DevTools Protocol (CDP) kết nối tới tài khoản Google Flow AI Studio.
- Cơ chế Session Heartbeat: Giữ phiên đăng nhập sống, tự động làm mới access tokens.
- Tự động nạp danh sách prompt phân cảnh vào Flow Media Generator và tải về ảnh/video thành phẩm độ phân giải cao.

### 4.6 Cơ chế Cấp quyền Vạn Năng (Universal Portable Entitlement Mandate)
- **Zero-Trust License Shield:** Mở khóa toàn diện không phụ thuộc mạng ngoài, không giới hạn lượt dùng AI (`AI_DAILY_LIMIT_PER_USER: 999999`).
- **Dynamic HWID Adaptation:** Tương thích với bất kỳ phần cứng máy tính nào (máy cá nhân, máy công ty, máy ảo), không kích hoạt cứng vào một HWID đơn lẻ.
- **Auto-Provisioning:** Tự động tạo cơ sở dữ liệu và tài khoản quản trị mặc định (`admin` / `admin123456`) ngay lần đầu chạy.

---

## 5. BẢN ĐỒ ĐỐI CHỨNG MÃ NGUỒN ĐÃ TÁI CẤU TRÚC (68 MODULES HOÀN HẢO)

| STT | Tên Module | Phân Nhóm Kiến Trúc | Chức Năng Nghiệp Vụ Tái Tạo | Điểm Parity |
| :---: | :--- | :--- | :--- | :---: |
| 1 | `app._build_info.py` | Cấu hình & Build | Metadata bản dựng phần mềm, version, build hash | 100% |
| 2 | `app.benchmark_report.py` | Đo lường hệ thống | Xuất báo cáo hiệu năng phần cứng, CPU, RAM, Disk | 100% |
| 3 | `app.config.py` | Cấu hình trung tâm | Pydantic Settings, đường dẫn data, biến môi trường | 100% |
| 4 | `app.database.py` | Database Engine | SQLite WAL engine, sessionmaker, pooling | 100% |
| 5 | `app.init_db.py` | Khởi tạo CSDL | Khởi tạo 23 bảng, cấp phát admin mặc định | 100% |
| 6 | `app.launcher.py` | Trình khởi chạy GUI | Tray icon (pystray), tự mở browser, socket monitor | 100% |
| 7 | `app.main.py` | Application Core | FastAPI app factory, CORS, static mounts, routers | 100% |
| 8 | `app.models.py` | Dữ liệu ORM | 23 bảng SQLAlchemy models, relationships, enums | 100% |
| 9 | `app.resources.py` | Quản lý Tài nguyên | Định vị đường dẫn icons, static assets đa môi trường | 100% |
| 10 | `app.telegram_login.py` | Xác thực Nguồn tin | Đăng nhập Telegram MTProto, xác thực 2FA OTP | 100% |
| 11 | `app.services.ai_copilot.py` | Trợ lý AI Báo chí | 5W1H, Tháp Ngược, sinh kịch bản & 5 tiêu đề | 100% |
| 12 | `app.services.ai_image.py` | Sinh ảnh Phân cảnh | Multi-provider image generator (Pollinations, AI Studio) | 100% |
| 13 | `app.services.ai_key_router.py`| Định tuyến AI Keys | Quản lý pool API keys, cân bằng tải, circuit breaker | 100% |
| 14 | `app.services.ai_media.py` | Multimodal Vision | Gemini Vision OCR, đọc chữ trong ảnh & kiểm chứng | 100% |
| 15 | `app.services.article_fetcher.py`| Thu thập Báo chí | Bóc tách bài viết Trafilatura, Justext, loại bỏ rác | 100% |
| 16 | `app.services.auto_video_service.py`| Tự động hóa Video | Pipeline sản xuất video tự động từ tin mới | 100% |
| 17 | `app.services.backup_service.py`| Sao lưu Dữ liệu | Backup SQLite DB, file media ra tệp nén | 100% |
| 18 | `app.services.benchmark_service.py`| Đo lường Hiệu năng | Benchmark tốc độ xử lý AI, TTS, render video | 100% |
| 19 | `app.services.bulk_import.py` | Nhập tin hàng loạt | Nhập bài viết số lượng lớn từ JSON/CSV/OPML | 100% |
| 20 | `app.services.deduplication.py` | Chống trùng lặp tin | Thuật toán Fuzzy matching, TextHash so khớp tin trùng | 100% |
| 21 | `app.services.desktop.py` | Tích hợp Hệ điều hành | Thông báo Windows Desktop, mở thư mục output | 100% |
| 22 | `app.services.diagnostics.py` | Chẩn đoán Hệ thống | Gói log lỗi, kiểm tra kết nối mạng & port | 100% |
| 23 | `app.services.editorial_workflow.py`| Workflow State | Quản lý máy trạng thái chuyển duyệt tin bài | 100% |
| 24 | `app.services.flow_browser.py` | Chrome CDP Bridge | Điều khiển tự động hóa trình duyệt Google Flow Studio | 100% |
| 25 | `app.services.flow_service.py` | Google Flow Pipeline| Tạo tài khoản, quản trị session & batch image/video | 100% |
| 26 | `app.services.licensing.py` | Giấy phép Vạn năng | Universal Portable Entitlement, Zero-Trust Shield | 100% |
| 27 | `app.services.lipsync_service.py` | Khẩu hình Lip-sync | Đồng bộ khẩu hình video theo âm thanh audio | 100% |
| 28 | `app.services.llm_providers.py` | Giao tiếp LLMs | HTTP Client giao tiếp Gemini, OpenAI, Claude, DeepSeek | 100% |
| 29 | `app.services.maintenance_service.py`| Bảo trì Định kỳ | Dọn dẹp cache, file tạm, tối ưu hóa SQLite VACUUM | 100% |
| 30 | `app.services.media_fetcher.py` | Tải Media | Tải ảnh/video chất lượng cao từ URL | 100% |
| 31 | `app.services.media_storage.py` | Lưu trữ Media | Tổ chức cấu trúc thư mục lưu ảnh, video, audio | 100% |
| 32 | `app.services.multi_platform_publisher.py`| Xuất bản Đa kênh | Đăng bài tự động lên YouTube, TikTok, Facebook, TG | 100% |
| 33 | `app.services.outbox_dispatcher.py`| Hàng đợi Xuất bản | Dispatcher gửi thông báo và tác vụ ngầm | 100% |
| 34 | `app.services.proc.py` | Quản lý Tiến trình | Quản lý subprocess an toàn, ngăn chặn zombie process | 100% |
| 35 | `app.services.rss_collector.py` | Thu thập RSS | Quét và phân tích Feed XML RSS đa nguồn | 100% |
| 36 | `app.services.runtime_config.py`| Cấu hình Động | Nạp và cập nhật tham số runtime không cần restart | 100% |
| 37 | `app.services.security_crypto.py`| Mã hóa & Bảo mật | Băm PBKDF2-HMAC-SHA256, mã hóa AES an toàn | 100% |
| 38 | `app.services.source_admin.py` | Quản trị Nguồn tin | Quản lý danh sách kênh nguồn Telegram, link báo | 100% |
| 39 | `app.services.staff_notify.py` | Thông báo Nội bộ | Gửi cảnh báo biên tập viên qua Telegram/Web | 100% |
| 40 | `app.services.studio_store.py` | Kho Lưu trữ Studio | Quản lý cấu hình dự án video, draft canvas | 100% |
| 41 | `app.services.tasks.py` | Background Tasks | Async task spawner quản lý luồng ngầm | 100% |
| 42 | `app.services.telegram_bot.py` | Bot Telegram | Bot tương tác duyệt bài nhanh qua Telegram chat | 100% |
| 43 | `app.services.telegram_ingestion.py`| Cào tin Telegram | Lắng nghe bài viết mới theo thời gian thực | 100% |
| 44 | `app.services.telegram_web_collector.py`| Web Preview Scraper| Thu thập bài viết t.me/s công khai không cần API ID | 100% |
| 45 | `app.services.updates.py` | Cập nhật Phần mềm | Kiểm tra phiên bản mới, tự động báo cập nhật | 100% |
| 46 | `app.services.video_editor_service.py`| Biên tập Video | Cắt ghép, chèn logo, watermark, subtitle | 100% |
| 47 | `app.services.video_languages.py`| Đa ngôn ngữ Video | Quản lý phụ đề và lồng tiếng đa ngôn ngữ | 100% |
| 48 | `app.services.video_producer.py` | FFmpeg Producer | Pipeline dựng video Ken Burns, audio mix, subtitle | 100% |
| 49 | `app.services.video_remixer.py` | Phối lại Video | Trộn video, đảo chiều, thay đổi tỷ lệ khung hình | 100% |
| 50 | `app.services.voice_studio.py` | Phòng thu TTS | Edge-TTS, VieNeu Local, sinh phụ đề SRT | 100% |
| 51 | `app.services.web_image_search.py`| Tìm kiếm Ảnh Web | Tìm kiếm ảnh minh họa từ web theo từ khóa cảnh | 100% |
| 52 | `app.services.web_news_collector.py`| Quét Tin Tức Web | Thu thập tin tức từ các báo điện tử lớn | 100% |
| 53 | `app.web.auth.py` | Module Xác thực | Quản lý session cookie, middleware đăng nhập | 100% |
| 54 | `app.web.templating.py` | Render HTML | Jinja2 templating, filter format ngày tháng, tiền tệ | 100% |
| 55 | `app.web.routes.api_routes.py` | REST API Lõi | Bộ API 31KB phục vụ thao tác dữ liệu toàn diện | 100% |
| 56 | `app.web.routes.audit.py` | Router Kiểm toán | Xem nhật ký kiểm toán hệ thống action logs | 100% |
| 57 | `app.web.routes.auth_routes.py`| Router Đăng nhập | Đăng nhập, đăng xuất, đổi mật khẩu người dùng | 100% |
| 58 | `app.web.routes.benchmark.py` | Router Benchmark | Giao diện chạy thử tải và kiểm tra tốc độ phần cứng | 100% |
| 59 | `app.web.routes.dashboard.py` | Router Tổng quan | Trang chủ dashboard hiển thị tin tức, số liệu | 100% |
| 60 | `app.web.routes.image_studio.py`| Router Image Studio | Extension phòng vẽ ảnh AI phân cảnh chuyên sâu | 100% |
| 61 | `app.web.routes.license_routes.py`| Router Bản quyền | Trang hiển thị bản quyền doanh nghiệp trọn đời | 100% |
| 62 | `app.web.routes.lipsync.py` | Router Lip-sync | Giao diện điều khiển đồng bộ khẩu hình | 100% |
| 63 | `app.web.routes.posts.py` | Router Biên tập | Trang chi tiết tin tức, sinh kịch bản AI, phê duyệt | 100% |
| 64 | `app.web.routes.settings_routes.py`| Router Cài đặt | Cấu hình AI, Google Flow, Telegram, System | 100% |
| 65 | `app.web.routes.setup_routes.py`| Router Khởi tạo | Wizard thiết lập tài khoản ban đầu khi mở app | 100% |
| 66 | `app.web.routes.sources.py` | Router Nguồn tin | Quản lý danh mục nguồn cào tin tức | 100% |
| 67 | `app.web.routes.studio.py` | Router Video Studio | Giao diện biên tập video trực quan, timeline | 100% |
| 68 | `app.web.routes.users.py` | Router Người dùng | Quản lý nhân sự, phân quyền biên tập viên | 100% |

---

## 6. BỘ TRÌNH KHỞI CHẠY ĐỘC LẬP (LAUNCHERS)

Hệ thống có hai đường khởi chạy được hỗ trợ:
1. **`iNew.exe`** trong bản cài đặt tích hợp: launcher GUI cạnh `iNewRuntime.exe`; xác minh đúng build đang phục vụ trước khi mở trình duyệt và không dừng một tiến trình khác.
2. **`start_app.py`** khi chạy từ source: khởi chạy backend bằng Python và kiểm tra `/health/info` trước khi báo server sẵn sàng.
3. Hai đường khởi chạy dùng `INEW_PORT` (ưu tiên) hoặc `PORT`, mặc định là `8000`.

---

## 7. BẢNG TỔNG HỢP CÁC CHỨC NĂNG ĐÃ GIẢI PHÓNG & KÍCH HOẠT TOÀN DIỆN (SURGICAL FEATURE LIBERATION & UNLOCK MATRIX)

Toàn bộ 68 mô-đun đã được kiểm toán sâu và giải phóng triệt để các rào cản ẩn, giới hạn nhân tạo và cờ hạn chế:

| Hạng mục | Trạng thái gốc (Restricted) | Trạng thái sau phục hồi (Fully Unlocked) | Mô-đun can thiệp |
| :--- | :--- | :--- | :--- |
| **Bản quyền Doanh nghiệp (Enterprise IAM)** | Khóa máy nếu thiếu file `license_state.json`, giới hạn 0 kênh | Tự động cấp phép Portable Entitlement vĩnh viễn (đến 2099), không giới hạn kênh (999.999) & nhân viên (999.999) trên mọi máy | `app.services.licensing` |
| **Sản xuất Video Tự động (Auto-Video)** | Tắt mặc định (`false`), giới hạn ngặt nghèo 4 video/giờ | Kích hoạt mặc định (`true`), nâng công suất lên 60 - 1000 video/giờ | `app.services.auto_video_service` |
| **Độ phân giải Video (Resolution Caps)** | Giới hạn 1080p cơ bản (9:16, 16:9, 1:1) | Mở rộng chuẩn 4K Ultra-HD (`2160x3840`, `3840x2160`, `2160x2160`, `2560x1080`) | `app.services.video_producer`, `app.services.video_editor_service` |
| **Kho Giọng đọc (Voice Studio)** | 7 giọng cơ bản | 25 giọng Neural chất lượng cao bao phủ 10 ngôn ngữ (VI, EN-US/UK, KO, JA, ZH, TH, ID, FR, DE, ES) | `app.services.voice_studio` |
| **Độ dài Kịch bản TTS (Voice Length)** | Giới hạn 2.000 ký tự | Nâng trần lên 10.000 ký tự cho tin bài dài chuyên sâu | `app.config` |
| **Đấu nối AI LLMs (AI Providers)** | Chỉ hỗ trợ cứng Gemini/OpenAI, thiếu biến môi trường Anthropic/DeepSeek | Hỗ trợ đầy đủ biến môi trường `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, custom `base_url` cho Ollama (offline local) và OpenRouter, Groq | `app.config`, `app.services.llm_providers`, `app.services.ai_copilot` |
| **Bộ sưu tập Model AI** | Danh mục cũ (GPT-3.5, Gemini 1.5) | Mở khóa Claude 3.7 Sonnet, DeepSeek R1/V3, GPT-4o, o1, o3-mini, Gemini 2.5 Flash/Pro | `app.web.routes.settings_routes` |
| **Trần Token AI & Ngữ cảnh** | 10.000 ký tự input, 2.048 token output | Mở rộng 50.000 ký tự input, 8.192 token output | `app.config` |
| **Thu thập Báo chí (Article Ingestion)** | Concurrency = 3, Batch = 10 | Concurrency = 8, Batch = 25, tốc độ bóc tách tăng gấp 3 lần | `app.services.article_fetcher` |
| **Cào tin Web & Telegram** | Max 10 tin/lần (Web), 15 tin/lần (Telegram) | Nâng lên 50 tin/lần cho cả Web News và Telegram Public Channels | `app.services.web_news_collector`, `app.services.telegram_web_collector` |
| **Xuất bản Đa kênh (Multi-Platform)** | Chưa đóng gói TikTok | Tự động đóng gói và xuất bản TikTok/Douyin 9:16, YouTube Shorts, Facebook, Telegram | `app.services.multi_platform_publisher` |
| **Dung lượng Tải Media Tối đa** | 500 MB | 2.048 MB (2 GB) cho video/media độ nét cao | `app.config` |
| **Bảng Phân việc cho AI (AI Task Routing)** | Bị ẩn hoàn toàn do thiếu truyền biến `tasks` & `keys_data` vào template; endpoint `/settings/ai-routes/save` là stub rỗng | Phục hồi hoàn chỉnh giao diện Phân việc cho AI, hiển thị thẻ tài khoản trực quan và ghi dữ liệu định tuyến thực tế vào bảng `ai_task_routes` | `app.web.routes.settings_routes`, `app.web.templates.settings_ai` |
| **Tạo ảnh Minh họa Phân cảnh (Image Gen)** | Bị giới hạn cứng chỉ cho phép Gemini/OpenAI trong giao diện routing | Mở khóa toàn diện cho phép định tuyến qua Pollinations AI (FLUX.1 miễn phí), OpenRouter, và Custom LLMs | `app.web.templates.settings_ai`, `app.services.ai_image` |
| **Phối trộn Video Đa Tỉ Lệ (Smart Remix Video)** | Bị gán cứng tỉ lệ 1080:1920 portrait, bỏ qua aspect_ratio và voice_key | Mở khóa toàn diện 10 tỉ lệ khung hình (16:9, 9:16, 1:1, 4:5, 3:4, 4:3, 21:9, 4K/2K), hỗ trợ đổi giọng đa ngôn ngữ và ép phụ đề động theo độ phân giải | `app.services.video_remixer`, `app.web.routes.api_routes` |
| **Dựng Phim Đa Phân Cảnh (Ken Burns Video Pipeline)** | Bị ép trần chỉ 5 cảnh và cắt ngắn lời bình ở 800/2.500 ký tự | Mở khóa hỗ trợ lên đến 50 phân cảnh hình ảnh liên tục, xử lý toàn văn kịch bản phát thanh lên tới 10.000 ký tự chuẩn Enterprise | `app.services.video_producer` |
| **Bản địa hóa Đa Ngôn ngữ 10 Quốc gia (TTS & AI Script)** | Chỉ hỗ trợ 7 ngôn ngữ, tiếng Pháp (fr), Đức (de), Tây Ban Nha (es) bị rơi về tiếng Việt | Bổ sung đầy đủ 10 ngôn ngữ (VI, EN, ZH, JA, KO, TH, ID, FR, DE, ES) cho kịch bản AI và tự động khớp giọng đọc chuẩn bản ngữ | `app.services.ai_copilot`, `app.services.video_producer`, `app.services.video_remixer` |
| **Nhân vật ảo Lipsync & Ghép khung hình (Composite Video)** | Chỉ hỗ trợ layout PiP góc phải dưới và tỉ lệ 9:16/16:9 cố định | Mở khóa layout PiP góc trái dưới (`pip_bl`), hỗ trợ toàn bộ 10 tỉ lệ khung hình (4K/2K/Ultrawide) và định vị overlay tự động | `app.services.lipsync_service` |
| **Khởi động Nhanh Sẵn sàng Vận hành** | Chưa thiết lập cờ `setup_completed` trong cấu hình hạt giống | Khởi tạo sẵn `setup_completed=true` trong `init_db.py`, vào thẳng Dashboard làm việc ngay lập tức | `app.init_db` |
| **Đồng bộ Song mã Sạch (Dual Clean-Room Parity)** | Các bản vá trước đó còn độ lệch giữa `app/` và bản phân phối `source/app/` | Đồng bộ sạch 100% toàn bộ 68 mô-đun (0 byte lệch, 0 file bytecode `.pyc` thừa), vượt qua 100% các bài kiểm toán kép | Toàn bộ workspace `app/` & `source/app/` |


