#!/usr/bin/env python3
"""Local-only Notion bridge for H Infinity. Uses Python standard library only."""
import argparse, ast, base64, getpass, json, os, re, sys, urllib.request, urllib.error, webbrowser
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
ROOT=Path(__file__).resolve().parent
INDEX=ROOT/'index.html'
HTML=INDEX.read_text(encoding='utf-8')
def parse_literal(name):
    return ast.literal_eval(re.search(r'const '+name+r'\s*=\s*(\[.*?\]);', HTML,re.S).group(1))
groups=parse_literal('groups'); page_ids=parse_literal('pageIds'); individual_pages=parse_literal('individualPages')
MEMBERS={p[0]:(page_ids[i] if i<8 else individual_pages[j]) for i,(_,ps) in enumerate(groups) for j,p in enumerate(ps)}
REFS={n:b for n,b,a,f in (line.split('|') for line in re.search(r'const refs=`(.*?)`;',HTML,re.S).group(1).splitlines())}
assert len(MEMBERS)==len(REFS)==27
TOKEN=os.getenv('NOTION_TOKEN','')
API='https://api.notion.com/v1'
def api(method,path,body=None):
    data=None if body is None else json.dumps(body,ensure_ascii=False).encode('utf-8')
    req=urllib.request.Request(API+path,data=data,method=method,headers={'Authorization':'Bearer '+TOKEN,'Notion-Version':'2022-06-28','Content-Type':'application/json'})
    try:
        with urllib.request.urlopen(req,timeout=35) as res: return json.load(res)
    except urllib.error.HTTPError as e:
        try: msg=json.loads(e.read()).get('message','')
        except Exception: msg=''
        raise RuntimeError(f'Notion HTTP {e.code}: {msg}') from None

def children(page):
    out=[]; cursor=''
    while True:
        r=api('GET',f'/blocks/{page}/children?page_size=100'+('&start_cursor='+cursor if cursor else ''))
        out.extend(r['results'])
        if not r.get('has_more'): return out
        cursor=r['next_cursor']
def plain(block):
    return ''.join(x.get('plain_text',x.get('text',{}).get('content','')) for x in block.get(block.get('type',''),{}).get('rich_text',[]))
def normalized(s): return s.replace('｜','|').strip()
def sync_one(item):
    name=item.get('name','');alias=item.get('alias','');page=item.get('pageId','')
    if not isinstance(alias,str) or len(alias)>100 or name not in MEMBERS or MEMBERS[name]!=page:
        raise ValueError('Invalid member or alias')
    blocks=children(page)
    target='Participant Onboarding|'+name
    start=next((i for i,b in enumerate(blocks) if normalized(plain(b))==target),None)
    if start is None: raise RuntimeError('Onboarding section not found; no change made')
    end=next((i for i in range(start+1,len(blocks)) if normalized(plain(blocks[i])).startswith('Participant Onboarding|')),len(blocks))
    prefix='稱呼（現場核實）：'
    existing=[b for b in blocks[start+1:end] if plain(b).startswith(prefix)]
    if len(existing)>1: raise RuntimeError('Duplicate alias blocks; review manually')
    rich=[{'type':'text','text':{'content':prefix+(alias or '未提供')}}]
    if existing:
        b=existing[0]
        if b['type']!='paragraph': raise RuntimeError('Existing alias block is not a paragraph')
        api('PATCH','/blocks/'+b['id'],{'paragraph':{'rich_text':rich}})
    else:
        anchor=next((b for b in blocks[start+1:end] if plain(b).startswith('Onboarding Member ID:')),blocks[start])
        api('PATCH',f'/blocks/{page}/children',{'after':anchor['id'],'children':[{'object':'block','type':'paragraph','paragraph':{'rich_text':rich}}]})
    # Read back before claiming success.
    verified=children(page)
    idx=next((i for i,b in enumerate(verified) if normalized(plain(b))==target),None)
    if idx is None: raise RuntimeError('Read-back section missing')
    stop=next((i for i in range(idx+1,len(verified)) if normalized(plain(verified[i])).startswith('Participant Onboarding|')),len(verified))
    if not any(plain(b)==prefix+(alias or '未提供') for b in verified[idx+1:stop]): raise RuntimeError('Read-back verification failed')
    return {'name':name,'alias':alias,'ok':True}

