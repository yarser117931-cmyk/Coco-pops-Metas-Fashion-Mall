import base64,json,os,sqlite3,tempfile,time,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import jwt
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
import clip_direct as broker
from clip_worker import parse_day_export,ExportInvalid,local_day
from datetime import datetime,timezone,timedelta

CSV=b'Date,Payment Status,Base Amount,Transaction ID,Payment Method Type\n2026-12-28 10:45,approved,49,a,cash\n2026-12-28 12:00,approved,75,b,credit_card\n2026-12-28 13:00,rejected,999,c,credit_card\n'
class ExportTests(unittest.TestCase):
 def test_cash_card_and_rejected(self):
  d=parse_day_export(CSV,'2026-12-28');self.assertEqual((d['total'],d['cash'],d['card'],d['count'],d['rejected_count']),(12400,4900,7500,2,1));self.assertEqual(d['displayed_count'],3)
 def test_duplicate_and_conflict(self):
  d=parse_day_export(CSV+b'2026-12-28 12:00,approved,75,b,credit_card\n','2026-12-28');self.assertEqual(d['count'],2)
  with self.assertRaises(ExportInvalid):parse_day_export(CSV+b'2026-12-28 12:00,approved,76,b,credit_card\n','2026-12-28')
 def test_wrong_day_and_gross_without_tips(self):
  with self.assertRaises(ExportInvalid):parse_day_export(CSV,'2026-12-27')
  with self.assertRaises(ExportInvalid):parse_day_export(CSV.replace(b'Base Amount',b'Total'),'2026-12-28')
 def test_tip_subtraction_and_spanish(self):
  raw='Fecha;Estado;Total;Propina;ID;M\u00e9todo de pago\n28/12/2026 12:00;Cobro aprobado;110;10;1;Efectivo caja\n'.encode()
  self.assertEqual(parse_day_export(raw,'2026-12-28')['cash'],10000)
 def test_bad_money_and_date(self):
  for value in (b'NaN',b'-1',b'1.001'):
   with self.assertRaises(ExportInvalid):parse_day_export(CSV.replace(b',49,',b','+value+b','),'2026-12-28')
  self.assertEqual(local_day('2026-12-29T05:59:00Z'),'2026-12-28')

class SessionTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'test.db'
  def db():
   c=sqlite3.connect(self.path);c.row_factory=sqlite3.Row;return c
  with db() as c:c.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
  self.app=SimpleNamespace(db=db,datetime=datetime,TZ=timezone(timedelta(hours=-6)))
  self.key=patch.dict(os.environ,{'CLIP_SESSION_ENCRYPTION_KEY':Fernet.generate_key().decode()});self.key.start()
 def tearDown(self):self.key.stop();self.tmp.cleanup()
 def test_encrypted_persistence(self):
  state={'storage':{'cookies':[{'domain':'.clip.mx','name':'test','value':'fake-session-for-test'}],'origins':[]},'session':{}}
  broker.store_session(self.app,state);self.assertEqual(broker.load_session(self.app),state)
  raw=broker.read_setting(self.app,'clip_direct_session')['encrypted'];self.assertNotIn('fake-session-for-test',raw)
 def test_reject_foreign_credentials(self):
  with self.assertRaises(ValueError):broker.store_session(self.app,{'storage':{'cookies':[{'domain':'.example.com'}],'origins':[]}})
 def test_no_session_not_connected(self):self.assertFalse(broker.status(self.app)['connected'])

class IdentityTests(unittest.TestCase):
 @classmethod
 def setUpClass(cls):cls.key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
 def claims(self):
  now=int(time.time());return dict(iss='https://token.actions.githubusercontent.com',aud=broker.AUD,sub='repo:test',exp=now+120,iat=now,nbf=now-1,repository_id=broker.REPO_ID,repository_owner_id=broker.OWNER_ID,repository=broker.REPO,ref='refs/heads/main',workflow_ref=broker.WORKFLOW,event_name='schedule',run_id='123')
 def verify(self,claims):
  client=SimpleNamespace(get_signing_key_from_jwt=lambda token:SimpleNamespace(key=self.key.public_key()))
  with patch.object(broker,'JWKS',client):return broker.worker_claims(jwt.encode(claims,self.key,algorithm='RS256'))
 def test_valid_repository(self):self.assertEqual(self.verify(self.claims())['run_id'],'123')
 def test_wrong_repository_branch_audience_and_expiry(self):
  for key,value in [('repository_id','9'),('ref','refs/heads/other'),('workflow_ref','other'),('event_name','pull_request'),('aud','other'),('exp',1)]:
   claims=self.claims();claims[key]=value
   with self.assertRaises(Exception):self.verify(claims)

if __name__=='__main__':unittest.main()
