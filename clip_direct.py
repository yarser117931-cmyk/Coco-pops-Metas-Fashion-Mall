"""Private Clip session broker for the repository's own GitHub Actions runner.

No Clip credentials, screenshots or downloaded exports belong in GitHub logs/artifacts.
"""
import base64,json,os,secrets,sys,threading,time
from collections import deque
from datetime import date,timedelta
from urllib.parse import urlparse

REPO='yarser117931-cmyk/Coco-pops-Metas-Fashion-Mall'
REPO_ID='1329277705'
OWNER_ID='237119965'
WORKFLOW=REPO+'/.github/workflows/clip-direct.yml@refs/heads/main'
AUD='coco-pops-fashion-mall-clip-direct'
ORIGIN='https://coco-pops-metas-fashion-mall.onrender.com'
LOCK=threading.RLock()
LIVE={'run':None,'seen':0,'frame':None,'commands':deque(),'host':'','message':'Esperando navegador de conexión.'}
JWKS=None

def worker_claims(token):
    import jwt
    global JWKS
    if not token or len(token)>16000:raise ValueError('Acceso de ejecución inválido')
    if JWKS is None:JWKS=jwt.PyJWKClient('https://token.actions.githubusercontent.com/.well-known/jwks',cache_keys=True,timeout=15)
    key=JWKS.get_signing_key_from_jwt(token).key
    claims=jwt.decode(token,key,algorithms=['RS256'],audience=AUD,issuer='https://token.actions.githubusercontent.com',options={'require':['exp','iat','nbf','sub','repository_id','repository_owner_id','ref','workflow_ref','run_id']},leeway=15)
    expected={'repository_id':REPO_ID,'repository_owner_id':OWNER_ID,'repository':REPO,'ref':'refs/heads/main','workflow_ref':WORKFLOW}
    if any(str(claims.get(k))!=v for k,v in expected.items()) or claims.get('event_name') not in ('schedule','workflow_dispatch','push'):
        raise ValueError('Ejecución no autorizada')
    return claims

def read_setting(app,key,default=None):
    with app.db() as c:r=c.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
    return json.loads(r['value']) if r else default

def write_setting(app,key,value):
    with app.db() as c:c.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(key,json.dumps(value,separators=(',',':'))))

def durable():
    connector=sys.modules.get('INICIAR_CON_SUPABASE')
    if connector and not connector.save():raise ValueError('No se confirmó el respaldo permanente. Se conserva el último cierre.')

def cipher():
    from cryptography.fernet import Fernet
    key=os.environ.get('CLIP_SESSION_ENCRYPTION_KEY','')
    if not key:raise ValueError('Falta configurar la protección de la sesión')
    return Fernet(key.encode())

def store_session(app,state):
    raw=json.dumps(state,separators=(',',':')).encode()
    if len(raw)>1_500_000 or not isinstance(state.get('storage'),dict):raise ValueError('Sesión inválida')
    storage=state['storage'];origins=storage.get('origins',[]);cookies=storage.get('cookies',[])
    if not cookies and not origins:raise ValueError('No se detectó una sesión de Clip')
    allowed=lambda h:h=='clip.mx' or h.endswith('.clip.mx') or h=='payclip.com' or h.endswith('.payclip.com')
    if any(not allowed(urlparse(o['origin']).hostname or '') for o in origins):raise ValueError('La sesión contiene sitios ajenos a Clip')
    if any(not allowed(c['domain'].lstrip('.')) for c in cookies):raise ValueError('La sesión contiene sitios ajenos a Clip')
    write_setting(app,'clip_direct_session',{'encrypted':cipher().encrypt(raw).decode(),'saved_at':app.datetime.now(app.TZ).isoformat()})
    durable()

def load_session(app):
    saved=read_setting(app,'clip_direct_session')
    return json.loads(cipher().decrypt(saved['encrypted'].encode())) if saved else None

def status(app):
    saved=read_setting(app,'clip_direct_session');sync=read_setting(app,'clip_direct_last')
    with LOCK:
        active=bool(LIVE['run'] and time.time()-LIVE['seen']<90)
        if not active:LIVE['frame']=None;LIVE['commands'].clear()
        verification=read_setting(app,'clip_direct_verification',{})
        error=read_setting(app,'clip_direct_error',{})
        return {'connected':bool(saved),'verified':verification.get('ok') is True,'saved_at':saved.get('saved_at') if saved else None,'last_sync':sync,'error':error.get('code'),'browser_active':active,'host':LIVE['host'] if active else '', 'message':LIVE['message'] if active else ('Conexión verificada.' if verification.get('ok') else 'Falta verificar la conexión con Clip.'),'workflow_url':'https://github.com/'+REPO+'/actions/workflows/clip-direct.yml'}

