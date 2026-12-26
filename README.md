# iNew - Hệ Thống Tin Tức & Sản Xuất Video Đa Nền Tảng (Reconstructed Source)

> **Bản tích hợp:** 1.0.6, build `1.0.6-integrated.20261207-repair` (đang kiểm định runtime đóng gói).
> **Nền đối chiếu:** bộ cài `iNew-Setup-1.0.6.exe`; chương trình gốc là native Nuitka, khác bộ chạy Python phục dựng.
> **Bằng chứng:** [kiểm toán bản gốc](output/integration-1.0.6/baseline/BASELINE_AUDIT.md), [quy trình đóng gói](scripts_reconstruct/packaging106/README.md). Các tuyên bố “100% parity” trước đây chưa được chứng minh và đã được rút lại.

`app/` là nguồn mà bộ đóng gói sử dụng; `source/app/` là bản sao phải đồng nhất. Phiên bản do `app/version.py` quản lý, không lấy số phiên bản cũ trong `.env`. Bản đang chạy sẽ giữ nguyên mã đã nạp cho tới lần khởi động sau; đổi mã nguồn không tự thay thế tiến trình đang hoạt động.

Nút **1-CLICK TẠO VIDEO** phải dùng cài đặt đã lưu, căn ảnh theo SRT thực, lắp thiết kế bằng Studio và lưu kết quả vào Kho video để duyệt trước khi đăng. Lượt kiểm tra đã hoàn tất dùng ảnh bài gốc theo yêu cầu bỏ qua Flow; điều đó không chứng minh khả năng tạo ảnh Flow.

---

## 1. Tổng Quan Kiến Trúc Hệ Thống

`iNew` là hệ thống tòa soạn số và sản xuất video/phát thanh đa nền tảng all-in-one:
- **Backend**: FastAPI, SQLAlchemy (SQLite WAL Mode, `busy_timeout=60000`), Telethon, Aiogram 3.x, Feedparser, Trafilatura, Justext.
- **Frontend**: Jinja2 HTML Templates, CSS3, Inter Font, Fabric.js Canvas Editor, Responsive Web UI.
- **AI Co-pilot Báo Chí**: Tự động bóc tách 5W1H, cấu trúc Tháp Ngược (Inverted Pyramid), sinh 5 phương án tiêu đề, tóm tắt thời sự, dịch thuật báo chí.
- **Voice Studio**: Neural TTS Engine (Edge-TTS đa giọng đọc `vi-VN-HoaiMyNeural`, `vi-VN-NamMinhNeural` & VieNeu Local).
- **Video Producer**: Pipeline dựng video tự động 1-Click (Shorts 9:16, YouTube 16:9, Feed 1:1) với hiệu ứng chuyển động Ken Burns đa phân cảnh, căn chỉnh phụ đề SRT tự động và ghép nhạc nền BGM.
- **Image Studio**: Tích hợp Google Flow (AI Studio Tool 42), Kira AI, xKiro và Pollinations để vẽ ảnh phân cảnh tự động.
- **Universal Portable Entitlement**: Cấp phép vạn năng vĩnh viễn không phụ thuộc phần cứng (Dynamic HWID Adaptation), tự động cấp quyền không giới hạn trên bất kỳ PC/VM nào.

---

## 2. Cấu Trúc Mã Nguồn (68 Modules Hoàn Chỉnh)

