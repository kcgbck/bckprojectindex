import csv
import datetime
import struct
import hashlib
import html
import http.client
import io
import json
import re
import time
import zipfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit

FORMATS = ('PDF', 'HWP', 'HWPX')
LINK = re.compile(r'(?:https?://(?:www\.)?law\.go\.kr)?(?P<path>/(?:LSW/)?flDownload\.do\?flSeq=(?P<id>\d+))(?!\d)', re.I)
IMG = re.compile(r'<img\b[^>]*>', re.I)


def public_allowed(row, rules):
    text = re.sub(r'[\s()（）\[\]{}<>〈〉「」·ㆍ_-]', '', row.get('law', '') + row.get('title', ''))
    return (row.get('source_key') in rules['allowed_source_keys']
            and str(row.get('id')) not in rules.get('excluded_ids', [])
            and not any(x in text for x in rules.get('link_only_title_contains', ['수상레저활동금지구역지정고시'])))


def check_public(items, rules, zip_path=None):
    rows = items.values() if isinstance(items, dict) else items
    archived = [r for r in rows if r['status'] == 'ARCHIVED']
    for row in archived:
        if not public_allowed(row, rules) or row['sha'] in rules.get('excluded_sha256', []):
            raise ValueError('공개 금지 첨부')
        if not official(row['url']) or urlsplit(row['url']).query != 'flSeq=' + str(row['id']):
            raise ValueError('첨부 URL 불일치')
    if zip_path is not None:
        with zipfile.ZipFile(zip_path) as z:
            for row in archived:
                sha = hashlib.sha256(z.read(row['zip_path'])).hexdigest()
                if sha != row['sha'] or sha in rules.get('excluded_sha256', []):
                    raise ValueError('공개 금지 첨부 바이트')


def scan_private(data, secrets=()):
    text = data.decode('utf-8', errors='replace')
    normalized = text.replace('\\\\', '/').replace('\\', '/')
    if (re.search(r'[?&]OC=[^&\s"\\]+|gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+', text, re.I)
            or re.search(r'(?:C:/Users/|/home/runner/|file://|\.agent-state)', normalized, re.I)
            or any(secret and (secret.decode('utf-8') if isinstance(secret, bytes) else secret) in text for secret in secrets)):
        raise ValueError('비공개 정보 발견')


def extract(laws, rules):
    result = {}
    def add(law, s, kind='', annex='', title='', expected=None):
        for match in LINK.finditer(IMG.sub('', html.unescape(s))):
            ident = match['id']
            status = 'PENDING'
            row = dict(id=ident, url='https://www.law.go.kr'+match['path'], source_key=law['source_key'],
                       source_version=law['source_version'], law=law['title'], kind=kind or '첨부',
                       annex_key=str(annex or ''), title=title or '첨부_'+ident, expected_format=expected, status=status)
            if not public_allowed(row, rules): row['status'] = 'LINK_ONLY'
            elif expected == 'OTHER': row['status'] = 'NOT_DOCUMENT'
            if ident in result and result[ident]['source_key'] != row['source_key']: raise ValueError('서로 다른 법령의 첨부 ID 중복')
            if ident not in result: result[ident] = row
    def walk(law, obj):
        if isinstance(obj, dict):
            for key, val in obj.items():
                if key == '별표서식이미지파일링크' or key == '첨부파일명': continue
                if key == '첨부파일링크':
                    values = val if isinstance(val, list) else [val]
                    names = obj.get('첨부파일명'); names = names if isinstance(names, list) else [names]
                    if len(values) != len(names): raise ValueError('첨부파일명 개수 불일치')
                    for v,n in zip(values,names):
                        ext = str(n).rsplit('.',1)[-1].upper()
                        if isinstance(v,str): add(law,v,expected=ext if ext in FORMATS else 'OTHER')
                elif key in ('별표서식파일링크','별표서식PDF파일링크'):
                    for v in val if isinstance(val,list) else [val]:
                        if isinstance(v,str): add(law,v,str(obj.get('별표구분','')),obj.get('별표키',''),obj.get('별표제목',''), 'PDF' if key.endswith('PDF파일링크') else None)
                else: walk(law,val)
        elif isinstance(obj,list):
            for v in obj: walk(law,v)
        elif isinstance(obj,str): add(law,obj)
    for law in laws['data'] if isinstance(laws,dict) else laws: walk(law, law['raw_data'])
    return result


