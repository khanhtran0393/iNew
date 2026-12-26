# Phương án dự phòng cho 1-CLICK TẠO VIDEO

Ngày triển khai: 05/12/2026. Áp dụng cho cả `app/` và `source/app/`.

## Cập nhật 06/12/2026: giữ đúng cài đặt đã lưu

Lượt tạo mới khóa năm cài đặt AI Copilot, giọng lời bình đã lưu và nguồn/model
ảnh đã chọn. Không đổi sang giọng khác, ảnh bài cũ, thẻ chữ, lời bình nguyên
văn thay AI hoặc bản dựng nhẹ. SRT phải có mốc từ chính TTS. Studio phải mở,
lắp timeline theo SRT và xuất thiết kế đã lưu đúng tỷ lệ Copilot trước khi
báo hoàn tất. Lỗi dịch vụ giữ lại đầu ra và bước lỗi để Thử lại.

Ngoại lệ có lựa chọn rõ ràng: khi bước ảnh Flow lỗi, người dùng có thể chọn
**Bỏ qua Flow · dùng ảnh gốc của bài**. Chỉ lượt hiện tại được chuyển sang ảnh
`origin=source` đã tải về, loại trừ toàn bộ ảnh AI/thẻ chữ/ảnh dự phòng của lượt
cũ. Không đổi cài đặt Flow toàn cục và không bật dự phòng giọng, SRT hoặc bố
cục Studio. Nếu bài chỉ có một ảnh gốc, ảnh đó được dùng lại ở các cảnh và ghi
rõ nguồn thực tế trong `image_sources`.

Bảng dự phòng bên dưới chỉ áp dụng cho các lượt cũ đã tạo trước cập nhật;
không phải hành vi mặc định của lượt mới. Video vẫn lưu Kho video để duyệt
và đăng thủ công. Link Duyệt giữ đúng video đã chọn, kể cả khi một bài có
nhiều bản video.

## Thứ tự xử lý

| Bước | Ưu tiên | Dự phòng |
|---|---|---|
| Kịch bản | Dùng bản đã hoàn thành; nếu chưa có, gọi bộ định tuyến AI hiện có | Thử lại lỗi tạm thời; cuối cùng lấy các câu nguyên văn từ nguồn khi xác nhận được ngôn ngữ. Báo rõ chưa có biên tập 5W1H, đổi tít hay dịch AI. |
| Giọng đọc | Giọng đã lưu đúng ngôn ngữ, có kiểm tra tệp và thời lượng | Tối đa ba giọng cùng ngôn ngữ, dành lượt cho bộ máy khác và một giọng khác của bộ máy ban đầu. Giữ nguyên giọng mặc định trong cài đặt. |
| Phụ đề | Mốc TTS có văn bản khớp lời bình và thời gian hợp lệ | Tạo SRT ước lượng từ chính lời đọc và thời lượng âm thanh thật, có cảnh báo. |
| Phân cảnh | Dùng phân cảnh đã lưu hoặc phân cảnh AI khớp đầy đủ lời đọc | Thử lại; chia nhóm cue SRT, tạo prompt từ lời bình, giữ nguyên toàn bộ nội dung và mốc chuyển cảnh. |
| Ảnh | Dùng ảnh đã hoàn thành; tiếp đến nhà cung cấp/model đã chọn | Tối đa hai nhà cung cấp khác đã cấu hình; ảnh có sẵn của cùng bài; cuối cùng thẻ tin bằng chữ từ tiêu đề và lời bình. Lưu nguồn thực tế của từng ảnh. |
| Timeline | Thiết kế Studio đã lưu và các mốc SRT thật | Thiết kế không đọc được dùng bố cục mặc định. Studio không sẵn sàng sau 30 giây hoặc lỗi lắp dự án thì chuyển xuất nhẹ trên máy chủ. |
| Xuất và lưu | Xuất đầy đủ thiết kế Studio | Thử lại; xuất từng cảnh, gắn phụ đề và ghép TTS bằng FFmpeg. Ghi nhận file hợp lệ trước khi lưu Kho video để lỗi cơ sở dữ liệu chỉ cần thử lưu lại. |

Lỗi tạm thời thông thường có tối đa hai lượt. Lỗi xác thực, cấu hình không hỗ trợ
và hết thời gian chờ chuyển phương án ngay. Không gọi chồng một dịch vụ vừa hết
thời gian chờ. Các lời gọi mạng bên trong bộ kết nối có cơ chế thử lại riêng.
Giới hạn ngoài: AI kịch bản/phân cảnh 180 giây, tạo ảnh bằng các nhà cung cấp
khác 150 giây mỗi lượt. Riêng XKiro có ngân sách 300 giây gồm gửi yêu cầu,
chờ kết quả và tải ảnh; bước ảnh 1-CLICK dành 330 giây để nhận kết quả này.

XKiro nhận yêu cầu bằng HTTP 202 và mã tác vụ; bộ kết nối hỏi trạng thái bằng
GET sau 2 giây, tăng dần khoảng chờ tối đa 10 giây, rồi tải `data[].url` khi
`succeeded`. Giữ đúng Base URL, tài khoản và model của kết nối đã lưu. Tệp
`<đường-dẫn-ảnh>.xkiro-job.json` lưu mã tác vụ và dấu vân tay của model, prompt,
kích thước, Base URL cùng mã băm tài khoản; không lưu API key. Thử lại với cùng
yêu cầu tiếp tục tác vụ đang xử lý hoặc tải lại ảnh đã tạo, không gửi yêu cầu
tạo mới khi mất kết nối, hết thời gian chờ hay lỗi tải ảnh. Sau khi nhận mã tác
vụ, các lỗi này cũng không chuyển sang model hoặc tài khoản khác. Trạng thái
`failed` cho phép lần gọi sau tạo tác vụ mới; `blocked` giữ lỗi từ nhà cung cấp
và không gửi lại cùng prompt.

## Minh bạch và tiếp tục

- `manifest.json` lưu `attempts`, `recoveries` và `image_sources`; không lưu API key.
- Giao diện hiển thị cảnh báo có thể mở rộng tại đúng bước; video dùng dự phòng
  luôn được nhắc kiểm tra lại trước khi duyệt.
- Thử lại sau lỗi xuất/lưu sử dụng dự án đã chuẩn bị. File video đã xuất được
  kiểm tra lại và dùng để hoàn tất lưu, không tạo lại kịch bản/TTS/ảnh.
- Xác nhận hình H.264, âm thanh AAC, thời lượng đúng TTS và bản ghi Kho video
  trước khi báo hoàn thành. Tệp thiếu âm thanh hợp lệ không được báo thành công.
- Bản dựng nhẹ có ảnh, TTS và phụ đề nhưng không giữ các lớp trang trí của Studio;
  thiết kế gốc vẫn còn trong dữ liệu đã lưu. Không tự đăng bài/video.

## Kiểm chứng

Kết quả thực thi, giới hạn dịch vụ bên ngoài và đường dẫn đầu ra được ghi trong
`output/one-click-recovery-verification/REPORT.md` sau lượt kiểm tra cuối.
