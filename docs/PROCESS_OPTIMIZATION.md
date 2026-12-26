# iNew — quy trình vận hành và đề xuất tối ưu

Ngày lập: 09/12/2026. Phạm vi: quy trình lấy tin, biên tập, tạo giọng/ảnh/video, kiểm tra, duyệt và xuất bản trong bản nguồn hiện có. Nền tảng FastAPI, SQLite và bộ xử lý media được giữ nguyên. Tài liệu phân biệt phần đã triển khai với đề xuất cần triển khai tiếp; kết quả tại máy không thay cho xác nhận dịch vụ bên ngoài.

## Những tối ưu đã triển khai trong các lượt này

1. Thống nhất kết quả kiểm tra: mã kết thúc `0` là đạt các bước đã chọn, `1` là lỗi, `2` là còn điều kiện bị chặn. CLI, worker và báo cáo phải khớp nhau; schema, số lượng bước, trạng thái và thời gian được kiểm tra trước khi chấp nhận kết quả. Đã tái hiện lỗi cũ bằng DB thật sao chép: tắt hồ sơ giọng trong bản sao tạo `17 đạt / 1 bị chặn`, nhưng CLI cũ trả `0`; bản sửa trả `2`.
2. Gắn bằng chứng với mã được kiểm: báo cáo lưu build, phiên Python, SHA-256 nguồn ứng dụng trước/sau và SHA-256 bản chụp SQLite đầu vào. Nếu nguồn đổi trong lúc kiểm, lượt đó thất bại và cần chạy lại. Lịch sử báo cáo phân biệt nguồn còn trùng, nguồn đã đổi và báo cáo cũ chưa có dấu nguồn. Dấu này đối chiếu tệp trên đĩa, không chứng minh tiến trình đang mở đã nạp lại mã.
3. Gom ca kiểm thật thành một lệnh với ba mức `quick`, `local`, `media`. Mỗi bước có log, deadline, mã kết thúc và dấu tệp; chạy tuần tự, giữ bằng chứng của các bước độc lập dù bước khác bị chặn. Ca media dùng giọng offline đã lưu; không tự đổi giọng hoặc gửi lời bình qua dịch vụ dự phòng để lấy kết quả đạt. Tham khảo [hướng dẫn chạy](PROCESS_CHECKS.md).
4. Ngăn hai tiến trình kiểm tra cùng một tệp SQLite đồng thời. Khóa cấp hệ điều hành theo đường dẫn DB giữ suốt thời gian worker; lượt thứ hai trả trạng thái bị chặn `2`, chỉ một snapshot/report được tạo. Khi tiến trình chủ kết thúc bất thường, hệ điều hành tự nhả khóa. Hai đường dẫn hard link tới cùng tệp chưa được gom vào một khóa chung.

Lệnh mặc định sau mỗi thay đổi liên quan quy trình:

```powershell
.\.venv\Scripts\python.exe -B scripts_reconstruct/check_process.py
```

Một lượt `local` thực tế đã hoàn thành ba nhóm kiểm trong 34,015 giây: core 17,955 giây, nguồn 8,584 giây, Studio 6,178 giây. Đây là số đo của lượt cụ thể, không phải cam kết thời gian trên máy khác. Ca media bổ sung tổng hợp giọng thật và tranh chấp/hủy FFmpeg nên tốn thời gian hơn.

## Quy trình vận hành đề xuất