def plan(current, manifest_items, attempts, rechecked, day=None):
    previous = {str(x['id']):x for x in (manifest_items.values() if isinstance(manifest_items,dict) else manifest_items)}
    items, queue = {}, []
    for state in (attempts, rechecked):
        for ident in set(state) - set(current): del state[ident]
    for ident, row in current.items():
        row = dict(row); old = previous.get(ident)
        attempt = attempts.get(ident, {})
        if row['status'] == 'PENDING' and isinstance(attempt, dict) and attempt.get('result') == 'NOT_DOCUMENT' and attempt.get('source_version') == row['source_version'] and not (old and old['status'] == 'ARCHIVED'):
            row['status'] = 'NOT_DOCUMENT'
        if row['status'] == 'PENDING' and old:
            if old['status'] == 'ARCHIVED':
                row.update({k:old[k] for k in ('sha','size','format','zip_path') if k in old})
                row['status'] = 'ARCHIVED'
                row['verified_version'] = old.get('verified_version',old['source_version'])
                evidence = rechecked.get(ident)
                if evidence == {'version': row['source_version'], 'sha': row['sha']}: row['verified_version'] = row['source_version']
                if row['source_version'] != row['verified_version']: queue.append(ident)
            elif old['status'] == 'NOT_DOCUMENT' and old['source_version'] == row['source_version']: row['status'] = 'NOT_DOCUMENT'
            else: queue.append(ident)
        elif row['status'] == 'PENDING': queue.append(ident)
        items[ident] = row
    if day is not None:
        queue = [i for i in queue if not unavailable(items[i], attempts, day) or (datetime.date.fromisoformat(day) - datetime.date.fromisoformat(attempts[i]['day'])).days >= 7]
    queue.sort(key=lambda i: (i in attempts, attempts[i].get('day','') if isinstance(attempts.get(i),dict) else str(attempts.get(i,'')), i))
    return items, queue


def unavailable(row, attempts, day):
    attempt = attempts.get(str(row['id']), {})
    if row['status'] == 'ARCHIVED' or attempt.get('source_version') != row['source_version'] or attempt.get('result') not in ('404', '410') or attempt.get('days', 0) < 3:
        return False
    return datetime.date.fromisoformat(day) >= datetime.date.fromisoformat(attempt['day'])


def cycle_queue(items, queue, cursor):
    rows = items.values() if isinstance(items, dict) else items
    ids = sorted((str(r['id']) for r in rows if r['status'] == 'ARCHIVED' and str(r['id']) not in set(queue)), key=int)
    return [i for i in ids if cursor is not None and int(i) > int(cursor)] + [i for i in ids if cursor is None or int(i) <= int(cursor)]


def signature_ok(data, fmt):
    if fmt == 'PDF': return data.startswith(b'%PDF-') and b'%%EOF' in data[-1024:] and b'startxref' in data[-2048:]
    if fmt == 'HWP':
        if len(data) < 512 or len(data) % 512 or not data.startswith(bytes.fromhex('D0CF11E0A1B11AE1')) or b'HWP Document File' not in data[:2*1024*1024]: return False
        if struct.unpack_from('<H', data, 30)[0] != 9: return False
        count = struct.unpack_from('<I', data, 44)[0]
        fat = [x for x in struct.unpack_from('<109I', data, 76) if x < 0xfffffffa]
        sector, difat_count = struct.unpack_from('<II', data, 68)
        seen = set()
        for _ in range(difat_count):
            if sector in seen or (sector + 2) * 512 > len(data): return False
            seen.add(sector)
            values = struct.unpack_from('<128I', data, (sector + 1) * 512)
            fat.extend(x for x in values[:127] if x < 0xfffffffa)
            sector = values[127]
        if count > len(fat) or any((x + 2) * 512 > len(data) for x in fat[:count]): return False
        entries = b''.join(data[(x+1)*512:(x+2)*512] for x in fat[:count])
        return all(v == 0xffffffff or (i+2)*512 <= len(data) for i, (v,) in enumerate(struct.iter_unpack('<I', entries)))
    if fmt == 'HWPX':
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z: return z.testzip() is None and z.read('mimetype') in (b'application/hwp+zip', b'application/vnd.hancom.hwpx') and any(n.startswith('Contents/') and n != 'Contents/' for n in z.namelist())
        except (KeyError,zipfile.BadZipFile,RuntimeError,OSError): return False
    return False


def official(url):
    p=urlsplit(url)
    return p.scheme == 'https' and p.netloc in ('law.go.kr','www.law.go.kr') and p.path in ('/LSW/flDownload.do','/flDownload.do') and bool(re.fullmatch(r'flSeq=\d+',p.query)) and not p.fragment


