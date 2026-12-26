# Kết nối kênh xuất bản trong iNew

Mở **Cài đặt → Đấu nối AI → Kết nối kênh xuất bản**. Danh sách có sáu nền tảng: Telegram, YouTube Shorts, Facebook/Fanpage, TikTok, Douyin và Zalo OA.

## Hai cách xuất bản

- **Đăng qua API khi đã cấp quyền:** ứng dụng gửi video bằng tài khoản đã cấp quyền. Bật một kênh hoặc lưu token chưa chứng minh kết nối thành công. Kết quả phải được nền tảng xác nhận.
- **Tải gói để đăng thủ công:** trên trang bài đã duyệt, chọn kênh và bấm xuất bản; tải ZIP chứa đúng video đã chọn, `title.txt`, `caption.txt`, thông tin bài và hướng dẫn. Mở trang đăng của nền tảng, kiểm tra nội dung rồi hoàn tất ở đó. Không cần token cho cách này.

Để sửa một kênh, mở **Sửa cấu hình / cấp quyền** trên thẻ kênh. Để trống ô token sẽ giữ thông tin cũ; chỉ đánh dấu **Xóa token đã lưu** khi muốn gỡ quyền khỏi iNew. Token được lưu mã hóa và không được điền lại vào trang hoặc đưa vào ZIP.

Khi kênh đã có lịch sử xuất bản hoặc một lượt đăng đang giữ khóa xử lý, iNew giữ cố định **nền tảng và ID kênh đích** để lịch sử và các lượt đang xử lý tiếp tục gắn với đúng nơi nhận. Quy tắc này áp dụng cả lượt đăng đầu tiên đang chạy, trước khi có kết quả trong lịch sử. Muốn chuyển nền tảng hoặc đích đăng, hãy tạo kênh mới. Vẫn có thể đổi tên, bật/tắt kênh, hoặc gia hạn token của cùng tài khoản. Với Douyin dùng `open_id` trong OAuth JSON, đổi Open ID cũng là đổi đích đăng và cần tạo kênh mới.

## Thông tin cần cho từng nền tảng

| Nền tảng | Cấp quyền và ID |
|---|---|
| Telegram | Bot Token; Chat ID hoặc `@ten_kenh`. Bot phải được cho phép đăng video trong kênh. Có thể dùng Bot Token hệ thống. |
| Facebook/Fanpage | Page ID và Page Access Token có quyền đăng video lên đúng Trang. |
| YouTube Shorts | OAuth access token, không dùng API key. Cần `youtube.upload` và `youtube.readonly` để kiểm tra đúng tài khoản. Channel ID là tùy chọn; nếu nhập thì phải trùng kênh cấp quyền. |
| TikTok | Access token của Content Posting API và quyền `video.publish`; ứng dụng phải đáp ứng yêu cầu của TikTok. Open ID là tùy chọn; nếu nhập, OAuth cần thêm `user.info.basic` để iNew đối chiếu đúng tài khoản trước khi tải video. Mỗi video lấy lại thông tin creator, hiển thị tài khoản, chọn quyền riêng tư không có giá trị mặc định, bật tương tác nếu muốn và xác nhận quyền nội dung/âm nhạc. Nội dung thương mại cần khai báo. |
| Douyin | Access token và Open ID của ứng dụng Douyin được cấp quyền đăng. Đây là kết nối riêng, không dùng token hay trang tải lên của TikTok. Xác nhận gửi cho từng video. |
| Zalo OA | OA access token và URL HTTPS công khai của ảnh đại diện bài video; tài khoản phải được cấp quyền tạo bài video. |

Ô cấp quyền nhận access token trực tiếp hoặc JSON. Những trường tùy chọn được hỗ trợ gồm `access_token`, `open_id`, `privacy_status` của YouTube (`private`, `unlisted`, `public`), và `avatar_url` của Zalo. Chỉ điền dữ liệu do tài khoản/ứng dụng được ủy quyền cấp; không chia sẻ token trong hội thoại hay ảnh chụp màn hình. Quyền riêng tư mặc định khi tải lên YouTube là `private`; muốn thay đổi hãy cấu hình rõ `privacy_status`. Token hết hạn cần cấp lại từ nhà cung cấp rồi cập nhật trong iNew.

