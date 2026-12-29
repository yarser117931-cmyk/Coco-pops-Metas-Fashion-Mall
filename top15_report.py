"""Public daily ranking; imports retain existing administrative authentication."""
import base64,csv,io,json,os,sqlite3,zlib,hashlib,math
from datetime import date,datetime,timedelta
from decimal import Decimal,InvalidOperation,ROUND_HALF_UP
from urllib.parse import urlparse,parse_qs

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
    return {'ok':True,'days':len(days),'transactions':sum(d['count'] for d in days.values()),'ignored':ignored}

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
            closed=[d['date'] for d in history.values() if d['confirmed']]
            if closed:selected=date.fromisoformat(max(closed))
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
:root{color-scheme:dark;--bg:#100e19;--panel:#211b2d;--pink:#f34fa0;--gold:#dfbd78;--text:#f9f5fa;--muted:#b6acbf;--green:#43df9e}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:17px/1.5 'Segoe UI',Arial,sans-serif}.wrap{max-width:1100px;margin:auto;padding:28px}.brand{font-weight:800;color:var(--pink);letter-spacing:.04em}h1{font-size:clamp(28px,5vw,46px);margin:12px 0 0}.sub{color:var(--muted)}.tools{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:22px 0}button,input,select{font:inherit;padding:10px 14px;border:1px solid #55435d;border-radius:10px;background:#211b2d;color:var(--text)}button{cursor:pointer;background:#56304a}button:hover{border-color:var(--pink)}button:disabled{opacity:.5;cursor:wait}input[type=checkbox]{width:20px;height:20px;vertical-align:middle}input[type=file]{max-width:100%}.card{padding:24px;background:var(--panel);border-radius:18px;margin:16px 0}.hero{display:grid;grid-template-columns:1fr 1fr;gap:20px}.money{font-size:clamp(28px,5vw,46px);font-weight:800}.gold{color:var(--gold)}.pink{color:var(--pink)}.green{color:var(--green)}.label{color:var(--muted);font-size:14px;letter-spacing:.05em;text-transform:uppercase}.bar{height:9px;border-radius:10px;background:#403149;overflow:hidden;margin-top:12px}.bar div{height:100%;background:var(--green)}table{width:100%;border-collapse:separate;border-spacing:0 7px}th{color:var(--muted);text-align:left;font-size:14px;padding:10px}td{background:var(--panel);padding:12px}td:first-child{border-radius:9px 0 0 9px;font-weight:800}td:last-child{border-radius:0 9px 9px 0;text-align:right;font-weight:800;white-space:nowrap}.selected td{background:#164837;color:#c4ffe9}.first td{color:var(--gold)}.notice{padding:14px;border:1px solid #9a7340;border-radius:10px;color:#ffe0ae}.hidden{display:none!important}a{color:#ffb2da}.login{max-width:470px;margin:10vh auto}small{font-size:14px}.status{white-space:pre-wrap}details summary{cursor:pointer;font-weight:700}label{display:block;margin:12px 0}.datecell{font-size:16px}@media(max-width:650px){.wrap{padding:15px}.hero{grid-template-columns:1fr}td{padding:10px 7px}.datecell{font-size:14px}h1{line-height:1.15}.money{font-size:34px}}@media print{.tools,.manage,.login{display:none!important}body{background:white;color:#171020}.card,td{background:#eee8f0!important;color:#171020!important}.selected td{background:#c4eedb!important}.wrap{max-width:none}table{break-inside:avoid}a{color:black}}
</style></head><body><div class="wrap"><header><div class="brand">COCO POPS · FASHION MALL</div><h1>ACTIVACIÓN TOP 15</h1><div id="subtitle" class="sub">Los mejores días de la historia</div></header>
<section id="login" class="card login hidden"><h2>Acceso al reporte</h2><p>Ingresa con el PIN de Dirección de tu aplicación de metas.</p><form id="loginform"><label>PIN de Dirección <input id="pin" type="password" inputmode="numeric" autocomplete="current-password" required></label><button>Entrar</button></form><p id="loginerror" role="alert"></p></section>
<main id="main" class="hidden"><section class="card" id="upload-panel"><h2>Cargar ventas del día</h2><p>Selecciona el CSV de <b>Transacciones de Clip</b> de un solo día, con efectivo y tarjeta. El ranking y la imagen se generan aquí.</p><input id="day-file" type="file" accept=".csv,text/csv"><label><input id="day-complete" type="checkbox"> El archivo incluye todas las ventas de efectivo y tarjeta del día completo.</label><button id="generate-file">Generar Top 15</button><p id="upload-status" class="status" role="status"></p><details id="save-panel" class="hidden"><summary>Guardar este día en el historial</summary><p>Usa el PIN de Dirección de la aplicación para conservar el cierre y consultarlo después desde cualquier dispositivo.</p><label>PIN de Dirección <input id="save-pin" type="password" inputmode="numeric" autocomplete="current-password"></label><button id="save-day">Guardar cierre</button></details><small>Generar el reporte no modifica el historial. Guardar requiere el PIN de Dirección. No se conserva el archivo con transacciones individuales.</small></section><div class="tools"><label>Fecha <input type="date" id="day"></label><label>Comparar con <select id="scope"><option value="weekday">Mismo día de la semana</option><option value="all">Todos los días de la historia</option></select></label><button id="reload">Último cierre</button><button id="download-image">Descargar imagen</button><button onclick="window.print()">Imprimir / PDF</button><a href="/admin">Dirección</a></div>
<div id="error" class="notice hidden" role="alert"></div><div id="report"><div class="card hero"><div><div class="label">Venta del día seleccionado</div><div id="total" class="money"></div><div id="breakdown" class="sub"></div><div id="state"></div></div><div><div id="rank-label" class="label">Posición histórica del mismo día</div><div id="rank" class="money green"></div><div id="count" class="sub"></div><div id="both-ranks" class="gold"></div></div></div>
<div class="card hero"><div><div id="record-label" class="label">Récord anterior del mismo día</div><div id="record" class="money gold"></div></div><div><div id="gap"></div><div class="bar"><div id="progress"></div></div><div id="percent" class="sub"></div></div></div>
<div id="pending" class="notice hidden">Pendiente de reporte completo: el monto disponible puede excluir efectivo o datos no sincronizados. La posición es provisional.</div>
<table aria-label="Top 15"><thead><tr><th>LUGAR</th><th>FECHA</th><th style="text-align:right">VENTAS MXN</th></tr></thead><tbody id="ranking"></tbody></table><div id="outside" class="card hidden"></div><div id="cutoff" class="sub"></div><div id="updated" class="sub"></div></div>
<details id="manage" class="card manage hidden"><summary>Actualizar ventas desde Transacciones de Clip</summary><p>Exporta el reporte de Transacciones con efectivo y tarjeta. Selecciona días completos. El importe de cada fecha reemplaza el anterior; no se suma de nuevo a la API.</p><input id="csv" type="file" accept=".csv,text/csv"><label><input type="checkbox" id="complete"> Confirmo que el archivo incluye efectivo y tarjeta de días completos ya cerrados.</label><button id="import">Importar reporte completo</button><p id="importstatus" class="status" role="status"></p><small>Los días aún en curso se conservan como provisionales. El efectivo registrado en terminal no está disponible en la API de transacciones.</small></details></main></div>
<script>
const $=id=>document.getElementById(id),money=v=>v==null?'Sin datos':new Intl.NumberFormat('es-MX',{style:'currency',currency:'MXN'}).format(v);let admin=false;let chosen=new URLSearchParams(location.search).get('fecha')||'';let seq=0;let previewMode=false;let uploadedText='';let uploadedComplete=false;const scope=()=> $('scope').value;
const fmt=s=>new Date(s+'T12:00:00').toLocaleDateString('es-MX',{day:'2-digit',month:'long',year:'numeric'});
async function api(path,body){let r=await fetch(path,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined,cache:'no-store'});let d=await r.json();if(!r.ok)throw Error(d.error||'No fue posible cargar el reporte');return d;}
function showError(s){$('error').textContent=s;$('error').classList.toggle('hidden',!s);}
function render(d){window.top15Data=d;$('day').value=d.date;$('subtitle').textContent='LOS 15 MEJORES '+(d.scope==='all'?'DÍAS':d.weekday.toUpperCase())+' DE LA HISTORIA';$('total').textContent=money(d.candidate.total);$('rank').textContent=d.rank==null?'Pendiente':'#'+d.rank;$('state').textContent=d.preview?(d.candidate.confirmed?'Reporte completo · sin guardar':'Reporte parcial · sin guardar'):(d.candidate.confirmed?'Cierre confirmado':'Venta provisional');$('rank-label').textContent=d.scope==='all'?'Posición entre todos los días':'Posición del mismo día de la semana';$('record-label').textContent=d.scope==='all'?'Récord anterior entre todos los días':'Récord anterior del mismo día';$('both-ranks').textContent=d.rank==null?'':('Mismo día: #'+d.weekday_rank+' de '+d.weekday_count+' · General: #'+d.overall_rank+' de '+d.overall_count);$('count').textContent=d.count+' fechas comparadas';$('breakdown').textContent=d.candidate.cash==null?'Desglose pendiente':'Efectivo '+money(d.candidate.cash)+' · Tarjeta '+money(d.candidate.card)+(d.candidate.other?' · Otros '+money(d.candidate.other):'');$('record').textContent=money(d.record);$('gap').textContent=d.record_gap==null?'Importa el reporte para calcular su posición':d.record_gap>0?'Faltan '+money(d.record_gap)+' para igualar el récord':d.candidate.total>d.record?'¡Nuevo récord histórico!':'Récord igualado';let pct=d.record&&d.candidate.total!=null?d.candidate.total/d.record*100:0;$('progress').style.width=Math.min(100,pct)+'%';$('percent').textContent=pct.toFixed(1)+'% del récord anterior';$('pending').classList.toggle('hidden',d.candidate.confirmed);$('ranking').replaceChildren();for(let row of d.top){let tr=document.createElement('tr');tr.className=row.selected?'selected':row.rank===1?'first':'';for(let val of ['#'+row.rank,fmt(row.date)+(row.selected?' · SELECCIONADO'+(!row.confirmed?' (parcial)':''):''),money(row.total)]){let td=document.createElement('td');td.textContent=val;tr.append(td);}tr.children[1].className='datecell';$('ranking').append(tr);}let outside=d.rank!=null&&!d.top.some(x=>x.selected);$('outside').classList.toggle('hidden',!outside);$('outside').textContent=outside?'Día seleccionado: lugar '+d.rank+' con '+money(d.candidate.total)+(d.candidate.confirmed?'':' (provisional)'):'';$('cutoff').textContent='Histórico cargado: '+(d.history_from?fmt(d.history_from):'sin datos')+' al '+(d.history_to?fmt(d.history_to):'sin datos')+(d.scope==='all'?'. Comparación con todos los cierres.':'. Comparación con cierres del mismo día de la semana.');$('updated').textContent='Consulta: '+new Date(d.generated_at).toLocaleString('es-MX',{timeZone:'America/Chihuahua',hour12:false})+' · Última carga del reporte: '+(d.candidate.updated_at?new Date(d.candidate.updated_at).toLocaleString('es-MX',{timeZone:'America/Chihuahua',hour12:false}):'histórico disponible');}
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
$('scope').onchange=()=>{if(previewMode)generateUpload();else load();};
$('save-day').onclick=async()=>{
 if(!previewMode||!uploadedText)return;
 if(!uploadedComplete||!window.top15Data.candidate.confirmed){$('upload-status').textContent='Para guardar un cierre confirma que el archivo está completo y espera a que termine el día (22:00, Chihuahua). Puedes descargar su ranking provisional.';return;}
 $('save-day').disabled=true;
 try{
  const pin=$('save-pin').value;$('save-pin').value='';
  if(pin)await api('/api/admin/login',{pin});
  await api('/api/top15/import',{csv_text:uploadedText,complete:true});
  $('upload-status').textContent='Cierre guardado. Ya puedes consultar esta fecha desde cualquier dispositivo.';
  await load();
 }catch(e){$('upload-status').textContent=e.message;}finally{$('save-day').disabled=false;}
};boot();setInterval(()=>{if(!previewMode&&!$('main').classList.contains('hidden'))load();},60000);
</script></body></html>'''

EXPORT_JS=r'''<script>
document.getElementById('download-image').onclick=()=>{
 const d=window.top15Data;if(!d||d.candidate.total==null){showError('Selecciona una fecha con ventas para generar la imagen.');return;}
 const c=document.createElement('canvas');c.width=1600;c.height=1900;const g=c.getContext('2d');
 const white='#f9f7fc',pink='#f32c93',gold='#f4cc73',muted='#b6a8c5';
 g.fillStyle='#090613';g.fillRect(0,0,1600,1900);
 function txt(x,y,t,size=30,color=white,bold=false,right=false){g.font=(bold?'700 ':'400 ')+size+'px Arial, sans-serif';g.fillStyle=color;g.textAlign=right?'right':'left';g.textBaseline='top';g.fillText(t,x,y);}
 function box(x,y,w,h,color,stroke){g.fillStyle=color;g.beginPath();g.roundRect(x,y,w,h,17);g.fill();if(stroke){g.strokeStyle=stroke;g.lineWidth=2;g.stroke();}}
 const ds=new Date(d.date+'T12:00:00'),when=ds.toLocaleDateString('es-MX',{day:'2-digit',month:'long',year:'numeric'});
 const short=s=>new Date(s+'T12:00:00').toLocaleDateString('es-MX',{day:'2-digit',month:'long',year:'numeric'}).replaceAll(' de ',' ');
 txt(64,34,'COCO POPS · FASHION MALL',30,pink,true);txt(64,90,'ACTIVACIÓN TOP 15',51,white,true);txt(64,157,(d.scope==='all'?'TODOS LOS DÍAS':d.weekday.toUpperCase())+' · RANKING HISTÓRICO',29,muted,true);
 txt(1050,98,d.preview?'REPORTE CARGADO':d.candidate.confirmed?'CIERRE CONFIRMADO':'VENTA PROVISIONAL',25,white,true);txt(1050,139,short(d.date),24,white,true);
 g.fillStyle=pink;g.fillRect(64,211,1472,3);box(64,239,1472,166,'#181124');
 txt(91,260,'LUGAR '+d.rank+' · '+(d.scope==='all'?'TODOS LOS DÍAS':d.weekday.toUpperCase())+' EN LA HISTORIA',35,gold,true);txt(91,320,when,32,white,true);txt(1500,304,money(d.candidate.total),55,gold,true,true);
 txt(83,449,'LUGAR',23,muted,true);txt(260,449,'FECHA',23,muted,true);txt(1508,449,'VENTAS MXN',23,muted,true,true);
 d.top.forEach((r,i)=>{const y=493+i*72,selected=r.selected,color=selected||r.rank===1?gold:white;box(64,y,1472,66,selected?'#541d44':i%2?'#110c1b':'#171022',selected?pink:null);txt(91,y+16,String(r.rank).padStart(2,'0'),31,color,true);txt(260,y+17,short(r.date)+(selected?' · SELECCIONADO':''),30,color,selected);txt(1507,y+13,money(r.total),34,color,true,true);});
 box(64,1610,1472,172,'#381a37',pink);txt(91,1632,when.toUpperCase(),26,'#ef92d1',true);txt(91,1676,'LUGAR '+d.rank+(d.preview?' · REPORTE CARGADO':d.candidate.confirmed?' CONFIRMADO':' PROVISIONAL'),38,white,true);txt(1500,1674,money(d.candidate.total),48,white,true,true);
 txt(91,1734,d.candidate.cash==null?'Desglose por forma de pago no disponible':'Efectivo '+money(d.candidate.cash)+'  +  Tarjeta '+money(d.candidate.card)+(d.candidate.other?'  +  Otros '+money(d.candidate.other):''),28,white);
 txt(67,1815,'Mismo día: #'+d.weekday_rank+' de '+d.weekday_count+' · General: #'+d.overall_rank+' de '+d.overall_count+' · MXN',24,white);txt(67,1851,'Consulta: '+new Date(d.generated_at).toLocaleString('es-MX',{timeZone:'America/Chihuahua',hour12:false})+' · Chihuahua',22,muted);
 c.toBlob(blob=>{if(!blob){showError('No fue posible generar la imagen.');return;}const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download='Top_15_'+(d.scope==='all'?'General':d.weekday)+'_'+d.date+'.png';document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);},'image/png');
};
</script>'''
HTML=HTML.replace('</body>',EXPORT_JS+'</body>')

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