def download(queue, items, out_dir, allow, transport, sleep, clock, rules, day=None, previous_attempts=None):
    out_dir=Path(out_dir); out_dir.mkdir(parents=True,exist_ok=True)
    requests=errors=failures=missing=0; stop=None; received=[]; attempts={}; rechecked={}; replaced=[]; tried=[]; last=None
    previous_attempts = previous_attempts or {}
    for ident in dict.fromkeys(queue):
        row=items[ident]
        if row['status'] in ('LINK_ONLY','NOT_DOCUMENT'): continue
        if not public_allowed(row, rules):
            failures += 1
            continue
        url=row['url']
        for hop in range(4):
            if not official(url) or urlsplit(url).query != 'flSeq=' + str(ident):
                errors+=1
                if ident not in tried: failures+=1
                break
            if last is not None:
                elapsed=clock()-last
                if hasattr(elapsed,'total_seconds'): elapsed=elapsed.total_seconds()
                if elapsed < 2: sleep(2-elapsed)
            if not allow(): stop='BUDGET'; break
            attempts[ident]={'day': day if day is not None else str(clock()), 'result':'ERROR', 'source_version':row['source_version']}
            requests+=1; last=clock()
            if ident not in tried: tried.append(ident)
            try:
                with transport(url) as response:
                    code=response.status; headers=response.headers
                    if code in (403,429) or headers.get('Retry-After') is not None: stop='RATE_LIMIT'; break
                    if code in (301,302,303,307,308):
                        url=urljoin(url,headers.get('Location',''))
                        if hop == 3: errors+=1
                        continue
                    if code in (404,410):
                        attempts[ident]['result']=str(code); missing+=1
                        prior = previous_attempts.get(ident, {})
                        same = prior.get('source_version') == row['source_version'] and prior.get('result') in ('404','410')
                        attempts[ident]['days'] = (prior.get('days', 0) if same else 0) + (0 if same and prior.get('day') == attempts[ident]['day'] else 1)
                        errors=0; break
                    if code != 200: errors+=1; break
                    length=headers.get('Content-Length')
                    if length is not None and (not str(length).isdigit() or int(length)>100*1024*1024): errors+=1; break
                    data=response.read(100*1024*1024+1)
                    if not data or len(data)>100*1024*1024 or (length is not None and len(data)!=int(length)) or re.match(rb'\s*(?:<!doctype|<html)',data,re.I) or headers.get('Content-Type','').split(';')[0].lower().strip()=='text/html': errors+=1; break
                    fmt=next((f for f in FORMATS if signature_ok(data,f)),None)
                    if fmt:
                        sha=hashlib.sha256(data).hexdigest(); old_sha=row.get('sha') if row['status']=='ARCHIVED' else None
                        if sha in rules.get('excluded_sha256', []): errors+=1; break
                        (out_dir/sha).write_bytes(data)
                        row.update(status='ARCHIVED',sha=sha,size=len(data),format=fmt,verified_version=row['source_version']); received.append(ident)
                        if old_sha == sha: rechecked[ident]={'version':row['source_version'], 'sha':sha}
                        elif old_sha: replaced.append(ident)
                        attempts.pop(ident,None)
                        errors=0
                    else:
                        is_zip = zipfile.is_zipfile(io.BytesIO(data))
                        hwpx = False
                        if is_zip:
                            try:
                                with zipfile.ZipFile(io.BytesIO(data)) as z:
                                    mime = z.read('mimetype').lower()
                                    hwpx = b'hwp' in mime or b'hancom' in mime
                            except (KeyError, zipfile.BadZipFile, RuntimeError, OSError):
                                pass
                        known = not hwpx and (data.startswith((b'\x89PNG\r\n\x1a\n',b'GIF87a',b'GIF89a',b'\xff\xd8\xff',b'BM')) or is_zip)
                        if known and row['status'] != 'ARCHIVED':
                            row['status']='NOT_DOCUMENT'; attempts[ident]['result']='NOT_DOCUMENT'; errors=0
                        else: errors+=1
                    break
            except (OSError, ValueError, http.client.HTTPException): errors+=1; break
        if attempts.get(ident, {}).get('result') == 'ERROR': failures += 1
        if stop: break
        if errors>=3: stop='ERRORS'; break
    return dict(requests=requests,stop_reason=stop,received=received,attempts=attempts,rechecked=rechecked,replaced=replaced,tried=tried,failures=failures,missing=missing)


def clean(s): return ' '.join(re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f]','',s).split()).rstrip('. ')
def number(row):
    if row['kind']=='첨부': return row['id']
    key=row['annex_key']; main,sub=int(key[:4]),int(key[4:6]); return f'{main}의{sub}' if sub else str(main)
