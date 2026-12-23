"""Local corpus. No credentials, account sessions, or network in this module."""
import contextlib, datetime as dt, hashlib, io, json, os, re, sqlite3, time, zipfile
from pathlib import Path
from urllib.parse import urlsplit

HERE=Path(__file__).resolve().parent
ROOT=HERE
HOME=HERE/'private'
DB=HOME/'corpus.sqlite3'
MEDIA=HOME/'media'
ENTRY=ROOT/'Threads.html'
BASE='http://127.0.0.1:18761'
CODE=re.compile('[A-Za-z0-9_-]{5,64}')
HOSTS={'threads.com','www.threads.com','threads.net','www.threads.net'}

def parse(url):
    u=urlsplit(url or '')
    m=re.fullmatch(r'/(?:@([\w.]+)/post|t)/([\w-]{5,64})(?:/media)?/?',u.path,re.ASCII)
    if u.scheme!='https' or u.netloc not in HOSTS or not m: raise ValueError('无法识别的 Threads 链接')
    return m[2],m[1] or '',u._replace(query='',fragment='').geturl()

def clean(s):
    if not isinstance(s,str):return ''
    try:return s.encode('latin1').decode('utf8')
    except UnicodeError:return s

def js(x):return json.dumps(x,ensure_ascii=False,separators=(',',':'))
def now():return int(time.time())
def stamp(x):
    if isinstance(x,(int,float)) and 0<x<100000000000:return int(x)
    if isinstance(x,str):
        try:return int(dt.datetime.fromisoformat(x.replace('Z','+00:00')).timestamp())
        except ValueError:pass
    return None

@contextlib.contextmanager
def db(read=False):
    if read:
        c=sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=15)
        c.execute('pragma query_only=on')
    else:
        HOME.mkdir(mode=0o700,parents=True,exist_ok=True);MEDIA.mkdir(mode=0o700,exist_ok=True)
        c=sqlite3.connect(DB,timeout=15)
    c.row_factory=sqlite3.Row
    try:
        with c:yield c
    finally:c.close()

def init():
    with db() as c:
        c.executescript('''pragma journal_mode=WAL;
        create table if not exists posts(code text primary key,root text not null,pos integer default 0,url text,author text default '',body text default '',published integer,saved integer,liked integer,oldsave integer,oldlike integer,profile integer default 0,added integer,likes integer,replies integer,reposts integer,updated integer,star integer default 0,seen integer default 0,later integer default 0,raw text);
        create index if not exists rootIdx on posts(root,pos);
        create table if not exists tags(code text,tag text,primary key(code,tag));
        create table if not exists marks(id integer primary key,code text,start integer,end integer,quote text,note text,created integer);
        create index if not exists markPost on marks(code);
        create table if not exists media(code text,slot integer,kind text,url text,file text,error text,primary key(code,slot));
        create table if not exists meta(k text primary key,v text);
        create table if not exists events(id integer primary key,ts integer,src text,detail text);
        create table if not exists versions(code text,ts integer,body text,unique(code,body));
        create virtual table if not exists idx using fts5(code UNINDEXED,body,tokenize='trigram');
        create trigger if not exists pnew after insert on posts when new.body!='' begin insert into idx(code,body) values(new.code,new.body);end;
        create trigger if not exists pchange after update of body on posts when new.body!=old.body begin
        insert or ignore into versions select old.code,strftime('%s','now'),old.body where old.body!='';
        delete from idx where code=old.code; insert into idx(code,body) select new.code,new.body where new.body!='';end;''')
        os.chmod(DB,0o600)

def event(c,src,detail):c.execute('insert into events(ts,src,detail) values(?,?,?)',(now(),src,detail[:400]))
def meta(c,k,default=''):
    x=c.execute('select v from meta where k=?',(k,)).fetchone();return x[0] if x else default
def setmeta(c,k,v):c.execute('insert or replace into meta values(?,?)',(k,v))

def seed(c,url,text='',author=''):
    code,name,url=parse(url)
    c.execute('''insert into posts(code,root,url,author,body,added) values(?,?,?,?,?,?) on conflict(code) do update set
    author=case when posts.author='' then excluded.author else posts.author end,
    body=case when posts.body='' then excluded.body else posts.body end,
    url=case when instr(excluded.url,'/@')>0 then excluded.url else posts.url end''',(code,code,url,name or author,text,now()))
    return code

