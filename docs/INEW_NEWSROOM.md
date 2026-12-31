# Tòa soạn iNew

Mở **Tổng quan → Tòa soạn**. Các trang biên tập, kho tin, kho video và cài đặt cũ giữ nguyên địa chỉ.

## Phiên biên tập

1. Chọn kênh rồi lọc tin. Câu “Tìm 5 tin trong 24 giờ qua, chưa đăng” giới hạn số nhóm đề xuất, giờ nhận tin và trạng thái theo nhật ký xuất bản. Có thể thêm từ khóa tiêu đề, “có ảnh” hoặc “được ít nhất 2 nguồn”. Bộ lọc có ảnh hiện xét cờ có tư liệu, có thể gồm video. Bộ phân tích chỉ nhận các mẫu này.
2. Mở **Radar tin nóng** để so sánh số tin trong hai khoảng 5, 15, 30 hoặc 60 phút. Có thể bật tự tải lại khi trang đang mở. Xem **Theo dõi** để tìm lại sự kiện có tin mới.
3. **Đối chiếu nguồn** hiển thị các tiêu đề theo giờ UTC và phần từ vựng mới. Kiểm tra thời gian nguồn đăng trước khi dùng lại tin cũ. Tóm tắt tại máy chọn câu nguyên văn. Ollama cần llama3.2 đang chạy tại 127.0.0.1 cổng 11434. Nút tổng hợp AI dùng dịch vụ đã cấu hình và có thể tính phí. Nội dung lưu riêng theo người dùng, tin và kênh.
4. **Sản xuất nội dung** mở bài. Nếu được quyền sửa, chọn bản nháp chuyển từ Tòa soạn trong bảng sản xuất. Sắp xếp bước bằng kéo thả hoặc phím lên xuống. Tải sản phẩm về trước khi rời trang. Tác vụ AI trên trang bài lấy dữ liệu đã lưu của bài gốc. Phụ đề ước tính cần căn lại với giọng đọc.
5. **Trợ lý sản xuất** tải ZIP cho tối đa 10 đề xuất theo bộ lọc. Gói có trích đoạn và mã nguồn tin để đối chiếu. Thẻ chữ là hình minh họa biên tập.
6. **Kho video → Xuất 3 tỷ lệ** giữ nguyên nội dung video, đặt trên nền mờ, xuất 9:16, 16:9, 1:1 và báo cáo kiểm tra. **Tòa soạn → Phục hồi video** dựng riêng từ MP3 và SRT còn lại của lượt lỗi thuộc tài khoản hiện tại. Không sửa hồ sơ lượt chạy. Các thao tác này cần FFmpeg, dung lượng tạm và video tối đa 30 phút.

## Quản trị

- **Theo kênh** lưu điểm tối thiểu, chủ đề, giọng văn, độ dài và lịch nháp. Chọn đúng kênh rồi bấm Áp dụng trước khi sửa. Lịch tính theo giờ Việt Nam. App cần chạy trong vòng hai phút sau mốc đã đặt. Hệ thống bỏ qua kênh tắt. Dữ liệu của mục tất cả kênh là cấu hình riêng.
- Chính sách mặc định giữ luồng cũ. Có thể dừng tự đăng cho kênh, hoặc lọc thêm theo điểm, chủ đề, hạn mức, trạng thái đã đăng, cảnh báo chất lượng và lời đọc nguyên văn. Các điều kiện bổ sung chỉ áp dụng cho trình đăng video tự động. Lịch giữ bài chỉ xác định thời điểm sớm nhất. Quyền duyệt và điều kiện nền tảng hiện có vẫn áp dụng.
- Cảnh báo Telegram mặc định tắt. Chỉ bật nếu muốn gửi thật đến nhóm đang hoạt động. Cảnh báo xét nhịp tăng và tối thiểu hai kênh thu thập.
- **Lịch và chi phí** cho quản trị và trưởng nhóm. Đơn giá ước tính và lịch nhắc ICS lưu theo trình duyệt. Quản trị viên có thể đặt hạn mức chung trong ngày theo giờ Việt Nam và đơn giá quy ước cho văn bản, ảnh, giọng đọc và video từ xa. Đặt hạn mức bằng 0 để tắt kiểm soát. Mỗi lượt thử, kể cả gọi lại hoặc từng đoạn đọc, có thể dùng thêm ngân sách. Đây là dự toán nội bộ, không phải hóa đơn nhà cung cấp. VieNeu tại máy không trừ ngân sách.
- Điểm số là gợi ý từ thời gian, nhịp tin, kênh nguồn, chủ đề, tư liệu và lịch sử. Số kênh không chứng minh số nguồn độc lập. Không xem kết quả đối chiếu là chứng nhận tính xác thực hoặc quyền sử dụng. Kiểm tra 80 câu đầu với tối đa 30 tin, 16.000 ký tự mỗi tin. Radar giới hạn 20.000 tin trong tối đa 90 ngày. Khi thiếu giờ nhận, dùng giờ tạo bản ghi.

## Công cụ mở rộng trong Tòa soạn

- **Dự báo** ước tính khả năng một nguồn khác đưa tin trong sáu giờ từ lúc nhóm tin xuất hiện. Huấn luyện lại khi nguồn thay đổi. So sánh nhóm đứng đầu với tỷ lệ chung trên phần lịch sử mới nhất. Đây không phải dự báo lượt xem.
- **Đối thủ & tương tác** so sánh các nguồn đã thu thập và tìm chủ đề còn thiếu. Có thể nhập số thực tế thủ công. Đồng bộ đọc số liệu YouTube, Facebook và TikTok cần kết nối có quyền phù hợp, mặc định tắt. Khi bật, dịch vụ kiểm tra định kỳ mỗi sáu giờ.
- **Trợ lý & quy trình** nhận lệnh như “Chọn 2 tin trong 24 giờ qua chưa đăng, viết Facebook và tạo video”. Dùng bộ phân tích tích hợp khi máy thiếu Ollama. Kéo các bước vào phần chung và hai nhánh, kiểm tra điều kiện rồi xem trước kết quả rồi mới chạy. Tác vụ lưu tiến độ để tiếp tục khi ứng dụng khởi động lại. Đầu ra để biên tập viên duyệt.
- **Video bản tin** ghép nhiều tin thành thẻ chữ kèm giọng VieNeu và phụ đề. Kiểm tra phát âm, số liệu và thứ tự trước khi sử dụng. Lịch dựng theo kênh cần bật riêng. Thử lại tác vụ lỗi từ danh sách bản tin. Với tác vụ đọc VieNeu riêng, mở danh sách công việc để chạy lại.
- Khi dùng gợi ý văn phong, kiểm tra số bài mẫu của kênh. Cần đọc bản gốc để xác nhận nguồn độc lập. Trùng tên miền, đoạn mở đầu hoặc ảnh là tín hiệu để rà soát. Ảnh chỉ có URL chưa được kiểm tra nội dung.

## Kiểm tra nội bộ

Chạy `.venv\Scripts\python.exe tests\newsroom_real_qa.py --advanced --render --browser --voice-retry --interrupt` tại thư mục dự án. Công cụ sao chép SQLite thật vào thư mục tạm, không khởi động các worker nền, dùng Edge và chặn trình duyệt truy cập ngoài máy. Cần có tài khoản quản trị, biên tập viên, kênh hoạt động và đủ tin thực tế. Các thao tác tạo nháp, theo dõi, thử hạn mức và lịch chạy trên bản sao. Kiểm tra từng video bằng `.venv\Scripts\python.exe -m app.services.video_quality VIDEO.mp4 --srt FILE.srt`.

