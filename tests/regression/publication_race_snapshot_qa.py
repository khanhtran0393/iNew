"""Interleave original channel updates with real publication routes on real data.

SQLAlchemy events only schedule the competing request; no application result,
provider response, database row or media file is mocked.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time


def main():
    root=Path(__file__).resolve().parents[2]
    out=root/'output/productivity-repair/publication-race-fix'
    out.mkdir(parents=True,exist_ok=True)
    data=out/('snapshot-'+time.strftime('%Y%m%d-%H%M%S'))
    data.mkdir()
    original=Path(os.environ['TEMP'])/'inew-audit-20261207/workflow-qa/data'
    with sqlite3.connect((original/'ak_news.db').as_uri()+'?mode=ro',uri=True) as src:
        with sqlite3.connect(data/'ak_news.db') as dst:src.backup(dst)
    with sqlite3.connect(data/'ak_news.db') as conn:
        conn.row_factory=sqlite3.Row
        video=dict(conn.execute("SELECT * FROM generated_videos WHERE status='ready' ORDER BY id DESC LIMIT 1").fetchone())
        targets=[dict(row) for row in conn.execute('SELECT * FROM publish_targets WHERE is_active=1 ORDER BY id LIMIT 2')]
        actual=Path(video['file_path']); copied=data/'outputs'/actual.name;copied.parent.mkdir();shutil.copy2(actual,copied)
        conn.execute('UPDATE generated_videos SET file_path=? WHERE id=?',(str(copied),video['id']))
    shutil.copy2(root/'data/.secret_key',data/'.secret_key')
    os.environ.update(DATA_ROOT_PATH=str(data),DATABASE_URL='sqlite:///'+(data/'ak_news.db').as_posix(),
                      LICENSE_ENFORCE='false',PYTHONDONTWRITEBYTECODE='1')
    sys.path.insert(0,str(root))
    from fastapi.testclient import TestClient
    from sqlalchemy import event
    from app.main import app
    from app.database import SessionLocal,engine
    from app.models import User,RawPost,PublishTarget,GeneratedVideo
    from app.web.auth import create_session_token
    from app.services.publication_review import (build_review,freeze_dispatch_intent,validate_dispatch_intent,require_review)
    from app.services.multi_platform_publisher import dispatch_video_to_targets
    from app.web.routes.api_routes import PublishVideoRequest,_publication_selection
    with SessionLocal() as db:
        user=next(u for u in db.query(User).filter_by(is_active=True).all() if u.role_slug=='admin')
        token=create_session_token(user.id,password_hash=user.password_hash)
    clients=[TestClient(app,base_url='http://testserver',follow_redirects=False) for _ in range(2)]
    for client in clients:client.cookies.set('inew_session',token)
    client,writer=clients
    results=[]
    def emit(name,passed,**detail):
        row={'check':name,'passed':bool(passed),**detail};results.append(row)
        print(json.dumps(row,ensure_ascii=False),flush=True)
        (out/'results.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
        assert passed,name
    def update(target,name):
        response=writer.post(f"/settings/publish-targets/{target['id']}/update",headers={'Origin':'http://testserver'},
                             data={'name':name,'platform':target['platform'],'target_id':target['target_id'] or '', 'publish_mode':'manual'})
        assert response.status_code==303 and 'publish_error' not in response.headers.get('location',''),response.text
    for target in targets:update(target,target['name'])
    post=client.get(f"/api/posts/{video['raw_post_id']}").json()['post']
    payload={'post_id':post['id'],'video_id':video['id'],'target_ids':[targets[0]['id']],'editorial_revision':post['revision']}
    def counts():
        with sqlite3.connect(data/'ak_news.db') as conn:
            return (conn.execute('SELECT COUNT(*) FROM publish_logs').fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM app_settings WHERE key LIKE 'publish_upload_lock:%'").fetchone()[0])
    baseline=counts()
    review=client.post('/api/publish-video/preflight',json=payload).json()
    emit('actual_existing_video_hash',review['review']['video']['sha256']==hashlib.sha256(copied.read_bytes()).hexdigest())
    # The competing original settings endpoint runs immediately after the
    # publication SELECT executes, while its old result cursor still exists.
    gate={'armed':True,'updates':0}
    def race(conn,cursor,statement,parameters,context,executemany):
        if gate['armed'] and 'FROM publish_targets' in statement and 'publish_targets.id IN (' in statement:
            gate['armed']=False
            update(targets[0],targets[0]['name']+' — kiểm tra đồng thời')
            gate['updates']+=1
    event.listen(engine,'after_cursor_execute',race)
    try:
        response=client.post('/api/publish-video',json={**payload,'review_token':review['review_token']},headers={'Origin':'http://testserver'})
    finally:event.remove(engine,'after_cursor_execute',race)
    body=response.json();result=(body.get('results') or [{}])[0]
    emit('original_endpoint_concurrent_channel_update_blocked',gate['updates']==1 and response.status_code==200
         and result.get('review_changed') is True and result.get('status')=='failed',http=response.status_code,result=result)
    emit('blocked_review_makes_no_log_or_lock',counts()==baseline,before=baseline,after=counts())
    # Capture an actual confirmed immutable contract, then change the same real
    # target using its original settings endpoint before dispatch consumes it.
    def contract(ids):
        req=PublishVideoRequest(**{**payload,'target_ids':ids})
        with SessionLocal() as db:
            owner=db.get(User,user.id)
            p,v,path,selected=_publication_selection(req,owner,db)
            view,fp=build_review(db,req,owner,p,v,path,selected)
            return freeze_dispatch_intent(req,owner,p,v,path,selected,view),path
    intent,path=contract([targets[0]['id']])
    detached_post,detached_target,_,_=validate_dispatch_intent(intent,post['id'],targets[0]['id'],path)
    original_name=detached_target.name
    update(targets[0],targets[0]['name']+' — cập nhật mới')
    emit('validated_send_snapshot_does_not_reload_later_config',detached_target.name==original_name
         and detached_post.id==post['id'])
    results_after=asyncio.run(dispatch_video_to_targets(post['id'],[targets[0]['id']],video_path=path,reviewed_intent=intent))
    emit('fresh_validation_rejects_contract_after_target_change',results_after[0].get('review_changed') is True, result=results_after[0])
    emit('contract_rejection_keeps_log_and_lock_counts',counts()==baseline)
    # A validated send itself uses original manual handling, and a concurrent
    # update after its commit must be caught separately for the next target.
    intent,path=contract([target['id'] for target in targets])
    gate={'armed':True,'updates':0}
    def next_target(session):
        if gate['armed']:
            # Only the real manual publication log commit schedules this update.
            with sqlite3.connect(data/'ak_news.db') as conn:
                changed=conn.execute('SELECT COUNT(*) FROM publish_logs').fetchone()[0]>baseline[0]
            if changed:
                gate['armed']=False
                update(targets[1],targets[1]['name']+' — đổi giữa hai kênh')
                gate['updates']+=1
    from sqlalchemy.orm import Session
    event.listen(Session,'after_commit',next_target)
    try:
        sequential=asyncio.run(dispatch_video_to_targets(post['id'],[target['id'] for target in targets],video_path=path,reviewed_intent=intent))
    finally:event.remove(Session,'after_commit',next_target)
    emit('each_target_revalidated_after_previous_manual_result',gate['updates']==1 and sequential[0]['status']=='manual_ready'
         and sequential[1].get('review_changed') is True,results=sequential)
    emit('only_actual_manual_handling_recorded_no_external_send',counts()==(baseline[0]+1,baseline[1]),after=counts())
    # A fresh real route submission still handles the exact reviewed video.
    latest=client.post('/api/publish-video/preflight',json=payload)
    response=client.post('/api/publish-video',json={**payload,'review_token':latest.json()['review_token']},headers={'Origin':'http://testserver'})
    body=response.json()
    emit('unchanged_original_endpoint_manual_submission_remains_valid',response.status_code==200
         and body['results'][0]['status']=='manual_ready' and body['confirmed_count']==0 and body['published'] is False)
    for c in clients:c.close()
    print(json.dumps({'passed':len(results),'failed':0,'external_publication':False,'primary_modified':False,'snapshot':str(data)}),flush=True)

if __name__=='__main__':main()
