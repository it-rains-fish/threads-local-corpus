"""Loopback helper for the HTML entry point. File and stdio remain usable independently."""
from library import *
import threading, secrets, socket, urllib.request, mimetypes, shutil, sys, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote
from concurrent.futures import ThreadPoolExecutor

if 'THREADS_PROXY' not in os.environ:
    try:
        with socket.create_connection(('127.0.0.1',7890),timeout=.3):os.environ['THREADS_PROXY']='http://127.0.0.1:7890'
    except OSError:pass
import public_reader as public

lock=threading.RLock(); task_lock=threading.Lock(); cancel=threading.Event()
status={'running':False,'message':''}

def output():
    with lock,db(True) as c:snapshot(c)

def fetch_media(codes):
    if not codes:return 0,0
    with db(True) as c:
        rows=c.execute('select * from media where file is null and code in ('+','.join('?'*len(codes))+')',codes).fetchall()
    def one(m):
        if cancel.is_set():return 0
        try:
            f=public.download(m['url'],MEDIA,m['code']+'_'+str(m['slot']).zfill(2),m['kind']);error=None
        except Exception as e:f=None;error=type(e).__name__
        with db() as c:c.execute('update media set file=?,error=? where code=? and slot=? and url=?',(f,error,m['code'],m['slot'],m['url']))
        return int(bool(f))
    with ThreadPoolExecutor(max_workers=2) as pool:ok=sum(pool.map(one,rows))
    return ok,len(rows)-ok


def work(opts):
    count=downloads=miss=fail=skipped=0;labels=[];kind=opts['kind'];value=opts.get('value','').strip();limit=min(50,max(1,int(opts.get('limit',5))))
    def summary():return f'已读取 {count} 段，媒体成功 {downloads}、未完成 {miss}，失败 {fail}，跳过 {skipped}'
    try:
        if kind=='user':queue=[value]*limit
        elif kind=='post':queue=[value]
        elif kind=='selection':queue=list(dict.fromkeys(opts['codes']))[:limit]
        else:
            sql={'repair':"select distinct root from posts join media using(code) where file is null",'fill':"select code from posts where body='' and raw is null and length(code)<=20 and not exists(select 1 from meta where k='failed:'||code) order by liked desc",'saved':"select code from posts where saved is not null and raw is null and length(code)<=20 and not exists(select 1 from meta where k='failed:'||code) order by saved desc",'retry':"select code from posts where exists(select 1 from meta where k='failed:'||code)"}[kind]
            with db(True) as c:queue=[r[0] for r in c.execute(sql+' limit ?',(limit,))]
        curkey='cursor:'+value.lower().lstrip('@');cur=None
        if kind=='user' and not opts.get('restart'):
            with db(True) as c:cur=meta(c,curkey) or None
        if not queue:labels.append('当前批次无符合条件的记录')
        for i,target in enumerate(queue):
            if cancel.is_set():break
            status.update(message=f'第 {i+1}/{len(queue)} 项 · '+summary())
            if kind!='user' and len(target)>20 and '://' not in target:
                skipped+=1;labels.append('长链接仅保留原始引用');continue
            if kind not in ('user','post'):
                if not CODE.fullmatch(target):raise ValueError('短码无效')
                with db(True) as c:
                    if not c.execute('select 1 from posts where code=?',(target,)).fetchone():raise ValueError('目标不在本地库')
            try:
                r=public.collect('user' if kind=='user' else 'post',target,cur)
                if not r['groups']:labels.append('未取得公开内容，未确认到底');break
                if r['warnings']:labels.extend(str(w)[:90] for w in r['warnings'][:1])
                codes=[]
                with db() as c:
                    for g in r['groups']:
                        group(c,g,kind=='user');codes.extend(parse(p['link'])[0] for p in g)
                    for k in codes:c.execute('delete from meta where k=?',('failed:'+k,))
                    if kind=='user' and (not r['more'] or r['cursor']):setmeta(c,curkey,(r['cursor'] or '') if r['more'] else '')
                count+=len(codes)
                if opts.get('media',True):
                    n,e=fetch_media(codes);downloads+=n;miss+=e
                if kind=='user':
                    if not r['more']:labels.append('本页未提供更多游标');break
                    if not r['cursor'] or r['cursor']==cur:labels.append('游标中断，未确认完整');break
                    cur=r['cursor']
                    if i==len(queue)-1:labels.append('已保存下一页进度')
            except Exception as e:
                fail+=1;name=type(e).__name__;labels.append(name)
                if name not in ('ThreadsNotFound','ValueError') or kind in ('user','post'):
                    labels.append('已停止本批；可稍后重试');break
                with db() as c:setmeta(c,'failed:'+target,name)
            if i+1<len(queue):cancel.wait(1.5)
    except Exception as e:fail+=1;labels.append(type(e).__name__)
    finally:
        msg=('已暂停 · ' if cancel.is_set() else '本批结束 · ')+summary()+'。'+'；'.join(dict.fromkeys(labels))[:240]
        try:
            with db() as c:event(c,'公开采集',msg)
            if (HERE/'reader.tpl').exists():output()
        finally:status.update(message=msg,running=False);task_lock.release()

