#!/usr/bin/env python3
"""Local-only Notion bridge for H Infinity. Uses Python standard library only."""
from threading import Lock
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
        raise RuntimeError(f'Notion HTTP {e.code}') from None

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
PROFILE_PREFIXES = {
    'fullName': '中文姓名：',
    'englishName': 'English Name：',
    'alias': '稱呼（現場核實）：',
    'gender': '性別（現場核實）：',
}
def section(blocks, names):
    headings = [
        (i, normalized(plain(block))) for i, block in enumerate(blocks)
        if normalized(plain(block)).startswith('Participant Onboarding|')
    ]
    matches = [i for i, title in headings if title.split('|', 1)[1] in names]
    if len(matches) != 1:
        return None
    start = matches[0]
    end = next((i for i, _ in headings if i > start), len(blocks))
    return blocks[start:end]

def paragraph(text):
    return {'rich_text': [{'type': 'text', 'text': {'content': text}}]}

def sync_one(item):
    name = item.get('name')
    page = item.get('pageId')
    if not isinstance(name, str) or MEMBERS.get(name) != page or not page:
        raise ValueError('Invalid member')
    if 'session' in item:
        return sync_attendance(item, name)
    fields = item.get('fields', {'alias': item.get('alias')})
    if not isinstance(fields, dict) or not fields or any(
        key not in PROFILE_PREFIXES or not isinstance(value, str)
        or len(value) > 100 or '\n' in value or '\r' in value
        for key, value in fields.items()
    ):
        raise ValueError('Invalid profile fields')
    blocks = section(children(page), {name})
    if blocks is None:
        raise RuntimeError('找不到唯一的個人 Onboarding 紀錄')
    changes = []
    for key, value in fields.items():
        prefix = PROFILE_PREFIXES[key]
        # Match the colon variants already used by Notion.
        variants = (prefix, prefix.replace('：', ':'))
        matches = [block for block in blocks[1:] if plain(block).startswith(variants)]
        if len(matches) > 1 or (matches and matches[0]['type'] != 'paragraph'):
            raise RuntimeError('個人欄位有重複或格式不符')
        if not matches and key in {'fullName', 'englishName'}:
            raise RuntimeError('找不到現有的姓名欄位')
        changes.append((matches[0] if matches else None, prefix + (value or '未提供')))
    anchor = next(
        (block for block in blocks[1:] if plain(block).startswith('Onboarding Member ID:')),
        blocks[0],
    )
    for block, text in changes:
        if block and plain(block) != text:
            api('PATCH', '/blocks/' + block['id'], {'paragraph': paragraph(text)})
        elif block is None:
            api('PATCH', f'/blocks/{page}/children', {
                'after': anchor['id'],
                'children': [{'object': 'block', 'type': 'paragraph', 'paragraph': paragraph(text)}],
            })
    verified = section(children(page), {name})
    values = [plain(block) for block in verified[1:]] if verified else []
    if any(values.count(text) != 1 for _, text in changes):
        raise RuntimeError('Notion 讀回核對失敗')
    result = {'name': name, 'ok': True}
    if 'fields' not in item:
        result['alias'] = fields['alias']
    return result

ICEBREAK = '3e09c8b2-debf-8094-aa7f-e6f63c9fc554'
BOOTCAMP = '3e09c8b2-debf-807b-840b-d388f9fa7aef'
ATTENDANCE_SESSIONS = [
    (ICEBREAK, '13 Dec 2026|Icebreak Day 1'),
    (ICEBREAK, '19 Dec 2026 AM|Icebreak Day 2'),
    (ICEBREAK, '19 Dec 2026 PM|Icebreak Day 2'),
    (ICEBREAK, '2 Jan 2027|Icebreak Day 3'),
    (BOOTCAMP, '8 Jan 2027|Bootcamp Day 1'),
    (BOOTCAMP, '9 Jan 2027|Bootcamp Day 2'),
    (BOOTCAMP, '10 Jan 2027|Bootcamp Day 3'),
]
ATTENDANCE_STATUS = {
    'pending': '未點名', 'present': '到場', 'late': '遲到',
    'early': '早退', 'both': '遲到及早退', 'absent': '缺席',
}

