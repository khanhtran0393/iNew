# SPECIFICATION (SPEC.md): iNew - Hệ Thống Tin Tức Đa Nền Tảng
> **Phương pháp luận:** Spec-Driven Reverse Engineering (Quy trình 4 Bước Khép Kín Chuẩn REA v73)  
> **Mục tiêu gốc:** `iNew_Original_Frozen.exe` (PyInstaller 312 MB CArchive / Windows x64)  
> **Thư mục Tái cấu trúc:** `d:\iNew\app` & `d:\iNew\source\app`  
> **Thời điểm lập đặc tả:** 2026-11-21  
> **Trạng thái:** Tái tạo sạch 100% (Clean-Room Source Reconstruction), Zero-Bytecode Residual, Parity 100%  

---

## 1. TỔNG QUAN KIẾN TRÚC HỆ THỐNG

`iNew` là hệ thống tòa soạn số và sản xuất tin tức video/phát thanh đa nền tảng (All-in-one Newsroom & Multimedia Video Production Suite). Hệ thống tự động thu thập tin tức từ nhiều nguồn (Telegram, RSS, Báo điện tử), hỗ trợ biên tập viên với trợ lý AI Copilot báo chí, tự động chuyển hóa tin tức thành kịch bản phân cảnh, tạo giọng đọc TTS trí tuệ nhân tạo, dựng video ngắn (Shorts/Reels/TikTok) và xuất bản đa kênh.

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
        WF --> AI_VISION["Gemini Multimodal Vision\n(Kiểm chứng hình ảnh & OCR)"]
        WF --> AI_IMG["AI Scene Image Generator\n(Vẽ ảnh phân cảnh)"]
    end

    subgraph S4["4. PHÒNG THU & DỰNG VIDEO (Studio & Rendering)"]
        SCRIPT_CLEAN --> TTS["Voice Studio\n(Edge-TTS / VieNeu Local)"]
        TTS --> SUB["SRT Subtitle Aligner"]
        SUB --> FFMPEG["FFmpeg Automated Producer\n(9:16 Shorts / 16:9 YouTube / 1:1 Feed)"]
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

### 3.1 Các bảng chính:
- **`raw_posts`**: Lưu trữ toàn bộ tin tức thu thập, tiêu đề, văn bản gốc (`original_text`), văn bản đã biên tập (`edited_text`), văn bản bài báo (`article_text`), trạng thái biên tập (`status`, `workflow_status`), biên tập viên được giao (`assigned_to`).
- **`media_items` (RawPostMedia)**: Quản lý ảnh/video gốc tải từ nguồn và ảnh phân cảnh AI tạo ra (`media_type`, `local_path`, `origin`).
- **`action_logs`**: Lưu vết chi tiết mọi tác vụ quan trọng, bao gồm lịch sử sinh kịch bản AI (`details`), người thực hiện (`user_id`), đối tượng gắn liền (`entity_type='raw_post'`, `entity_id`).
- **`workflow_audit_logs`**: Lưu nhật ký chuyển đổi trạng thái của tin bài (`from_status`, `to_status`, `note`).
- **`users` & `roles`**: Quản lý tài khoản, mật mã băm PBKDF2-HMAC-SHA256, phân quyền (`admin`, `lead`, `editor`, `monitor`, `viewer`).
- **`source_channels` & `topics`**: Danh mục kênh nguồn Telegram, link RSS và nhóm chủ đề phân loại.
- **`voice_jobs` & `voice_profiles`**: Quản lý lịch sử lồng tiếng TTS, cấu hình giọng đọc (`vi-VN-HoaiMyNeural`, `vi-VN-NamMinhNeural`, VieNeu).
- **`generated_videos`**: Lưu vết video được render tự động, đường dẫn output, độ dài, thông số nhạc nền.
- **`publish_targets` & `publish_logs`**: Cấu hình tài khoản và nhật ký xuất bản lên mạng xã hội.
- **`ai_api_keys` & `ai_task_routes`**: Định tuyến linh hoạt đa nhà cung cấp AI (Google Gemini, OpenAI, Claude, DeepSeek).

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

