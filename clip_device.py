"""Scoped local-PC pairing. Clip's session stays on the owner's Windows PC."""
import hashlib,hmac,json,secrets
from datetime import date,timedelta
from urllib.parse import urlparse
from clip_direct import read_setting,write_setting,durable,respond,private_headers,ORIGIN

def device(app,headers):
    token=headers.get('Authorization','').removeprefix('Bearer ')
    if not token or len(token)>150:return None
    identity=token.split('.',1)[0]
    if len(identity)!=24 or not all(c in '0123456789abcdef' for c in identity):return None
    entry=read_setting(app,'clip_pc:'+identity)
    if not entry or entry.get('revoked') or not hmac.compare_digest(entry['hash'],hashlib.sha256(token.encode()).hexdigest()):return None
    return identity,entry

def config(app,entry):
    now=app.datetime.now(app.TZ);end=now.date() if now.hour>=22 else now.date()-timedelta(days=1)
    with app.db() as c:
        last=c.execute('SELECT MAX(sale_date) day FROM top15_daily WHERE confirmed=1').fetchone()['day']
        check=c.execute('SELECT * FROM top15_daily WHERE sale_date=?',('2026-12-27',)).fetchone()
    start=date.fromisoformat(last)+timedelta(days=1) if last else end;days=[]
    while start<=end and len(days)<7:days.append(start.isoformat());start+=timedelta(days=1)
    expected={k:check[k+'_cents'] for k in ('total','cash','card','other')} if check else None
    return {'dates':days,'verified':entry.get('verified') is True,'check_date':'2026-12-27','expected':expected}

def verify(app,entry,d):
    expected=config(app,entry)['expected']
    if d.get('date')!='2026-12-27' or d.get('complete') is not True or not expected:raise ValueError('No se pudo verificar la cuenta')
    if any(type(d.get(k)) is not int or d[k]!=expected[k] for k in expected):raise ValueError('El cierre de control no coincide con Fashion Mall')
    if type(d.get('count')) is not int or d['count']<=0:raise ValueError('Faltan operaciones')

def install(app):
    old_get=app.Handler.do_GET;old_post=app.Handler.do_POST
    def get(h):
        path=urlparse(h.path).path
        if path=='/clip-conexion':
            raw=PANEL.encode();private_headers(h,'text/html; charset=utf-8',len(raw));h.wfile.write(raw);return
        if path=='/api/clip-device/config':
            found=device(app,h.headers)
            if not found:return respond(h,{'error':'Computadora no vinculada'},401)
            return respond(h,config(app,found[1]))
        if path=='/api/admin/clip-device/status':
            if not app.auth(h,True):return respond(h,{'error':'Solo Dirección'},401)
            with app.db() as c:rows=c.execute("SELECT key,value FROM settings WHERE key LIKE 'clip_pc:%'").fetchall()
            devices=[]
            for row in rows:
                value=json.loads(row['value'])
                if not value.get('revoked'):devices.append({'id':row['key'].split(':',1)[1],'verified':value.get('verified',False),'last_sync':value.get('last_sync'),'error':value.get('error')})
            return respond(h,{'devices':devices})
        return old_get(h)
    def post(h):
        path=urlparse(h.path).path
        if path=='/api/admin/clip-device/register':
            if not app.auth(h,True):return respond(h,{'error':'PIN de Dirección requerido'},401)
            if h.headers.get('Origin',ORIGIN)!=ORIGIN:return respond(h,{'error':'Origen inválido'},403)
            with app.db() as c:rows=c.execute("SELECT value FROM settings WHERE key LIKE 'clip_pc:%'").fetchall()
            active=sum(not json.loads(r['value']).get('revoked') for r in rows)
            if active>=3:return respond(h,{'error':'Ya hay tres equipos vinculados. Contacta a Dirección.'},409)
            identity=secrets.token_hex(12);token=identity+'.'+secrets.token_urlsafe(32)
            write_setting(app,'clip_pc:'+identity,{'hash':hashlib.sha256(token.encode()).hexdigest(),'created_at':app.datetime.now(app.TZ).isoformat(),'verified':False})
            try:durable()
            except ValueError:return respond(h,{'error':'No se confirmó el respaldo. No se completó la vinculación.'},503)
            return respond(h,{'ok':True,'token':token})
        if path=='/api/admin/clip-device/revoke':
            if not app.auth(h,True):return respond(h,{'error':'Solo Dirección'},401)
            if h.headers.get('Origin',ORIGIN)!=ORIGIN:return respond(h,{'error':'Origen inválido'},403)
            body=app.read_json(h);identity=body.get('id','')
            if not isinstance(identity,str) or len(identity)!=24:return respond(h,{'error':'Equipo inválido'},400)
            value=read_setting(app,'clip_pc:'+identity)
            if not value:return respond(h,{'error':'Equipo no encontrado'},404)
            value['revoked']=True;write_setting(app,'clip_pc:'+identity,value);durable();return respond(h,{'ok':True})
        if not path.startswith('/api/clip-device/'):return old_post(h)
        found=device(app,h.headers)
        if not found:return respond(h,{'error':'Computadora no vinculada'},401)
        identity,entry=found
        try:
            body=app.read_json(h)
            if path.endswith('/verify'):
                verify(app,entry,body['daily']);entry['verified']=True;entry['error']=None
                write_setting(app,'clip_pc:'+identity,entry);durable();return respond(h,{'ok':True})
            if path.endswith('/result'):
                if not entry.get('verified'):return respond(h,{'error':'Falta verificar la cuenta Clip de este equipo'},403)
                import top15_report
                d=body['daily'];d['source']='clip_pc';d['run_url']=ORIGIN+'/clip-device/'+identity
                top15_report.apply_browser_snapshot(app,d)
                entry['last_sync']=d['date'];entry['error']=None;write_setting(app,'clip_pc:'+identity,entry);durable()
                report=top15_report.report(app,d['date']);return respond(h,{'ok':True,'date':d['date'],'rank':report['rank']})
            if path.endswith('/error'):
                code=body.get('code')
                entry['error']=code if code in ('login_required','portal_changed','export_invalid','connection_failed') else 'connection_failed'
                write_setting(app,'clip_pc:'+identity,entry);durable();return respond(h,{'ok':True})
            if path.endswith('/revoke'):
                entry['revoked']=True;write_setting(app,'clip_pc:'+identity,entry);durable();return respond(h,{'ok':True})
            return respond(h,{'error':'Ruta no encontrada'},404)
        except (ValueError,TypeError,KeyError):return respond(h,{'error':'No se aceptó el reporte. Se conserva el último cierre confirmado.'},400)
        except Exception:return respond(h,{'error':'No se confirmó el respaldo del cierre.'},503)
    app.Handler.do_GET=get;app.Handler.do_POST=post