| Bước | Điều kiện để đi tiếp | Khi chưa đạt | Bằng chứng cần giữ |
| --- | --- | --- | --- |
| 1. Nguồn tin | Nguồn đang bật, truy cập được; lấy đúng nguồn được chọn | Chỉ rõ URL/kênh/quyền truy cập; không báo thành công từ HTTP 200 chung chung | Nguồn, thời điểm, số tin mới, lỗi thật |
| 2. Biên tập | Có nội dung gốc; bản biên tập và lời bình tách riêng | Giữ nội dung đã duyệt; báo xung đột khi có hai bản sửa | Phiên bản bài, người sửa, trạng thái duyệt |
| 3. Kiểm tra trước chạy | Dữ liệu, dung lượng, công cụ, giọng, ngôn ngữ, khả năng SRT, ảnh và thiết kế phù hợp đúng bài | Liệt kê từng mục còn thiếu và đường dẫn sửa; chưa tạo lượt AI/TTS | Cấu hình đã chụp cho lượt; kết quả từng điều kiện |
| 4. Kịch bản và lời bình | Nội dung không rỗng, đúng ngôn ngữ/độ dài; lời bình được tách rõ | Chỉ thử lại lỗi tạm thời có giới hạn; giữ nguyên lỗi tài khoản/hạn mức | Phản hồi gốc, lời bình, số lần thử và thời gian |
| 5. Giọng và mốc phụ đề | Đúng giọng đã chọn, MP3 hợp lệ, SRT khớp lời bình và thời lượng | Dừng đúng bước; giữ đầu ra hợp lệ để phục hồi; không âm thầm đổi giọng | MP3, SRT, hash lời bình, tốc độ, nguồn mốc thời gian |
| 6. Ảnh | Người dùng chọn rõ ảnh AI hay ảnh gốc; ảnh tồn tại và đọc được | Giữ nguyên lựa chọn toàn cục; lỗi nhà cung cấp hiện đúng nguyên nhân | Nguồn ảnh thực dùng, tệp/hash, cảnh tương ứng |
| 7. Studio và xuất video | Thiết kế đã lưu; căn ảnh theo phụ đề; output có video/audio và thời lượng đúng | Tác vụ hiện trong Jobs; hủy/tiếp tục theo quyền sở hữu process thật | Thiết kế, manifest, log FFmpeg, output |
| 8. Kiểm và duyệt | Xem video thực, nghe giọng, kiểm phụ đề/khung hình; duyệt đúng phiên bản | Sửa đúng phần; thay nội dung thì làm mất hiệu lực duyệt cũ | Metadata media, người duyệt, hash phiên bản |
| 9. Xuất bản | Chọn rõ video, chú thích, nền tảng và tài khoản đích | Giữ hàng đợi và lỗi; chưa coi là đăng khi chưa có xác nhận nền tảng | Ý định gửi bất biến, mã bài/URL xác nhận, trạng thái thật |
| 10. Sao lưu và phục hồi | Gói đủ dữ liệu/media/cấu hình; thử khôi phục vào nơi riêng | Không thử ghi đè dữ liệu đang dùng để chứng minh backup | Hash gói, kết quả SQLite, số tệp, khả năng giải mã |

Đây là chuẩn đích cho toàn luồng. Các bước có dịch vụ ngoài hoặc tác động xuất bản phải có bằng chứng riêng; lượt kiểm đọc không làm chúng trở thành đã đạt.

## Đề xuất theo mức ưu tiên

| Ưu tiên | Việc cần làm | Căn cứ hiện tại | Tiêu chí hoàn tất |
| --- | --- | --- | --- |
| P1 | Bổ sung SRT cho giọng local, giữ đúng hồ sơ đã lưu | Thử thật `profile:1`: MP3 hợp lệ 3,12 giây, 35.660 byte nhưng không có SRT. Luồng 1-click nghiêm ngặt yêu cầu SRT nên còn bị tắc sau bước giọng | Tạo MP3 và SRT trên câu ngắn/lời bình dài; không mất/lặp chữ, mốc đơn điệu, không vượt audio; thử tốc độ 0,5×/1×/2×; qua phân cảnh và xuất video thật |
| P1 | Hợp nhất kiểm tra điều kiện theo bài/cấu hình và thông báo có chỗ sửa | Readiness hiện chưa nhận bài/ngôn ngữ/thiết kế và chưa kiểm khả năng SRT; Start kiểm một phần riêng. Nhánh lỗi object trong JavaScript có nguy cơ hiện `[object Object]` | Cùng bài/cấu hình cho cùng kết quả giữa kiểm tra và Start; từng lỗi hiển thị đúng thông điệp và liên kết sửa; kiểm lại không tạo run hay gọi AI/TTS |
| P2 | Chọn ảnh gốc ngay đầu lượt và phục hồi cho mọi engine phù hợp | Backend có `source_photo`, nhưng UI đang mở sau lỗi ảnh và giới hạn Flow; cấu hình ảnh lưu hiện dùng xkiro | Người dùng chọn theo lượt; dùng ảnh nguồn thật, thiếu/hỏng ảnh được phát hiện sớm; không gọi tạo ảnh AI khi chọn ảnh gốc; cấu hình toàn cục không đổi |
| P2 | Ngăn nhiều tiến trình khởi chạy cùng lượt kiểm tra trên cùng dữ liệu | Trước sửa, hai lệnh thật cùng DB tạo hai báo cáo đạt chồng nhau. Đã thêm khóa cấp hệ điều hành theo đường dẫn DB: lượt thứ hai trả `2` và không tạo snapshot; chủ khóa thoát bất thường thì lệnh mới chạy được | Hai CLI cùng DB chỉ tạo một worker/report; lượt trùng trả rõ ràng `2`; kết thúc cưỡng bức chủ khóa rồi chạy lại thành công. Đã kiểm bằng hai CLI thật và snapshot DB |
| P2 | Chuẩn hóa đường dẫn đầu vào của mọi ca kiểm | Một số ca nguồn còn cố định `<repo>/data`; runner hiện chặn nếu cấu hình khác để tránh kiểm nhầm dữ liệu | Mọi ca dùng cùng snapshot helper từ cấu hình thực; chạy được với data-root riêng mà không sửa `.env`; báo cáo lưu đúng nhận dạng đầu vào |
| P2 | Cổng xác nhận bản phân phối sau thay đổi | Mã nguồn mới và bộ cài cũ là hai đối tượng khác nhau | Đóng gói lại sau khi chốt thay đổi; smoke bộ cài trong dữ liệu riêng; kiểm khởi động, trang chính, giọng/media, nâng cấp và hash; không dùng kết quả source để khẳng định bộ cài đạt |

