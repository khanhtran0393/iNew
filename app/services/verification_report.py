"""Verification report contract and source identity; no database/provider access."""
import hashlib
import math
from pathlib import Path


STATUSES = ('passed', 'failed', 'blocked', 'not_run')


def validate_report(report):
    """Return 0/1/2 for selected checks; reject incomplete or inconsistent evidence."""
    if not isinstance(report, dict) or report.get('schema') != 'inew-real-verification/v1':
        raise ValueError('Không nhận được báo cáo kiểm tra hợp lệ.')
    checks = report.get('checks')
    if not isinstance(checks, list) or not checks:
        raise ValueError('Báo cáo chưa có các bước kiểm tra.')
    counts = dict.fromkeys(STATUSES, 0)
    names = set()
    for check in checks:
        if not isinstance(check, dict) or check.get('status') not in counts:
            raise ValueError('Bước kiểm tra có trạng thái không hợp lệ.')
        name = check.get('name')
        if not isinstance(name, str) or not name or name in names:
            raise ValueError('Bước kiểm tra thiếu tên hoặc bị lặp.')
        names.add(name)
        counts[check['status']] += 1
    summary = report.get('summary')
    if not isinstance(summary, dict) or any(type(summary.get(key)) is not int or summary[key] != value
                                             for key, value in counts.items()):
        raise ValueError('Tổng kết không khớp các bước kiểm tra thực tế.')
    for key in ('started_at', 'finished_at'):
        value = report.get(key)
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError('Báo cáo thiếu thời điểm bắt đầu hoặc hoàn tất.')
    if report['finished_at'] < report['started_at']:
        raise ValueError('Thời điểm hoàn tất báo cáo không hợp lệ.')
    expected_status = 'failed' if counts['failed'] else ('blocked' if counts['blocked'] else 'passed_selected_checks')
    if report.get('status') != expected_status or not counts['passed'] + counts['failed'] + counts['blocked']:
        raise ValueError('Trạng thái báo cáo không khớp kết quả đã kiểm.')
    return 1 if counts['failed'] else (2 if counts['blocked'] else 0)


def report_exit_code(report):
    try:
        code = validate_report(report)
    except ValueError:
        return 1
    if any(key in report and report[key] != code for key in ('returncode', 'worker_returncode')):
        return 1
    return code


def source_fingerprint():
    """Hash application source/assets only; exclude generated caches and user secrets."""
    app = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    paths = sorted(path for path in app.rglob('*') if path.is_file()
                   and path.suffix.lower() in {'.py', '.html', '.js', '.css', '.json'}
                   and '__pycache__' not in path.parts)
    for path in paths:
        relative = path.relative_to(app).as_posix()
        digest.update(relative.encode('utf-8') + b'\0')
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return {'sha256': digest.hexdigest(), 'files': len(paths), 'scope': 'application_source_and_assets'}
