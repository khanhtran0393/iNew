"""Verify actual 1.0.6/current database upgrades only on SQLite backup clones.
No seeding, secret migration, provider calls, production writes, or credential output.
"""
from pathlib import Path
import argparse,datetime,hashlib,json,os,secrets,shutil,sqlite3,subprocess,sys,uuid
ROOT=Path(__file__).resolve().parents[1]
EVIDENCE=ROOT/'output/integration-1.0.6/baseline/upgrade106'

def digest_rows(rows):
 h=hashlib.sha256()
 for row in rows:h.update(json.dumps(list(row),ensure_ascii=False,default=str,separators=(',',':')).encode());h.update(b'\n')
 return h.hexdigest()

def snapshot(path, reference=None):
 c=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True);out={}
 for (name,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall():
  q='"'+name.replace('"','""')+'"';cols=[x[1] for x in c.execute('PRAGMA table_info('+q+')')];item={'rows':c.execute('SELECT COUNT(*) FROM '+q).fetchone()[0]}
  if 'id' in cols:item['ids_sha256']=digest_rows(c.execute('SELECT id FROM '+q+' ORDER BY id'))
  safe=[x for x in ['id','raw_post_id','original_text','edited_text','article_text','editorial_notes','previous_text','old_text','new_text','message_payload_json'] if x in cols] if name in ['raw_posts','raw_post_edit_history','raw_post_edit_histories','outbox_notifications'] else []
  if reference is not None:safe=reference.get(name,{}).get('selected_columns',[])
  if safe:item['selected_content_sha256']=digest_rows(c.execute('SELECT '+','.join('"'+x+'"' for x in safe)+' FROM '+q+' ORDER BY '+('id' if 'id' in cols else 'rowid')));item['selected_columns']=safe
  out[name]=item
 c.close();return out

def worker(args):
 sys.path.insert(0,str(args.stage));os.chdir(args.stage)
 from sqlalchemy import select, event
 from sqlalchemy.orm.attributes import flag_modified
 from sqlalchemy.orm import Session
 from app.database import Base,engine
 import app.models as m
 from app.init_db import ensure_schema_columns, init_db, hash_password
 before=snapshot(args.db);result={'phase':args.phase,'database':str(args.db),'migration_error':None,'query_gates':[],'write_gates':[],'before':before}
 try:
  if args.phase=='before':Base.metadata.create_all(bind=engine)
  result['upgrade_report']=ensure_schema_columns(engine)
  state_before_repeat=snapshot(args.db)
  result['repeat_upgrade_report']=ensure_schema_columns(engine)
  init_db()
  result['idempotent_and_full_init_preserved_rows']=state_before_repeat==snapshot(args.db,state_before_repeat)
 except Exception as exc:result['migration_error']={'type':type(exc).__name__,'message':str(getattr(exc,'orig',exc))[:500]}
 for mapper in sorted(Base.registry.mappers,key=lambda x:x.local_table.name):
  try:
   with Session(engine) as s:s.query(mapper.class_).limit(0).all()
   result['query_gates'].append({'table':mapper.local_table.name,'passed':True})
  except Exception as exc:result['query_gates'].append({'table':mapper.local_table.name,'passed':False,'error_type':type(exc).__name__,'error':str(getattr(exc,'orig',exc))[:350]})
 # These records are explicit, rolled-back QA transactions on real database clones.
 # No external API is invoked and no working AI/credential claim is made.
 if args.phase!='before':
  sql_writes={};created_objects=[]
  import re
  def count_write(conn,cursor,statement,parameters,context,executemany):
   match=re.match(r'\s*(INSERT INTO|UPDATE|DELETE FROM)\s+["`]?([A-Za-z_][A-Za-z0-9_]*)',statement,re.I)
   if match:
    key=match.group(2)+':'+match.group(1).upper();sql_writes[key]=sql_writes.get(key,0)+1
  event.listen(engine,'before_cursor_execute',count_write)
  with engine.connect() as foreign_key_conn:foreign_key_conn.exec_driver_sql('PRAGMA foreign_keys=ON')
  session=Session(engine);session.begin();tag=uuid.uuid4().hex[:12]
  def add(obj):
   session.add(obj);session.flush();table=obj.__table__.name;pk=tuple(getattr(obj,x.key) for x in obj.__mapper__.primary_key);session.expire(obj);session.refresh(obj)
   attr=next((a for a in ['description','editorial_notes','note','error_message','last_error','details','value','text','new_text','label','title','voice_label','custom_system_instruction','metric_value','priority','is_active'] if hasattr(type(obj),a)),None)
   if attr:
    val=getattr(obj,attr)
    if isinstance(val,bool):setattr(obj,attr,not val)
    elif isinstance(val,(int,float)):setattr(obj,attr,val+1)
    else:setattr(obj,attr,(val or '')+' verification-update')
    session.flush();session.expire(obj);session.refresh(obj)
   if not attr:
    prop=next(prop for prop in obj.__mapper__.column_attrs if not prop.columns[0].primary_key)
    flag_modified(obj,prop.key);session.flush();session.expire(obj);session.refresh(obj);attr=prop.key
   result['write_gates'].append({'table':table,'inserted':True,'updated':True,'round_trip':True});created_objects.append(obj)
   return obj
  try:
   role=add(m.Role(name='Upgrade verification '+tag,slug='upgrade-'+tag,permissions_json='[]'))
   user=add(m.User(username='upgrade-'+tag,password_hash=hash_password(secrets.token_urlsafe(24)),full_name='Upgrade verification',role_id=role.id))
   topic=add(m.Topic(name='Upgrade '+tag,slug='upgrade-'+tag))
   source=add(m.SourceChannel(title='Upgrade verification',source_type='web',quota_mb=1024,url='http://127.0.0.1/upgrade-verification/'+tag))
   add(m.TopicSource(topic_id=topic.id,source_channel_id=source.id))
   group=add(m.EditorialGroup(title='Upgrade verification',topic_id=topic.id,telegram_chat_id=-int('9'+str(int(tag[:7],16)))))
   post=add(m.RawPost(source_channel_id=source.id,channel_message_id=int(tag[:7],16),original_text='Upgrade transaction verification',normalized_text='upgrade transaction verification',text_hash=hashlib.sha256(tag.encode()).hexdigest(),assigned_to=user.id))
   add(m.MediaItem(raw_post_id=post.id,telegram_message_id=post.channel_message_id,media_type='photo',file_path='upgrade-verification.png',file_size_bytes=0))
   add(m.RawPostEditHistory(raw_post_id=post.id,user_id=user.id,old_text='Upgrade transaction verification',new_text='Upgrade transaction verification edited'))
   add(m.WorkflowAuditLog(raw_post_id=post.id,user_id=user.id,action='verification',to_status='editing',note='Upgrade verification'))
   add(m.OutboxNotification(raw_post_id=post.id,editorial_group_id=group.id,target_chat_id=int(group.telegram_chat_id),text='Upgrade verification'))
   add(m.AppSetting(key='upgrade-verification:'+tag,value='verification'))
   key=add(m.AiApiKey(provider='verification',label='Upgrade verification',api_key_encrypted='',model='verification-only',purpose='general'))
   add(m.AiTaskRoute(task_code='upgrade-'+tag,ai_key_id=key.id,provider='verification',model='verification-only',priority=1))
   session.add(m.AiTaskRoute(task_code='upgrade-'+tag,ai_key_id=key.id,provider='verification',model='verification-only',priority=2));session.flush()
   result['multi_priority_route_gate']=session.query(m.AiTaskRoute).filter_by(task_code='upgrade-'+tag).count()==2
   add(m.AiUsageLog(user_id=user.id,provider='verification',model='verification-only',task='verification',raw_post_id=post.id,ai_key_id=key.id))
   target=add(m.PublishTarget(platform='verification',name='Upgrade verification',target_id=tag,access_token_encrypted=None))
   add(m.PublishLog(publish_target_id=target.id,raw_post_id=post.id,status='verification'))
   add(m.SystemMetric(metric_name='cpu_percent',metric_value=0))
   add(m.ActionLog(user_id=user.id,action='verification',entity_type='verification',entity_id=post.id,message='Upgrade verification'))
   add(m.GeneratedVideo(raw_post_id=post.id,title='Upgrade verification',output_path='upgrade-verification.mp4'))
   add(m.VoiceProfile(name='Upgrade verification',reference_path='upgrade-verification.wav',consent_note='Local rollback verification',created_by_id=user.id))
   add(m.VoiceJob(voice_key='verification',voice_label='Verification',text='Upgrade verification',user_id=user.id,raw_post_id=post.id))
   add(m.LipsyncJob(source_media_path='upgrade-verification.png',audio_path='upgrade-verification.wav'))
   result['delete_gates']=[]
   for obj in reversed(created_objects):
    table=obj.__table__.name;session.delete(obj);session.flush();result['delete_gates'].append({'table':table,'deleted':True})
  except Exception as exc:result['write_failure']={'type':type(exc).__name__,'message':str(getattr(exc,'orig',exc))[:500],'completed_tables':len(result['write_gates'])}
  finally:session.rollback();session.close();event.remove(engine,'before_cursor_execute',count_write)
  result['write_sql_evidence']=sql_writes
  result['actual_insert_update_all_models']=all(sql_writes.get(x['table']+':INSERT INTO',0)>0 and sql_writes.get(x['table']+':UPDATE',0)>0 and sql_writes.get(x['table']+':DELETE FROM',0)>0 for x in result['write_gates'])
 result['after']=snapshot(args.db,before)
 # Compare original non-null cell values inside SQLite; no data values are returned.
 baseline=Path(str(args.db).split('-'+args.phase+'-test-')[0]+'-before.sqlite3')
 conn=sqlite3.connect(args.db,uri=True);conn.execute('ATTACH DATABASE ? AS origin',(baseline.as_uri()+'?mode=ro',));cell_checks={}
 for (table,) in conn.execute("SELECT name FROM origin.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
  qt='"'+table.replace('"','""')+'"';columns=conn.execute('PRAGMA origin.table_info('+qt+')').fetchall();names=[x[1] for x in columns];keys=[x[1] for x in columns if x[5]] or (['id'] if 'id' in names else [])
  if not keys:continue
  join=' AND '.join('a."'+x+'" IS b."'+x+'"' for x in keys);predicate=' OR '.join('(b."'+x+'" IS NOT NULL AND a."'+x+'" IS NOT b."'+x+'")' for x in names)
  changed=conn.execute('SELECT COUNT(*) FROM origin.'+qt+' b JOIN main.'+qt+' a ON '+join+' WHERE '+predicate).fetchone()[0];cell_checks[table]=changed
 result['original_nonnull_cells_changed_counts']=cell_checks
 if args.phase!='before':
  cols={x[1] for x in conn.execute('PRAGMA table_info(raw_post_edit_histories)')}
  if cols:
   result['history_copy_accounting']={'legacy_rows':conn.execute('SELECT COUNT(*) FROM raw_post_edit_histories').fetchone()[0],'copied_exact_rows':conn.execute("SELECT COUNT(*) FROM raw_post_edit_histories l JOIN raw_post_edit_history c ON c.id=l.id WHERE c.raw_post_id IS l.raw_post_id AND c.previous_text IS COALESCE(l.old_text,'') AND c.edited_at IS l.created_at AND c.new_text IS l.new_text").fetchone()[0]}
 conn.close()
 result['preservation']={name:all(result['after'].get(name,{}).get(k)==v for k,v in row.items()) for name,row in before.items()}
 result['passed']=not result['migration_error'] and all(x['passed'] for x in result['query_gates']) and all(result['preservation'].values()) and not any(result['original_nonnull_cells_changed_counts'].values()) and result.get('idempotent_and_full_init_preserved_rows',False) and (args.phase=='before' or len(result['write_gates'])==23 and result.get('actual_insert_update_all_models',False) and result.get('multi_priority_route_gate',False) and len(result.get('delete_gates',[]))==23 and not result.get('write_failure'))
 args.report.write_text(json.dumps(result,indent=2),encoding='utf8');engine.dispose();print(json.dumps({'phase':args.phase,'database':args.db.name,'query_passed':sum(x['passed'] for x in result['query_gates']),'query_total':len(result['query_gates']),'write_passed':len(result['write_gates']),'migration_error':result['migration_error'],'write_failure':result.get('write_failure'),'original_table_preservation':all(result['preservation'].values()),'passed':result['passed']},indent=2));return 0 if result['passed'] else 1

def routing_worker(args):
 sys.path.insert(0,str(args.stage));os.chdir(args.stage)
 from sqlalchemy import text
 from sqlalchemy.orm import Session
 from app.database import engine
 from app.models import AiApiKey,AiTaskRoute,Topic
 from app.services.ai_key_router import resolve_candidates
 from app.services.llm_providers import merge_system_instruction
 tag=uuid.uuid4().hex[:12]
 with engine.begin() as conn:conn.execute(text('UPDATE ai_api_keys SET is_active=0'))
 with Session(engine) as session:
  topic=Topic(name='Routing verification '+tag,slug='routing-'+tag);other=Topic(name='Other routing '+tag,slug='other-routing-'+tag);session.add_all([topic,other]);session.flush()
  control=json.dumps({'primary_key_id':999999,'fallback_key_ids':[999998]})
  specs=[('first',5,topic.id,'rewrite',control),('second',1,topic.id,'rewrite','Saved editorial guidance'),('wrong-topic',0,other.id,'rewrite',None),('wrong-purpose',0,topic.id,'translate',None),('general',9,None,'general',None)]
  keys={}
  for label,priority,tid,purpose,instruction in specs:
   key=AiApiKey(provider='openai',label=label+' '+tag,api_key_encrypted='',model='verification-only',purpose=purpose,topic_id=tid,priority=priority,custom_system_instruction=instruction);session.add(key);session.flush();keys[label]=key.id
  session.add(AiTaskRoute(task_code='rewrite',ai_key_id=keys['first'],provider='openai',model='first-route-model',priority=2))
  session.add(AiTaskRoute(task_code='rewrite',ai_key_id=keys['second'],provider='openai',model='second-route-model',priority=1,custom_system_instruction=json.dumps({'primary_key_id':keys['wrong-purpose'],'system_instruction':'Saved route guidance'})))
  session.commit();topic_id=topic.id
 candidates=resolve_candidates(task='rewrite',topic_id=topic_id);ids=[item['id'] for item in candidates if item.get('id')];first=next(item for item in candidates if item.get('id')==keys['second']);second=next(item for item in candidates if item.get('id')==keys['first']);base='Caller editorial system guidance';merged=merge_system_instruction(base,first.get('custom_system_instruction'))
 checks={'native_priority_and_FK_first':ids[:2]==[keys['second'],keys['first']],'other_topic_excluded':keys['wrong-topic'] not in ids,'other_purpose_excluded':keys['wrong-purpose'] not in ids,'generic_fallback_retained':keys['general'] in ids,'canonical_model_used':first.get('model')=='second-route-model','saved_key_instruction_forwarded':first.get('custom_system_instruction')=='Saved editorial guidance\n\nSaved route guidance','routing_JSON_kept_opaque':second.get('custom_system_instruction') is None and merge_system_instruction(base,control)==base,'caller_editorial_system_preserved':merged==base+'\n\nSaved editorial guidance\n\nSaved route guidance'}
 result={'checks':checks,'passed':all(checks.values()),'candidate_count':len(candidates),'provider_requests':0,'database_clone':str(args.db),'limits':'Real ORM/configuration resolution and prompt merge only; no provider endpoint, generated content or credential validity was tested. Existing fixture-copy keys were disabled in this disposable routing clone before resolution; no stored credential was read.'};args.report.write_text(json.dumps(result,indent=2),encoding='utf8');engine.dispose();print(json.dumps(result,indent=2));return 0 if result['passed'] else 1

def main():
 ap=argparse.ArgumentParser();ap.add_argument('--phase',choices=['before','after'],default='after');ap.add_argument('--worker',action='store_true');ap.add_argument('--routing-worker',action='store_true');ap.add_argument('--db',type=Path);ap.add_argument('--stage',type=Path);ap.add_argument('--report',type=Path);ap.add_argument('--executable',type=Path);args=ap.parse_args()
 if args.routing_worker:return routing_worker(args)
 if args.worker:return worker(args)
 run=Path(json.loads((EVIDENCE/'active-verification-run.json').read_text())['run']);stage=run/('stage-'+args.phase);pkg=stage/'app';pkg.mkdir(parents=True,exist_ok=True);(pkg/'services').mkdir(exist_ok=True)
 for rel in ['__init__.py','config.py','database.py','models.py','init_db.py','version.py','runtime_paths.py']:
  src=ROOT/'app'/rel
  if args.phase=='before' and rel in ['models.py','init_db.py']:src=run/'source-before/app'/rel
  if src.is_file():shutil.copy2(src,pkg/rel)
 for rel in ['__init__.py','schema_upgrade_106.py','ai_key_router.py','security_crypto.py','llm_providers.py']:

  src=ROOT/'app/services'/rel
  if src.is_file():shutil.copy2(src,pkg/'services'/rel)
 outcomes=[]
 for kind in ['native','current']:
  source=run/(kind+'-before.sqlite3');clone=run/(kind+'-'+args.phase+'-test-'+uuid.uuid4().hex[:8]+'.sqlite3');s=sqlite3.connect(source.as_uri()+'?mode=ro',uri=True);d=sqlite3.connect(clone);s.backup(d);d.close();s.close();data=stage/(kind+'-data');data.mkdir(exist_ok=True)
  env={k:v for k,v in os.environ.items() if k.upper() in ['SYSTEMROOT','WINDIR','COMSPEC','PATH','PATHEXT','TEMP','TMP']};env.update(DATABASE_URL='sqlite:///'+clone.as_posix(),DATA_ROOT_PATH=data.as_posix(),SECRET_KEY=secrets.token_urlsafe(48),PYTHONDONTWRITEBYTECODE='1',AI_ENABLED='false',SEED_DEMO_DATA='false',TELEGRAM_API_ID='0',TELEGRAM_API_HASH='',TELEGRAM_BOT_TOKEN='')
  (stage/'.env').write_text('DATABASE_URL='+env['DATABASE_URL']+'\nDATA_ROOT_PATH='+env['DATA_ROOT_PATH']+'\nSECRET_KEY='+env['SECRET_KEY']+'\n',encoding='utf8')
  if args.executable is not None:
   executable=args.executable.resolve()
   if not executable.is_file():raise SystemExit('Frozen executable not found.')
   compiled=subprocess.run([str(executable),'--upgrade-database','--data-root',str(data),'--database-url',env['DATABASE_URL']],cwd=str(stage),env=env,text=True,capture_output=True,encoding='utf8',errors='replace',timeout=120)
   (run/(kind+'-compiled-upgrade-stdout.log')).write_text(compiled.stdout,encoding='utf8');(run/(kind+'-compiled-upgrade-stderr.log')).write_text(compiled.stderr,encoding='utf8');(run/(kind+'-compiled-upgrade.json')).write_text(json.dumps({'exit_code':compiled.returncode,'executable':str(executable),'executable_sha256':hashlib.sha256(executable.read_bytes()).hexdigest(),'database_clone':str(clone)},indent=2),encoding='utf8')
   if compiled.returncode!=0:print('Compiled migration failed for',kind,'exit',compiled.returncode);outcomes.append({'database':kind,'phase':args.phase,'exit_code':compiled.returncode});continue
  report=run/(kind+'-'+args.phase+'-report.json');cmd=[str(ROOT/'.venv/Scripts/python.exe'),'-I','-B',str(Path(__file__).resolve()),'--worker','--phase',args.phase,'--db',str(clone),'--stage',str(stage),'--report',str(report)];res=subprocess.run(cmd,cwd=str(stage),env=env,text=True,capture_output=True,encoding='utf8',errors='replace');(run/(kind+'-'+args.phase+'-stdout.log')).write_text(res.stdout,encoding='utf8');(run/(kind+'-'+args.phase+'-stderr.log')).write_text(res.stderr,encoding='utf8');print(res.stdout)
  if res.stderr:print('Worker stderr recorded:',kind,args.phase,'bytes',len(res.stderr.encode()))
  if res.returncode==0 and args.phase=='after':
   routing_db=run/(kind+'-routing-'+uuid.uuid4().hex[:8]+'.sqlite3');source_conn=sqlite3.connect(clone.as_uri()+'?mode=ro',uri=True);dest_conn=sqlite3.connect(routing_db);source_conn.backup(dest_conn);dest_conn.close();source_conn.close();routing_env=dict(env);routing_env['DATABASE_URL']='sqlite:///'+routing_db.as_posix();routing_report=run/(kind+'-routing-report.json');routing_cmd=[str(ROOT/'.venv/Scripts/python.exe'),'-I','-B',str(Path(__file__).resolve()),'--routing-worker','--phase','after','--db',str(routing_db),'--stage',str(stage),'--report',str(routing_report)];routing=subprocess.run(routing_cmd,cwd=str(stage),env=routing_env,text=True,capture_output=True,encoding='utf8',errors='replace');(run/(kind+'-routing-stdout.log')).write_text(routing.stdout,encoding='utf8');(run/(kind+'-routing-stderr.log')).write_text(routing.stderr,encoding='utf8');print(routing.stdout)
   if routing.stderr:print('Routing worker stderr recorded:',kind,'bytes',len(routing.stderr.encode()))
   if routing.returncode!=0:res.returncode=routing.returncode
  outcomes.append({'database':kind,'phase':args.phase,'exit_code':res.returncode,'report':str(report)})
 (run/(args.phase+'-summary.json')).write_text(json.dumps(outcomes,indent=2),encoding='utf8');return 0 if all(x['exit_code']==0 for x in outcomes) else 1
if __name__=='__main__':raise SystemExit(main())