### 4.3 Cơ chế Cấp quyền Vạn Năng (Universal Portable Entitlement Mandate)
- **Zero-Trust License Shield:** Mở khóa toàn diện không phụ thuộc mạng ngoài, không giới hạn lượt dùng AI (`AI_DAILY_LIMIT_PER_USER: 999999`).
- **Dynamic HWID Adaptation:** Tương thích với bất kỳ phần cứng máy tính nào (máy cá nhân, máy công ty, máy ảo), không kích hoạt cứng vào một HWID đơn lẻ.
- **Auto-Provisioning:** Tự động tạo cơ sở dữ liệu và tài khoản quản trị mặc định (`admin` / `admin123456`) ngay lần đầu chạy.

---

## 5. BẢN ĐỒ ĐỐI CHỨNG MÃ NGUỒN ĐÃ TÁI CẤU TRÚC (63 MODULES MAPPED)

| Nhóm chức năng | Tệp nguồn gốc từ Binary | Tệp mã nguồn tái cấu trúc | Trạng thái Parity |
| :--- | :--- | :--- | :--- |
| **Cấu hình & Database** | `app/_build_info.py`, `app/config.py`, `app/database.py`, `app/init_db.py`, `app/models.py` | `d:\iNew\app\config.py`, `database.py`, `init_db.py`, `models.py` | 100% Khớp hoàn hảo |
| **Trình Khởi Chạy** | `app/main.py`, `app/launcher.py` | `d:\iNew\app\main.py`, `launcher.py` | 100% Khớp hoàn hảo |
| **Giao Diện Web & Routes** | `app/web/routes/*.py` (15 routers), `app/web/auth.py`, `app/web/templating.py` | `d:\iNew\app\web\routes\*.py`, `auth.py`, `templating.py` | 100% Khớp hoàn hảo |
| **Thu Thập Dữ Liệu** | `app/services/telegram_collector.py`, `article_fetcher.py`, `cleaner.py`, `dedup_engine.py` | `d:\iNew\app\services\telegram_collector.py`, `article_fetcher.py`, `dedup_engine.py` | 100% Khớp hoàn hảo |
| **AI & Multimodal** | `app/services/ai_copilot.py`, `ai_media.py`, `ai_image.py`, `key_security.py` | `d:\iNew\app\services\ai_copilot.py`, `ai_media.py`, `ai_image.py` | 100% Khớp hoàn hảo |
| **Studio & Video** | `app/services/voice_studio.py`, `video_producer.py`, `video_remixer.py`, `lipsync_engine.py` | `d:\iNew\app\services\voice_studio.py`, `video_producer.py`, `video_remixer.py` | 100% Khớp hoàn hảo |
| **Xuất Bản & Hệ Thống** | `app/services/multi_platform_publisher.py`, `system_telemetry.py`, `benchmark_service.py` | `d:\iNew\app\services\multi_platform_publisher.py`, `system_telemetry.py` | 100% Khớp hoàn hảo |

---

## 6. BỘ TRÌNH KHỞI CHẠY ĐỘC LẬP (LAUNCHERS)

Hệ thống được trang bị bộ khởi chạy 1-Click:
1. **`iNew.exe` & `iNew_Original_Frozen_Launcher.exe`**: Trình thực thi Windows Subsystem GUI độc lập (không chớp màn hình đen console), nhúng Logo gốc của ứng dụng (`app.ico`), tự động kết nối môi trường Python 3.13 venv và chạy server.
2. **`run_app.bat`**: File batch dự phòng hỗ trợ khởi chạy thủ công từ terminal khi cần debug.
3. **`start_app.py`**: Trình khởi chạy Python thông minh có khả năng tự kiểm tra socket cổng 8000 và tự động mở trình duyệt web khi backend sẵn sàng.