def start(x):
    if not task_lock.acquire(False):raise ValueError('已有采集任务在运行')
    cancel.clear();status.update(running=True,message='正在读取公开内容…');threading.Thread(target=work,args=(x,),daemon=True).start()

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def ok(self):return self.headers.get('Host')=='127.0.0.1:18761' and self.headers.get('Origin') in (BASE,'null',None)
    def reply(self,data,code=200,typ='application/json; charset=utf-8',more=None):
        if not isinstance(data,bytes):data=js(data).encode()
        self.send_response(code);self.send_header('Content-Type',typ);self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store');self.send_header('X-Frame-Options','DENY');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Referrer-Policy','no-referrer')
        if self.headers.get('Origin')=='null':
            self.send_header('Access-Control-Allow-Origin','null');self.send_header('Access-Control-Allow-Headers','X-Local-Archive, Content-Type');self.send_header('Access-Control-Allow-Methods','POST, GET, OPTIONS')
        if more:
            for k,v in more.items():self.send_header(k,v)
        self.end_headers();self.wfile.write(data)
    def do_OPTIONS(self):self.reply(b'',200 if self.ok() else 403)
    def do_GET(self):
        if not self.ok():return self.reply({},403)
        if self.path=='/' and self.headers.get('Origin')!='null':return self.reply(ENTRY.read_bytes().replace(b'__RUNTIME__',KEY.encode(),1),typ='text/html; charset=utf-8')
        if self.path=='/ready':return self.reply({'name':'threads-corpus-local'})
        if self.path.startswith('/media/') and self.headers.get('Origin')!='null':
            name=unquote(self.path[7:]);f=(MEDIA/name).resolve()
            if not name or f.parent!=MEDIA.resolve() or not f.is_file():return self.reply({},404)
            size=f.stat().st_size;a=0;b=size-1;rg=re.fullmatch('bytes=(\\d+)-(\\d*)',self.headers.get('Range',''))
            if rg:a=int(rg[1]);b=min(b,int(rg[2] or b))
            if not 0<=a<=b:return self.reply({},416)
            self.send_response(206 if rg else 200);self.send_header('Content-Type',mimetypes.guess_type(name)[0] or 'application/octet-stream');self.send_header('Accept-Ranges','bytes');self.send_header('Content-Length',str(b-a+1));self.send_header('Cross-Origin-Resource-Policy','same-origin')
            if rg:self.send_header('Content-Range',f'bytes {a}-{b}/{size}')
            self.end_headers()
            with f.open('rb') as src:
                src.seek(a);left=b-a+1
                while left:
                    data=src.read(min(left,1<<17))
                    if not data:break
                    self.wfile.write(data);left-=len(data)
            return
        self.reply({},404)
    def do_POST(self):
        if not self.ok() or not secrets.compare_digest(self.headers.get('X-Local-Archive',''),KEY):return self.reply({},403)
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<=n<=(512*1024*1024 if self.path=='/import' else 4*1024*1024):raise ValueError('文件过大，请选择精简的官方 ZIP')
            payload=self.rfile.read(n);x=None if self.path=='/import' else json.loads(payload)
            if self.path=='/state':
                with db(True) as c:return self.reply({'rows':records(c),'stats':stats(c),'job':status})
            if self.path=='/status':
                with db(True) as c:return self.reply({**status,'events':[dict(r) for r in c.execute('select * from events order by id desc limit 5')]})
            if self.path=='/run':start(x);return self.reply(status)
            if self.path=='/pause':cancel.set();return self.reply(status)
            with lock:
                with db() as c:
                    if self.path=='/import':msg=archive(c,io.BytesIO(payload))
                    elif self.path=='/edit':
                        for act in x:edit(c,act)
                        msg='已保存到本机'
                    else:return self.reply({},404)
                output()
            self.reply({'message':msg})
        except (BrokenPipeError,ConnectionResetError):return
        except Exception as e:self.reply({'error':str(e)[:110] if isinstance(e,ValueError) else '操作未完成：'+type(e).__name__},400)

if __name__=='__main__':
    init()
    if '--repair-initial' in sys.argv:
        task_lock.acquire();work({'kind':'repair','limit':10});print(status);raise SystemExit()
    with db() as c:
        KEY=meta(c,'local_key') or secrets.token_urlsafe(32);setmeta(c,'local_key',KEY)
    output()
    try:server=ThreadingHTTPServer(('127.0.0.1',18761),Handler)
    except OSError:print('端口 18761 已被使用。请直接打开 Threads.html。');raise SystemExit(1)
    print('Local HTML:',BASE,flush=True)
    if '--open' in sys.argv:webbrowser.open(BASE)
    try:server.serve_forever()
    except KeyboardInterrupt:server.server_close()
