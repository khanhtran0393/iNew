# Tier 4 E2E Fix — Báo cáo bàn giao từng bước

**Ngày:** 12/01/2026
**Repo:** `D:\iNew`
**Test oracle:** `tests/e2e/run_e2e.py` (tier 4 = `test_tier4_scenarios.py`)

---

## BƯỚC 1 — Audit file 0-byte trong `D:\AK_News_Data`

**Sản phẩm:** báo cáo inventory trước khi xóa.

| Nhóm | Số lượng | Đường dẫn mẫu |
|---|---|---|
| `chunk_voiceover_*.mp3` | 120 | `D:\AK_News_Data\final_outputs\post_*\chunk_voiceover_*.mp3` |
| `lipsync_voice_*.mp3` | 1 | `D:\AK_News_Data\...\lipsync_voice_1.mp3` |
| `ak_news.db` | 1 | `D:\AK_News_Data\ak_news.db` |
| **Tổng** | **121** | — (121/121 đã xóa) |

**Kết luận:** `chunk_voiceover` là artifact của deployment cũ — không có tham chiếu nào trong `source/app` hay runtime `app` (xác minh: `CODE_HITS_chunk_voiceover: 0`).

**Sản phẩm còn lại:** `ZERO_BYTE_TOTAL: 0` (verify lại ở Bước 7).

---

## BƯỚC 2 — Harden `voice_studio.py` (TTS)

**File:** `source/app/services/voice_studio.py` — dòng 829-838
**Sản phẩm:** file TTS hỏng không còn để lại file rỗng.

```python
    verified, _dur, reason = _verify_audio_file(output_path)
    if not verified:
        logger.error(f"Audio verification failed for {voice_key} -> {output_path}: {reason}")
        try:
            if output_path.exists():
                output_path.unlink()      # <-- THAY DOI: xoa file loi
        except OSError:
            pass
        return False
    return True
```

> Truoc day: khi `_verify_audio_file()` tra ve `verified=False`, ham chi `return False` va **de lai file 0-byte** tren dia.

---

## BƯỚC 3 — Harden `lipsync_service.py` (render + luồng TTS)

**File:** `source/app/services/lipsync_service.py`

### 3a. `render_talking_photo_clip()` — dòng 94-112

```python
    code, stdout, stderr = await run_process_async(cmd)
    out = Path(output_path)
    if code != 0:
        logger.error(f"Error in render_talking_photo_clip: {stderr}")
        try:
            if out.is_file() and out.stat().st_size == 0:
                out.unlink()               # <-- THAY DOI: xoa output rong
        except OSError:
            pass
        return False
    if not out.is_file() or out.stat().st_size == 0:   # <-- THAY DOI moi
        logger.error(f"Render produced empty/missing output: {output_path}")
        try:
            if out.is_file():
                out.unlink()
        except OSError:
            pass
        return False
    return True
```

### 3b. Luồng lipsync — dòng 293-300

```python
            if audio_path and os.path.exists(audio_path):
                if os.path.abspath(audio_path) != os.path.abspath(str(audio_file)):
                    import shutil
                    shutil.copy2(audio_path, str(audio_file))
                if not audio_file.exists() or audio_file.stat().st_size == 0:
                    raise RuntimeError("Lipsync audio file is missing or empty after copy")
            else:
                ok_tts = await synthesize_to_file(text, voice, audio_file, speed=speed)
                if not ok_tts:
                    raise RuntimeError("Lipsync voice synthesis failed")
            if not audio_file.exists() or audio_file.stat().st_size == 0:
                raise RuntimeError("Lipsync audio file is missing or empty")
```

**Thay doi cot lo y:**
1. `await synthesize_to_file(...)` → gan ket qua vao `ok_tts`, kiem tra `if not ok_tts: raise RuntimeError(...)`.
2. Them check `audio_file.exists()` va `st_size == 0` sau ca 2 nhanh (copy co san / TTS moi).

---

## BƯỚC 4 — Mirror `source/app` → runtime `app`

**Sản phẩm:** 3 file đồng bộ byte-identical (SHA-256 khớp):

| File tương đối | SHA-256 (16 ký tự đầu) | Trạng thái |
|---|---|---|
| `services/voice_studio.py` | `ed0d3d350bdff271` | OK |
| `services/lipsync_service.py` | `2c00f39a22d6ce7f` | OK |
| `web/routes/lipsync.py` | `f5dc46f429520d0b` | OK |

```
MISSING: []
EXTRA:   []
MISMATCHED: []
```

**Patch bàn giao:**
- `tier4_hygiene_focused.patch` — 3 hunk, ~15.9 KB (chỉ phần hardening của Bước 2 + 3)
- `tier4_hygiene_fix.patch` — diff đầy đủ 6 file source+runtime, ~124 KB (bao gồm cả thay đổi từ các phiên trước)

---

## BƯỚC 5 — Dọn `.pyc` / `__pycache__`

**Sản phẩm:** `FORBIDDEN_PYC: 0` (theo đúng skip-list của harness: `.venv`, `.git`, `build`, `dist`, `iNew.exe_extracted`, `_disasm`).