def sync_attendance(item, name):
    session, fields = item['session'], item.get('fields')
    if type(session) is not int or not 0 <= session < len(ATTENDANCE_SESSIONS):
        raise ValueError('Invalid attendance session')
    if not isinstance(fields, dict) or set(fields) != {'status', 'in', 'out', 'note'}:
        raise ValueError('Invalid attendance fields')
    if any(not isinstance(value, str) for value in fields.values()):
        raise ValueError('Invalid attendance values')
    if fields['status'] not in ATTENDANCE_STATUS or len(fields['note']) > 1500 or any(
        fields[key] and not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', fields[key])
        for key in ('in', 'out')
    ):
        raise ValueError('Invalid attendance values')
    page, label = ATTENDANCE_SESSIONS[session]
    toggles = [
        block for block in children(page)
        if block.get('type') in {'toggle', 'heading_3'} and block.get('has_children')
        and normalized(plain(block)).split('（', 1)[0] == label
    ]
    if len(toggles) != 1:
        raise RuntimeError('找不到唯一的 Notion 點名場次')
    target = toggles[0]['id']
    rows = children(target)
    checks = [
        block for block in rows if block.get('type') == 'to_do'
        and (plain(block) == name or plain(block).startswith(name + ' · '))
    ]
    prefix = f'實際出席｜{name}｜'
    records = [block for block in rows if plain(block).startswith(prefix)]
    if len(checks) > 1 or len(records) > 1 or any(b['type'] != 'paragraph' for b in records):
        raise RuntimeError('Notion 點名紀錄有重複或格式不符')
    text = (prefix + ATTENDANCE_STATUS[fields['status']]
            + f"｜到場：{fields['in'] or '—'}｜離場：{fields['out'] or '—'}")
    if fields['note']:
        text += '\n備註／更正：' + fields['note']
    if records:
        if plain(records[0]) != text:
            api('PATCH', '/blocks/' + records[0]['id'], {'paragraph': paragraph(text)})
    else:
        body = {'children': [{'object': 'block', 'type': 'paragraph', 'paragraph': paragraph(text)}]}
        if checks:
            body['after'] = checks[0]['id']
        api('PATCH', f'/blocks/{target}/children', body)
    checked = fields['status'] not in {'pending', 'absent'}
    if checks and checks[0]['to_do']['checked'] != checked:
        api('PATCH', '/blocks/' + checks[0]['id'], {'to_do': {'checked': checked}})
    readback = children(target)
    verified = [block for block in readback if plain(block).startswith(prefix)]
    if len(verified) != 1 or plain(verified[0]) != text:
        raise RuntimeError('Notion 出席詳情讀回核對失敗')
    if checks and not any(
        block['id'] == checks[0]['id'] and block.get('to_do', {}).get('checked') == checked
        for block in readback
    ):
        raise RuntimeError('Notion 點名狀態讀回核對失敗')
    return {'name': name, 'session': session, 'ok': True}

SYNC_LOCK = Lock()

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
            if not 0 < size <= 2_000_000: raise ValueError('Invalid request size')
            payload=json.loads(self.rfile.read(size));items=payload.get('items',[])
            if not isinstance(items, list) or len(items) > 216 or not all(isinstance(item, dict) for item in items): raise ValueError('Invalid items')
            results=[]
            with SYNC_LOCK:
                for item in items:
                    try:
                        results.append(sync_one(item))
                    except (ValueError, RuntimeError, urllib.error.URLError) as error:
                        results.append({'name': item.get('name'), 'session': item.get('session'),
                                        'ok': False, 'error': str(error)})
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