```
source/
├── app/
│   ├── config.py                 # Cấu hình hệ thống & biến môi trường Pydantic
│   ├── database.py               # Kết nối SQLite WAL & SessionLocal
│   ├── init_db.py                # Khởi tạo 23 bảng CSDL & tài khoản admin mặc định
│   ├── launcher.py               # Trình khởi chạy hệ thống, system tray & browser
│   ├── main.py                   # FastAPI application factory & middleware
│   ├── models.py                 # 23 SQLAlchemy models & quan hệ bảng
│   ├── resources.py              # Xử lý đường dẫn tài nguyên tĩnh
│   ├── benchmark_report.py       # Báo cáo hiệu năng hệ thống
│   ├── telegram_login.py         # Đăng nhập Telegram MTProto
│   ├── _build_info.py            # Thông tin bản dựng
│   ├── services/                 # 38 dịch vụ nghiệp vụ độc lập
│   │   ├── ai_copilot.py         # Trợ lý AI báo chí, 5W1H & kịch bản
│   │   ├── ai_image.py           # Sinh ảnh AI phân cảnh
│   │   ├── ai_key_router.py      # Định tuyến thông minh multi-provider AI keys
│   │   ├── ai_media.py           # Gemini Multimodal OCR & kiểm chứng hình ảnh
│   │   ├── article_fetcher.py    # Thu thập báo điện tử (Trafilatura/Justext)
│   │   ├── auto_video_service.py # Dịch vụ sản xuất video tự động
│   │   ├── backup_service.py     # Sao lưu CSDL & truyền file
│   │   ├── flow_browser.py       # CDP Browser automation cho Google Flow
│   │   ├── flow_service.py       # Pipeline sinh ảnh/video Google Flow
│   │   ├── licensing.py          # Bộ máy cấp phép vạn năng Zero-Trust
│   │   ├── lipsync_service.py    # Đồng bộ khẩu hình video Lip-sync
│   │   ├── video_producer.py     # FFmpeg video producer & Ken Burns pipeline
│   │   ├── voice_studio.py       # Neural TTS & SRT subtitle aligner
│   │   └── ... (38 services)
│   └── web/
│       ├── auth.py               # Xác thực PBKDF2 & Cookie sessions
│       ├── templating.py         # Jinja2 template environment & helpers
│       ├── routes/               # 18 API & Web Router Modules
│       │   ├── api_routes.py     # 31KB RESTful API endpoints
│       │   ├── dashboard.py      # Trang tổng quan tin tức & thống kê
│       │   ├── posts.py          # Quy trình biên tập bài viết & kịch bản
│       │   ├── settings_routes.py# Cấu hình AI, Flow, Telegram, System
│       │   ├── image_studio.py   # Extension studio tạo ảnh AI
│       │   ├── videos.py         # Quản lý kho video thành phẩm
│       │   └── ... (18 routes)
│       ├── static/               # Assets tĩnh (CSS, Fonts, Images, JS, Fabric.js)
│       └── templates/            # 24 giao diện Jinja2 HTML responsive
├── data/                         # Thư mục dữ liệu cục bộ & SQLite DB
├── ffmpeg/                       # FFmpeg binary
├── vieneu/                       # Thư viện VieNeu neural speech synthesis
├── vieneu_utils/                 # Tiện ích phát âm & âm học VieNeu
├── .env.example                  # File mẫu biến môi trường
├── main.py                       # Python entry point độc lập
├── requirements.txt              # Danh sách thư viện phụ thuộc chuẩn hóa
└── start_app.py                  # Khởi chạy bản source bằng Python
```

---

## 3. Hướng Dẫn Cài Đặt & Khởi Chạy

### Bước 1: Cài Đặt Môi Trường
```bash
pip install -r requirements.txt
```

### Bước 2: Thiết Lập Biến Môi Trường
```bash
copy .env.example .env
```

### Bước 3: Khởi Chạy Ứng Dụng
- Với bản Windows đã cài, mở `iNew.exe` trong thư mục cài đặt. Khi chạy từ source, dùng lệnh:
```bash
python start_app.py
```
Mặc định ứng dụng mở tại `http://localhost:8000`. Có thể đặt `INEW_PORT` (ưu tiên) hoặc `PORT` để chọn cổng khác; launcher và backend dùng chung giá trị này.

- **Tài khoản quản trị mặc định:**
  - Tên đăng nhập: `admin`
  - Mật khẩu: `admin123456`