def worker_config(app):
    now=app.datetime.now(app.TZ);target=now.date() if now.hour>=22 else now.date()-timedelta(days=1)
    with app.db() as c:
        last=c.execute('SELECT MAX(sale_date) day FROM top15_daily WHERE confirmed=1').fetchone()['day']
        check=c.execute('SELECT * FROM top15_daily WHERE sale_date=?',('2026-12-27',)).fetchone()
    start=date.fromisoformat(last)+timedelta(days=1) if last else target
    days=[]
    while start<=target and len(days)<7:days.append(start.isoformat());start+=timedelta(days=1)
    expected={k:check[k+'_cents'] for k in ('total','cash','card','other')} if check else None
    return {'session':load_session(app),'verified':read_setting(app,'clip_direct_verification',{}).get('ok') is True,'dates':days,'check_date':'2026-12-27','expected':expected,'last_sync':read_setting(app,'clip_direct_last')}

def private_headers(h,content_type,length,status=200):
    h.send_response(status);h.send_header('Content-Type',content_type);h.send_header('Content-Length',str(length));h.send_header('Cache-Control','no-store');h.send_header('X-Content-Type-Options','nosniff');h.send_header('Referrer-Policy','no-referrer');h.end_headers()

def respond(h,obj,status=200):
    raw=json.dumps(obj,ensure_ascii=False).encode();private_headers(h,'application/json; charset=utf-8',len(raw),status);h.wfile.write(raw)

