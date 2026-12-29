"""Public daily ranking; imports retain existing administrative authentication."""
import base64,csv,io,json,os,sqlite3,zlib,hashlib,math
from datetime import date,datetime,timedelta
from decimal import Decimal,InvalidOperation,ROUND_HALF_UP
from urllib.parse import urlparse,parse_qs
from coco_pops_brand import BRAND_LOGO_DATA

def cents(value):
    try:
        n=Decimal(str(value).replace(',','').strip())
        if not n.is_finite() or n<0: raise ValueError('Importe inválido')
        return int((n*100).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
    except (InvalidOperation,TypeError): raise ValueError('Importe inválido')

def parse_transactions(text):
    if not isinstance(text,str) or len(text.encode())>9_000_000:raise ValueError('Archivo vacío o mayor de 9 MB')
    rd=csv.DictReader(io.StringIO(text.lstrip('\ufeff')))
    required={'Date','Payment Status','Base Amount','Transaction ID','Payment Method Type'}
    if not required.issubset(rd.fieldnames or []):raise ValueError('Selecciona el CSV completo de Transacciones de Clip (efectivo y tarjeta).')
    days={};seen={};ignored=0
    for row in rd:
        if row['Payment Status'].strip().lower()!='approved':ignored+=1;continue
        rid=row['Transaction ID'].strip()
        if not rid:raise ValueError('Operación aprobada sin Transaction ID')
        fingerprint=tuple(row.get(k,'').strip() for k in ('Date','Base Amount','Payment Method Type'))
        if rid in seen:
            if seen[rid]!=fingerprint:raise ValueError('Hay una transacción duplicada con datos distintos. Reexporta el reporte completo de Clip.')
            continue
        seen[rid]=fingerprint
        try:dt=datetime.fromisoformat(row['Date'].strip())
        except ValueError:
            try:dt=datetime.strptime(row['Date'].strip(),'%d/%m/%Y %H:%M')
            except ValueError:raise ValueError('Fecha inválida en el archivo')
        # English merchant exports contain local store times, not UTC.
        if dt.tzinfo is not None:raise ValueError('El CSV debe usar fechas locales de la sucursal sin zona horaria.')
        key=dt.date().isoformat();amount=cents(row['Base Amount']);method=row['Payment Method Type'].strip().lower()
        kind='cash' if method in ('cash','efectivo') else 'card' if 'card' in method else 'other'
        d=days.setdefault(key,dict(date=key,total=0,cash=0,card=0,other=0,count=0))
        d[kind]+=amount;d['total']+=amount;d['count']+=1
    if not days:raise ValueError('El CSV no tiene operaciones aprobadas.')
    return days,ignored

def setup(app):
    with app.db() as c:
        c.execute('CREATE TABLE IF NOT EXISTS top15_daily(sale_date TEXT PRIMARY KEY,total_cents INTEGER NOT NULL,cash_cents INTEGER,card_cents INTEGER,other_cents INTEGER,transactions INTEGER NOT NULL,confirmed INTEGER NOT NULL DEFAULT 0,source TEXT NOT NULL,updated_at TEXT NOT NULL)')
        raw=os.getenv('TOP15_HISTORY_B64','')
        if raw:
            digest=hashlib.sha256(raw.encode()).hexdigest();key='top15_seed:'+digest
            if not c.execute('SELECT 1 FROM settings WHERE key=?',(key,)).fetchone():
                records=json.loads(zlib.decompress(base64.b64decode(raw)))
                for d in records:
                    c.execute('INSERT OR IGNORE INTO top15_daily VALUES(?,?,?,?,?,?,?,?,?)',(d['date'],d['total'],d.get('cash'),d.get('card'),d.get('other'),d.get('count',0),1,'historico_transacciones',app.datetime.now(app.TZ).isoformat()))
                c.execute('INSERT INTO settings VALUES(?,?)',(key,'loaded'))
    raw=os.getenv('TOP15_CLIP_DAILY_JSON','')
    if raw:
        try:apply_browser_snapshot(app,json.loads(raw))
        except (ValueError,TypeError,KeyError):
            print('Top15: invalid browser snapshot rejected; previous history preserved',flush=True)

def apply_browser_snapshot(app,d):
    """Trusted control-plane delivery; never an unauthenticated HTTP import."""
    key=d['date'];day=date.fromisoformat(key);now=app.datetime.now(app.TZ)
    if day>now.date() or (day==now.date() and now.hour<22):raise ValueError('El día no ha cerrado')
    def integer(x):
        if type(x) is not int or x<0:raise ValueError('Se requieren enteros no negativos')
        return x
    for k in ('total','cash','card','other','count','displayed_count','rejected_count'):
        integer(d[k])
    if d['total']!=sum(d[k] for k in ('cash','card','other')):raise ValueError('Desglose no conciliado')
    if d['count']+d['rejected_count']!=d['displayed_count']:raise ValueError('Conteo no conciliado')
    if d['count']<=0 or d.get('complete') is not True:raise ValueError('Extracción incompleta')
    direct=d.get('source')=='clip_directo';pc=d.get('source')=='clip_pc'
    evidence='https://coco-pops-metas-fashion-mall.onrender.com/clip-device/' if pc else 'https://github.com/yarser117931-cmyk/Coco-pops-Metas-Fashion-Mall/actions/runs/' if direct else 'https://agent.tinyfish.ai/runs/'
    if not str(d['run_url']).startswith(evidence):raise ValueError('Falta evidencia')
    pages=d['pages']
    if not pages or len(pages)>100:raise ValueError('Faltan páginas')
    sums={k:0 for k in ('total','cash','card','other','count','displayed_count','rejected_count')}
    for p in pages:
        for k in sums:sums[k]+=integer(p[k])
        if p['total']!=p['cash']+p['card']+p['other'] or p['count']+p['rejected_count']!=p['displayed_count']:raise ValueError('Página no conciliada')
    if any(sums[k]!=d[k] for k in sums):raise ValueError('Páginas no conciliadas')
    digest=hashlib.sha256(json.dumps(d,sort_keys=True).encode()).hexdigest()
    marker='top15_browser:'+digest
    with app.db() as c:
        if c.execute('SELECT 1 FROM settings WHERE key=?',(marker,)).fetchone():return
        c.execute('INSERT OR REPLACE INTO top15_daily VALUES(?,?,?,?,?,?,?,?,?)',(key,d['total'],d['cash'],d['card'],d['other'],d['count'],1,'clip_pc' if pc else 'clip_directo' if direct else 'clip_navegador',now.isoformat()))
        c.execute('INSERT INTO settings VALUES(?,?)',(marker,'applied'))
        c.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',('top15_browser_last',json.dumps({'date':key,'digest':digest,'run_url':d['run_url']})))
        c.execute('INSERT INTO audit(ts,action,detail) VALUES(?,?,?)',(now.isoformat(),'top15_browser',json.dumps({'date':key,'count':d['count'],'digest':digest,'run_url':d['run_url']})))
    print('Top15 browser snapshot applied: '+key+' '+digest,flush=True)

def save_export(app,text,full_days):
    days,ignored=parse_transactions(text);now=app.datetime.now(app.TZ);stamp=now.isoformat()
    for key in days:
        if date.fromisoformat(key)>now.date():raise ValueError('El archivo contiene fechas futuras.')
    with app.db() as c:
        for key,d in days.items():
            closed=bool(full_days and (date.fromisoformat(key)<now.date() or now.hour>=22))
            previous=c.execute('SELECT confirmed FROM top15_daily WHERE sale_date=?',(key,)).fetchone()
            if previous and previous['confirmed'] and not closed:raise ValueError('Hay cierres confirmados en esas fechas. Para reemplazarlos, selecciona el reporte completo de días cerrados.')
            c.execute('INSERT OR REPLACE INTO top15_daily VALUES(?,?,?,?,?,?,?,?,?)',(key,d['total'],d['cash'],d['card'],d['other'],d['count'],int(closed),'csv_transacciones',stamp))
        c.execute('INSERT INTO audit(ts,action,detail) VALUES(?,?,?)',(stamp,'top15_import',json.dumps({'dates':sorted(days),'ignored':ignored,'transactions':sum(d['count'] for d in days.values())})))
    return {'ok':True,'days':len(days),'transactions':sum(d['count'] for d in days.values()),'ignored':ignored,'confirmed_days':[key for key in days if full_days and (date.fromisoformat(key)<now.date() or now.hour>=22)]}

def preview_export(app,text,complete=False,key=None,scope='weekday'):
    days,ignored=parse_transactions(text)
    if len(days)!=1:raise ValueError('Carga el reporte de un solo día. El archivo contiene '+str(len(days))+' fechas con ventas.')
    selected=next(iter(days))
    if key and key!=selected:raise ValueError('La fecha seleccionada no coincide con el archivo.')
    now=app.datetime.now(app.TZ);d=days[selected]
    candidate=dict(d,confirmed=bool(complete and (date.fromisoformat(selected)<now.date() or now.hour>=22)),source='csv_vista_previa',updated_at=now.isoformat())
    result=report(app,selected,scope,candidate)
    result.update(preview=True,ignored=ignored,transactions=d['count'])
    return result

def report(app,key=None,scope='weekday',override=None):
    if scope not in ('weekday','all'):raise ValueError('Tipo de ranking inválido.')
    now=app.datetime.now(app.TZ);selected=date.fromisoformat(key) if key else now.date()
    if selected>now.date():raise ValueError('Selecciona una fecha de hoy o anterior.')
    with app.db() as c:
        history={r['sale_date']:{'date':r['sale_date'],'total':cents(r['total']),'confirmed':True,'source':'historico','cash':None,'card':None,'other':None,'updated_at':None} for r in c.execute('SELECT sale_date,total FROM daily_history WHERE sale_date<=?',(str(now.date()),))}
        # One authoritative record per date. Never add CSV totals to API totals.
        for r in c.execute('SELECT * FROM top15_daily WHERE sale_date<=?',(str(now.date()),)):
            history[r['sale_date']]={'date':r['sale_date'],'total':r['total_cents'],'cash':r['cash_cents'],'card':r['card_cents'],'other':r['other_cents'],'confirmed':bool(r['confirmed']),'source':r['source'],'updated_at':r['updated_at']}
        if not key:
            available=list(history)
            if available:selected=date.fromisoformat(max(available))
        candidate=history.get(str(selected))
        if candidate is None:
            r=c.execute("SELECT COUNT(*) n,COALESCE(SUM(amount),0) total FROM transactions WHERE status='paid' AND substr(ts,1,10)=?",(str(selected),)).fetchone()
            candidate={'date':str(selected),'total':cents(r['total']) if r['n'] else None,'cash':None,'card':None,'other':None,'confirmed':False,'source':'pendiente_csv','updated_at':None}
        if override is not None:candidate=override
        all_baseline=[d for d in history.values() if d['date']!=str(selected) and d['confirmed']]
        weekday_baseline=[d for d in all_baseline if date.fromisoformat(d['date']).weekday()==selected.weekday()]
        baseline=all_baseline if scope=='all' else weekday_baseline
        value=candidate['total'];rank=1+sum(d['total']>value for d in baseline) if value is not None else None
        combined=baseline+[candidate] if value is not None else baseline
        combined.sort(key=lambda d:(-d['total'],d['date']))
        top=[]
        for d in combined[:15]:top.append(dict(d,rank=1+sum(x['total']>d['total'] for x in combined),selected=d['date']==str(selected)))
        record=max((d['total'] for d in baseline),default=0);dates=sorted(history)
        def amounts(d):return {k:(v/100 if k in ('total','cash','card','other') and v is not None else v) for k,v in d.items()}
        return {'date':str(selected),'weekday':app.DAYS_ES[selected.weekday()],'scope':scope,'weekday_rank':1+sum(d['total']>value for d in weekday_baseline) if value is not None else None,'weekday_count':len(weekday_baseline)+(value is not None),'overall_rank':1+sum(d['total']>value for d in all_baseline) if value is not None else None,'overall_count':len(all_baseline)+(value is not None),'candidate':amounts(candidate),'rank':rank,'count':len(baseline)+(value is not None),'top':list(map(amounts,top)),'record':record/100,'record_gap':max(0,record-value)/100 if value is not None else None,'next_gap':min((d['total']-value for d in baseline if d['total']>value),default=0)/100 if value is not None else None,'history_from':dates[0] if dates else None,'history_to':dates[-1] if dates else None,'generated_at':now.isoformat(),'clip_ok':bool(app.CLIP_SYNC_STATE.get('last_ok')),'clip_error':bool(app.CLIP_SYNC_STATE.get('last_error'))}

HTML=r'''<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Coco Pops | Top 15 diario</title><style>
:root{color-scheme:light;--bg:#fff6f9;--panel:#fff;--pink:#d52a78;--gold:#92632b;--text:#492237;--muted:#876879;--green:#9f245d;--line:#f1dce5}*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at top right,#fce2ee,transparent 58%),var(--bg);color:var(--text);font:16px/1.5 'Segoe UI',Arial,sans-serif}.wrap{max-width:1180px;margin:auto;padding:30px 28px 45px}header{display:flex;align-items:center;gap:27px;border-bottom:1px solid var(--line);padding-bottom:23px;margin-bottom:20px}#brand-logo{width:135px;height:88px;object-fit:contain;flex-shrink:0}.brand{font-weight:700;color:var(--pink);font-size:12px;letter-spacing:.14em;text-transform:uppercase}h1{font-size:34px;letter-spacing:-1px;margin:2px 0;font-weight:750;line-height:1.2}h2{font-size:22px;letter-spacing:-.4px;margin:0 0 10px}.sub{color:var(--muted);font-size:14px}#subtitle{font-size:12px;letter-spacing:.07em;margin-top:7px}.header-tag{margin-left:auto;border:1px solid #eecddd;border-radius:99px;padding:8px 15px;color:#a74270;background:#fff9fc;font-size:12px;font-weight:650;white-space:nowrap}.tools{display:flex;gap:12px;flex-wrap:wrap;align-items:end;margin:18px 0 24px;padding:16px;background:#fff;border:1px solid var(--line);border-radius:18px}.tools label{margin:0;display:grid;gap:5px;font-size:12px;color:var(--muted);font-weight:650}.tools a{font-size:12px;align-self:center;margin-left:auto}button,input,select{font:inherit;padding:11px 14px;border:1px solid #e8cedb;border-radius:11px;background:#fff;color:var(--text);min-height:45px}button{cursor:pointer;font-weight:650;transition:background .15s,transform .15s}button:hover{border-color:var(--pink);background:#fff1f7}button:active{transform:translateY(1px)}button:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{outline:3px solid #e9a1c2;outline-offset:3px}button:disabled{opacity:.5;cursor:wait}#download-image,#generate-file,#save-day,.upload-shortcut{background:var(--pink);border-color:var(--pink);color:white;box-shadow:0 4px 12px #c43c7b17}#download-image:hover,#generate-file:hover,#save-day:hover{background:#b91e63}.tools button[onclick*="print"]{display:none}input[type=checkbox]{width:19px;height:19px;min-height:0;vertical-align:middle;accent-color:var(--pink)}input[type=file]{width:100%;max-width:100%;background:#fff9fc;border-style:dashed;border-width:2px;margin:8px 0}input::file-selector-button{font:inherit;border:0;border-radius:7px;background:#f8d9e8;color:#86214e;padding:9px 14px;margin-right:12px;cursor:pointer}.card{padding:24px;background:var(--panel);border:1px solid var(--line);border-radius:21px;margin:18px 0;box-shadow:0 6px 23px #8e365107}.summary-grid{display:grid;grid-template-columns:1.32fr 1fr 1fr;gap:17px;margin:20px 0}.sales-card{padding:25px 27px;border-radius:22px;background:linear-gradient(120deg,#ce307a,#ac225f);color:white;box-shadow:0 12px 24px #b92b6221;min-height:205px}.sales-card .label{color:#fbe1ef}.sales-card .money{font-size:48px;color:white;margin:9px 0 12px;letter-spacing:-1.5px}.sales-card .sub{color:#ffe8f2;font-size:13px}.sales-card #state{font-size:11px;color:#fff1f8;margin-top:10px;display:inline-block;background:#ffffff1e;border-radius:99px;padding:3px 10px}.rank-card{position:relative;display:flex;flex-direction:column;align-items:flex-start;text-align:left;border:1px solid #efd4e1;border-radius:22px;padding:25px 24px;background:white;min-height:205px;box-shadow:0 6px 23px #8e365107}.rank-card .rank-value{font-size:56px;font-weight:800;color:#91224f;line-height:1.15;margin:9px 0 4px;letter-spacing:-2px}.rank-card .sub{font-weight:400}.rank-card.active{border:2px solid #d64788;padding:24px 23px;background:#fffafd}.rank-card.active::after{content:'VIENDO';position:absolute;top:13px;right:14px;font-size:9px;letter-spacing:.08em;color:#b12c68;background:#fbe1ed;padding:3px 7px;border-radius:20px}.label{color:var(--muted);font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase}.money{font-size:30px;font-weight:750;letter-spacing:-.5px}.gold{color:var(--gold)}.pink{color:var(--pink)}.green{color:var(--green)}.hero{display:grid;grid-template-columns:1fr 1fr;gap:28px}.record-card{padding:20px 25px;margin-top:0;background:#fffafc;box-shadow:none}.record-card .money{font-size:26px;margin-top:4px}.record-card #gap{font-weight:650;font-size:15px}.record-card #percent{font-size:12px;margin-top:5px}.bar{height:7px;border-radius:10px;background:#f5dce7;overflow:hidden;margin-top:11px}.bar div{height:100%;background:linear-gradient(90deg,#ed96bd,#cf367b)}.ranking-heading{display:flex;justify-content:space-between;align-items:center;margin:30px 0 13px}.ranking-heading h2{margin:0;font-size:23px}.ranking-heading #count{font-size:12px}.table-wrap{background:#fff;border:1px solid var(--line);border-radius:20px;padding:8px 15px 15px;box-shadow:0 6px 23px #8e365107}table{width:100%;border-collapse:separate;border-spacing:0 5px}th{color:#9b6b80;text-align:left;font-size:10px;letter-spacing:.12em;padding:12px 15px;font-weight:750}td{background:#fff8fb;padding:12px 15px;border-top:1px solid transparent;border-bottom:1px solid transparent}td:first-child{border-radius:10px 0 0 10px;font-weight:800;width:88px;color:#a45978}td:last-child{border-radius:0 10px 10px 0;text-align:right;font-weight:750;white-space:nowrap;font-size:17px}.selected td{background:#fbe0ec;border-color:#edb5d0;color:#922454}.selected td:first-child{border-left:4px solid #d52a78}.first td{color:#986125;background:#fff8ed}.first td:first-child{font-size:21px}.datecell{font-size:14px}.notice{padding:13px 17px;border:1px solid #eed3ad;border-radius:13px;color:#8b5b25;background:#fffbf3;font-size:13px;margin:15px 0}.hidden{display:none!important}a{color:#b02e69;text-decoration:none}a:hover{text-decoration:underline}.login{max-width:470px;margin:10vh auto}small{font-size:12px;color:var(--muted)}.status{white-space:pre-wrap;color:#9d275d;font-size:13px}details summary{cursor:pointer;font-weight:700;list-style-position:inside}details summary small{font-weight:400;margin-left:10px}#upload-details{border:1px dashed #e2acc4;box-shadow:none;background:#fff9fc;margin-top:24px}#upload-details[open] summary{margin-bottom:16px}#upload-panel{padding:3px 0 0;border:0;margin:0;box-shadow:none;background:transparent}#upload-panel h2{display:none}#upload-panel p{font-size:14px}#save-panel{margin:18px 0;padding:16px;border-radius:14px;background:#f9e6ef}#save-panel p{font-size:13px}label{display:block;margin:12px 0}#cutoff,#updated{font-size:11px;margin:8px 3px}#outside{background:#fce9f2;border-color:#ebbbd0;color:#912454;font-weight:700;font-size:15px}#both-ranks{display:none}.report-footer{margin-top:20px}.manage{font-size:13px}#upload-status:empty{display:none}@media(max-width:850px){.summary-grid{grid-template-columns:1.2fr 1fr 1fr}.sales-card{padding:23px 20px}.sales-card .money{font-size:37px}.rank-card{padding:23px 17px}.rank-card.active{padding:22px 16px}.rank-card .rank-value{font-size:48px}.tools{gap:9px}.tools a{margin-left:0}}@media(max-width:640px){.wrap{padding:18px 15px 28px}header{gap:17px;padding-bottom:16px;margin-bottom:15px}#brand-logo{width:95px;height:68px}h1{font-size:26px}.brand{font-size:10px}.header-tag{display:none}#subtitle{font-size:10px}.tools{padding:12px;gap:10px}.tools label{flex:1;min-width:140px}.tools label select,.tools label input{width:100%;font-size:13px}.tools button{font-size:12px;flex:1;white-space:nowrap;padding:10px}.tools a{display:none}.summary-grid{grid-template-columns:1fr 1fr;gap:12px;margin:16px 0}.sales-card{grid-column:1/-1;min-height:160px;padding:20px 23px}.sales-card .money{font-size:44px;margin:6px 0}.rank-card,.rank-card.active{min-height:165px;padding:20px 16px}.rank-card.active{padding:19px 15px}.rank-card .rank-value{font-size:46px}.rank-card .label{font-size:10px;max-width:105px}.rank-card .sub{font-size:12px}.rank-card.active::after{top:9px;right:9px;font-size:8px}.hero{grid-template-columns:1fr;gap:12px}.record-card{padding:17px 20px}.record-card .money{font-size:24px}.record-card #gap{font-size:13px}.ranking-heading{margin-top:24px}.ranking-heading h2{font-size:21px}.table-wrap{padding:5px 7px 10px;border-radius:15px}th{padding:10px 8px}td{padding:12px 8px}.datecell{font-size:12px}td:last-child{font-size:14px}td:first-child{width:45px;font-size:13px}.card{padding:18px}details summary small{display:block;margin-left:20px;font-size:11px}}@media print{.tools,.manage,.login,#upload-details,.header-tag{display:none!important}body{background:white}.wrap{max-width:none}.card,.rank-card{box-shadow:none}.sales-card{-webkit-print-color-adjust:exact;print-color-adjust:exact}table{break-inside:avoid}}
</style></head><body><div class="wrap"><header><img id="brand-logo" src="__OFFICIAL_LOGO__" alt="Coco Pops · Logotipo oficial" width="135" height="88"><div><div class="brand">Fashion Mall · Chihuahua</div><h1>Ventas &amp; ranking</h1><div id="subtitle" class="sub">Los mejores días de la historia</div></div><span class="header-tag">Panel de Dirección</span></header>
<section id="login" class="card login hidden"><h2>Acceso al reporte</h2><p>Ingresa con el PIN de Dirección de tu aplicación de metas.</p><form id="loginform"><label>PIN de Dirección <input id="pin" type="password" inputmode="numeric" autocomplete="current-password" required></label><button>Entrar</button></form><p id="loginerror" role="alert"></p></section>
<main id="main" class="hidden"><div class="tools"><label>Fecha <input type="date" id="day"></label><label>Comparar con <select id="scope"><option value="weekday">Mismo día de la semana</option><option value="all">Todos los días de la historia</option></select></label><button id="reload">Última venta</button><button class="upload-shortcut" onclick="document.getElementById('upload-details').open=true;document.getElementById('upload-panel').scrollIntoView({behavior:'smooth'})">Cargar ventas</button><button id="download-image">Descargar imagen</button><button onclick="window.print()">Imprimir / PDF</button><a href="/admin">Dirección</a></div>
<div id="error" class="notice hidden" role="alert"></div><div id="report"><div class="summary-grid"><section class="sales-card"><div class="label">Venta del día seleccionado</div><div id="total" class="money"></div><div id="breakdown" class="sub"></div><div id="state"></div></section><button id="view-weekday" class="rank-card active"><span class="label">Mismo día de la semana</span><span id="weekday-position" class="rank-value">—</span><span id="weekday-caption" class="sub"></span></button><button id="view-general" class="rank-card"><span class="label">Toda la historia</span><span id="general-position" class="rank-value">—</span><span id="general-caption" class="sub"></span></button></div><div class="card hero record-card"><div><div id="record-label" class="label">Récord anterior del mismo día</div><div id="record" class="money gold"></div></div><div><div id="gap"></div><div class="bar"><div id="progress"></div></div><div id="percent" class="sub"></div></div></div>
<div id="pending" class="notice hidden">Pendiente de reporte completo: el monto disponible puede excluir efectivo o datos no sincronizados. La posición es provisional.</div>
<div class="ranking-heading"><div><h2>Los 15 mejores</h2><span id="rank-label" class="sub"></span><span id="rank" class="hidden"></span><span id="both-ranks" class="hidden"></span></div><span id="count" class="sub"></span></div><div class="table-wrap"><table aria-label="Top 15"><thead><tr><th>LUGAR</th><th>FECHA</th><th style="text-align:right">VENTAS MXN</th></tr></thead><tbody id="ranking"></tbody></table></div><div id="outside" class="card hidden"></div><div id="cutoff" class="sub"></div><div id="updated" class="sub"></div><details id="upload-details" class="card"><summary>Cargar ventas de un día <small>Sube el archivo de Clip y genera tu reporte</small></summary><section class="card" id="upload-panel"><h2>Cargar ventas del día</h2><p>Selecciona el CSV de <b>Transacciones de Clip</b> de un solo día, con efectivo y tarjeta, acumulado desde la apertura. Puedes actualizarlo a mediodía, por la tarde y al cierre.</p><input id="day-file" type="file" accept=".csv,text/csv"><label><input id="day-complete" type="checkbox"> Este es el reporte completo del día ya terminado (cierre).</label><button id="generate-file">Generar Top 15</button><p id="upload-status" class="status" role="status"></p><details id="save-panel" class="hidden"><summary>Guardar o actualizar este día</summary><p>Guarda el acumulado del día con tu PIN de Dirección. Cada actualización reemplaza la venta anterior de esta fecha, sin sumarla. Los cortes intermedios son provisionales; al cierre marca el archivo como completo.</p><label>PIN de Dirección <input id="save-pin" type="password" inputmode="numeric" autocomplete="current-password"></label><button id="save-day">Guardar actualización</button></details><small>Generar el reporte no modifica el historial. Guardar requiere el PIN de Dirección. No se conserva el archivo con transacciones individuales.</small></section></details></div>
<details id="manage" class="card manage hidden"><summary>Actualizar ventas desde Transacciones de Clip</summary><p>Exporta el reporte de Transacciones con efectivo y tarjeta. Selecciona días completos. El importe de cada fecha reemplaza el anterior; no se suma de nuevo a la API.</p><input id="csv" type="file" accept=".csv,text/csv"><label><input type="checkbox" id="complete"> Confirmo que el archivo incluye efectivo y tarjeta de días completos ya cerrados.</label><button id="import">Importar reporte completo</button><p id="importstatus" class="status" role="status"></p><small>Los días aún en curso se conservan como provisionales. El efectivo registrado en terminal no está disponible en la API de transacciones.</small></details></main></div>
<script>
const $=id=>document.getElementById(id),money=v=>v==null?'Sin datos':new Intl.NumberFormat('es-MX',{style:'currency',currency:'MXN'}).format(v);let admin=false;let chosen=new URLSearchParams(location.search).get('fecha')||'';let seq=0;let previewMode=false;let uploadedText='';let uploadedComplete=false;const scope=()=> $('scope').value;
const fmt=s=>new Date(s+'T12:00:00').toLocaleDateString('es-MX',{day:'2-digit',month:'long',year:'numeric'});
let serviceCooldownUntil=0;
async function api(path,body){
 if(Date.now()<serviceCooldownUntil)throw Error('El servicio está temporalmente ocupado. Espera un minuto antes de intentar de nuevo.');
 const r=await fetch(path,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined,cache:'no-store'});
 if(r.status===429){const seconds=Number(r.headers.get('Retry-After'));serviceCooldownUntil=Date.now()+1000*(Number.isFinite(seconds)&&seconds>0?seconds:60);throw Error('Render limitó temporalmente el acceso. Espera un minuto; no vuelvas a cargar el archivo mientras tanto.');}
 const text=await r.text();let d;try{d=JSON.parse(text);}catch(e){throw Error('El servidor no está disponible en este momento. Intenta más tarde.');}
 if(!r.ok)throw Error(d.error||'No fue posible cargar el reporte');return d;
}
function showError(s){$('error').textContent=s;$('error').classList.toggle('hidden',!s);}
function render(d){window.top15Data=d;$('day').value=d.date;$('subtitle').textContent='LOS 15 MEJORES '+(d.scope==='all'?'DÍAS':d.weekday.toUpperCase())+' DE LA HISTORIA';$('total').textContent=money(d.candidate.total);$('rank').textContent=d.rank==null?'Pendiente':'#'+d.rank;$('state').textContent=d.preview?(d.candidate.confirmed?'Reporte completo · sin guardar':'Reporte parcial · sin guardar'):(d.candidate.confirmed?'Cierre confirmado':'Venta provisional');$('rank-label').textContent=d.scope==='all'?'Posición entre todos los días':'Posición del mismo día de la semana';$('record-label').textContent=d.scope==='all'?'Récord anterior entre todos los días':'Récord anterior del mismo día';$('both-ranks').textContent=d.rank==null?'':('Mismo día: #'+d.weekday_rank+' de '+d.weekday_count+' · General: #'+d.overall_rank+' de '+d.overall_count);$('count').textContent=d.count+' fechas comparadas';$('weekday-position').textContent=d.weekday_rank==null?'—':'#'+d.weekday_rank;$('general-position').textContent=d.overall_rank==null?'—':'#'+d.overall_rank;$('weekday-caption').textContent='De '+d.weekday_count+' '+d.weekday.toLowerCase()+' comparados';$('general-caption').textContent='De '+d.overall_count+' días de ventas';$('view-weekday').classList.toggle('active',d.scope!=='all');$('view-general').classList.toggle('active',d.scope==='all');$('breakdown').textContent=d.candidate.cash==null?'Desglose pendiente':'Efectivo '+money(d.candidate.cash)+' · Tarjeta '+money(d.candidate.card)+(d.candidate.other?' · Otros '+money(d.candidate.other):'');$('record').textContent=money(d.record);$('gap').textContent=d.record_gap==null?'Importa el reporte para calcular su posición':d.record_gap>0?'Faltan '+money(d.record_gap)+' para igualar el récord':d.candidate.total>d.record?'¡Nuevo récord histórico!':'Récord igualado';let pct=d.record&&d.candidate.total!=null?d.candidate.total/d.record*100:0;$('progress').style.width=Math.min(100,pct)+'%';$('percent').textContent=pct.toFixed(1)+'% del récord anterior';$('pending').classList.toggle('hidden',d.candidate.confirmed);$('ranking').replaceChildren();for(let row of d.top){let tr=document.createElement('tr');tr.className=row.selected?'selected':row.rank===1?'first':'';for(let val of ['#'+row.rank,fmt(row.date)+(row.selected?' · SELECCIONADO'+(!row.confirmed?' (parcial)':''):''),money(row.total)]){let td=document.createElement('td');td.textContent=val;tr.append(td);}tr.children[1].className='datecell';$('ranking').append(tr);}let outside=d.rank!=null&&!d.top.some(x=>x.selected);$('outside').classList.toggle('hidden',!outside);$('outside').textContent=outside?'Día seleccionado: lugar '+d.rank+' con '+money(d.candidate.total)+(d.candidate.confirmed?'':' (provisional)'):'';$('cutoff').textContent='Histórico cargado: '+(d.history_from?fmt(d.history_from):'sin datos')+' al '+(d.history_to?fmt(d.history_to):'sin datos')+(d.scope==='all'?'. Comparación con todos los cierres.':'. Comparación con cierres del mismo día de la semana.');$('updated').textContent='Consulta: '+new Date(d.generated_at).toLocaleString('es-MX',{timeZone:'America/Chihuahua',hour12:false})+' · Última carga del reporte: '+(d.candidate.updated_at?new Date(d.candidate.updated_at).toLocaleString('es-MX',{timeZone:'America/Chihuahua',hour12:false}):'histórico disponible');}
async function load(){previewMode=false;$('save-panel').classList.add('hidden');let n=++seq;try{let d=await api('/api/top15?'+new URLSearchParams(chosen?{fecha:chosen,tipo:scope()}:{tipo:scope()}));if(n!==seq)return;render(d);showError('');}catch(e){showError(e.message);}}
async function boot(){$('main').classList.remove('hidden');$('login').classList.add('hidden');await load();try{let me=await api('/api/me');admin=!!(me.authenticated&&me.session&&me.session.admin);$('manage').classList.toggle('hidden',!admin);}catch(e){$('manage').classList.add('hidden');}}
$('loginform').onsubmit=async e=>{e.preventDefault();try{await api('/api/admin/login',{pin:$('pin').value});$('pin').value='';await boot();}catch(e){$('loginerror').textContent=e.message;}};$('reload').onclick=()=>{chosen='';history.replaceState(null,'','/top15');load();};$('day').onchange=()=>{chosen=$('day').value;$('upload-status').textContent='Consulta del historial guardado.';history.replaceState(null,'','/top15?'+new URLSearchParams({fecha:chosen}));load();};$('import').onclick=async()=>{let file=$('csv').files[0];if(!file){$('importstatus').textContent='Selecciona un archivo CSV.';return;}if(file.size>9000000){$('importstatus').textContent='El archivo excede 9 MB.';return;}$('import').disabled=true;try{let d=await api('/api/top15/import',{csv_text:await file.text(),complete:$('complete').checked});$('importstatus').textContent='Importadas '+d.transactions+' operaciones en '+d.days+' días. No se duplican importes.';await load();}catch(e){$('importstatus').textContent=e.message;}finally{$('import').disabled=false;} };
async function generateUpload(){
 const file=$('day-file').files[0];if(!file){$('upload-status').textContent='Selecciona el CSV de Transacciones de Clip.';return;}
 if(file.size>9000000){$('upload-status').textContent='El archivo debe ser menor de 9 MB.';return;}
 $('generate-file').disabled=true;const n=++seq;
 try{
  const text=await file.text(),complete=$('day-complete').checked;
  const d=await api('/api/top15/preview',{csv_text:text,complete,scope:scope()});if(n!==seq)return;
  uploadedText=text;uploadedComplete=complete;previewMode=true;chosen=d.date;render(d);showError('');
  $('save-panel').classList.remove('hidden');$('upload-status').textContent='Reporte generado: '+fmt(d.date)+' · '+d.transactions+' operaciones aprobadas · '+d.ignored+' operaciones no aprobadas excluidas. Descarga la imagen o guarda el cierre para futuras consultas.';
 }catch(e){$('upload-status').textContent=e.message;}finally{$('generate-file').disabled=false;}
}
$('generate-file').onclick=generateUpload;
$('scope').onchange=()=>{if(previewMode)generateUpload();else load();};$('view-weekday').onclick=()=>{$('scope').value='weekday';$('scope').onchange();};$('view-general').onclick=()=>{$('scope').value='all';$('scope').onchange();};
$('save-day').onclick=async()=>{
 if(!previewMode||!uploadedText)return;
 $('save-day').disabled=true;
 try{
  const pin=$('save-pin').value;$('save-pin').value='';
  if(pin)await api('/api/admin/login',{pin});
  const complete=$('day-complete').checked;
  const saved=await api('/api/top15/import',{csv_text:uploadedText,complete});
  const closed=saved.confirmed_days.includes(chosen);
  $('upload-status').textContent=(closed?'Cierre guardado.':'Venta provisional guardada.')+' El importe anterior de esta fecha fue reemplazado; no se sumó. Disponible desde cualquier dispositivo.';
  await load();
 }catch(e){$('upload-status').textContent=e.message;}finally{$('save-day').disabled=false;}
};boot();
</script></body></html>'''

EXPORT_JS=r'''<script>
document.getElementById('download-image').onclick=async()=>{
 const d=window.top15Data;if(!d||d.candidate.total==null){showError('Selecciona una fecha con ventas para generar la imagen.');return;}
 const c=document.createElement('canvas');c.width=1600;c.height=1900;const g=c.getContext('2d');
 const white='#4d2039',pink='#cf2b76',gold='#8c5a28',muted='#967085';
 g.fillStyle='#fff4f8';g.fillRect(0,0,1600,1900);
 function txt(x,y,t,size=30,color=white,bold=false,right=false){g.font=(bold?'700 ':'400 ')+size+'px Arial, sans-serif';g.fillStyle=color;g.textAlign=right?'right':'left';g.textBaseline='top';g.fillText(t,x,y);}
 function box(x,y,w,h,color,stroke){g.fillStyle=color;g.beginPath();g.roundRect(x,y,w,h,17);g.fill();if(stroke){g.strokeStyle=stroke;g.lineWidth=2;g.stroke();}}
 const ds=new Date(d.date+'T12:00:00'),when=ds.toLocaleDateString('es-MX',{day:'2-digit',month:'long',year:'numeric'});
 const short=s=>new Date(s+'T12:00:00').toLocaleDateString('es-MX',{day:'2-digit',month:'long',year:'numeric'}).replaceAll(' de ',' ');
 const logo=document.getElementById('brand-logo');try{if(!logo.complete)await logo.decode();g.drawImage(logo,64,30,235,151);}catch(e){showError('El logotipo no terminó de cargar. Intenta descargar otra vez.');return;}txt(340,40,'COCO POPS · FASHION MALL',25,pink,true);txt(340,85,'TOP 15 DE VENTAS',48,white,true);txt(340,149,(d.scope==='all'?'TODOS LOS DÍAS':d.weekday.toUpperCase())+' · RANKING HISTÓRICO',29,muted,true);
 txt(1050,98,d.preview?'REPORTE CARGADO':d.candidate.confirmed?'CIERRE CONFIRMADO':'VENTA PROVISIONAL',25,white,true);txt(1050,139,short(d.date),24,white,true);
 g.fillStyle=pink;g.fillRect(64,211,1472,3);box(64,239,1472,166,'#ffffff');
 txt(91,260,'LUGAR '+d.rank+' · '+(d.scope==='all'?'TODOS LOS DÍAS':d.weekday.toUpperCase())+' EN LA HISTORIA',35,gold,true);txt(91,320,when,32,white,true);txt(1500,304,money(d.candidate.total),55,gold,true,true);
 txt(83,449,'LUGAR',23,muted,true);txt(260,449,'FECHA',23,muted,true);txt(1508,449,'VENTAS MXN',23,muted,true,true);
 d.top.forEach((r,i)=>{const y=493+i*72,selected=r.selected,color=selected||r.rank===1?gold:white;box(64,y,1472,66,selected?'#f8d6e7':i%2?'#fff9fc':'#ffedf5',selected?pink:null);txt(91,y+16,String(r.rank).padStart(2,'0'),31,color,true);txt(260,y+17,short(r.date)+(selected?' · SELECCIONADO':''),30,color,selected);txt(1507,y+13,money(r.total),34,color,true,true);});
 box(64,1610,1472,172,'#f7d9e8',pink);txt(91,1632,when.toUpperCase(),26,'#a22c60',true);txt(91,1676,'LUGAR '+d.rank+(d.preview?' · REPORTE CARGADO':d.candidate.confirmed?' CONFIRMADO':' PROVISIONAL'),38,white,true);txt(1500,1674,money(d.candidate.total),48,white,true,true);
 txt(91,1734,d.candidate.cash==null?'Desglose por forma de pago no disponible':'Efectivo '+money(d.candidate.cash)+'  +  Tarjeta '+money(d.candidate.card)+(d.candidate.other?'  +  Otros '+money(d.candidate.other):''),28,white);
 txt(67,1815,'Mismo día: #'+d.weekday_rank+' de '+d.weekday_count+' · General: #'+d.overall_rank+' de '+d.overall_count+' · MXN',24,white);txt(67,1851,'Consulta: '+new Date(d.generated_at).toLocaleString('es-MX',{timeZone:'America/Chihuahua',hour12:false})+' · Chihuahua',22,muted);
 c.toBlob(blob=>{if(!blob){showError('No fue posible generar la imagen.');return;}const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download='Top_15_'+(d.scope==='all'?'General':d.weekday)+'_'+d.date+'.png';document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);},'image/png');
};
</script>'''
HTML=HTML.replace('__OFFICIAL_LOGO__',BRAND_LOGO_DATA).replace('</body>',EXPORT_JS+'</body>')

def install(app):
    old_init=app.init_db
    def initialize():old_init();setup(app)
    app.init_db=initialize
    original_get=app.Handler.do_GET;original_post=app.Handler.do_POST
    def get(self):
        p=urlparse(self.path)
        if p.path=='/top15':
            raw=HTML.encode();self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw);return
        if p.path=='/api/top15':
            try:return app.json_out(self,report(app,parse_qs(p.query).get('fecha',[None])[0],parse_qs(p.query).get('tipo',['weekday'])[0]))
            except ValueError as e:return app.json_out(self,{'error':str(e)},400)
        return original_get(self)
    def post(self):
        if urlparse(self.path).path=='/api/top15/preview':
            try:
                size=int(self.headers.get('Content-Length','0'))
                if size<=0 or size>10_000_000:raise ValueError('El archivo debe ser menor de 9 MB.')
                body=app.read_json(self)
                return app.json_out(self,preview_export(app,body.get('csv_text',''),body.get('complete') is True,scope=body.get('scope','weekday')))
            except (ValueError,KeyError,TypeError,csv.Error) as e:return app.json_out(self,{'error':str(e)},400)
        if urlparse(self.path).path=='/api/top15/import':
            if not app.auth(self,True):return app.json_out(self,{'error':'Solo Dirección puede importar cierres.'},401)
            try:
                body=app.read_json(self);result=save_export(app,body.get('csv_text',''),body.get('complete') is True)
                # Make the existing Supabase backup durable before acknowledging a write.
                import sys
                connector=sys.modules.get('INICIAR_CON_SUPABASE')
                if connector and not connector.save():return app.json_out(self,{'error':'Datos cargados localmente; el respaldo está pendiente. No vuelvas a importar. Contacta a Dirección.'},503)
                return app.json_out(self,result)
            except (ValueError,KeyError,TypeError) as e:return app.json_out(self,{'error':str(e)},400)
        return original_post(self)
    app.Handler.do_GET=get;app.Handler.do_POST=post
    for field in ('ADMIN_HTML','INDEX_HTML'):
        value=getattr(app,field)
        setattr(app,field,value.replace('<body>','<body><div style="padding:10px 24px"><a href="/top15" style="color:#b61464;font-weight:800">Ver Top 15 diario</a></div>',1))
