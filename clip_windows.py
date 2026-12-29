"""Coco Pops' own Windows connector. No Clip password is collected by this app."""
import argparse,base64,csv,ctypes,http.cookiejar,io,json,os,shutil,subprocess,sys,tempfile,threading,time,urllib.request,urllib.error
from pathlib import Path
from datetime import datetime
from xml.sax.saxutils import escape
from clip_worker import BASE,export_day,restore_browser,state_for,LoginRequired,PortalChanged,ExportInvalid

FOLDER=Path(os.getenv('LOCALAPPDATA',str(Path.home())))/'CocoPopsClip'
TASK='CocoPopsClipCierre'
class Blob(ctypes.Structure):_fields_=[('cbData',ctypes.c_ulong),('pbData',ctypes.POINTER(ctypes.c_ubyte))]

def protect(data,decrypt=False):
    if sys.platform!='win32':raise RuntimeError('Este programa requiere Windows')
    buffer=ctypes.create_string_buffer(data);source=Blob(len(data),ctypes.cast(buffer,ctypes.POINTER(ctypes.c_ubyte)));target=Blob()
    function=ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    function.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_ulong,ctypes.POINTER(Blob)]
    function.restype=ctypes.c_int
    if not function(ctypes.byref(source),None,None,None,None,1,ctypes.byref(target)):raise ctypes.WinError()
    try:return ctypes.string_at(target.pbData,target.cbData)
    finally:
        free=ctypes.windll.kernel32.LocalFree;free.argtypes=[ctypes.c_void_p];free.restype=ctypes.c_void_p;free(ctypes.cast(target.pbData,ctypes.c_void_p))

def save(data):
    FOLDER.mkdir(parents=True,exist_ok=True)
    raw=protect(json.dumps(data,separators=(',',':')).encode())
    temp=FOLDER/'connection.tmp';temp.write_bytes(raw);temp.replace(FOLDER/'connection.bin')

def load():
    path=FOLDER/'connection.bin'
    return json.loads(protect(path.read_bytes(),True)) if path.exists() else None

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

def request(path,body=None,token=None,opener=None):
    headers={'Content-Type':'application/json'}
    if token:headers['Authorization']='Bearer '+token
    data=json.dumps(body,separators=(',',':')).encode() if body is not None else None
    req=urllib.request.Request(BASE+path,data=data,headers=headers)
    opener=opener or urllib.request.build_opener(NoRedirect())
    for attempt in range(3):
        try:
            with opener.open(req,timeout=70) as r:return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (502,503,504) and attempt<2:time.sleep(5);continue
            raise
        except urllib.error.URLError:
            if attempt==2:raise
            time.sleep(5)

class DeviceServer:
    def __init__(self,token):self.token=token
    def call(self,path,body=None):return request('/api/clip-device/'+path,body,self.token)

def pair(pin):
    jar=http.cookiejar.CookieJar();opener=urllib.request.build_opener(NoRedirect(),urllib.request.HTTPCookieProcessor(jar))
    request('/api/admin/login',{'pin':pin},opener=opener)
    reply=request('/api/admin/clip-device/register',{},opener=opener)
    return {'token':reply['token'],'state':None}

def command(args):
    return subprocess.run(args,capture_output=True,text=True,creationflags=0x08000000,check=True)

def install_task():
    executable=FOLDER/'CocoPopsClipWindows.exe'
    if not getattr(sys,'frozen',False):raise RuntimeError('Utiliza el programa compilado para instalar el horario')
    if Path(sys.executable).resolve()!=executable.resolve():shutil.copy2(sys.executable,executable)
    result=command(['whoami','/user','/fo','csv','/nh'])
    sid=next(csv.reader(io.StringIO(result.stdout.strip())))[1]
    if not sid.startswith('S-1-'):raise RuntimeError('No se pudo identificar la sesión de Windows')
    boundary=datetime.now().strftime('%Y-%m-%d')+'T23:15:00'
    xml=f'''<?xml version="1.0" encoding="UTF-16"?><Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><RegistrationInfo><Description>Actualiza el Top 15 de Coco Pops desde Clip con efectivo y tarjeta.</Description></RegistrationInfo><Triggers><CalendarTrigger><StartBoundary>{boundary}</StartBoundary><Enabled>true</Enabled><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger><LogonTrigger><Enabled>true</Enabled><UserId>{escape(sid)}</UserId></LogonTrigger></Triggers><Principals><Principal id="Author"><UserId>{escape(sid)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals><Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable><Enabled>true</Enabled><ExecutionTimeLimit>PT25M</ExecutionTimeLimit></Settings><Actions Context="Author"><Exec><Command>{escape(str(executable))}</Command><Arguments>--sync</Arguments><WorkingDirectory>{escape(str(FOLDER))}</WorkingDirectory></Exec></Actions></Task>'''
    with tempfile.TemporaryDirectory() as directory:
        path=Path(directory)/'task.xml';path.write_text(xml,encoding='utf-16')
        command(['schtasks','/Create','/TN',TASK,'/XML',str(path),'/F'])

