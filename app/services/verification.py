"""Selected empirical checks in an isolated snapshot; no automatic publishing."""
import json
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
import threading
import uuid
from pathlib import Path
from sqlalchemy.engine import make_url
from app.config import settings
from app.services.verification_report import source_fingerprint, validate_report

_running = threading.Lock()


class VerificationAlreadyRunning(ValueError):
    """Another process currently owns a check for the same input database."""


@contextmanager
def _database_singleflight(database_path):
    """Nonblocking OS file lock shared by every checker for the same SQLite file."""
    resolved = Path(database_path).expanduser().resolve()
    lock_key = hashlib.sha256(os.path.normcase(str(resolved)).encode('utf-8')).hexdigest()[:20]
    lock_path = resolved.parent / f'.inew-verification-{lock_key}.lock'
    with lock_path.open('a+b') as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise VerificationAlreadyRunning('Đang có lượt kiểm tra khác dùng cùng dữ liệu. Hãy đợi lượt hiện tại hoàn tất.') from exc
            unlock = lambda: (handle.seek(0), msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1))
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise VerificationAlreadyRunning('Đang có lượt kiểm tra khác dùng cùng dữ liệu. Hãy đợi lượt hiện tại hoàn tất.') from exc
            unlock = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        try:
            yield
        finally:
            unlock()

def run_verification(*, user_id=None):
    if not _running.acquire(blocking=False):
        raise ValueError('Đang có một lượt kiểm thử. Hãy đợi lượt hiện tại hoàn tất.')
    try:
        url=make_url(settings.DATABASE_URL)
        if url.get_backend_name()!='sqlite' or not url.database:
            raise ValueError('Kiểm thử cách ly hiện yêu cầu dữ liệu SQLite.')
        database_path = Path(url.database).expanduser().resolve()
        with _database_singleflight(database_path):
            return _run_locked_verification(url, database_path, user_id=user_id)
    finally: _running.release()


def _run_locked_verification(url, database_path, *, user_id=None):
    root=settings.data_dir/'verification'/uuid.uuid4().hex
    data=root/'snapshot'; data.mkdir(parents=True,exist_ok=False)
    from app.version import VERSION, BUILD_ID, RUNTIME_VARIANT
    provenance = {'version': VERSION, 'build_id': BUILD_ID, 'runtime_variant': RUNTIME_VARIANT,
                  'python': sys.version.split()[0], 'code_before': source_fingerprint()}
    with sqlite3.connect(database_path.as_uri()+'?mode=ro',uri=True,timeout=60) as src:
        with sqlite3.connect(data/'ak_news.db') as dst: src.backup(dst)
    provenance['input_snapshot_sha256'] = hashlib.sha256((data/'ak_news.db').read_bytes()).hexdigest()
    (root/'verification.json').write_text(json.dumps({'isolated':True, 'id':root.name,
                                                     'provenance':provenance}),encoding='utf-8')
    for name in ('.secret_key','flow_config.json','flow_accounts.json'):
        if (settings.data_dir/name).is_file(): shutil.copy2(settings.data_dir/name,data/name)
    env=dict(os.environ,DATA_ROOT_PATH=str(data),DATABASE_URL='sqlite:///'+(data/'ak_news.db').as_posix(),
             PYTHONDONTWRITEBYTECODE='1',INEW_VERIFICATION_ROOT=str(root),LICENSE_ENFORCE='false')
    args=['--verification-worker',str(root)] if getattr(sys,'frozen',False) else ['-B','-m','app.services.verification_worker',str(root)]
    if user_id is not None: args+=['--user-id',str(user_id)]
    with (root/'execution.log').open('w',encoding='utf-8') as log:
        process=subprocess.run([sys.executable,*args],env=env,stdout=log,stderr=subprocess.STDOUT,
                               timeout=600,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if not (root/'result.json').is_file():
        raise RuntimeError('Chưa tạo được báo cáo kiểm thử. Nhật ký được giữ trong thư mục verification.')
    result=json.loads((root/'result.json').read_text(encoding='utf-8'))
    expected = validate_report(result)
    if process.returncode != expected:
        raise RuntimeError('Mã kết thúc tiến trình không khớp báo cáo. Nhật ký được giữ trong thư mục verification.')
    provenance['code_after'] = source_fingerprint()
    provenance['code_unchanged_during_check'] = provenance['code_before'] == provenance['code_after']
    if not provenance['code_unchanged_during_check']:
        result['checks'].append({'name':'verification_code_unchanged', 'status':'failed',
                                 'detail':'Mã ứng dụng thay đổi trong lượt kiểm. Hãy chạy lại trên mã ổn định.'})
        result['summary']['failed'] += 1
        result['status'] = 'failed'
    result.update(id=root.name,returncode=validate_report(result),worker_returncode=process.returncode,
                  provenance=provenance,report_dir=str(root),execution_log=str(root/'execution.log'))
    temporary = root/'result.final.json'
    temporary.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    temporary.replace(root/'result.json')
    return result
