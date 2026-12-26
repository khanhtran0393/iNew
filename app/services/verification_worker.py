"""Original HTTP routes and real database/media only, without startup workers."""
import argparse
import json
import os
import sqlite3
import time
from pathlib import Path


def _collect_real_media_assets(db, resolve_media_path):
    """Return readable local media outputs recorded by completed app jobs."""
    from app.models import GeneratedVideo, LipsyncJob, RawPostMedia, VoiceJob

    media = [resolve_media_path(item.local_path, media_only=True)
             for item in db.query(RawPostMedia).all() if item.local_path]
    voices = [resolve_media_path(job.output_path or "", media_only=True)
              for job in db.query(VoiceJob).filter_by(status="done").all()]
    videos = [resolve_media_path(video.file_path or "", media_only=True)
              for video in db.query(GeneratedVideo).all()]
    lipsync = [resolve_media_path(job.output_path or "", media_only=True)
               for job in db.query(LipsyncJob).filter_by(status="completed").all()]
    supported = {".mp4", ".mp3", ".wav", ".m4a"}
    return [path for path in media + voices + videos + lipsync
            if path and path.suffix.lower() in supported]


def main(argv=None):
    parser=argparse.ArgumentParser()
    parser.add_argument('root',type=Path); parser.add_argument('--user-id',type=int)
    args=parser.parse_args(argv); root=args.root.resolve()
    if (Path(os.environ.get('INEW_VERIFICATION_ROOT','')).resolve()!=root or not(root/'verification.json').is_file()
            or Path(os.environ.get('DATA_ROOT_PATH','')).resolve()!=root/'snapshot'):
        raise RuntimeError('Worker requires an explicitly created isolated snapshot.')
    from app.config import settings,resolve_media_path
    if Path(settings.DATABASE_URL.removeprefix('sqlite:///')).resolve()!=root/'snapshot/ak_news.db':
        raise RuntimeError('Refusing to test outside the snapshot.')
    from app.init_db import init_db
    init_db()
    from app.services.runtime_config import apply_saved_config
    apply_saved_config()
    from app.database import SessionLocal
    from app.models import User,RawPost
    from app.web.auth import create_session_token
    from app.main import app
    from fastapi.testclient import TestClient
    from app.services.proc import probe_media
    from app.services.readiness import build_readiness
    report={'schema':'inew-real-verification/v1','started_at':time.time(),'isolated':True,'publication_attempted':False,'checks':[]}
    def record(name,status,detail=None):
        item=dict(name=name,status=status,detail=detail);report['checks'].append(item)
        print(json.dumps(item,ensure_ascii=False),flush=True)
    client=TestClient(app,follow_redirects=False,raise_server_exceptions=False)
    with SessionLocal() as db:
        user=db.get(User,args.user_id) if args.user_id else next((u for u in db.query(User).filter_by(is_active=True).all() if u.role_slug=='admin'),None)
        if not user or not user.is_active or user.role_slug!='admin': raise RuntimeError('An active snapshot administrator is required.')
        client.cookies.set('inew_session',create_session_token(user.id,password_hash=user.password_hash))
        post=db.query(RawPost).filter(RawPost.deleted_at.is_(None)).order_by(RawPost.id.desc()).first()
        post_id=post.id if post else None
        before=(post.edited_text,post.workflow_status) if post else None
    record('authentication','passed','Cơ chế phiên thật xác thực tài khoản quản trị hiện tại trong bản sao; chưa kiểm mật khẩu đăng nhập.')
    for page in ['/dashboard','/posts','/videos','/voice','/editor/video','/settings/system','/settings/ai','/sources','/users','/topics','/jobs']:
        started=time.perf_counter();response=client.get(page)
        record('page '+page,'passed' if response.status_code==200 else 'failed',{'http':response.status_code,'ms':round((time.perf_counter()-started)*1000,2)})
    if post_id:
        response=client.get(f'/posts/{post_id}');record('article_detail','passed' if response.status_code==200 else 'failed',{'http':response.status_code})
    else: record('article_detail','blocked','Chưa có bài nguồn.')
    ready=build_readiness('one_click');record('prerequisites','passed' if ready['ok'] else 'blocked',ready)
    samples=[]
    for _ in range(5):
        started=time.perf_counter();response=client.get('/videos?tab=source&state=downloaded')
        if response.status_code!=200:break
        samples.append(round((time.perf_counter()-started)*1000,2))
    record('downloaded_media_filter','passed' if len(samples)==5 and sorted(samples)[2]<1000 else 'failed',{'samples_ms':samples})
    with sqlite3.connect(root/'snapshot/ak_news.db') as conn:
        issues=conn.execute('PRAGMA foreign_key_check').fetchall();ok=conn.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
    record('database_integrity','passed' if ok and not issues else 'failed',{'sqlite_ok':ok,'foreign_key_violations':len(issues)})
    with SessionLocal() as db:
        assets = _collect_real_media_assets(db, resolve_media_path)
    if assets:
        try:
            info=probe_media(assets[0]);record('real_media_probe','passed' if info.get('streams') else 'failed',{'file':assets[0].name,'probe':info})
        except Exception as exc:record('real_media_probe','failed',str(exc)[:300])
    else:record('real_media_probe','blocked','Chưa có tệp âm thanh/video thật.')
    with SessionLocal() as db:
        after=db.get(RawPost,post_id) if post_id else None
        unchanged=(after.edited_text,after.workflow_status)==before if after else before is None
    record('editorial_content_preserved','passed' if unchanged else 'failed')
    for name,reason in [('collection','Không tự thu thập trong lượt kiểm đọc.'),('script_generation','Không tự gọi AI có thể tốn hạn mức.'),('scene_generation','Kiểm trong tác vụ phân cảnh với kịch bản thật.'),('saved_voice_tts','Kiểm trong Voice Studio với giọng đã lưu.'),('image_generation','Không tự gửi prompt ảnh.'),('render_video','Dùng Studio xuất thử và kiểm tệp kết quả.'),('backup_restore','Dùng phần Sao lưu để kiểm khôi phục gói đầy đủ.'),('publication','Kiểm thử an toàn không gửi bài hoặc tin nhắn ra ngoài.')]:
        record(name,'not_run',reason)
    report['finished_at']=time.time()
    report['summary']={s:sum(c['status']==s for c in report['checks']) for s in ('passed','failed','blocked','not_run')}
    report['status']='failed' if report['summary']['failed'] else ('blocked' if report['summary']['blocked'] else 'passed_selected_checks')
    (root/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8');client.close()
    from app.services.verification_report import report_exit_code
    return report_exit_code(report)

if __name__=='__main__': raise SystemExit(main())