def open_browser(p,state):
    # An installed local browser on the owner's own network. No proxies or spoofing.
    for channel in ('msedge','chrome'):
        try:browser=p.chromium.launch(channel=channel,headless=False);return browser,restore_browser(browser,state)
        except Exception:continue
    raise RuntimeError('No se encontró Edge o Chrome instalado')

def diagnose(error):
    if isinstance(error,LoginRequired):return 'login_required','Clip necesita que vuelvas a iniciar sesión en este programa.'
    if isinstance(error,PortalChanged):return 'portal_changed','La página de Clip cambió o no se pudo seleccionar el reporte completo. No se modificó el último cierre.'
    if isinstance(error,ExportInvalid):return 'export_invalid','La descarga no pasó la verificación de fecha, efectivo y tarjeta. No se publicó un cierre incompleto.'
    if isinstance(error,urllib.error.HTTPError) and error.code==401:return 'connection_failed','El PIN o la vinculación del equipo no son válidos.'
    return 'connection_failed','No se pudo completar la conexión. Revisa internet y vuelve a abrir el programa.'

def sync_data(data,interactive=None):
    server=DeviceServer(data['token']);config=server.call('config')
    if not interactive:
        if not config['verified'] or not data.get('state'):raise LoginRequired('missing_session')
        if not config['dates']:return server
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser,context=open_browser(p,data.get('state'));page=context.new_page()
        try:
            if interactive:
                interactive.note('Se abrió el navegador. Inicia sesión directamente en Clip. Después pulsa «Ya inicié sesión».')
                try:page.goto('https://dashboard.clip.mx/',wait_until='domcontentloaded',timeout=90000)
                except Exception as error:
                    if 'interrupted by another navigation' not in str(error):raise
                interactive.enable_verify(True)
                deadline=time.time()+1800
                while not interactive.ready.is_set():
                    if time.time()>deadline:raise LoginRequired('expired')
                    if page.is_closed():raise LoginRequired('closed')
                    page.wait_for_timeout(500)
                interactive.enable_verify(False);interactive.note('Verificando descarga completa de efectivo y tarjeta…')
                data['state']=state_for(context,page);save(data)
                check=export_day(page,config['check_date']);expected=config['expected']
                if not expected or any(check[k]!=expected[k] for k in ('total','cash','card','other')):raise ExportInvalid('control_mismatch')
                server.call('verify',{'daily':check});data['state']=state_for(context,page);save(data)
            elif not config['verified'] or not data.get('state'):raise LoginRequired('missing_session')
            for key in config['dates']:
                daily=export_day(page,key);result=server.call('result',{'daily':daily})
                if not result.get('ok'):raise ExportInvalid('rejected')
                data['state']=state_for(context,page);save(data)
            data['state']=state_for(context,page);save(data)
        finally:context.close();browser.close()
    return server

def record(message):
    FOLDER.mkdir(parents=True,exist_ok=True)
    # Fixed operational text only: never exceptions, URLs, exports or tokens.
    (FOLDER/'estado.txt').write_text(datetime.now().isoformat(timespec='seconds')+'\n'+message,encoding='utf-8')

def background():
    data=None
    try:
        data=load()
        if not data:return 1
        with Operation():sync_data(data)
        record('Revisión automática completada.');return 0
    except Exception as error:
        if isinstance(error,Busy):return 0
        code,message=diagnose(error);record(message)
        try:
            if data:DeviceServer(data['token']).call('error',{'code':code})
        except Exception:pass
        return 1

class Busy(Exception):pass
class Operation:
    def __enter__(self):
        self.kernel=ctypes.windll.kernel32
        self.kernel.CreateMutexW.restype=ctypes.c_void_p;self.kernel.CreateMutexW.argtypes=[ctypes.c_void_p,ctypes.c_int,ctypes.c_wchar_p]
        self.kernel.CloseHandle.argtypes=[ctypes.c_void_p];self.kernel.ReleaseMutex.argtypes=[ctypes.c_void_p]
        self.handle=self.kernel.CreateMutexW(None,True,'Local\\CocoPopsClipConnector')
        if not self.handle:raise ctypes.WinError()
        if self.kernel.GetLastError()==183:
            self.kernel.CloseHandle(self.handle);raise Busy('Otra revisión está en curso')
        return self
    def __exit__(self,*args):self.kernel.ReleaseMutex(self.handle);self.kernel.CloseHandle(self.handle)

