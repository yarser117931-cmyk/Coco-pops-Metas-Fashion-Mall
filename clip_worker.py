"""Own scheduled Clip browser. Emits operational status only, never account data."""
import argparse,base64,csv,io,json,os,re,time,unicodedata,urllib.request,urllib.error
from datetime import date,datetime
from decimal import Decimal,InvalidOperation
from urllib.parse import urlencode,urlparse
from zoneinfo import ZoneInfo

BASE='https://coco-pops-metas-fashion-mall.onrender.com'
AUD='coco-pops-fashion-mall-clip-direct'
TZ=ZoneInfo('America/Chihuahua')
class LoginRequired(Exception):pass
class PortalChanged(Exception):pass
class ExportInvalid(Exception):pass

def norm(s):return re.sub('[^a-z0-9]','',unicodedata.normalize('NFKD',str(s)).encode('ascii','ignore').decode().lower())
def cents(s):
    try:v=Decimal(str(s).replace('$','').replace(',','').strip())
    except InvalidOperation:raise ExportInvalid('invalid_amount')
    if not v.is_finite() or v<0 or v*100!=(v*100).to_integral_value():raise ExportInvalid('invalid_amount')
    return int(v*100)

def local_day(s):
    s=s.strip()
    try:dt=datetime.fromisoformat(s.replace('Z','+00:00'))
    except ValueError:
        for fmt in ('%d/%m/%Y %H:%M:%S','%d/%m/%Y %H:%M','%m/%d/%Y %H:%M:%S','%Y-%m-%d','%d/%m/%Y'):
            try:dt=datetime.strptime(s,fmt);break
            except ValueError:continue
        else:raise ExportInvalid('invalid_date')
    if dt.tzinfo:dt=dt.astimezone(TZ)
    return dt.date().isoformat()

def parse_day_export(raw,key):
    if len(raw)>10_000_000:raise ExportInvalid('export_too_large')
    try:text=raw.decode('utf-8-sig')
    except UnicodeDecodeError:text=raw.decode('latin-1')
    dialect=csv.Sniffer().sniff(text[:5000],delimiters=',;\t')
    rd=csv.DictReader(io.StringIO(text),dialect=dialect)
    headers={norm(h):h for h in (rd.fieldnames or [])}
    def field(names,required=True):
        for name in names:
            if name in headers:return headers[name]
        if required:raise ExportInvalid('unrecognized_export_columns')
    fdate=field(('date','fecha','fechadetransaccion','fechatransaccion'))
    fid=field(('transactionid','id','iddetransaccion','idtransaccion'))
    fstatus=field(('paymentstatus','status','estado','estatus','estadodelpago'))
    fmethod=field(('paymentmethodtype','paymentmethod','metododepago','formadepago','metodo'))
    fbase=field(('baseamount','montobase','importebase','subtotal'),False)
    ftotal=field(('total','totalamount','montototal','monto','amount'),False)
    ftip=field(('tipamount','tip','propina'),False)
    if not fbase and not (ftotal and ftip):raise ExportInvalid('base_amount_not_identified')
    sums=dict(total=0,cash=0,card=0,other=0,count=0,displayed_count=0,rejected_count=0)
    seen={}
    for row in rd:
        if not any(row.values()):continue
        if local_day(row[fdate])!=key:raise ExportInvalid('export_includes_different_dates')
        rid=row[fid].strip()
        if not rid:raise ExportInvalid('missing_transaction_id')
        status=norm(row[fstatus]);approved=status in ('approved','aprobado','aprobada','cobroaprobado','paid','pagado','exitoso')
        fingerprint=(status,row.get(fbase or ftotal),row[fmethod])
        if rid in seen:
            if seen[rid]!=fingerprint:raise ExportInvalid('conflicting_duplicate')
            continue
        seen[rid]=fingerprint;sums['displayed_count']+=1
        if not approved:sums['rejected_count']+=1;continue
        amount=cents(row[fbase]) if fbase else cents(row[ftotal])-cents(row[ftip] or '0')
        if amount<0:raise ExportInvalid('invalid_tip')
        method=norm(row[fmethod]);kind='cash' if 'cash' in method or 'efectivo' in method else 'card' if any(w in method for w in ('card','tarjeta','visa','master','amex','terminalclip','americanexpress')) else 'other'
        sums[kind]+=amount;sums['total']+=amount;sums['count']+=1
    if not sums['count']:raise ExportInvalid('no_approved_transactions')
    return dict(sums,date=key,complete=True,pages=[sums.copy()])

