# Kiểm tra quy trình iNew bằng một lệnh

Runner gọi tuần tự các ca kiểm chứng thật hiện có. Mỗi ca chạy ứng dụng gốc với SQLite và vùng ghi riêng của nó; runner không thay provider, tạo phản hồi API giả, gửi bài hay tin nhắn. Kết quả là bằng chứng cho các bước được chọn, không phải tuyên bố toàn bộ ứng dụng đã được kiểm thử.

Core giữ một khóa hệ điều hành không chờ theo đường dẫn tuyệt đối của SQLite nguồn trong suốt lượt snapshot và kiểm. Hai CLI/app cùng dùng một đường dẫn chỉ có một worker; lượt sau trả `2` và không tạo snapshot/report trùng. Hệ điều hành tự giải phóng khóa khi tiến trình chủ thoát, kể cả khi bị dừng cưỡng bức. Hai đường dẫn hard link tới cùng tệp chưa được xem là một đường dẫn chung.

Chạy từ thư mục repo bằng Python đang có đủ thư viện của iNew:

```powershell
.\.venv\Scripts\python.exe -B scripts_reconstruct/check_process.py
```

Mặc định là `--profile local`. Runner tự chọn một bản dựng thật trong `data/studio/projects/*.json` có `objects` là danh sách khác rỗng. Các dự án rỗng hoặc chỉ có `elements` không đáp ứng đầu vào của ca persistence. Có thể chỉ định rõ dự án hiện có:

```powershell
.\.venv\Scripts\python.exe -B scripts_reconstruct/check_process.py --profile local --project data/studio/projects/6874.json
```

| Profile | Các bước, đúng thứ tự | Giới hạn mỗi bước |
| --- | --- | --- |
| `quick` | `run_verification.py` | 660 giây |
| `local` | Core, `tests/regression/source_controls_http_real_qa.py`, `tests/regression/studio_persistence_real_qa.py` | 660, 120, 180 giây |
| `media` | Toàn bộ local, `tests/regression/editor_voice_outputs_real_qa.py`, `scripts_reconstruct/verify_voice_job_render_contention.py`, cùng script với `--cancel-during-validation` | 660, 120, 180, 300, 150, 150 giây |

Ca media luôn chạy tuần tự. Việc chạy đồng thời hai yêu cầu giọng đọc nằm trong ca editor gốc để kiểm tra tính duy nhất của đầu ra; runner không chạy các ca media độc lập cùng lúc. `quick` tiết kiệm thời gian khi chỉ cần kiểm tra trang, phiên quản trị, DB, bộ lọc và media trong core.

```powershell
.\.venv\Scripts\python.exe -B scripts_reconstruct/check_process.py --profile quick
.\.venv\Scripts\python.exe -B scripts_reconstruct/check_process.py --profile media
```

Trước khi chạy, runner kiểm tra cấu hình thực tế theo `Settings` gốc và thứ tự ưu tiên `.env` của ứng dụng. Nó thực thi phần định nghĩa cấu hình trước câu `settings = Settings()`, rồi khởi tạo chính lớp đó; không gọi hàm tạo/ghi secret ở cấp module. Không in khóa API, mật khẩu hoặc secret.

`local` và `media` yêu cầu `DATA_ROOT_PATH` quy về `<repo>/data` và DB SQLite quy về `<repo>/data/ak_news.db`: một số ca gốc còn cố định nguồn ở vị trí này. Nếu cấu hình trỏ sang nơi khác, runner dừng `blocked` với lý do và đường dẫn đã resolve, thay vì âm thầm kiểm tra một DB khác. `quick` chỉ gọi core vốn hỗ trợ snapshot từ vị trí SQLite đã cấu hình. Runner không chỉnh cấu hình để làm preflight vượt qua.

