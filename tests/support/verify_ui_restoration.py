import os, tempfile, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent.parent
import sys
sys.path.insert(0,str(ROOT))
os.environ['PYTHONDONTWRITEBYTECODE']='1'
RUN=Path(tempfile.mkdtemp(prefix='ui-restoration-',dir=ROOT / '.tmp_test'))
os.environ['DATABASE_URL']='sqlite:///'+(RUN/'app.db').as_posix()
os.environ['DATA_ROOT_PATH']=str(RUN/'data')
os.environ['ADMIN_USERNAME']='audit_admin'
os.environ['ADMIN_PASSWORD']='ui-audit-local-only-123'
os.environ['TELEGRAM_BOT_TOKEN']=''
from app.init_db import init_db
from app.database import SessionLocal
from app.models import RawPost, VoiceProfile, VoiceJob, User, Topic, EditorialGroup, AppSetting
from app.main import app
from fastapi.testclient import TestClient
from app.services.auto_video_service import get_auto_video_config

class UiRestoration(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  init_db()
  cls.client=TestClient(app,raise_server_exceptions=False)
  response=cls.client.post('/auth/login',data={'username':os.environ['ADMIN_USERNAME'],'password':os.environ['ADMIN_PASSWORD']},follow_redirects=False)
  assert response.status_code==303, response.text[:300]
  with SessionLocal() as db:
   admin=db.query(User).filter_by(username=os.environ['ADMIN_USERNAME']).one()
   post=RawPost(title='Bản tin kiểm tra liên kết',original_text='Nội dung bài viết để chọn làm lời bình.')
   db.add(post); db.flush(); cls.post_id=post.id
   profile=VoiceProfile(speaker_name='Giọng kiểm tra',reference_path=str(ROOT/'data/final_outputs/post_1/voice_1.mp3'),reference_seconds=3.0,created_by_id=admin.id,is_shared=True)
   db.add(profile); db.flush(); cls.profile_id=profile.id
   job=VoiceJob(user_id=admin.id,voice_key='edge:vi-VN-HoaiMyNeural',voice_label='Giọng kiểm tra lịch sử',text='Bản tin đã lưu',speed=1.25,expressiveness=0.9,status='cancelled')
   db.add(job); db.commit(); cls.job_id=job.id
 def test_voice_parameters_persisted(self):
  response=self.client.post('/api/voice/jobs',json={'text':'Bản tin kiểm tra tốc độ','voice_key':'edge:vi-VN-HoaiMyNeural','speed':1.35,'expressiveness':1.1})
  self.assertEqual(response.status_code,200,response.text[:200])
  with SessionLocal() as db:
   job=db.get(VoiceJob,response.json()['job_id'])
   self.assertAlmostEqual(job.speed,1.35)
   self.assertAlmostEqual(job.expressiveness,1.1)
 def test_preview_real_edge_audio(self):
  response=self.client.post('/api/voice/preview',json={'text':'Chào mừng quý vị đến với bản tin.','voice_key':'edge:vi-VN-HoaiMyNeural','speed':1.3,'expressiveness':1.1})
  self.assertEqual(response.status_code,200,response.text[:100] if response.status_code!=200 else '')
  self.assertEqual(response.headers['content-type'],'audio/mpeg')
  self.assertGreater(len(response.content),1024)
  self.assertTrue(response.headers.get('X-Preview-Text'))
 def test_profile_update_keeps_sharing(self):
  response=self.client.post(f'/api/voice/profiles/{self.profile_id}/update',json={'name':'Giọng đổi tên','gender':'male'})
  self.assertEqual(response.status_code,200,response.text[:200])
  with SessionLocal() as db:
   profile=db.get(VoiceProfile,self.profile_id)
   self.assertTrue(profile.is_shared)
   self.assertEqual(profile.gender,'male')
 def test_editorial_group_topic_round_trip(self):
  with SessionLocal() as db:
   topic=Topic(name='UI flow-topic restoration',slug='ui-flow-topic-restoration',description='Integration test topic')
   db.add(topic); db.commit(); topic_id=topic.id
  response=self.client.post('/editorial-groups/create',data={'name':'Nhóm kiểm tra liên kết chủ đề','telegram_chat_id':'-1008889991234','topic_id':str(topic_id)},follow_redirects=False)
  self.assertEqual(response.status_code,303,response.text[:200])
  with SessionLocal() as db:
   group=db.query(EditorialGroup).filter_by(telegram_chat_id=-1008889991234).one()
   group_id=group.id
   link=db.query(AppSetting).filter_by(key=f'editorial_group_topic:{group.id}').first()
   self.assertIsNotNone(link)
   self.assertEqual(link.value,str(topic_id))
  response=self.client.get('/topics')
  self.assertEqual(response.status_code,200,response.text[:200])
  self.assertIn('UI flow-topic restoration',response.text)
  response=self.client.post(f'/editorial-groups/{group_id}/delete',follow_redirects=False)
  self.assertEqual(response.status_code,303)
  with SessionLocal() as db:self.assertIsNone(db.query(AppSetting).filter_by(key=f'editorial_group_topic:{group_id}').first())
 def test_image_studio_uses_configured_outputs(self):
  import shutil
  from app.web.routes.image_studio import OUTPUTS_STUDIO_DIR
  from app.config import settings
  self.assertEqual(OUTPUTS_STUDIO_DIR.resolve(),(settings.outputs_dir/'image_studio').resolve())
  shutil.copy2(ROOT/'app/web/static/img/icon-256.png',OUTPUTS_STUDIO_DIR/'audit_original_icon.png')
  response=self.client.get('/api/image-studio/recent-images')
  image=next(item for item in response.json()['images'] if item['filename']=='audit_original_icon.png')
  response=self.client.get(image['url'])
  self.assertEqual(response.status_code,200)
 def test_clone_create_contract(self):
  sample=ROOT/'data/final_outputs/post_1/voice_1.mp3'
  response=self.client.post('/api/voice/profiles',data={'name':'Giọng mẫu','speaker_name':'Người đọc mẫu','gender':'male','consent_note':'Đồng ý sử dụng ghi âm nội bộ','consent_confirmed':'true','is_shared':'true'},files={'audio':('source.mp3',sample.read_bytes(),'audio/mpeg')})
  self.assertEqual(response.status_code,200,response.text[:200])
  payload=response.json()
  self.assertTrue(payload.get('voice_key','').startswith('profile:'))
  self.assertGreater(payload['reference_seconds'],0)
  self.assertEqual(payload['profile']['gender'],'male')
  self.assertEqual(payload['profile']['speaker_name'],'Người đọc mẫu')
  self.assertEqual(payload['profile']['consent_note'],'Đồng ý sử dụng ghi âm nội bộ')
 def test_flow_configuration_uses_tenant_data_root(self):
  from app.config import settings
  from app.services import flow_service
  root=settings.data_dir.resolve()
  self.assertEqual(flow_service.FLOW_CONFIG_FILE.resolve(),root/'flow_config.json')
  self.assertEqual(flow_service.FLOW_ACCOUNTS_FILE.resolve(),root/'flow_accounts.json')
  self.assertEqual(flow_service.FLOW_PROFILES_DIR.resolve(),root/'flow_browser_profile')
  from hashlib import sha256
  legacy_config=ROOT/'app/data/flow_config.json'
  legacy_accounts=ROOT/'app/data/flow_accounts.json'
  config_hash=sha256(legacy_config.read_bytes()).digest()
  accounts_hash=sha256(legacy_accounts.read_bytes()).digest()
  original_accounts=flow_service.get_flow_accounts()
  self.assertEqual(sha256((root/'flow_accounts.json').read_bytes()).digest(),accounts_hash)
  self.assertEqual(sha256(legacy_accounts.read_bytes()).digest(),accounts_hash)
  saved=flow_service.save_flow_config({'aspect':'4:3'})
  self.assertEqual(flow_service.get_flow_config()['aspect'],'4:3')
  self.assertEqual((root/'flow_config.json').exists(),True)
  self.assertEqual(sha256(legacy_config.read_bytes()).digest(),config_hash)
  flow_service.save_flow_accounts(original_accounts)
  self.assertEqual(len(flow_service.get_flow_accounts()),len(original_accounts))
  self.assertEqual((root/'flow_accounts.json').exists(),True)
  self.assertEqual(sha256(legacy_accounts.read_bytes()).digest(),accounts_hash)
  self.assertFalse((ROOT/'app/data/flow_config.json').exists() and (ROOT/'app/data/flow_config.json').read_text(encoding='utf-8').find('4:3') >= 0)
 def test_checkbox_can_disable_automation(self):
  response=self.client.post('/settings/auto-video/save',data={'only_with_media':'true','max_per_hour':'2'},follow_redirects=False)
  self.assertEqual(response.status_code,303,response.text[:200])
  with SessionLocal() as db:self.assertFalse(get_auto_video_config(db)['enabled'])
 def test_post_json_for_image_studio(self):
  response=self.client.get(f'/api/posts/{self.post_id}')
  self.assertEqual(response.status_code,200,response.text[:200])
  self.assertEqual(response.json()['post']['title'],'Bản tin kiểm tra liên kết')
 def test_voice_history_restored(self):
  response=self.client.get('/voice')
  self.assertEqual(response.status_code,200,response.text[:200])
  self.assertTrue(f'data-job="{self.job_id}"' in response.text, 'Persisted voice history was not rendered')
  self.assertTrue('let engine = {' in response.text, 'Engine state must be an object')
 def test_clone_page_renders(self):
  response=self.client.get('/voice?tab=clone')
  self.assertEqual(response.status_code,200,response.text[:200])
  self.assertIn(f'voice=profile:{self.profile_id}',response.text)
  self.assertIn(f'editProfile({self.profile_id},',response.text)
 def test_voice_status_contract(self):
  response=self.client.get('/api/voice/status')
  self.assertEqual(response.status_code,200)
  self.assertIsInstance(response.json()['engine'],dict)
  self.assertIsInstance(response.json()['voices'],list)
 def test_voice_speed_validation(self):
  response=self.client.post('/api/voice/jobs',json={'text':'Bản tin','voice_key':'edge:vi-VN-HoaiMyNeural','speed':0})
  self.assertEqual(response.status_code,422,response.text[:200])
 def test_preview_speed_validation(self):
  response=self.client.post('/api/voice/preview',json={'text':'Bản tin','voice_key':'edge:vi-VN-HoaiMyNeural','speed':0})
  self.assertEqual(response.status_code,422,response.text[:200])

if __name__=='__main__':unittest.main(verbosity=2)