def photo_one(name,blockid):
    b=api('GET','/blocks/'+blockid)
    info=b.get('image',{})
    url=info.get(info.get('type',''),{}).get('url')
    if not url or urlparse(url).scheme!='https': raise RuntimeError('No image download URL')
    with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'HInfinity-local-attendance'}),timeout=45) as r:
        raw=r.read(20*1024*1024+1)
    if len(raw)>20*1024*1024: raise RuntimeError('Photo exceeds 20 MB')
    if raw.startswith(b'\xff\xd8\xff'): mime='image/jpeg'
    elif raw.startswith(b'\x89PNG\r\n\x1a\n'): mime='image/png'
    elif raw.startswith(b'RIFF') and raw[8:12]==b'WEBP': mime='image/webp'
    else: raise RuntimeError('Not a supported image file')
    # Optional Pillow optimizes size and strips metadata. Original image bytes are used if unavailable.
    try:
        from PIL import Image,ImageOps
        from io import BytesIO
        im=ImageOps.exif_transpose(Image.open(BytesIO(raw))).convert('RGB');im.thumbnail((600,600));buf=BytesIO();im.save(buf,'JPEG',quality=86);raw=buf.getvalue();mime='image/jpeg'
    except ImportError: pass
    return 'data:'+mime+';base64,'+base64.b64encode(raw).decode('ascii')

def embed():
    global HTML
    pat=r'/\*EMBEDDED_PHOTOS_START\*/(.*?)/\*EMBEDDED_PHOTOS_END\*/'
    photos=json.loads(re.search(pat,HTML,re.S).group(1))
    def work(pair):
        n,b=pair
        try: return n,photo_one(n,b),None
        except Exception as e:return n,None,str(e)
    with ThreadPoolExecutor(max_workers=2) as ex:
        for n,data,err in ex.map(work,REFS.items()):
            if data: photos[n]=data;print('OK',n,flush=True)
            else: print('FAILED',n,err,flush=True)
    HTML=re.sub(pat,lambda m:'/*EMBEDDED_PHOTOS_START*/'+json.dumps(photos,ensure_ascii=False,separators=(',',':'))+'/*EMBEDDED_PHOTOS_END*/',HTML,count=1,flags=re.S)
    INDEX.write_text(HTML,encoding='utf-8');print(f'Embedded {len(photos)}/27 photos in index.html')
    if len(photos)!=27: print('Some photos unavailable; retry after checking Notion permissions. Existing embedded photos retained.')
    return len(photos)==27

class Handler(BaseHTTPRequestHandler):
    def respond(self,status,body,ctype):
        self.send_response(status);self.send_header('Content-Type',ctype);self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.end_headers();self.wfile.write(body)
    def do_GET(self):
        if self.path in ('/','/index.html'): self.respond(200,INDEX.read_bytes(),'text/html; charset=utf-8')
        else:self.respond(404,b'Not found','text/plain')
    def do_POST(self):
        if self.path!='/api/profile-sync':return self.respond(404,b'Not found','text/plain')
        expected={f'http://127.0.0.1:{self.server.server_port}',f'http://localhost:{self.server.server_port}'}
        if self.headers.get('Origin') not in expected or self.headers.get('Content-Type','').split(';')[0]!='application/json': return self.respond(403,b'Forbidden','text/plain')
        try:
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<20000: raise ValueError('Invalid request size')
            payload=json.loads(self.rfile.read(size));items=payload.get('items',[])
            if not isinstance(items,list) or len(items)>27: raise ValueError('Invalid items')
            results=[]
            for i in items:
                try: results.append(sync_one(i))
                except Exception as e:results.append({'name':i.get('name',''),'alias':i.get('alias',''),'ok':False,'error':str(e)})
            self.respond(200,json.dumps({'results':results},ensure_ascii=False).encode(),'application/json; charset=utf-8')
        except Exception as e:self.respond(400,json.dumps({'error':str(e)}).encode(),'application/json')
    def log_message(self,fmt,*args): print('Local request:',fmt%args)

if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('--embed-only',action='store_true');ap.add_argument('--skip-photos',action='store_true');ap.add_argument('--port',type=int,default=8765);args=ap.parse_args()
    if not TOKEN:TOKEN=getpass.getpass('Notion integration token (hidden): ').strip()
    if not TOKEN:sys.exit('A Notion integration token is required.')
    if not args.skip_photos: embed()
    if args.embed_only:sys.exit(0)
    server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler);url=f'http://127.0.0.1:{args.port}/';print('Attendance tool:',url);webbrowser.open(url)
    try:server.serve_forever()
    except KeyboardInterrupt:server.server_close()