def zip_paths(items):
    paths={}; used=set()
    for row in sorted(items,key=lambda x:x['id']):
        prefix=f"{clean(row['law'])}/{row['kind']}_{number(row)}"; title='' if row['kind']=='첨부' else '_'+clean(row['title'])
        for suffix in ('','_'+row['id']):
            end=suffix+'.'+row['format'].lower(); limit=180-len(prefix)-len(end)
            if limit<0: raise ValueError('ZIP 경로 길이 오류')
            path=prefix+title[:limit].rstrip('. ')+end
            if path.casefold() not in used: paths[row['id']]=path; used.add(path.casefold()); break
        else: raise ValueError('ZIP 경로 중복')
    return paths


def status_label(row):
    if row['status']=='ARCHIVED' and row.get('verified_version', row['source_version']) != row['source_version']: return '보관됨(재확인 대기)'
    return {'ARCHIVED':'보관됨','PENDING':'대기','LINK_ONLY':'링크 전용','NOT_DOCUMENT':'문서 아님'}[row['status']]


def build_zip(items, previous_zip, new_dir, out_path, rules):
    check_public(items, rules)
    rows=list(items.values()) if isinstance(items,dict) else list(items)
    archived=[x for x in rows if x['status']=='ARCHIVED']; paths=zip_paths(archived)
    old=zipfile.ZipFile(previous_zip) if previous_zip else None
    try:
        with zipfile.ZipFile(out_path,'w',compression=zipfile.ZIP_DEFLATED,allowZip64=True) as z:
            for row in archived:
                source=Path(new_dir)/row['sha']
                if not source.is_file(): source=Path(new_dir)/row['sha'][:2]/row['sha']
                data=source.read_bytes() if source.is_file() else old.read(row['zip_path']) if old else (_ for _ in ()).throw(ValueError('원본 없음'))
                if hashlib.sha256(data).hexdigest()!=row['sha'] or len(data)!=row['size'] or not signature_ok(data,row['format']): raise ValueError('원본 검증 실패: '+row['id'])
                row['zip_path']=paths[row['id']]; z.writestr(row['zip_path'],data)
            stream=io.StringIO(newline=''); writer=csv.writer(stream); writer.writerow(['법령명','법령키','법령버전','종류','annex_key','표시번호','제목','형식','첨부ID','크기','SHA256','ZIP경로','공식링크','상태','확인한 법령버전'])
            for row in rows: writer.writerow([row.get(k,'') for k in ('law','source_key','source_version','kind','annex_key')]+[number(row) if row['kind']=='첨부' or row['annex_key'] else '',row['title'],row.get('format',''),row['id'],row.get('size',''),row.get('sha',''),row.get('zip_path',''),row['url'],status_label(row),row.get('verified_version','')])
            z.writestr('index.csv',stream.getvalue().encode('utf-8-sig'))
            z.writestr('SHA256SUMS',''.join(f"{r['sha']}  {r['zip_path']}\n" for r in sorted(archived,key=lambda x:x['zip_path'])))
    finally:
        if old: old.close()
    verify_zip(items,out_path,rules)


def verify_zip(items,path,rules):
    check_public(items, rules, path)
    rows=list(items.values()) if isinstance(items,dict) else list(items); archived=[r for r in rows if r['status']=='ARCHIVED']
    with zipfile.ZipFile(path) as z:
        expected={r['zip_path'] for r in archived}|{'index.csv','SHA256SUMS'}
        if len(z.namelist())!=len(expected) or set(z.namelist())!=expected: raise ValueError('ZIP 목록 불일치')
        sums=''.join(f"{r['sha']}  {r['zip_path']}\n" for r in sorted(archived,key=lambda x:x['zip_path']))
        if z.read('SHA256SUMS').decode('utf-8') != sums: raise ValueError('SHA256SUMS 불일치')
        index=list(csv.DictReader(io.StringIO(z.read('index.csv').decode('utf-8-sig'))))
        indexed={r['첨부ID']:r for r in index}
        if len(indexed)!=len(index) or set(indexed)!={r['id'] for r in rows}: raise ValueError('index ID 불일치')
        for r in rows:
            entry=indexed[r['id']]
            if entry['상태']!=status_label(r) or entry['ZIP경로']!=r.get('zip_path','') or entry['SHA256']!=r.get('sha','') or ('확인한 법령버전' in entry and entry['확인한 법령버전']!=r.get('verified_version','')): raise ValueError('index 내용 불일치')
        for r in archived:
            data=z.read(r['zip_path'])
            if len(data)!=r['size'] or hashlib.sha256(data).hexdigest()!=r['sha'] or not signature_ok(data,r['format']): raise ValueError('ZIP 원본 불일치')
    return True


def files_digest(items):
    rows=items.values() if isinstance(items,dict) else items
    content=sorted((r['id'],r['sha'] if r['status']=='ARCHIVED' else 'LINK_ONLY') for r in rows if r['status'] in ('ARCHIVED','LINK_ONLY'))
    return hashlib.sha256(json.dumps(content,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
