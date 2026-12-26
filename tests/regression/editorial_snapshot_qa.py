"""Real HTTP/SQLite editorial regression. Never opens primary DB for writes.

Run: .venv/Scripts/python.exe tests/regression/editorial_snapshot_qa.py
Add --retry-real-tts to retry the original audited run using its real cached AI
script and the saved voice. This can make external provider calls, never publish.
"""
import argparse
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
    parser = argparse.ArgumentParser()
    parser.add_argument('--retry-real-tts', action='store_true')
    parser.add_argument('--port', type=int, default=8138)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    out = root / 'output/productivity-repair/editorial'
    out.mkdir(parents=True, exist_ok=True)
    # Each run gets its own immutable-before/working data directory.
    data = out / ('snapshot-' + time.strftime('%Y%m%d-%H%M%S'))
    data.mkdir()
    source = root / '.task-backups/productivity-repair-20261207/before-data.db'
    source_db = sqlite3.connect('file:' + source.as_posix() + '?mode=ro', uri=True)
    target_db = sqlite3.connect(data / 'ak_news.db')
    source_db.backup(target_db)
    source_db.close(); target_db.close()
    baseline = Path(os.environ.get('TEMP', r'C:\Users\Khanh\AppData\Local\Temp')) / 'inew-audit-20261207/workflow-qa'
    for name in ('.secret_key', '.install_id', 'license.json', 'license_state.json', 'flow_config.json', 'flow_accounts.json'):
        old = root / 'data' / name
        if old.is_file(): shutil.copy2(old, data / name)
    run = json.loads((baseline / 'run-result.json').read_text(encoding='utf-8'))
    run_id = run['id']
    destination = data / 'outputs/one_click' / run_id
    original_folder = baseline / 'data/outputs/one_click' / run_id
    shutil.copytree(original_folder, destination)
    def remap(value):
        if isinstance(value, str): return value.replace(str(baseline / 'data'), str(data))
        if isinstance(value, list): return [remap(item) for item in value]
        if isinstance(value, dict): return {key: remap(item) for key, item in value.items()}
        return value
    run = remap(run)
    (destination / 'manifest.json').write_text(json.dumps(run, ensure_ascii=False), encoding='utf-8')
    os.environ.update(DATA_ROOT_PATH=str(data), DATABASE_URL='sqlite:///' + (data / 'ak_news.db').as_posix(),
                      PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8')
    sys.path.insert(0, str(root))
    import httpx
    from app.database import SessionLocal
    from app.models import User
    from app.web.auth import create_session_token
    with SessionLocal() as db:
        user = db.query(User).filter_by(id=run['user_id']).one()
        token = create_session_token(user.id, password_hash=user.password_hash)
        other_editor = next((item for item in db.query(User).filter_by(is_active=True).all() if item.role_slug == 'editor'), None)
        editor_token = create_session_token(other_editor.id, password_hash=other_editor.password_hash) if other_editor else None
    log = open(out / 'http-server.log', 'w', encoding='utf-8')
    command = [sys.executable, '-c', "import uvicorn; uvicorn.run('app.main:app', host='127.0.0.1', port=" + str(args.port) + ", lifespan='off')"]
    process = subprocess.Popen(command, cwd=root, env=os.environ.copy(), stdout=log, stderr=subprocess.STDOUT,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    results = []
    def emit(name, passed, **details):
        row = {'check': name, 'passed': bool(passed), **details}; results.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
        (out / 'results.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
        assert passed, name
    def state(client):
        response = client.get('/api/posts/6874'); response.raise_for_status(); return response.json()['post']
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{args.port}', timeout=30, cookies={'inew_session': token}) as client:
            for _ in range(120):
                try:
                    response = client.get('/api/posts/6874')
                    if response.status_code == 200: break
                except httpx.ConnectError: pass
                time.sleep(.25)
            emit('snapshot_original_endpoint_auth', response.status_code == 200, status=response.status_code, snapshot=str(data))
            claim = client.post('/posts/6874/claim')
            emit('claim_real_existing_article', claim.status_code == 303)
            for target in ('reviewing', 'approved'):
                existing = state(client)
                response = client.post('/posts/6874/status', data={'status': target, 'expected_revision': existing['revision']})
                emit('initial_' + target, response.status_code == 303 and state(client)['workflow_status'] == target)
            before = state(client)
            emit('snapshot_approved_real_article', before['workflow_status'] == 'approved', text_sha256=hashlib.sha256((before['edited_text'] or '').encode()).hexdigest())
            if editor_token:
                with httpx.Client(base_url=f'http://127.0.0.1:{args.port}', timeout=30, cookies={'inew_session': editor_token}) as outsider:
                    forbidden_save = outsider.post('/api/posts/6874/save-editor', json={'edited_text': before['edited_text'] or '', 'expected_revision': before['revision']})
                    forbidden_draft = outsider.post('/api/posts/6874/editor-draft?tab=qa', json={'edited_text': before['edited_text'] or ''})
                    forbidden_run = outsider.post('/api/one-click/start', json={'post_id': 6874})
                    emit('assignment_rights_preserved', [forbidden_save.status_code, forbidden_draft.status_code, forbidden_run.status_code] == [403, 403, 403],
                         statuses=[forbidden_save.status_code, forbidden_draft.status_code, forbidden_run.status_code])
            page = client.get('/posts/6874')
            emit('article_page_with_revision_and_draft_review', page.status_code == 200 and 'editor-config' in page.text and 'editor-preview-narration' in page.text)
            feed = client.get('/feed?assignee=me&status=active&page=2')
            emit('filtered_feed_with_navigation_context', feed.status_code == 200 and 'feed-context-config' in feed.text)
            narration = (destination / '02-narration.txt').read_text(encoding='utf-8')
            response = client.post('/api/posts/6874/editor-draft?tab=qa-window-a', json={'edited_text': narration, 'editorial_notes': before['editorial_notes'] or '', 'expected_revision': before['revision']})
            after_draft = state(client)
            emit('autosave_preserves_editorial_and_approval', response.status_code == 200 and after_draft == before)
            loaded = client.get('/api/posts/6874/editor-draft?tab=qa-window-a').json()['draft']
            emit('server_draft_reload_recovery', loaded['edited_text'] == narration and loaded['expected_revision'] == before['revision'])
            other_tab = client.get('/api/posts/6874/editor-draft?tab=qa-window-b').json()['draft']
            emit('drafts_isolated_between_tabs', other_tab is None)
            preview = client.get(f'/api/one-click/{run_id}/narration-preview').json()
            emit('real_narration_diff_preview', preview['success'] and bool(preview['diff']) and preview['narration'] == narration)
            bad = client.post(f'/api/one-click/{run_id}/apply-narration', json={'expected_revision': preview['expected_revision'], 'narration_hash': '0' * 64})
            emit('changed_narration_rejected', bad.status_code == 409 and state(client) == before, status=bad.status_code)
            applied = client.post(f'/api/one-click/{run_id}/apply-narration', json={'expected_revision': preview['expected_revision'], 'narration_hash': preview['narration_hash']})
            after = state(client)
            emit('explicit_apply_invalidates_approval', applied.status_code == 200 and after['edited_text'] == narration and after['workflow_status'] == 'editing' and after['revision'] != before['revision'])
            stale = client.post('/api/posts/6874/save-editor', json={'edited_text': before['edited_text'] or '', 'editorial_notes': before['editorial_notes'] or '', 'expected_revision': before['revision']})
            emit('competing_stale_tab_rejected_without_overwrite', stale.status_code == 409 and state(client) == after and stale.json().get('conflict'), status=stale.status_code)
            draft_after_conflict = client.get('/api/posts/6874/editor-draft?tab=qa-window-a').json()['draft']
            emit('conflict_retains_recovery_draft', draft_after_conflict['edited_text'] == narration)
            malformed = client.post('/api/posts/6874/save-editor', json={'editorial_notes': 'not a text save'})
            emit('missing_text_does_not_erase_content', malformed.status_code == 422 and state(client) == after)
            legacy = client.post('/posts/6874/save', data={'edited_text': narration, 'editorial_notes': before['editorial_notes'] or ''})
            emit('legacy_html_save_still_redirects', legacy.status_code == 303, status=legacy.status_code)
            legacy_json = client.post('/api/posts/6874/save-editor', json={'edited_text': narration})
            emit('legacy_json_save_still_supported', legacy_json.status_code == 200 and legacy_json.json()['ok'])
            from concurrent.futures import ThreadPoolExecutor
            competing_base = state(client)
            payloads = [{'edited_text': value, 'expected_revision': competing_base['revision']}
                        for value in (before['edited_text'] or '', narration)]
            def competing_save(payload):
                with httpx.Client(base_url=f'http://127.0.0.1:{args.port}', timeout=30, cookies={'inew_session': token}) as contender:
                    return contender.post('/api/posts/6874/save-editor', json=payload)
            with ThreadPoolExecutor(max_workers=2) as pool:
                competing = list(pool.map(competing_save, payloads))
            emit('simultaneous_expected_revision_single_winner', sorted(r.status_code for r in competing) == [200, 409],
                 statuses=[r.status_code for r in competing])
            # Retain only existing real article/narration text throughout QA.
            current = state(client)
            restored = client.post('/api/posts/6874/save-editor', json={'edited_text': narration, 'expected_revision': current['revision']})
            emit('save_after_resolving_competing_revision', restored.status_code == 200)
            current = state(client)
            for target in ('reviewing', 'approved'):
                response = client.post('/posts/6874/status', data={'status': target, 'expected_revision': current['revision']})
                current = state(client)
                emit('revision_checked_' + target, response.status_code == 303 and current['workflow_status'] == target)
            edited = client.post('/api/posts/6874/save-editor', json={'edited_text': before['edited_text'] or '', 'editorial_notes': before['editorial_notes'] or '', 'expected_revision': current['revision']})
            changed = state(client)
            emit('manual_edit_invalidates_approval', edited.status_code == 200 and changed['workflow_status'] == 'editing')
            stale_approval = client.post('/posts/6874/status', data={'status': 'reviewing', 'expected_revision': current['revision']})
            emit('stale_workflow_transition_rejected', stale_approval.status_code == 409 and state(client) == changed)
            browser_env = {**os.environ, 'INEW_QA_URL': f'http://127.0.0.1:{args.port}', 'INEW_QA_OUT': str(out),
                           'INEW_QA_TOKEN': token, 'INEW_QA_NARRATION': str(destination / '02-narration.txt')}
            browser = subprocess.run(['node', str(root / 'tests/regression/editorial_browser_qa.cjs')], cwd=root,
                                     env=browser_env, capture_output=True, text=True, encoding='utf-8', timeout=120)
            (out / 'browser.log').write_text(browser.stdout + browser.stderr, encoding='utf-8')
            print(browser.stdout, end='', flush=True)
            if browser.returncode: print(browser.stderr, flush=True)
            emit('real_browser_editor_recovery_navigation', browser.returncode == 0, exit_code=browser.returncode)
            for target in ('reviewing', 'approved'):
                current = state(client)
                response = client.post('/posts/6874/status', data={'status': target, 'expected_revision': current['revision']})
                emit('prepare_approved_article_for_pipeline_' + target, response.status_code == 303)
            if args.retry_real_tts:
                original = state(client)
                response = client.post(f'/api/one-click/{run_id}/retry', json={})
                emit('retry_original_cached_script_saved_voice', response.status_code == 200, response=response.json())
                until = time.monotonic() + 240
                while time.monotonic() < until:
                    body = client.get(f'/api/one-click/{run_id}').json()['run']
                    if body['status'] in ('failed', 'prepared', 'done'): break
                    time.sleep(1)
                (out / 'actual-provider-run.json').write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding='utf-8')
                emit('actual_pipeline_preserves_approved_content', state(client) == original,
                     pipeline_status=body['status'], provider_error=body.get('error'),
                     script_reused=any(s['key'] == 'script' and s['status'] == 'done' for s in body['stages']))
                emit('actual_pipeline_reached_terminal_checkpoint', body['status'] in ('failed', 'prepared', 'done'))
            else:
                print(json.dumps({'check': 'real_provider_retry', 'status': 'not-run', 'reason': 'Enable --retry-real-tts to call the saved voice service.'}), flush=True)
            con = sqlite3.connect(data / 'ak_news.db')
            count = con.execute("select count(*) from workflow_audit_logs where raw_post_id=6874 and action='approval_invalidated'").fetchone()[0]
            integrity = con.execute('pragma integrity_check').fetchone()[0]; con.close()
            emit('snapshot_integrity_and_invalidation_audit', integrity == 'ok' and count >= 2, integrity=integrity, audit_count=count)
    finally:
        process.terminate()
        try: process.wait(timeout=20)
        except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=10)
        log.close()
    print(json.dumps({'passed': len(results), 'failed': 0, 'scope': 'Real original HTTP routes and SQLite snapshot; no external publication'}), flush=True)


if __name__ == '__main__':
    main()