PANEL='''<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Coco Pops · Conectar Windows</title><style>body{background:#100e19;color:#f9f5fa;font:18px/1.6 system-ui;margin:0}main{max-width:850px;margin:auto;padding:32px 22px}h1{color:#f34fa0;line-height:1.2}section{background:#211b2d;padding:26px;border-radius:18px;margin:24px 0}a{color:#ffb2da}.button{display:inline-block;background:#a42669;color:white;text-decoration:none;padding:14px 20px;border-radius:12px;font-weight:700}small{color:#c6b9ce}.notice{border-left:4px solid #e5bd76;padding-left:16px}</style></head><body><main><h1>Conectar Clip desde Windows</h1><p>El Top 15 se actualizará desde tu computadora. Esta alternativa no utiliza TinyFish.</p><section><h2>Activación inicial</h2><ol><li>Abre esta página en la computadora con Windows de Coco Pops.</li><li>Descarga y abre <b>CocoPopsClipWindows.exe</b>.</li><li>Ingresa el PIN de Dirección de tu aplicación de metas.</li><li>El programa abrirá Edge para que inicies sesión directamente en Clip.</li><li>Cuando veas tus transacciones, pulsa <b>«Ya inicié sesión: verificar y activar»</b> en el programa.</li></ol><a class="button" href="https://github.com/yarser117931-cmyk/Coco-pops-Metas-Fashion-Mall/releases/latest/download/CocoPopsClipWindows.exe">Descargar para Windows</a><p><small>Programa propio de Coco Pops. La descarga estará disponible cuando termine la compilación.</small></p></section><section><h2>Después de la activación</h2><p>La revisión queda programada diariamente a las <b>23:15</b>. La computadora debe estar encendida, conectada a internet y con tu sesión de Windows iniciada. Si estaba apagada, se intentará recuperar el cierre al volver a iniciar sesión.</p><p>La sesión de Clip queda protegida por Windows en ese equipo. No tendrás que subir archivos diariamente.</p><p class="notice">La conexión no se considera activa hasta que el programa confirme que pudo descargar y verificar efectivo y tarjeta.</p><a href="/top15">Abrir Top 15 público</a></section></main></body></html>'''