Phần SRT nên ưu tiên mốc **đo từ số mẫu âm thanh của từng đoạn tổng hợp thật** để tận dụng bộ VieNeu hiện có. Chia theo câu/mệnh đề, giữ nguyên thứ tự và nội dung, cộng thời lượng sau xử lý tốc độ và khoảng ngắt. Chỉ tuyên bố độ chính xác ranh giới đoạn đã đo; không gọi đó là căn chỉnh từng từ. Phương án căn chỉnh cưỡng bức trên audio cuối cần chọn thêm thư viện/model và đo chất lượng tiếng Việt, CPU, dung lượng; môi trường hiện chưa có các gói alignment đã kiểm. Đây là đề xuất kỹ thuật, chưa phải tính năng đã triển khai.

Trước khi thay phần SRT, cần chốt tiêu chí chất lượng ranh giới cảnh: đoạn/câu đo được có đáp ứng nhu cầu dựng của người dùng hay cần căn từng từ. Không nên sinh mốc chia tỷ lệ theo số chữ rồi gắn nhãn “chính xác theo âm thanh”.

## Chuẩn kiểm sau thay đổi và trước phát hành

- Sau thay đổi trang/logic cơ bản: chạy `local`, xem từng log, đối chiếu nguồn `app/` với `source/app/` và kiểm toàn vẹn SQLite ở chế độ chỉ đọc.
- Sau thay đổi giọng/FFmpeg/hủy/lưu media: chạy `media` sau khi nguồn ổn định; các ca tổng hợp dùng đúng giọng offline đã lưu. Không chạy nhiều lượt media độc lập cùng lúc để đo hiệu năng.
- Sau thay đổi quy trình 1-click: kiểm riêng luồng từ bài thật tới video thật, xác nhận nội dung được giữ, phụ đề/ảnh đúng mốc, thiết kế đúng, đầu ra trong Kho video. Đạt các ca thành phần chưa đủ cho cổng này.
- Sau thay đổi backup/restore hoặc trước nâng cấp dữ liệu: tạo gói thật, phục hồi riêng, kiểm hash, SQLite và khả năng đọc media/cấu hình. Có tệp ZIP chưa đủ chứng minh khả năng phục hồi.
- Trước phân phối: chốt mã, đóng gói, thử nâng cấp/khởi động trên vùng dữ liệu riêng rồi ghi hash bộ cài và bằng chứng. Giữ trạng thái các dịch vụ chưa kiểm là `not_run` hoặc `blocked` đúng nguyên nhân.

Không đặt lịch chạy tự động trong lượt này. Tần suất phù hợp để đề xuất áp dụng là `local` sau mỗi nhóm sửa và `media` sau thay đổi media; lịch thực tế do nhịp phát hành quyết định.

## Bằng chứng đầu vào và phạm vi chưa xác nhận

- Đợt sửa tám lỗi trước: `output/blocker-repair-20261208/REPORT.md`.
- Lỗi CLI trước sửa: `output/process-exit-before.log` (17 đạt, 1 bị chặn nhưng mã kết thúc 0).
- Hai nhánh sau sửa: `output/process-exit-after-blocked.log`, `output/process-exit-final-passed.log`.
- Lượt local: `output/process-checks/20261209-020016-f499a861/summary.json` và `summary.md`.
- Thiếu SRT giọng local: `output/local-subtitle-audit-20261209/execution.log`, `result.json` và MP3 thật cùng thư mục.
- Tranh chấp khóa liên tiến trình: `output/process-optimization-20261209/singleflight-crash-recovery-final.log` và thư mục bằng chứng snapshot được ghi trong log.
- Hướng dẫn vận hành và cách đọc exit/log: `docs/PROCESS_CHECKS.md`.

Các báo cáo nêu trên có mốc thời gian và phạm vi riêng; dùng fingerprint để biết còn khớp nguồn hiện tại hay không. Kết quả cuối của lượt tối ưu nằm trong báo cáo `output/process-optimization-20261209/REPORT.md`. Lượt này không chứng minh nhà cung cấp ảnh/AI luôn khả dụng, không xác nhận phát âm từng từ của mẫu giọng, không đăng nội dung ra ngoài và không tự xây lại bộ cài.