Các điều kiện sẵn có khác: DB thật có quản trị viên đang hoạt động; local/media có topic và nguồn RSS đang bật để kiểm các control HTTP, cùng dự án Studio thật. Nguồn RSS này không được thu thập. Media cần Python từ 3.12, FFmpeg/FFprobe đi kèm, package VieNeu, hồ sơ giọng offline đang lưu đang hoạt động/được chia sẻ và có reference audio thật hoặc preset `vieneu:`, MP3 và bản narration gốc mà ca contention đang dùng. SQL preflight đọc cột vật lý `voice_profiles.reference_path`; `ref_audio_path` là tên ORM, không phải cột SQLite. Các ca gốc tự đọc giọng đang lưu, không cố định profile ID. Nếu giọng lưu là giọng qua mạng, runner báo blocked và giữ nguyên lựa chọn. Model offline còn thiếu hoặc hỏng sẽ thể hiện trong log ca gốc; runner không tải model hoặc đổi engine.

Mỗi subprocess được chạy với `cwd` và `PYTHONPATH` là repo, `-B`, UTF-8, không tạo bytecode, HuggingFace offline. Thư mục tạm của mỗi ca được đưa vào thư mục evidence riêng. Studio nhận `--out` riêng; ca contention cũng nhận `--output` riêng. Một số ca gốc vẫn ghi artifact theo đường dẫn sẵn có, chẳng hạn core dưới `<configured-data>/verification` và editor dưới `output/blocker-repair-20261208`; report giữ đường dẫn và hash artifact thực tế tìm thấy trong output của chúng. Runner không sửa các ca này để đổi hành vi.

Ca editor gốc gọi endpoint có nhánh fallback Edge. Để kiểm giọng offline mà vẫn giữ nguyên ca gốc, runner khởi chạy nó qua chế độ nội bộ của chính runner: cài audit hook chặn kết nối/DNS ngoài loopback và chặn import Edge-TTS, rồi `runpy.run_path` script gốc. Đây là giới hạn thực thi, không phải phản hồi API giả hoặc thay hàm synthesize. Nếu VieNeu lỗi và endpoint thử fallback, ca thật thất bại và ghi sự kiện bị chặn; narration không được gửi ra ngoài. Hook cho phép loopback vì asyncio trên Windows dùng socket nội bộ. Hai ca contention vốn có bảo vệ mạng riêng. Các hash của wrapper và script editor gốc đều nằm trong report.

Output mặc định là thư mục mới:

```text
output/process-checks/<YYYYMMDD-HHMMSS>-<uuid8>/
  summary.json
  summary.md
  source-start.json
  source-end.json
  core/execution.log
  source_controls/execution.log
  studio_persistence/execution.log
  ... các bước media nếu được chọn ...
```

Có thể đổi đích bằng `--out PATH`. PATH phải chưa tồn tại; runner không ghi đè một lượt trước. Không đặt output trong các cây mã đang được hash (`app`, `source/app`, `tests`, `scripts_reconstruct`) vì artifact mới sẽ được phát hiện là thay đổi mã. Report JSON và Markdown lưu command chính xác, thời điểm, thời lượng, exit, timeout, log, SHA256 script/log/output, lý do bị chặn và danh sách PID thuộc cây tiến trình của từng ca. Không dùng shell để ghép command.

Runner lưu fingerprint byte của `app`, `source/app`, `tests`, `scripts_reconstruct` và `run_verification.py` trước/sau. Đổi, thêm hoặc xóa file trong các cây này trong lúc kiểm tra khiến cả lượt `failed`, kể cả khi tất cả subprocess trả 0. Chờ agent khác sửa mã xong rồi chạy để kết quả gắn với cùng một phiên bản. Fingerprint phát hiện thay đổi mã; nó không thay thế kiểm tra AST hoặc đối chiếu mirror riêng.

| Exit của runner | Ý nghĩa |
| --- | --- |
| `0` | Tất cả bước đã chọn đã chạy và thành công; mã nguồn không đổi trong lượt. |
| `2` | Thiếu điều kiện, cấu hình không tương thích, core bị blocked, DB đã có lượt kiểm khác hoặc còn bước đã chọn chưa chạy. |
| `1` | Ca gốc thất bại, timeout, không có report core hợp lệ, cleanup chưa được xác nhận, hoặc mã nguồn thay đổi. |

