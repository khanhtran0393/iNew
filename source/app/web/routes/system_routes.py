from pathlib import Path
from fastapi import APIRouter, Request, Depends, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.web.templating import templates
from app.web.auth import get_current_user, require_admin
from app.services.diagnostics import build_zip
from app.services.maintenance_service import run_maintenance_once
from app.services.backup_service import (backup_sqlite_now, backup_full_now, restore_full_backup,
                                         get_backup_status, list_backups)
from app.services.data_integrity import build_integrity_report
from app.config import settings
from fastapi import UploadFile, File, Form
import asyncio
import uuid
from urllib.parse import urlparse

router = APIRouter(tags=["system"])


def _same_origin(request: Request):
    origin = request.headers.get("origin")
    if origin and urlparse(origin).netloc.lower() != request.headers.get("host", "").lower():
        raise HTTPException(status_code=403, detail="Chỉ thực hiện thao tác từ trang iNew đang mở.")


def _backup_file(filename):
    # Only a listed, regular file directly in the configured backup directory.
    allowed = {item["filename"] for item in list_backups()}
    if not isinstance(filename, str) or filename not in allowed:
        raise HTTPException(status_code=404, detail="Không tìm thấy bản sao lưu.")
    path = settings.backup_dir / filename
    if path.is_symlink() or not path.resolve().is_relative_to(settings.backup_dir.resolve()):
        raise HTTPException(status_code=400, detail="Đường dẫn sao lưu không hợp lệ.")
    return path


@router.post('/system/verify')
async def system_verify(request: Request, user: User = Depends(require_admin)):
    _same_origin(request)
    from app.services.verification import run_verification
    try:
        return await asyncio.to_thread(run_verification, user_id=user.id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception('Isolated verification failed')
        raise HTTPException(500, 'Chưa hoàn tất kiểm thử. Nhật ký được giữ lại trong thư mục verification.') from exc


@router.get('/system/verification-results')
def verification_results(user: User = Depends(require_admin)):
    import json
    from app.services.verification_report import source_fingerprint
    current_code = source_fingerprint()['sha256']
    directory = settings.data_dir/'verification'
    results = []
    paths = sorted(directory.glob('*/result.json'), key=lambda path: path.stat().st_mtime, reverse=True)
    for path in paths[:10]:
        try:
            result = json.loads(path.read_text(encoding='utf-8'))
            result['id'] = path.parent.name
            provenance = result.get('provenance') or {}
            checked_code = (provenance.get('code_after') or {}).get('sha256')
            result['code_current'] = (checked_code == current_code and
                                      provenance.get('code_unchanged_during_check') is True) if checked_code else None
            results.append(result)
        except (OSError, ValueError):
            continue
    return {'results': results}


@router.get("/system/backups")
def backups_status(user: User = Depends(require_admin)):
    return {**get_backup_status(), "backups": list_backups(),
            "note": "Lịch tự động tạo gói database nhỏ. Gói đầy đủ được tạo thủ công; không tự xóa gói đầy đủ."}


@router.post("/system/backups/create")
async def backups_create(request: Request, user: User = Depends(require_admin)):
    _same_origin(request)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Yêu cầu sao lưu không hợp lệ.") from exc
    kind = body.get("kind")
    try:
        if kind == "database_only":
            result = await asyncio.to_thread(backup_sqlite_now)
        elif kind == "full":
            result = await asyncio.to_thread(backup_full_now, body.get("password", ""))
        else:
            raise ValueError("Chọn gói database hoặc gói đầy đủ.")
        return {"ok": True, "result": result}
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/system/backups/download/{filename}")
def backups_download(filename: str, user: User = Depends(require_admin)):
    path = _backup_file(filename)
    return FileResponse(path, filename=path.name, media_type="application/zip" if path.suffix == ".zip" else "application/gzip")


@router.post("/system/backups/restore")
async def backups_restore(request: Request, user: User = Depends(require_admin)):
    _same_origin(request)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Yêu cầu khôi phục không hợp lệ.") from exc
    path = _backup_file(body.get("filename"))
    if not path.name.endswith(".inew.zip"):
        raise HTTPException(status_code=400, detail="Gói database nhỏ chỉ chứa DB. Hãy chọn gói đầy đủ .inew.zip để kiểm khôi phục công việc và khóa.")
    try:
        report = await asyncio.to_thread(restore_full_backup, path, body.get("password", ""))
        return {"ok": True, "report": report}
    except Exception as exc:
        # Do not expose decrypted settings, passwords or raw cryptography errors.
        detail = str(exc) if isinstance(exc, (ValueError, OSError)) else "Gói không hợp lệ, tệp hỏng hoặc không giải mã được. Thư mục dữ liệu chính được giữ nguyên."
        raise HTTPException(status_code=400, detail=detail) from exc


@router.post("/system/backups/restore-upload")
async def backups_restore_upload(request: Request, archive: UploadFile = File(...), password: str = Form(...), user: User = Depends(require_admin)):
    _same_origin(request)
    if not (archive.filename or "").endswith(".inew.zip"):
        raise HTTPException(status_code=400, detail="Chọn gói đầy đủ có đuôi .inew.zip.")
    # A randomized temporary file; uploaded names never select a filesystem path.
    temp = settings.backup_dir / ("incoming_" + uuid.uuid4().hex + ".part")
    try:
        size = 0
        with temp.open("xb") as stream:
            while block := await archive.read(1024 * 1024):
                size += len(block)
                if size > 100 * 1024 ** 3:
                    raise ValueError("Gói tải lên vượt 100 GB; dùng gói đã lưu trên máy.")
                await asyncio.to_thread(stream.write, block)
        report = await asyncio.to_thread(restore_full_backup, temp, password)
        return {"ok": True, "report": report}
    except Exception as exc:
        detail = str(exc) if isinstance(exc, (ValueError, OSError)) else "Gói không hợp lệ, tệp hỏng hoặc không giải mã được. Thư mục dữ liệu chính được giữ nguyên."
        raise HTTPException(status_code=400, detail=detail) from exc
    finally:
        await archive.close()
        temp.unlink(missing_ok=True)


@router.get("/system/integrity")
async def system_integrity(audio: bool = False, user: User = Depends(require_admin)):
    try:
        return await asyncio.to_thread(build_integrity_report, inspect_audio=audio)
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Chưa hoàn tất kiểm tra dữ liệu: " + str(exc)) from exc


@router.get("/support")
def support(request: Request, user: User = Depends(get_current_user)):
    return templates.TemplateResponse("support.html", {"request": request, "current_user": user})


@router.get("/help")
def help_page(request: Request, user: User = Depends(get_current_user)):
    return templates.TemplateResponse("help.html", {"request": request, "current_user": user})


@router.get("/support/diagnostics.zip")
def download_diagnostics_zip(user: User = Depends(require_admin)):
    zip_path = build_zip()
    if not zip_path or not Path(zip_path).exists():
        raise HTTPException(status_code=500, detail="Không thể tạo gói chẩn đoán hệ thống")
    return FileResponse(
        str(zip_path),
        media_type="application/zip",
        filename="inew_diagnostics.zip"
    )


@router.post("/maintenance/run")
def maintenance_run_action(user: User = Depends(require_admin)):
    run_maintenance_once()
    return RedirectResponse(url="/dashboard", status_code=303)

@router.get("/system/settings")
def system_settings(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    # The canonical settings route supplies update/restart/LAN context too.
    return RedirectResponse(url="/settings/system", status_code=303)
