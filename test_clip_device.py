import json,sqlite3,tempfile,threading,unittest,urllib.request,urllib.error
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime,timezone,timedelta
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import clip_device,top15_report

class DeviceTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();path=Path(self.tmp.name)/'db'
  class Connection(sqlite3.Connection):
   def __exit__(self,*args):
    try:return super().__exit__(*args)
    finally:self.close()
  def db():
   c=sqlite3.connect(path,factory=Connection);c.row_factory=sqlite3.Row;return c
  with db() as c:c.executescript('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);CREATE TABLE audit(ts TEXT,action TEXT,detail TEXT);CREATE TABLE daily_history(sale_date TEXT PRIMARY KEY,total REAL);CREATE TABLE transactions(ts TEXT,amount REAL,status TEXT);')
  class Clock(datetime):
   @classmethod
   def now(cls,tz=None):return cls(2026,12,28,22,30,tzinfo=tz)
  class H(BaseHTTPRequestHandler):
   def log_message(self,*args):pass
   def do_GET(self):self.send_response(404);self.end_headers()
   def do_POST(self):self.send_response(404);self.end_headers()
  def auth(h,admin=False):return {'admin':True} if h.headers.get('Cookie')=='session=test-only' else None
  def read_json(h):return json.loads(h.rfile.read(int(h.headers.get('Content-Length','0'))))
  self.app=SimpleNamespace(db=db,datetime=Clock,TZ=timezone(timedelta(hours=-6)),DAYS_ES=['Lunes','Martes','Miércoles','Jueves','Viernes','Sábado','Domingo'],CLIP_SYNC_STATE={},Handler=H,auth=auth,read_json=read_json)
  top15_report.setup(self.app)
  with db() as c:c.execute("INSERT INTO top15_daily VALUES('2026-12-27',15000,10000,5000,0,2,1,'test','test')")
  clip_device.install(self.app);self.server=ThreadingHTTPServer(('127.0.0.1',0),H);threading.Thread(target=self.server.serve_forever,daemon=True).start();self.base='http://127.0.0.1:'+str(self.server.server_port)
 def tearDown(self):self.server.shutdown();self.server.server_close();self.tmp.cleanup()
 def call(self,path,body=None,admin=False,token=None,origin=None):
  headers={'Content-Type':'application/json'}
  if admin:headers['Cookie']='session=test-only'
  if token:headers['Authorization']='Bearer '+token
  if origin:headers['Origin']=origin
  req=urllib.request.Request(self.base+path,data=json.dumps(body).encode() if body is not None else None,headers=headers)
  with urllib.request.urlopen(req) as r:return json.load(r)
 def register(self):return self.call('/api/admin/clip-device/register',{},True)['token']
 def snapshot(self,day='2026-12-27'):
  p=dict(total=15000,cash=10000,card=5000,other=0,count=2,displayed_count=3,rejected_count=1)
  return dict(p,date=day,complete=True,pages=[p.copy()])
 def test_private_pairing_and_scoped_config(self):
  with self.assertRaises(urllib.error.HTTPError) as e:self.call('/api/admin/clip-device/register',{})
  self.assertEqual(e.exception.code,401)
  with self.assertRaises(urllib.error.HTTPError) as e:self.call('/api/admin/clip-device/register',{},True,origin='https://example.com')
  self.assertEqual(e.exception.code,403)
  token=self.register();data=self.call('/api/clip-device/config',token=token);self.assertFalse(data['verified']);self.assertNotIn('session',data)
  with self.app.db() as c:raw=c.execute("SELECT value FROM settings WHERE key LIKE 'clip_pc:%'").fetchone()['value'];self.assertNotIn(token,raw)
  status=self.call('/api/admin/clip-device/status',admin=True);self.assertNotIn('hash',str(status));self.assertNotIn(token,str(status))
 def test_verified_close_and_duplicate_does_not_add(self):
  token=self.register()
  with self.assertRaises(urllib.error.HTTPError) as e:self.call('/api/clip-device/result',{'daily':self.snapshot('2026-12-28')},token=token)
  self.assertEqual(e.exception.code,403)
  self.call('/api/clip-device/verify',{'daily':self.snapshot()},token=token)
  for _ in range(2):self.call('/api/clip-device/result',{'daily':self.snapshot('2026-12-28')},token=token)
  result=top15_report.report(self.app,'2026-12-28');self.assertEqual(result['candidate']['total'],150);self.assertEqual(result['candidate']['source'],'clip_pc')
  self.call('/api/clip-device/revoke',{},token=token)
  with self.assertRaises(urllib.error.HTTPError) as e:self.call('/api/clip-device/config',token=token)
  self.assertEqual(e.exception.code,401)
 def test_wrong_control_rejected(self):
  token=self.register();d=self.snapshot();d['total']=1
  with self.assertRaises(urllib.error.HTTPError) as e:self.call('/api/clip-device/verify',{'daily':d},token=token)
  self.assertEqual(e.exception.code,400)

if __name__=='__main__':unittest.main()