class Server:
    def __init__(self):self.token='';self.until=0
    def identity(self):
        if time.time()<self.until:return self.token
        url=os.environ['ACTIONS_ID_TOKEN_REQUEST_URL']+'&'+urlencode({'audience':AUD})
        req=urllib.request.Request(url,headers={'Authorization':'Bearer '+os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']})
        with urllib.request.urlopen(req,timeout=30) as r:token=json.load(r)['value']
        self.token=token;self.until=time.time()+60;return token
    def call(self,path,body=None):
        data=json.dumps(body,separators=(',',':')).encode() if body is not None else None
        req=urllib.request.Request(BASE+'/api/clip-direct/'+path,data=data,headers={'Authorization':'Bearer '+self.identity(),'Content-Type':'application/json'})
        with urllib.request.urlopen(req,timeout=60) as r:return json.load(r)

def state_for(context,page):
    state=context.storage_state(indexed_db=True)
    # Keep only the merchant's Clip authentication domains.
    allowed=lambda host:host=='clip.mx' or host.endswith('.clip.mx') or host=='payclip.com' or host.endswith('.payclip.com')
    state['cookies']=[c for c in state['cookies'] if allowed(c['domain'].lstrip('.'))]
    state['origins']=[o for o in state['origins'] if allowed(urlparse(o['origin']).hostname or '')]
    session=page.evaluate('({origin:location.origin,values:Object.fromEntries(Object.entries(sessionStorage))})')
    return {'storage':state,'session':session}

def restore_browser(browser,state):
    context=browser.new_context(storage_state=state['storage'] if state else None,viewport={'width':1280,'height':900},locale='es-MX',timezone_id='America/Chihuahua',accept_downloads=True)
    if state and state.get('session'):
        payload=json.dumps(state['session'])
        context.add_init_script('const saved='+payload+';if(location.origin===saved.origin){for(const [k,v] of Object.entries(saved.values)){sessionStorage.setItem(k,v);}}')
    return context

def connect(server,context,page):
    print('Clip connection: opening official portal',flush=True)
    try:page.goto('https://dashboard.clip.mx/',wait_until='domcontentloaded',timeout=90000)
    except Exception as error:
        if 'interrupted by another navigation' not in str(error):raise
        page.wait_for_timeout(1800)
    deadline=time.time()+1500;announced=False
    while time.time()<deadline:
        host=urlparse(page.url).hostname or ''
        if not (host.endswith('.clip.mx') or host.endswith('.payclip.com')):raise LoginRequired('unexpected_login_domain')
        image=base64.b64encode(page.screenshot(type='jpeg',quality=45)).decode()
        response=server.call('frame',{'image':image,'host':host})
        if not announced:print('Clip connection: private browser ready for owner sign-in',flush=True);announced=True
        for cmd in response.get('commands',[]):
            action=cmd['action']
            if action=='click':page.mouse.click(cmd['x'],cmd['y'])
            elif action=='text':page.keyboard.insert_text(cmd['text']);cmd['text']=''
            elif action=='key':page.keyboard.press(cmd['key'])
            elif action=='scroll':page.mouse.wheel(cmd['x'],cmd['y'])
            elif action=='stop':return False
            elif action=='save':
                if host!='dashboard.clip.mx' or re.search('login|authorize|callback',urlparse(page.url).path,re.I):continue
                saved=state_for(context,page);server.call('session',{'state':saved,'renewal':True});return True
        page.wait_for_timeout(1800)
    raise LoginRequired('connection_expired')

def click_visible(locator):
    for i in range(min(locator.count(),20)):
        item=locator.nth(i)
        if item.is_visible():item.click();return True
    return False

def set_exact_date(page,key):
    target=date.fromisoformat(key)
    opened=click_visible(page.get_by_role('button',name=re.compile(r'fecha|date',re.I)))
    if not opened:opened=click_visible(page.get_by_text(re.compile(r'^(Fecha|Date)\s*:',re.I)))
    if not opened:raise PortalChanged('date_filter_unrecognized')
    page.wait_for_timeout(600)
    inputs=page.locator('input[type=date]')
    visible=[inputs.nth(i) for i in range(inputs.count()) if inputs.nth(i).is_visible()]
    if len(visible)>=2:
        for loc in visible[:2]:loc.fill(key);loc.press('Tab')
    else:
        candidates=page.locator('input[placeholder*="DD" i],input[placeholder*="MM" i],input[aria-label*="fecha" i],input[aria-label*="date" i],input[placeholder*="inicio" i],input[placeholder*="fin" i]')
        visible=[candidates.nth(i) for i in range(candidates.count()) if candidates.nth(i).is_visible() and candidates.nth(i).is_editable()]
        if len(visible)<2:raise PortalChanged('date_inputs_unrecognized')
        for loc in visible[:2]:
            placeholder=(loc.get_attribute('placeholder') or '').lower()
            value=target.strftime('%m/%d/%Y' if placeholder.startswith('mm') else '%d/%m/%Y')
            loc.fill(value);loc.press('Tab')
    click_visible(page.get_by_role('button',name=re.compile(r'^(Aplicar|Apply|Guardar|Aceptar|Buscar)$',re.I)))
    page.wait_for_timeout(1200)
    page.keyboard.press('Escape')

def export_day(page,key):
    page.goto('https://dashboard.clip.mx/movements',wait_until='domcontentloaded',timeout=90000)
    page.wait_for_timeout(2500)
    if urlparse(page.url).hostname!='dashboard.clip.mx' or re.search('/login|/authorize',page.url,re.I):raise LoginRequired('login_required')
    # Select sales, never deposits. If the site changed, fail closed.
    if not click_visible(page.get_by_role('tab',name=re.compile(r'^(Ventas|Sales)$',re.I))):
        if not click_visible(page.get_by_text(re.compile(r'^(Ventas|Sales)$',re.I))):raise PortalChanged('sales_tab_unrecognized')
    set_exact_date(page,key)
    if not click_visible(page.get_by_role('button',name=re.compile(r'descargar.*reporte|download.*report',re.I))):raise PortalChanged('download_button_unrecognized')
    click_visible(page.get_by_role('radio',name=re.compile('CSV',re.I))) or click_visible(page.get_by_text(re.compile('^CSV$',re.I)))
    with page.expect_download(timeout=90000) as event:
        if not click_visible(page.get_by_role('button',name=re.compile(r'^(Descargar|Download)$',re.I))):raise PortalChanged('download_confirmation_unrecognized')
    download=event.value
    if download.failure():raise ExportInvalid('download_failed')
    filename=download.suggested_filename
    # Clip's filtered export name contains the full start/end dates.
    if not filename.lower().endswith('.csv') or filename.count(key)<2:raise ExportInvalid('export_date_range_not_verified')
    path=download.path()
    try:return parse_day_export(path.read_bytes(),key)
    finally:path.unlink(missing_ok=True)

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--mode',choices=['sync','connect'],default='sync');args=parser.parse_args()
    server=Server();stage='config'
    try:
        config=server.call('config')
        stage='browser_start'
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True)
            context=restore_browser(browser,config['session']);page=context.new_page()
            if args.mode=='connect':
                stage='interactive_connection'
                if not connect(server,context,page):return
                config=server.call('config')
                check=export_day(page,config['check_date'])
                expected=config['expected']
                if not expected or any(check[k]!=expected[k] for k in ('total','cash','card','other')):
                    server.call('verification',{'ok':False,'date':config['check_date']});raise ExportInvalid('source_verification_failed')
                server.call('verification',{'ok':True,'date':config['check_date']})
                server.call('session',{'state':state_for(context,page)})
                print('Clip source verification succeeded. No financial data written to logs.')
            elif not config['session'] or not config['verified']:raise LoginRequired('login_required')
            for key in config['dates']:
                daily=export_day(page,key)
                response=server.call('result',{'daily':daily,'state':state_for(context,page)})
                if not response.get('ok'):raise ExportInvalid('server_rejected_export')
                print('Daily close published:',key)
            context.close();browser.close()
    except Exception as error:
        code='login_required' if isinstance(error,LoginRequired) else 'portal_changed' if isinstance(error,PortalChanged) else 'export_invalid' if isinstance(error,ExportInvalid) else 'worker_failed'
        try:server.call('error',{'code':code})
        except Exception:pass
        # No exception text/traceback: browser libraries can embed credentials in URLs.
        print('Clip sync stopped safely:',code,'stage='+stage,'type='+type(error).__name__)
        if isinstance(error,urllib.error.HTTPError):print('HTTP status:',error.code)
        network=re.search(r'net::[A-Z_]+',str(error))
        if network:print('Browser network status:',network.group(0))
        if 'interrupted by another navigation' in str(error):print('Browser status: navigation_interrupted')
        if isinstance(error,PortalChanged):print('UI component requiring review:',str(error))
        raise SystemExit(1)

if __name__=='__main__':main()