def archive(c,source):
    # Read two allowlisted members in memory. Never extract the account archive.
    report=[]
    with zipfile.ZipFile(source) as z:
        for kind in ('saved','liked'):
            name=kind+'_threads.json'; files=[f for f in z.infolist() if f.filename in (name,'threads/'+name) or f.filename.endswith('/threads/'+name) and 'messages' not in f.filename.split('/')]
            if not files:continue
            if len(files)!=1 or files[0].file_size>64*1024*1024:raise ValueError('重复或过大的 Threads 数据文件')
            b=z.read(files[0]); key='last_v2_'+kind; digest=hashlib.sha256(b).hexdigest()
            data=json.loads(b.decode('utf-8-sig'))
            if kind=='liked':data=data['text_post_app_media_likes']
            if not isinstance(data,list):raise ValueError('导出包结构不匹配')
            if meta(c,key)==digest:
                report.append(f'{kind}：相同快照，未重复导入');continue
            items={};skipped=0
            for x in data:
                try:
                    if kind=='saved':
                        v={r.get('label'):r for r in x['label_values']};u=v['URL']; rows=[(u.get('href') or u['value'],clean(v.get('Caption',{}).get('value')),x.get('timestamp'))]
                    else:rows=[(j['href'],'',j.get('timestamp')) for j in x['string_list_data']]
                    if not rows:skipped+=1
                    for url,body,t in rows:
                        code,_,url=parse(url);items[code]=(url,body,stamp(t))
                except (ValueError,KeyError,TypeError,AttributeError):skipped+=1
            if not items:raise ValueError('列表为空或字段不匹配，原库未变')
            old='oldsave' if kind=='saved' else 'oldlike'
            old_codes={row[0] for row in c.execute(f'select code from posts where {kind} is not null')}
            if not skipped:c.execute(f'update posts set {old}={kind},{kind}=NULL where {kind} is not null')
            for code,(url,body,t) in items.items():
                seed(c,url,body);c.execute(f'update posts set {kind}=?,{old}=null where code=?',(t or 0,code))
                if body:c.execute('insert or ignore into versions values(?,?,?)',(code,t,body))
            setmeta(c,key,digest)
            report.append(f'{kind}：{len(items)} 条，新增 {len(items.keys()-old_codes)}，跳过 {skipped}，'+('保留旧状态' if skipped else f'转历史 {len(old_codes-items.keys())}'))
    if not report:raise ValueError('未找到 Threads 收藏或点赞。请选择官方 JSON 格式备份 ZIP。')
    msg='；'.join(report);event(c,'导入',msg);return msg

def group(c,parts,profile=False):
    if not parts:return
    head=parts[0];root=parse(head['link'])[0];author=head.get('author') or {}
    old=c.execute('select root,pos from posts where code=?',(root,)).fetchone()
    offset=0
    if old and old[0]!=root:root,offset=old
    for n,p in enumerate(parts):
        a=p.get('author') or {};s=p.get('stats') or {}
        if n and (not a.get('id') or a['id']!=author.get('id')):continue
        code=seed(c,p['link'],p.get('text') or '',a.get('username') or '')
        if code!=root:c.execute('update posts set root=?,pos=pos+? where root=? and code!=?',(root,n+offset,code,code))
        c.execute('''update posts set root=?,pos=?,profile=max(profile,?),published=coalesce(?,published),
        body=coalesce(nullif(?,''),body),likes=?,replies=?,reposts=?,updated=?,raw=? where code=?''',
        (root,n+offset,int(profile),stamp(p.get('published_at')),p.get('text'),None if p.get('is_like_count_hidden') else s.get('like_count'),s.get('reply_count'),s.get('repost_count'),now(),js(p),code))
        m=p.get('media') or {}
        for i,x in enumerate(m.get('items') or ([m] if m else []),1):
            kind='video' if x.get('video') else 'image';url=x.get(kind)
            if not isinstance(url,str):continue
            c.execute('''insert into media(code,slot,kind,url) values(?,?,?,?) on conflict(code,slot) do update set url=excluded.url,kind=excluded.kind,
            file=case when excluded.kind=media.kind then media.file else null end,error=null''',(code,i,kind,url))

def migrate(c):
    if meta(c,'migrated'):return
    wall=(ROOT/'本地收藏墙/index.html').read_text()
    def script(key):return json.loads(re.search(key+r'>(.*?)</script>',wall,re.S)[1])
    authors=script('id="archive-authors"');tags=json.loads((ROOT/'本地收藏墙/标签数据/threads-tags.json').read_text())
    for r in script('data-threads-saved'):
        k=parse(r['url'])[0];seed(c,r['url'],r['text'],authors.get(k,''));c.execute('update posts set saved=? where code=?',(r['ts'],k))
        c.executemany('insert or ignore into tags values(?,?)',[(k,t) for t in tags.get(k,[]) if t!='待归类'])
    for g in json.loads((ROOT/'本地工具/threads-scraper-master/threads_all.json').read_text()):group(c,g['posts'],True)
    setmeta(c,'migrated','yes')