## Đọc kết quả

- **Chờ đăng thủ công:** chưa có bài đăng bên ngoài. Tải ZIP và hoàn tất trên nền tảng.
- **Đang xử lý:** lượt đăng đã bắt đầu hoặc nền tảng đã tiếp nhận, nhưng chưa xác nhận hoàn tất. Không gửi lại để tránh trùng. Dùng **Kiểm tra trạng thái**; nếu chưa xác nhận được, kiểm tra trang quản lý của nền tảng.
- **Thành công:** có xác nhận mà bộ kết nối hiện tại nhận diện từ nền tảng; quyền hiển thị vẫn theo cấu hình riêng tư của tài khoản/bài.
- **Thất bại hoặc chưa rõ kết quả:** đọc thông báo. Lỗi kết nối không chứng minh nền tảng chưa nhận bài; kiểm tra trên nền tảng trước khi gửi lại.

Douyin có thể giữ trạng thái đang xử lý sau khi đã tạo Item ID. Phiên bản này không đoán API kiểm duyệt không được xác minh; hãy đối chiếu trong Douyin Creator Center. iNew giữ khóa chống gửi lại trong trường hợp chưa rõ kết quả.

Khi nền tảng đã cấp mã bài, mã xử lý hoặc phiên tải, iNew giữ lại thông tin đó để kiểm tra lượt cũ khi một bước tiếp theo lỗi kết nối. Thông tin tiếp tục có thể cấp quyền thực hiện tác vụ, như URL phiên tải và vé xử lý, được lưu mã hóa. TikTok kiểm tra bằng Publish ID đã nhận. YouTube có thể kiểm tra lại phiên tải mà không gửi lại dữ liệu video; chỉ khi nền tảng xác nhận phiên tải chưa đủ dữ liệu thì mới cho phép thử lại lượt tải.

Với Zalo OA, nút kiểm tra có thể tiếp tục tạo bài đã được cho phép sau khi video chuyển đổi xong. Khi đã nhận vé tạo bài, các lần kiểm tra tiếp theo giữ đúng vé đó. Nếu chưa rõ yêu cầu tạo bài Zalo hoặc Douyin đã thành công hay chưa, iNew giữ trạng thái chưa xác nhận và không tự tạo thêm bài; cần đối chiếu trong OA hoặc Douyin Creator Center trước khi gửi lại.

Chỉ bài đã duyệt hoặc hoàn thành, chưa xóa hay từ chối mới được xuất bản. Video phải thuộc đúng bài và ở trạng thái hoàn tất. Gỡ kênh có lịch sử chỉ ẩn/tắt cấu hình, giữ lại lịch sử xuất bản.

## Phạm vi đã kiểm chứng

Đợt kiểm tra này dùng HTTP thật, cơ sở dữ liệu SQLite riêng từ bản sao lưu, video MP4 có sẵn do ứng dụng tạo và kiểm tra cú pháp JavaScript lấy từ trang đã kết xuất. Chưa xác minh thao tác giao diện trực tiếp trong đợt này vì công cụ điều khiển chưa hỗ trợ trình duyệt Windows hiện có. Việc đăng thành công lên tài khoản bên ngoài vẫn cần token hợp lệ cùng một bài đăng cụ thể được chủ tài khoản cho phép. Không coi các bài kiểm tra nội bộ hoặc trạng thái đã bật là bằng chứng đã đăng lên mạng xã hội.

Các yêu cầu chỉ đọc tới API thật đã kiểm tra việc từ chối khi thiếu hoặc sai thông tin cấp quyền; chúng không chứng minh tài khoản đã kết nối thành công. Luồng đăng có xác thực, xử lý/kiểm duyệt của nền tảng và khôi phục một lượt đăng thực đã được tiếp nhận chưa được xác nhận bằng việc đăng nội dung ra bên ngoài trong đợt kiểm tra này.