def install(app):
    old_get=app.Handler.do_GET;old_post=app.Handler.do_POST
    def get(h):
        path=urlparse(h.path).path
        if path=='/clip-conexion':
            raw=PANEL.encode();private_headers(h,'text/html; charset=utf-8',len(raw));h.wfile.write(raw);return
        if path.startswith('/api/admin/clip-direct/'):
            if not app.auth(h,True):return respond(h,{'error':'Ingresa con el PIN de Dirección.'},401)
            if path.endswith('/status'):return respond(h,status(app))
            if path.endswith('/frame'):
                with LOCK:frame=LIVE['frame'] if time.time()-LIVE['seen']<90 else None
                if not frame:return respond(h,{'error':'Esperando imagen del navegador.'},404)
                private_headers(h,'image/jpeg',len(frame));h.wfile.write(frame);return
            return respond(h,{'error':'Ruta no encontrada'},404)
        if path=='/api/clip-direct/config':
            try:worker_claims(h.headers.get('Authorization','').removeprefix('Bearer '))
            except Exception as error:
                print('Clip worker identity rejected: '+type(error).__name__,flush=True)
                return respond(h,{'error':'Ejecución no autorizada'},401)
            try:return respond(h,worker_config(app))
            except Exception as error:
                print('Clip worker configuration unavailable: '+type(error).__name__,flush=True)
                return respond(h,{'error':'No se pudo abrir la sesión protegida'},503)
        return old_get(h)
    def post(h):
        path=urlparse(h.path).path
        if path.startswith('/api/admin/clip-direct/'):
            if not app.auth(h,True):return respond(h,{'error':'Ingresa con el PIN de Dirección.'},401)
            if h.headers.get('Origin',ORIGIN)!=ORIGIN:return respond(h,{'error':'Origen inválido'},403)
            try:
                body=app.read_json(h)
                if path.endswith('/command'):
                    action=body.get('action')
                    if action not in ('click','text','key','scroll','save','stop'):raise ValueError('Acción inválida')
                    command={'action':action,'id':secrets.token_hex(8)}
                    if action=='text':
                        if not isinstance(body.get('text'),str) or len(body['text'])>2000:raise ValueError('Texto inválido')
                        command['text']=body['text']
                    if action in ('click','scroll'):
                        for k in ('x','y'):
                            v=body.get(k)
                            if type(v) not in (int,float) or abs(v)>2000:raise ValueError('Coordenada inválida')
                            command[k]=v
                    if action=='key':
                        if body.get('key') not in ('Enter','Tab','Backspace','Escape','Control+a'):raise ValueError('Tecla inválida')
                        command['key']=body['key']
                    with LOCK:
                        if time.time()-LIVE['seen']>90 or not LIVE['run']:raise ValueError('Inicia primero el navegador de conexión')
                        if len(LIVE['commands'])>30:raise ValueError('Espera a que terminen las acciones anteriores')
                        LIVE['commands'].append(command)
                    return respond(h,{'ok':True})
            except (ValueError,TypeError,KeyError) as e:return respond(h,{'error':str(e)},400)
            return respond(h,{'error':'Ruta no encontrada'},404)
        if not path.startswith('/api/clip-direct/'):return old_post(h)
        try:claims=worker_claims(h.headers.get('Authorization','').removeprefix('Bearer '))
        except Exception:return respond(h,{'error':'Ejecución no autorizada'},401)
        try:
            body=app.read_json(h);run=str(claims['run_id'])
            if path.endswith('/frame'):
                raw=base64.b64decode(body['image'],validate=True)
                if len(raw)>700_000:raise ValueError('Imagen demasiado grande')
                host=str(body.get('host',''))
                if not (host.endswith('.clip.mx') or host.endswith('.payclip.com')):raise ValueError('Solo se permite el portal de Clip')
                with LOCK:
                    if LIVE['run'] not in (None,run) and time.time()-LIVE['seen']<90:raise ValueError('Otro navegador está conectado')
                    LIVE.update(run=run,seen=time.time(),frame=raw,host=host,message='Navegador listo. Inicia sesión en Clip y guarda la conexión.')
                    commands=list(LIVE['commands']);LIVE['commands'].clear()
                return respond(h,{'ok':True,'commands':commands})
            if path.endswith('/session'):
                if body.get('renewal') is True:write_setting(app,'clip_direct_verification',{'ok':False})
                store_session(app,body['state'])
                with LOCK:LIVE['message']='Sesión guardada. Verificando lectura completa de ventas…';LIVE['frame']=None;LIVE['commands'].clear()
                return respond(h,{'ok':True})
            if path.endswith('/result'):
                import top15_report
                d=body['daily'];d['run_url']='https://github.com/'+REPO+'/actions/runs/'+run;d['source']='clip_directo'
                top15_report.apply_browser_snapshot(app,d)
                write_setting(app,'clip_direct_last',{'date':d['date'],'updated_at':app.datetime.now(app.TZ).isoformat(),'verified':True})
                write_setting(app,'clip_direct_error',{})
                if body.get('state'):store_session(app,body['state'])
                durable();r=top15_report.report(app,d['date'])
                return respond(h,{'ok':True,'date':d['date'],'rank':r['rank']})
            if path.endswith('/verification'):
                write_setting(app,'clip_direct_verification',{'ok':body.get('ok') is True,'date':body.get('date'),'updated_at':app.datetime.now(app.TZ).isoformat()});durable()
                if body.get('ok') is True:write_setting(app,'clip_direct_error',{})
                with LOCK:LIVE['message']='Conexión verificada con el histórico.' if body.get('ok') else 'La sesión se guardó, pero falta verificar el reporte de ventas.'
                return respond(h,{'ok':True})
            if path.endswith('/error'):
                code=body.get('code')
                if code not in ('login_required','portal_changed','export_invalid','verification_failed','worker_failed'):code='worker_failed'
                write_setting(app,'clip_direct_error',{'code':code,'updated_at':app.datetime.now(app.TZ).isoformat()});durable()
                with LOCK:LIVE['message']='Se necesita revisar la conexión: '+code
                return respond(h,{'ok':True})
            return respond(h,{'error':'Ruta no encontrada'},404)
        except (ValueError,TypeError,KeyError):return respond(h,{'error':'No se aceptaron datos incompletos. Se conserva el último cierre.'},400)
        except Exception:return respond(h,{'error':'La conexión no pudo completar el respaldo.'},503)
    app.Handler.do_GET=get;app.Handler.do_POST=post