def stats(c):
    counts=dict(c.execute('''select count(*) total,count(distinct root) threads,count(saved) saved,count(liked) liked,count(oldsave) oldsave,count(oldlike) oldlike,
    sum(saved is not null and liked is not null) both,sum(body!='') texts,sum(body='') pending,count(published) dated,count(likes) counted,sum(profile) profile,sum(star) starred,
    (select count(distinct code) from tags) tagged,(select count(*) from marks) marks,(select count(*) from media) slots,(select count(file) from media) files from posts''').fetchone())
    return counts

FIELDS='code,root,pos,url,author,body,published,saved,liked,oldsave,oldlike,profile,added,likes,replies,reposts,updated,star,seen,later'
def records(c,roots=None):
    args=tuple(roots or []);clause=''
    if roots is not None:
        if not args:return []
        clause=' where root in ('+','.join('?'*len(args))+')'
    result={r['code']:dict(r,tags=[],marks=[],media=[]) for r in c.execute('select '+FIELDS+' from posts'+clause+' order by root,pos,code',args)}
    sub=' where code in (select code from posts'+clause+')' if clause else ''
    for r in c.execute('select * from tags'+sub+' order by tag',args):result[r['code']]['tags'].append(r['tag'])
    for r in c.execute('select * from marks'+sub+' order by start',args):result[r['code']]['marks'].append(dict(r))
    for r in c.execute('select code,slot,kind,file,error from media'+sub+' order by slot',args):result[r['code']]['media'].append(dict(r))
    return list(result.values())

def edit(c,x):
    action=x['op'];codes=list(dict.fromkeys(x.get('codes') or [x.get('code')]))
    if not codes or len(codes)>20000:raise ValueError('选择数量有误')
    for k in codes:
        row=c.execute('select body from posts where code=?',(k,)).fetchone()
        if not row:raise ValueError('帖子不存在')
        if action in ('star','later','seen'):
            c.execute('update posts set '+action+'=? where code=?',(int(bool(x['value'])),k))
        elif action=='tag':
            t=x['tag'].strip()[:80]
            if not t:raise ValueError('标签不能为空')
            if x.get('remove'):c.execute('delete from tags where code=? and tag=?',(k,t))
            else:c.execute('insert or ignore into tags values(?,?)',(k,t))
        elif action=='mark':
            a,b=int(x.get('start',0)),int(x.get('end',0));q=x.get('quote','');note=x.get('note','').strip()[:6000]
            if not (0<=a<=b<=len(row[0])) or row[0][a:b]!=q or not(q or note):raise ValueError('原文与选区不一致或笔记为空')
            c.execute('insert into marks(code,start,end,quote,note,created) values(?,?,?,?,?,?)',(k,a,b,q,note,now()))
        elif action=='unmark':c.execute('delete from marks where id=? and code=?',(x['id'],k))
        elif action=='note':c.execute('update marks set note=? where id=? and code=?',(x['note'][:6000],x['id'],k))
        else:raise ValueError('未知操作')

def snapshot(c):
    payload=js({'rows':records(c),'stats':stats(c)}).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
    import base64, mimetypes
    images={}; left=16*1024*1024
    for (name,) in c.execute("select distinct file from media where file is not null and kind='image' order by file"):
        path=(MEDIA/name).resolve()
        if path.parent!=MEDIA.resolve() or not path.is_file() or path.stat().st_size>left:continue
        mime=mimetypes.guess_type(name)[0]
        if mime not in ('image/jpeg','image/webp','image/png','image/gif','image/avif'):continue
        data=path.read_bytes(); left-=len(data); images[name]='data:'+mime+';base64,'+base64.b64encode(data).decode('ascii')
    page=(HERE/'reader.tpl').read_text().replace('__CONTROLS__',(HERE/'controls.js').read_text()).replace('__BASE__',BASE).replace('__CORE__',str(HERE)).replace('__CORPUS__',payload).replace('__IMAGES__',js(images).replace('<','\\u003c'))
    tmp=ENTRY.with_suffix('.html.part');tmp.write_text(page);tmp.chmod(0o600);tmp.replace(ENTRY)

if __name__=='__main__':
    import sys
    init()
    with db() as c:
        migrate(c)
        if len(sys.argv)>1:print(archive(c,sys.argv[1]))
        print(stats(c))
        if (HERE/'reader.tpl').exists():snapshot(c)