Các bước độc lập vẫn chạy tuần tự sau một bước failed/blocked để thu đủ bằng chứng; trạng thái tổng vẫn ưu tiên failed `1`, rồi blocked `2`, rồi passed `0`. Runner chỉ dừng phần còn lại khi preflight chung bị chặn, người dùng ngắt hoặc cleanup process chưa được xác nhận. Các bước đã chọn chưa chạy vẫn xuất hiện là `blocked`, có lý do, và không được tính là đã qua. Core trả `2` được giữ là blocked; core report có failure được giữ là failed. `summary.json` ghi cả summary gốc để phân biệt trạng thái điều kiện của core với kết quả subprocess.

Tám nhóm ngoại vi được ghi riêng là `not_run`: thu thập, sinh kịch bản, phân cảnh AI, quy trình TTS đầy đủ, sinh ảnh, xuất video đầu-cuối, backup/restore đầy đủ, publication. Core vốn không chạy chúng; profile media thêm ca giọng offline và contention riêng, không biến tám nhóm này thành đã kiểm đầu-cuối. `not_run` ngoại vi không làm exit 0 thất bại; một bước **đã chọn** mà chưa chạy luôn chặn exit 0.

Khi timeout hoặc ngắt, runner chỉ dừng PID đã quan sát là con của ca do nó tạo và đối chiếu thời điểm tạo process để tránh nhầm PID tái sử dụng. Lần lượt terminate, chờ hữu hạn, kill phần còn lại rồi ghi kết quả cleanup. Nó không tìm/kill app chính đang mở hoặc process theo tên.

Có thể hạ mọi deadline để kiểm tra đường timeout thật, không dùng executable giả:

```powershell
.\.venv\Scripts\python.exe -B scripts_reconstruct/check_process.py --profile quick --timeout 0.05
```

Lệnh này chạy core gốc thật rồi dừng riêng cây process khi hết 0.05 giây: kết quả mong đợi là exit `1`, `timed_out=true`, log và summary được giữ. Kiểm tra thiếu đầu vào bằng đường dẫn chắc chắn không tồn tại trả `2` và không khởi chạy ca:

```powershell
.\.venv\Scripts\python.exe -B scripts_reconstruct/check_process.py --profile local --project output/process-checks/no-such-project.json
```

Trước khi tin kết quả, đọc `summary.md`, mở log của từng ca đã chọn và đối chiếu `summary.json`. Không gọi runner cùng lúc với một lượt sửa mã hoặc một lượt kiểm media khác nếu mục đích là đo thời gian xử lý ổn định.

## Bằng chứng chạy thật ngày 09/12/2026

| Lượt | Kết quả | Report |
| --- | --- | --- |
| Local | 3 passed, 0 failed, 0 blocked; exit 0; 34,015 giây | `output/process-checks/20261209-020016-f499a861/summary.json` |
| Media đầy đủ, sau review | 6 passed, 0 failed, 0 blocked; exit 0; 138,487 giây | `output/process-checks/20261209-020535-14bbbbde/summary.json` |
| Hai process cùng core và một DB | Lượt trùng exit 2, không sinh report; một lượt exit 0. Sau khi process giữ file lock thoát cưỡng bức, lượt mới exit 0 | `output/process-optimization-20261209/singleflight-crash-recovery-final.log` |
| Thiếu project thật | 3 selected blocked, exit 2; không khởi chạy ca | `output/process-checks/20261209-020503-c824e8d4/summary.json` |
| Core gốc với timeout 0,05 giây | 1 failed, exit 1; `timed_out=true`, không còn process con sống | `output/process-checks/20261209-020844-91fc88ed/summary.json` |

Lượt media giữ nguyên 453 file được fingerprint, xác minh lại toàn bộ SHA256 log và 41 bản ghi artifact. Editor ghi `prohibited_attempts=[]`, `edge_imported=false`; cả hai ca tranh chấp/hủy kết thúc thành công. Tám nhóm ngoại vi vẫn ghi `not_run`. Lệnh gọi lại `--out` vào thư mục media đã có trả 2; hash summary cũ không đổi. Các con số trên gắn với mã và đầu vào tại thời điểm ghi trong report, không thay cho lượt kiểm tra trên bản sửa sau này.
