import hashlib
import shutil
import tempfile
import unittest
import zipfile
import uuid
from contextlib import contextmanager
from pathlib import Path
import law_files as f

RULES = {'allowed_source_keys':['law:1'], 'excluded_ids':[], 'excluded_sha256':[]}
PDF = b'%PDF-1.4\nstartxref\n0\n%%EOF\n'

@contextmanager
def workdir():
    path=Path('.agent-state/law-sync/test-tmp') / uuid.uuid4().hex
    path.mkdir(parents=True)
    try:
        yield str(path)
    finally:
        shutil.rmtree(path)

class FilesTest(unittest.TestCase):
    def test_workdir_removes_only_its_own_directory(self):
        with workdir() as tmp:
            path = Path(tmp)
            (path / 'sample').write_text('test', encoding='utf-8')
            self.assertTrue(path.exists())
        self.assertFalse(path.exists())

    def test_hwpx_alternate_mimetype_and_broken_document(self):
        import io
        def archive(mime, contents=True):
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w') as z:
                z.writestr('mimetype', mime)
                if contents: z.writestr('Contents/section0.xml', 'x')
            return data.getvalue()
        self.assertTrue(f.signature_ok(archive('application/vnd.hancom.hwpx'), 'HWPX'))
        class Resp:
            status=200; headers={}
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n): return archive('application/hwp+zip', False)
        rows=f.extract([self.law({'x':'/flDownload.do?flSeq=1'})],{'allowed_source_keys':['law:1']})
        with workdir() as tmp:
            result=f.download(['1'],rows,tmp,lambda:True,lambda _:Resp(),lambda _:None,lambda:0,RULES)
        self.assertEqual(rows['1']['status'], 'PENDING')
        self.assertEqual(result['attempts']['1']['result'], 'ERROR')
    def law(self,raw,title='법',key='law:1',version='1'):
        return {'title':title,'source_key':key,'source_version':version,'raw_data':raw}
    def test_extract_and_link_rules(self):
        raw={'별표':{'별표구분':'별표','별표키':'000100A','별표제목':'제목 &amp; 내용','별표서식파일링크':'/LSW/flDownload.do?flSeq=1','별표서식PDF파일링크':'/flDownload.do?flSeq=2','별표서식이미지파일링크':'/flDownload.do?flSeq=3'},'첨부파일링크':['/flDownload.do?flSeq=4','/flDownload.do?flSeq=5'],'첨부파일명':['x.hwp','x.zip'],'other':'<img src="/flDownload.do?flSeq=6"> /flDownload.do?flSeq=7'}
        rows=f.extract([self.law(raw)],{'allowed_source_keys':['law:1']})
        self.assertEqual(set(rows),{'1','2','4','5','7'}); self.assertEqual(rows['1']['title'],'제목 &amp; 내용'); self.assertEqual(rows['5']['status'],'NOT_DOCUMENT')
        for title,key in [('(서) 수상 레저 활동 금지 구역 지정 고시','law:1'),('법','law:new')]:
            x=f.extract([self.law(raw,title,key)],{'allowed_source_keys':['law:1']}); self.assertTrue(all(r['status']=='LINK_ONLY' for r in x.values()))
        with self.assertRaises(ValueError): f.extract([self.law({'첨부파일링크':['a','b'],'첨부파일명':['a']})],{'allowed_source_keys':['law:1']})
    def test_comparison_and_zip(self):
        with workdir() as tmp:
            p=Path(tmp); data=PDF; sha=hashlib.sha256(data).hexdigest(); (p/sha).write_bytes(data)
            def row(i,v='1',status='PENDING'): return dict(id=i,url='https://www.law.go.kr/flDownload.do?flSeq='+i,source_key='law:1',source_version=v,law='법',kind='첨부',annex_key='',title='첨부_'+i,expected_format='PDF',status=status)
            current={i:row(i,'2') for i in ('1','2')}; old=[dict(row('1'),status='ARCHIVED',sha=sha,size=len(data),format='PDF',zip_path='old.pdf')]
            items,q=f.plan(current,old,{},{}); self.assertEqual(set(q),{'1','2'}); self.assertEqual(items['1']['sha'],sha)
            items['2'].update(status='ARCHIVED',sha=sha,size=len(data),format='PDF'); f.build_zip(items,None,p,p/'out.zip',RULES); self.assertTrue(f.verify_zip(items,p/'out.zip',RULES))
            with zipfile.ZipFile(p/'out.zip') as z: self.assertEqual(len(z.namelist()),4)
            d=f.files_digest(items); items['2']['title']='바뀜'; self.assertEqual(d,f.files_digest(items))
            items['1']=row('1','2','LINK_ONLY'); f.build_zip(items,p/'out.zip',p,p/'next.zip',RULES); self.assertEqual(len(zipfile.ZipFile(p/'next.zip').namelist()),3)
            _,q=f.plan({'1':row('1','2')},old,{}, {'1':{'version':'2','sha':sha}}); self.assertEqual(q,[])
    def test_requests_redirect_budget_rate_and_error(self):
        class Resp:
            def __init__(self,status,headers=None,body=b''): self.status=status; self.headers=headers or {}; self.body=body
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n): return self.body
        with workdir() as tmp:
            rows=f.extract([self.law({'x':'/flDownload.do?flSeq=1 /flDownload.do?flSeq=2'})],{'allowed_source_keys':['law:1']})
            answers=iter([Resp(302,{'Location':'/flDownload.do?flSeq=1'}),Resp(200,body=PDF)]); tick=[0]
            result=f.download(['1'],rows,tmp,lambda:True,lambda u:next(answers),lambda x:tick.__setitem__(0,tick[0]+x),lambda:tick[0],RULES); self.assertEqual(result['requests'],2); self.assertEqual(result['received'],['1'])
            result=f.download(['2'],rows,tmp,lambda:False,lambda u:self.fail('request'),lambda x:None,lambda:0,RULES); self.assertEqual((result['requests'],result['stop_reason']),(0,'BUDGET'))
            result=f.download(['2'],rows,tmp,lambda:True,lambda u:Resp(200,{'Retry-After':'1'}),lambda x:None,lambda:0,RULES); self.assertEqual(result['stop_reason'],'RATE_LIMIT')
            for code in (403,429):
                result=f.download(['2'],rows,tmp,lambda:True,lambda u:Resp(code),lambda x:None,lambda:0,RULES); self.assertEqual((result['requests'],result['stop_reason']),(1,'RATE_LIMIT'))
            many={str(i):dict(rows['2'],id=str(i),url='https://www.law.go.kr/flDownload.do?flSeq='+str(i)) for i in range(3)}
            result=f.download(list(many),many,tmp,lambda:True,lambda u:Resp(500),lambda x:None,lambda:0,RULES)
            self.assertEqual((result['requests'],result['stop_reason']),(3,'ERRORS'))

    def test_recheck_preserves_old_until_success(self):
        class Resp:
            def __init__(self,code,body=b''): self.status=code; self.body=body; self.headers={}
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n): return self.body
        with workdir() as tmp:
            raw={'x':'/flDownload.do?flSeq=12'}
            old=f.extract([self.law(raw,version='1')],{'allowed_source_keys':['law:1']})['12']
            old.update(status='ARCHIVED',sha=hashlib.sha256(PDF + b'old').hexdigest(),size=len(PDF + b'old'),format='PDF',zip_path='old.pdf')
            current=f.extract([self.law(raw,version='2')],{'allowed_source_keys':['law:1']})
            items,queue=f.plan(current,[old],{},{}); self.assertEqual(queue,['12'])
            result=f.download(queue,items,tmp,lambda:True,lambda u:Resp(500),lambda t:None,lambda:0,RULES)
            self.assertEqual(items['12']['sha'],old['sha']); self.assertEqual(result['rechecked'],{})
            result=f.download(queue,items,tmp,lambda:True,lambda u:Resp(200,PDF + b'old'),lambda t:None,lambda:0,RULES)
            self.assertEqual(items['12']['sha'],old['sha']); self.assertEqual(result['rechecked'],{'12':{'version':'2','sha':old['sha']}})
            result=f.download(queue,items,tmp,lambda:True,lambda u:Resp(200,PDF + b'new'),lambda t:None,lambda:0,RULES)
            self.assertNotEqual(items['12']['sha'],old['sha']); self.assertEqual(result['rechecked'],{})
            self.assertEqual(f.plan({},[old],{},{}),({},[]))
    def test_unknown_and_known_non_document_rechecks(self):
        class Resp:
            status=200; headers={}
            def __init__(self, body): self.body=body
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n): return self.body
        with workdir() as tmp:
            row=self.law({'x':'/flDownload.do?flSeq=42'},version='2')
            current=f.extract([row],{'allowed_source_keys':['law:1']})
            old=dict(current['42'],status='ARCHIVED',sha='a'*64,size=5,format='PDF',verified_version='1')
            for body in (b'unknown bytes',b'\x89PNG\r\n\x1a\nimage'):
                items,q=f.plan(current,[old],{},{}); result=f.download(q,items,tmp,lambda:True,lambda u:Resp(body),lambda t:None,lambda:0,RULES)
                self.assertEqual(items['42']['sha'],old['sha']); self.assertEqual(items['42']['status'],'ARCHIVED')
                self.assertEqual(result['rechecked'],{})
            items,q=f.plan(current,[],{},{}); result=f.download(q,items,tmp,lambda:True,lambda u:Resp(b'unknown bytes'),lambda t:None,lambda:0,RULES)
            self.assertEqual(items['42']['status'],'PENDING')
            items,q=f.plan(current,[],{},{}); result=f.download(q,items,tmp,lambda:True,lambda u:Resp(b'\x89PNG\r\n\x1a\nimage'),lambda t:None,lambda:0,RULES,day='2026-12-22')
            self.assertEqual(result['attempts']['42'],{'day':'2026-12-22','result':'NOT_DOCUMENT','source_version':'2'})
            items,q=f.plan(current,[],{'42':{'day':'2026-12-22','result':'NOT_DOCUMENT','source_version':'2'}},{})
            self.assertEqual(q,[]); self.assertEqual(items['42']['status'],'NOT_DOCUMENT')

    def test_network_boundaries(self):
        class Resp:
            def __init__(self,status,body=b'',headers=None): self.status=status; self.body=body; self.headers=headers or {}
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n): return self.body
        rows=f.extract([self.law({'x':' '.join('/flDownload.do?flSeq='+str(i) for i in range(5))})],{'allowed_source_keys':['law:1']})
        with workdir() as tmp:
            def run(responses, count=5, allow=lambda:True):
                answers=iter(responses); return f.download(list(rows)[:count],{k:dict(v) for k,v in rows.items()},tmp,allow,lambda u:next(answers),lambda t:None,lambda:0,RULES)
            result=run([Resp(500),Resp(404),Resp(500),Resp(500),Resp(500)])
            self.assertEqual((result['requests'],result['stop_reason']),(5,'ERRORS'))
            for response in (Resp(200,PDF,{'Content-Length':'10'}),Resp(200,b'<html>error</html>'),Resp(302,headers={'Location':'https://example.com/flDownload.do?flSeq=9'})):
                result=run([response],1); self.assertEqual(result['requests'],1); self.assertEqual(result['received'],[])
            result=run([Resp(302,headers={'Location':'/flDownload.do?flSeq=0'})]*4,1)
            self.assertEqual(result['requests'],4); self.assertEqual(result['received'],[])
            self.assertEqual(run([],1,lambda:False)['requests'],0)

    def test_public_and_truncated_documents(self):
        rules = {'allowed_source_keys':['law:1'], 'excluded_ids':['8'], 'excluded_sha256':[]}
        self.assertFalse(f.public_allowed(dict(id='8', source_key='law:1', law='법', title='첨부'), rules))
        self.assertFalse(f.signature_ok(b'%PDF-header', 'PDF'))
        with self.assertRaises(ValueError):
            f.scan_private(b'file://private')

    def test_private_scan_patterns(self):
        for sample in (b'?OC=abc', b'&OC=abc', b'ghp_abc', b'github_pat_abc',
                       b'C:\\Users\\name', b'C:/Users/name', b'C:\\\\Users\\\\name',
                       b'/home/runner/a', b'file://x', b'.agent-state', b'secret-value'):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                f.scan_private(sample, ['secret-value'])
        f.scan_private(b'?OC=&public=ok')

    def test_excluded_redirect_and_archive(self):
        rules = dict(RULES, excluded_ids=['8'])
        row = f.extract([self.law({'x':'/flDownload.do?flSeq=7'})], rules)['7']
        class Response:
            status=302; headers={'Location':'/flDownload.do?flSeq=8'}
            def __enter__(self): return self
            def __exit__(self,*args): pass
        calls=[]
        with workdir() as tmp:
            result=f.download(['7'], {'7':row}, tmp, lambda:True, lambda url:(calls.append(url) or Response()), lambda _:None, lambda:0, rules)
            self.assertEqual(len(calls),1)
            self.assertEqual(result['received'],[])
            sha=hashlib.sha256(PDF).hexdigest()
            (Path(tmp)/sha).write_bytes(PDF)
            archived=dict(row,status='ARCHIVED',sha=sha,size=len(PDF),format='PDF')
            for modified, policy in ((dict(archived,source_key='law:other'),rules), (dict(archived,id='8'),rules), (archived,dict(rules,excluded_sha256=[sha]))):
                with self.assertRaises(ValueError): f.build_zip({'7':modified},None,tmp,Path(tmp)/'bad.zip',policy)
                with self.assertRaises(ValueError): f.verify_zip({'7':modified},Path(tmp)/'bad.zip',policy)

    def test_cooldown_and_cycle(self):
        row=f.extract([self.law({'x':'/flDownload.do?flSeq=1'})],RULES)['1']
        class Missing:
            status=404; headers={}
            def __enter__(self): return self
            def __exit__(self,*args): pass
        history={}
        with workdir() as tmp:
            for day in ('2026-12-01','2026-12-02','2026-12-03'):
                result=f.download(['1'],{'1':row},tmp,lambda:True,lambda _:Missing(),lambda _:None,lambda:0,RULES,day=day,previous_attempts=history)
                history.update(result['attempts'])
            self.assertEqual(history['1']['days'],3)
            self.assertEqual(f.plan({'1':row},[],history,{},day='2026-12-09')[1],[])
            self.assertEqual(f.plan({'1':row},[],history,{},day='2026-12-10')[1],['1'])
        rows={str(i):dict(row,id=str(i),status='ARCHIVED',sha=str(i)) for i in (1,2,3)}
        self.assertEqual(f.cycle_queue(rows,['2'],'1'),['3','1'])
        self.assertEqual(f.cycle_queue(rows,[], '3'),['1','2','3'])

    def test_recheck_evidence_is_bound_to_bytes_and_version(self):
        row=f.extract([self.law({'x':'/flDownload.do?flSeq=1'},version='1')],RULES)['1']
        sha_a=hashlib.sha256(PDF).hexdigest()
        old=dict(row,status='ARCHIVED',sha=sha_a,size=len(PDF),format='PDF',verified_version='1')
        version2=dict(row,source_version='2')
        items,q=f.plan({'1':version2},[old],{}, {'1':{'version':'2','sha':sha_a}})
        self.assertEqual(q,[])
        sha_b=hashlib.sha256(PDF+b'B').hexdigest()
        version3=dict(items['1'],source_version='3',sha=sha_b,verified_version='3')
        items,q=f.plan({'1':version2},[version3],{}, {'1':{'version':'2','sha':sha_a}})
        self.assertEqual(q,['1'])
        class Response:
            status=200; headers={}
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n): return PDF
        with workdir() as tmp:
            result=f.download(f.cycle_queue({'1':version3},[],None),{'1':version3},tmp,lambda:True,lambda _:Response(),lambda _:None,lambda:0,RULES)
            self.assertEqual(result['replaced'],['1'])
            self.assertEqual(version3['sha'],sha_a)

    def test_truncated_formats_rejected_and_archive_preserved(self):
        import io
        data=io.BytesIO()
        with zipfile.ZipFile(data,'w') as z:
            z.writestr('mimetype','application/hwp+zip')
            z.writestr('Contents/section.xml','sample')
        hwpx=data.getvalue()
        for fmt, sample in [('PDF',b'%PDF-1.4'), ('PDF',PDF[:-8]), ('HWP',bytes.fromhex('D0CF11E0A1B11AE1')+b'HWP Document File'), ('HWPX',hwpx[:-10])]:
            self.assertFalse(f.signature_ok(sample,fmt))
        row=f.extract([self.law({'x':'/flDownload.do?flSeq=1'})],RULES)['1']
        row.update(status='ARCHIVED',sha='a'*64, size=10,format='PDF')
        class Response:
            status=200; headers={}
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n): return b'%PDF-1.4'
        with workdir() as tmp:
            result=f.download(['1'],{'1':row},tmp,lambda:True,lambda _:Response(),lambda _:None,lambda:0,RULES)
        self.assertEqual(row['sha'],'a'*64)
        self.assertEqual(result['failures'],1)

    def test_seed_archive_and_private_data(self):
        import os, json
        if os.environ.get('LAW_SYNC_SEED_TEST') != '1': self.skipTest('이관본 시험 비활성화')
        seed=Path('.agent-state/law-sync/seed')
        rules=json.loads(Path('config/law_publish_rules.json').read_text(encoding='utf-8'))
        manifest=json.loads((seed/'files/manifest.json').read_text(encoding='utf-8'))
        self.assertTrue(f.verify_zip(manifest['items'],seed/'files/law-files.zip',rules))
        for path in (seed/'body/laws_data.json',seed/'body/manifest.json',seed/'files/manifest.json'):
            f.scan_private(path.read_bytes())
        with zipfile.ZipFile(seed/'files/law-files.zip') as z: f.scan_private(z.read('index.csv'))

if __name__=='__main__': unittest.main()