class Window:
    def __init__(self):
        import tkinter as tk
        from tkinter import ttk,messagebox
        self.tk=tk;self.box=messagebox;self.ready=threading.Event();self.root=tk.Tk();self.root.title('Coco Pops · Conectar Clip');self.root.geometry('680x540');self.root.configure(bg='#100e19')
        tk.Label(self.root,text='COCO POPS · FASHION MALL',fg='#f34fa0',bg='#100e19',font=('Segoe UI',18,'bold')).pack(pady=(24,10))
        tk.Label(self.root,text='Actualización automática del Top 15',fg='white',bg='#100e19',font=('Segoe UI',15,'bold')).pack()
        tk.Label(self.root,text='Inicia sesión en Clip desde Edge. Tu contraseña se escribe\núnicamente en la página oficial de Clip.',fg='#d1c6d9',bg='#100e19',font=('Segoe UI',11)).pack(pady=14)
        tk.Label(self.root,text='PIN de Dirección de la aplicación Coco Pops',fg='white',bg='#100e19').pack()
        self.pin=tk.Entry(self.root,show='*',font=('Segoe UI',15),justify='center');self.pin.pack(pady=8)
        self.start=tk.Button(self.root,text='Conectar Clip',command=self.begin,bg='#a42669',fg='white',font=('Segoe UI',12,'bold'));self.start.pack(pady=5)
        self.verify=tk.Button(self.root,text='Ya inicié sesión: verificar y activar',command=self.ready.set,state='disabled',font=('Segoe UI',11,'bold'));self.verify.pack(pady=8)
        self.status=tk.StringVar(value='La activación se completa después de verificar las ventas.')
        tk.Label(self.root,textvariable=self.status,fg='#f4cc73',bg='#100e19',font=('Segoe UI',11),wraplength=610).pack(pady=14)
        tk.Label(self.root,text='Se programará una revisión diaria a las 23:15. Mantén la computadora\nencendida, con internet y tu sesión de Windows iniciada.',fg='#c3b5cd',bg='#100e19',font=('Segoe UI',10)).pack(pady=8)
        tk.Button(self.root,text='Desactivar revisión diaria',command=self.disable).pack(pady=8)
    def note(self,text):self.root.after(0,self.status.set,text)
    def enable_verify(self,enabled):self.root.after(0,lambda:self.verify.configure(state='normal' if enabled else 'disabled'))
    def begin(self):
        pin=self.pin.get();self.pin.delete(0,'end');self.start.configure(state='disabled');self.ready.clear();threading.Thread(target=self.work,args=(pin,),daemon=True).start()
    def disable(self):
        try:
            with Operation():
                data=load()
                if data:DeviceServer(data['token']).call('revoke',{})
                try:command(['schtasks','/Delete','/TN',TASK,'/F'])
                except subprocess.CalledProcessError:pass
                (FOLDER/'connection.bin').unlink(missing_ok=True)
            self.note('Revisión diaria desactivada. Este equipo quedó desvinculado.')
        except Exception:self.note('No se pudo desactivar. Comprueba que no haya una revisión en curso.')
    def work(self,pin):
        data=None
        try:
            self.note('Vinculando esta computadora…')
            data=load()
            if not data:
                if not pin.isdigit():raise ValueError('PIN requerido')
                data=pair(pin);save(data)
            pin=''
            with Operation():sync_data(data,self);install_task()
            record('Conexión verificada y revisión diaria programada.')
            self.note('Conexión verificada. Actualización diaria activada a las 23:15. Ya puedes cerrar el programa.')
        except Exception as error:
            code,message=diagnose(error);record(message);self.note(message)
            if data:
                try:DeviceServer(data['token']).call('error',{'code':code})
                except Exception:pass
        finally:self.enable_verify(False);self.root.after(0,lambda:self.start.configure(state='normal'))
    def run(self):self.root.mainloop()

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--sync',action='store_true');parser.add_argument('--self-test',action='store_true');args=parser.parse_args()
    if sys.platform!='win32':return 2
    if args.self_test:
        try:
            sample=b'Coco Pops synthetic test';assert protect(protect(sample),True)==sample
            with Operation():pass
            import tkinter,playwright.sync_api
            with playwright.sync_api.sync_playwright() as p:
                browser=None
                for channel in ('msedge','chrome'):
                    try:browser=p.chromium.launch(channel=channel,headless=True);break
                    except Exception:continue
                if browser is None:return 1
                page=browser.new_page();page.set_content('<title>Coco Pops local test</title>');assert page.title()=='Coco Pops local test';browser.close()
            return 0
        except Exception:return 1
    if args.sync:return background()
    Window().run();return 0

if __name__=='__main__':raise SystemExit(main())