**Nguyên nhân tái phát:** các lệnh chẩn đoán chạy `py_compile` / `import pydantic` **không có `-B`**. Vì `D:\iNew` nằm đầu `sys.path`, `pydantic` bị resolve từ vendor dump gốc (`D:\iNew\pydantic\`) thay vì bản trong `.venv` → ghi `.pyc` vào đó → fail hygiene.

**Phòng vệ đã áp dụng:**
- `main.py`, `app/main.py`, `tests/e2e/run_e2e.py` đều set `sys.dont_write_bytecode = True`
- `PYTHONDONTWRITEBYTECODE=1` + `-B` cho mọi lệnh chạy trong phiên này
- App entrypoint không sin bytecode

**Lưu ý (rủi ro còn lại):** các thư mục vendor gốc `D:\iNew\pydantic*\` là **gitignored** (`.gitignore` dòng 78-80) và **được giữ nguyên có chủ đích** — chúng shadow package trong `.venv` khi cwd = repo root. Bất kỳ tooling nào chạy từ thư mục gốc mà không `-B` sẽ tạo lại `.pyc` và làm fail Scenario 6. (Không sửa `tests/e2e/e2e_harness.py` vì đó là test oracle.)

---

## BƯỚC 6 — Chạy lại test

### Tier 4 (mục tiêu chính) — `tier4_run_new.log`

```
......
----------------------------------------------------------------------
Ran 6 tests in 181.856s

OK

======================================================================
E2E Summary (tier=4, pattern=*)
  Tests run : 6
  Failures  : 0
  Errors    : 0
  Skipped   : 0
  Duration  : 181.86s
  .pyc found: 0
======================================================================
```

**Exit code: 0**

### Full suite — `tierall_run_new.log`

```
.............................................................................................................................
----------------------------------------------------------------------
Ran 125 tests in 787.331s

OK

======================================================================
E2E Summary (tier=all, pattern=*)
  Tests run : 125
  Failures  : 0
  Errors    : 0
  Skipped   : 0
  Duration  : 787.33s
  .pyc found: 0
======================================================================
```

**Exit code: 0**

---

## BƯỚC 7 — Verify cuối

Script: `C:\Users\Khanh\Documents\Cline\final_verify2.py` (chạy bằng `python -B`)

```
=============
= STEP-VERIFY 1: zero-byte media in D:\AK_News_Data
=============
ZERO_BYTE_TOTAL: 0
HYGIENE_BAD: 0

=============
= STEP-VERIFY 2: forbidden .pyc under D:\iNew (harness skip-list applied)
=============
FORBIDDEN_PYC: 0

=============
= STEP-VERIFY 3: source/app <-> app symmetry (SHA-256)
=============
   services/voice_studio.py        OK  sha256=ed0d3d350bdff271
   services/lipsync_service.py     OK  sha256=2c00f39a22d6ce7f
   web/routes/lipsync.py           OK  sha256=f5dc46f429520d0b
MISSING: []
EXTRA:   []
MISMATCHED: []

=============
= STEP-VERIFY 4: chunk_voiceover artifacts in code + runtime data
=============
CODE_HITS_chunk_voiceover: 0 []
DATA_HITS_chunk_voiceover: 0

=============
= STEP-VERIFY 5: mock/dummy token hygiene in runtime data
=============
TOKEN_BAD: 0 []


=============
= OVERALL
=============
HYGIENE_BAD: 0
FORBIDDEN_PYC: 0
SYMMETRY_OK: True
ALL_CHECKS_PASS: True
```

**EXITCODE=0**

Ngoài ra: **không còn process test/uvicorn nào còn sót**; scratch scripts đã xóa (36 items trong `C:\Users\Khanh\Documents\Cline`).

---

## TÓM TẮT FILE ĐÃ SỬA

| File | Loại thay đổi |
|---|---|
| `source/app/services/voice_studio.py` | Bước 2 — xóa output file khi audio verification fail |
| `source/app/services/lipsync_service.py` | Bước 3a+3b — cleanup output rỗng + check TTS/âm thanh |
| `source/app/web/routes/lipsync.py` | Mirror (nội dung đồi bộ với app/) |
| `app/services/voice_studio.py` | Mirror |
| `app/services/lipsync_service.py` | Mirror |
| `app/web/routes/lipsync.py` | Mirror |

## FILE PHÁT SINH (không theo dõi bởi git)

| File | Mô tả |
|---|---|
| `tier4_run_new.log` | Log Tier 4 pass (bằng chứng) |
| `tierall_run_new.log` | Log full suite pass (bằng chứng) |
| `tier4_hygiene_focused.patch` | Patch 3 hunk — chỉ phần hardening |
| `tier4_hygiene_fix.patch` | Patch diff đầy đủ 6 file |
| `TIER4_FIX_REPORT.md` | File báo cáo này |

## TRẠNG THÁI

**HOÀN TẤT — Tier 4 6/6 pass, full suite 125/125 pass, 0 hygiene violation.**


