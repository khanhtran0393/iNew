"""Exercise real publication validation/review without sending any publication."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time


def main():
    root = Path(__file__).resolve().parents[2]
    output = root / 'output/productivity-repair/publication'
    output.mkdir(parents=True, exist_ok=True)
    data = output / ('snapshot-' + time.strftime('%Y%m%d-%H%M%S'))
    data.mkdir()
    original = Path(os.environ['TEMP']) / 'inew-audit-20261207/workflow-qa/data'
    src = sqlite3.connect('file:' + (original / 'ak_news.db').as_posix() + '?mode=ro', uri=True)
    dest = sqlite3.connect(data / 'ak_news.db'); src.backup(dest); dest.close(); src.close()
    con = sqlite3.connect(data / 'ak_news.db'); con.row_factory = sqlite3.Row
    video = dict(con.execute("select * from generated_videos where status='ready' order by id desc limit 1").fetchone())
    original_file = Path(video['file_path']); copied = data / 'outputs' / original_file.name
    copied.parent.mkdir(); shutil.copy2(original_file, copied)
    con.execute('update generated_videos set file_path=? where id=?', (str(copied), video['id'])); con.commit()
    target = dict(con.execute('select * from publish_targets where is_active=1 order by id limit 1').fetchone()); con.close()
    for name in ('.secret_key', '.install_id', 'license.json', 'license_state.json'):
        file = root / 'data' / name
        if file.is_file(): shutil.copy2(file, data / name)
    os.environ.update(DATA_ROOT_PATH=str(data), DATABASE_URL='sqlite:///' + (data / 'ak_news.db').as_posix(),
                      PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8')
    sys.path.insert(0, str(root))
    import httpx
    from app.database import SessionLocal
    from app.models import User
    from app.web.auth import create_session_token
    with SessionLocal() as db:
        user = next(u for u in db.query(User).filter_by(is_active=True).all() if u.role_slug == 'admin')
        token = create_session_token(user.id, password_hash=user.password_hash)
    server_log = open(output / 'server.log', 'w', encoding='utf-8')
    process = subprocess.Popen([sys.executable, '-c', "import uvicorn; uvicorn.run('app.main:app',host='127.0.0.1',port=8139,lifespan='off')"],
                               cwd=root, env=os.environ.copy(), stdout=server_log, stderr=subprocess.STDOUT,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    results = []
    def emit(check, passed, **details):
        result = {'check': check, 'passed': bool(passed), **details}; results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        (output / 'results.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
        assert passed, check
    def audit_state():
        connection = sqlite3.connect(data / 'ak_news.db')
        result = {'logs': connection.execute('select count(*) from publish_logs').fetchone()[0],
                  'locks': connection.execute("select count(*) from app_settings where key like 'publish_upload_lock:%'").fetchone()[0]}
        connection.close(); return result
    try:
        with httpx.Client(base_url='http://127.0.0.1:8139', cookies={'inew_session': token}, timeout=30, headers={'Origin': 'http://127.0.0.1:8139'}) as client:
            for _ in range(120):
                try:
                    response = client.get('/api/posts/' + str(video['raw_post_id']))
                    if response.status_code == 200: break
                except httpx.ConnectError: pass
                time.sleep(.25)
            post = response.json()['post']; pid = post['id']
            emit('real_snapshot_existing_approved_video', post['workflow_status'] == 'approved' and copied.stat().st_size > 0,
                 snapshot=str(data), video_id=video['id'], file_sha256=hashlib.sha256(copied.read_bytes()).hexdigest())
            payload = {'post_id': pid, 'video_id': video['id'], 'target_ids': [target['id']], 'editorial_revision': post['revision']}
            initial = audit_state()
            for name, change, expected in [
                ('empty_targets', {'target_ids': []}, 400),
                ('missing_video_identity', {'video_id': None}, 422),
                ('wrong_video_identity', {'video_id': 2147483647}, 404),
                ('inactive_or_missing_target', {'target_ids': [2147483647]}, 404),
                ('duplicated_target', {'target_ids': [target['id'], target['id']]}, 422),
                ('stale_editorial_revision', {'editorial_revision': '0' * 64}, 409),
            ]:
                response = client.post('/api/publish-video/preflight', json={**payload, **change})
                emit('preflight_rejects_' + name, response.status_code == expected, status=response.status_code)
            missing_config = client.post('/api/publish-video/preflight', json=payload)
            emit('automatic_missing_credentials_rejected', missing_config.status_code == 422, status=missing_config.status_code)
            updated = client.post(f"/settings/publish-targets/{target['id']}/update", data={'name': target['name'], 'platform': target['platform'],
                                  'target_id': target['target_id'] or '', 'publish_mode': 'manual'})
            emit('configure_existing_snapshot_channel_manual_via_original_settings', updated.status_code == 303 and 'publish_error' not in updated.headers.get('location', ''))
            response = client.post('/api/publish-video/preflight', json=payload)
            review = response.json()
            emit('read_only_review_exact_original_video_manual_caption', response.status_code == 200 and review['review']['video']['id'] == video['id']
                 and review['review']['video']['sha256'] == hashlib.sha256(copied.read_bytes()).hexdigest()
                 and review['review']['targets'][0]['publish_mode'] == 'manual', status=response.status_code)
            (output / 'review.json').write_text(json.dumps(review, ensure_ascii=False, indent=2), encoding='utf-8')
            emit('preflight_makes_no_publish_log_or_lock', audit_state() == initial)
            no_confirmation = client.post('/api/publish-video', json=payload)
            emit('submission_without_human_review_rejected', no_confirmation.status_code == 409 and audit_state() == initial, status=no_confirmation.status_code)
            changed_script = {'hook_title': post['title'] or '', 'voiceover': post['edited_text'] or ''}
            tampered = client.post('/api/publish-video', json={**payload, 'script': changed_script, 'review_token': review['review_token']})
            emit('submission_changed_caption_rejected', tampered.status_code == 409 and audit_state() == initial, status=tampered.status_code)
            # Change the same existing target with the original settings endpoint;
            # even without a send, a previous review must become invalid.
            client.post(f"/settings/publish-targets/{target['id']}/update", data={'name': target['name'], 'platform': target['platform'],
                        'target_id': target['target_id'] or '', 'publish_mode': 'automatic'})
            changed_target = client.post('/api/publish-video', json={**payload, 'review_token': review['review_token']})
            emit('submission_changed_target_config_rejected', changed_target.status_code in (409, 422) and audit_state() == initial, status=changed_target.status_code)
            client.post(f"/settings/publish-targets/{target['id']}/update", data={'name': target['name'], 'platform': target['platform'],
                        'target_id': target['target_id'] or '', 'publish_mode': 'manual'})
            group = client.post('/api/publish-target-groups', json={'name': target['name'], 'target_ids': [target['id']]})
            loaded = client.get('/api/publish-target-groups').json()
            emit('explicit_personal_target_group_persisted', group.status_code == 200 and loaded['groups'][target['name']] == [target['id']])
            invalid_group = client.post('/api/publish-target-groups', json={'name': target['name'], 'target_ids': []})
            emit('empty_group_rejected_without_replacing_saved_group', invalid_group.status_code == 422 and client.get('/api/publish-target-groups').json() == loaded)
            browser_env = {**os.environ, 'INEW_QA_TOKEN': token, 'INEW_QA_URL': 'http://127.0.0.1:8139', 'INEW_QA_OUT': str(output),
                           'INEW_QA_POST': str(pid), 'INEW_QA_VIDEO': str(video['id']), 'INEW_QA_TARGET': str(target['id']), 'INEW_QA_GROUP': target['name']}
            browser = subprocess.run(['node', str(root / 'tests/regression/publication_browser_qa.cjs')], env=browser_env, cwd=root,
                                     capture_output=True, text=True, encoding='utf-8', timeout=120)
            (output / 'browser.log').write_text(browser.stdout + browser.stderr, encoding='utf-8'); print(browser.stdout, end='', flush=True)
            if browser.returncode: print(browser.stderr, flush=True)
            emit('real_chrome_publication_review', browser.returncode == 0, exit_code=browser.returncode)
            emit('no_publication_after_all_validation_and_browser_checks', audit_state() == initial, before=initial, after=audit_state())
    finally:
        process.terminate()
        try: process.wait(timeout=20)
        except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=10)
        server_log.close()
    print(json.dumps({'passed': len(results), 'failed': 0, 'publication_sends': 0}), flush=True)


if __name__ == '__main__': main()