PANEL=r'''<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Conectar Clip · Coco Pops</title><style>
body{margin:0;background:#100e19;color:#f9f5fa;font:17px/1.5 system-ui,Arial}main{max-width:1280px;margin:24px auto;padding:20px}h1{color:#f34fa0}section{padding:20px;margin:18px 0;background:#211b2d;border-radius:16px}button,input{font:inherit;border:1px solid #66516d;border-radius:9px;padding:10px;margin:5px;background:#33243c;color:white}button,a{cursor:pointer}a{color:#ffb2da}#screen{width:100%;display:block;cursor:crosshair;border:1px solid #66516d}small{color:#c3b5cd}.hidden{display:none}#entry{width:min(90%,460px)}.notice{color:#f5d184}#status{white-space:pre-wrap}</style></head><body><main><h1>Conectar Clip con el Top 15</h1><p>Acceso exclusivo de Dirección. Esta conexión no utiliza TinyFish.</p>
<section id="login"><form id="loginform"><label>PIN de Dirección <input id="pin" type="password" autocomplete="current-password" required></label><button>Entrar</button></form><div id="loginerror"></div></section>
<div id="panel" class="hidden"><section><strong>1. Inicia el navegador de conexión</strong><p>Abre el enlace de GitHub, pulsa <b>Run workflow</b>, elige <b>connect</b> y confirma. Regresa a esta página; el navegador aparecerá aquí al terminar la preparación.</p><a target="_blank" rel="noopener" href="https://github.com/yarser117931-cmyk/Coco-pops-Metas-Fashion-Mall/actions/workflows/clip-direct.yml">Abrir conexión en GitHub</a><p id="status" role="status"></p><p class="notice">Las ventas seguirán mostrando el último cierre confirmado hasta que la conexión quede verificada.</p></section>
<section><strong>2. Inicia sesión en la página de Clip que aparece abajo</strong><p>Haz clic en el campo de correo dentro de la imagen. Escribe en el recuadro protegido y pulsa «Escribir en Clip». Repite para la contraseña o el código que Clip solicite.</p><input id="entry" type="password" autocomplete="off" placeholder="Texto para escribir en Clip"><button id="type">Escribir en Clip</button><button data-key="Tab">Tab</button><button data-key="Enter">Enter</button><button data-key="Backspace">Borrar</button><button data-key="Control+a">Seleccionar todo</button><button id="up">Subir</button><button id="down">Bajar</button><p>Sitio abierto: <b id="host">Esperando navegador…</b></p><img id="screen" alt="Navegador privado de Clip" width="1280" height="900"><small>No escribas contraseñas en el chat. Las teclas se transmiten al navegador privado y no se guardan en registros.</small></section>
<section><strong>3. Guarda la conexión</strong><p>Cuando veas tus transacciones dentro de Clip, pulsa el botón. La sesión se conservará cifrada para los cierres automáticos. Si Clip la vence, podrás renovarla aquí.</p><button id="save">Guardar conexión</button><button id="stop">Cerrar navegador</button><a href="/top15">Ver Top 15</a></section></div></main><script>
const $=id=>document.getElementById(id);let active=false,lastState='';
async function call(path,body){let r=await fetch(path,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined,cache:'no-store'});let j=await r.json();if(!r.ok)throw Error(j.error||'No fue posible conectar');return j;}
async function command(b){try{await call('/api/admin/clip-direct/command',b);$('entry').value='';}catch(e){$('status').textContent=e.message;}}
async function refresh(){try{let s=await call('/api/admin/clip-direct/status');active=s.browser_active;$('host').textContent=s.host||'Esperando navegador…';$('status').textContent=(s.verified?'Conexión verificada. ':s.connected?'Sesión guardada, pendiente de validación. ':'Sin sesión guardada. ')+s.message+(s.last_sync?'\nÚltimo cierre directo: '+s.last_sync.date:'')+(s.error?'\nRevisión necesaria: '+s.error:'');if(active)$('screen').src='/api/admin/clip-direct/frame?t='+Date.now();}catch(e){$('status').textContent=e.message;}}
async function boot(){let me=await call('/api/me');if(me.authenticated&&me.session.admin){$('login').classList.add('hidden');$('panel').classList.remove('hidden');await refresh();}}
$('loginform').onsubmit=async e=>{e.preventDefault();try{await call('/api/admin/login',{pin:$('pin').value});$('pin').value='';await boot();}catch(e){$('loginerror').textContent=e.message;}};
$('screen').onclick=e=>{if(!active)return;const r=e.target.getBoundingClientRect();command({action:'click',x:Math.round((e.clientX-r.left)*1280/r.width),y:Math.round((e.clientY-r.top)*900/r.height)});};
$('type').onclick=()=>command({action:'text',text:$('entry').value});$('entry').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();command({action:'text',text:$('entry').value});}};document.querySelectorAll('[data-key]').forEach(b=>b.onclick=()=>command({action:'key',key:b.dataset.key}));$('up').onclick=()=>command({action:'scroll',x:0,y:-650});$('down').onclick=()=>command({action:'scroll',x:0,y:650});$('save').onclick=()=>command({action:'save'});$('stop').onclick=()=>command({action:'stop'});boot();setInterval(()=>{if(!$('panel').classList.contains('hidden'))refresh();},3000);
</script></body></html>'''
