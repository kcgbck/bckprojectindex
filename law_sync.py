import base64
import copy
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import queue
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

import law_files as lf

SCHEMA = 'law-sync/1'
LIMIT = 96
KEEP = 5
STATE_BRANCH = 'law-sync-state'
PREFIX = {'body': 'law-body-', 'files': 'law-files-'}
TAG = re.compile(r'^law-(body|files)-(\d{6})-([0-9a-f]{12})$')
ROOT = Path(__file__).resolve().parent
KST = dt.timezone(dt.timedelta(hours=9))

class Conflict(Exception): pass
class StateError(Exception): pass
class Invalid(Exception): pass
class Missing(Exception): pass


def canonical_body_entries(laws):
    rows = laws['data'] if isinstance(laws, dict) else laws
    return [{'source_key': x['source_key'], 'version': x['source_version'],
             'raw_sha256': hashlib.sha256(json.dumps(x['raw_data'], ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()} for x in rows]


def canonical_body_digest(laws):
    rows = sorted(canonical_body_entries(laws), key=lambda x: x['source_key'])
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def sha(path):
    with Path(path).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def dump(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


class GitHub:
    def __init__(self, repo, run=subprocess.run):
        self.repo, self.run = repo, run

    def call(self, args, data=None, missing=False, conflict=False, timeout=120):
        env = os.environ.copy()
        env.pop('LAW_API_KEY', None)
        try:
            p = self.run(['gh', *args], input=json.dumps(data).encode() if data is not None else None,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise OSError('GitHub 호출 실패') from None
        raw = p.stdout.decode('utf-8', errors='replace') if isinstance(p.stdout, bytes) else (p.stdout or '')
        match = re.match(r'^HTTP/\S+\s+(\d{3})(?:[^\r\n]*)\r?\n', raw)
        if not match: raise OSError('GitHub 응답 상태 없음')
        status = int(match.group(1))
        parts = re.split(r'\r?\n\r?\n', raw, maxsplit=1)
        body = parts[1] if len(parts) == 2 else ''
        if status == 404 and missing: return None
        if not 200 <= status < 300:
            message = ''
            try: message = json.loads(body).get('message', '')
            except (ValueError, AttributeError): pass
            if conflict == 'contents' and (status == 409 or (status == 422 and 'sha' in message.lower() and 'supplied' in message.lower())): raise Conflict('상태 충돌')
            if conflict == 'ref' and status == 422 and 'Reference already exists' in message: raise Conflict('상태 충돌')
            raise OSError(f'GitHub HTTP {status}')
        if p.returncode: raise OSError(f'GitHub HTTP {status} 호출 실패')
        if '--method' in args and args[args.index('--method') + 1] == 'DELETE': return None
        try: return json.loads(body)
        except ValueError: raise OSError('GitHub JSON 응답 오류') from None

    def api(self, path, method='GET', data=None, **kwargs):
        args = ['api', '-i', '--method', method, f'repos/{self.repo}/{path}']
        if data is not None: args += ['--input', '-']
        return self.call(args, data, **kwargs)

    def releases(self):
        result, page = [], 1
        while True:
            rows = self.api(f'releases?per_page=100&page={page}')
            if not isinstance(rows, list): raise OSError('릴리스 목록 오류')
            result.extend(rows)
            if len(rows) < 100: return result
            page += 1

    def create_draft(self, tag, notes):
        return self.api('releases', 'POST', {'tag_name': tag, 'name': tag, 'body': notes, 'draft': True, 'make_latest': 'false'})

    def retag_draft(self, ident, tag, notes):
        return self.api(f'releases/{ident}', 'PATCH', {'tag_name': tag, 'name': tag, 'body': notes})

    def delete_asset(self, ident): self.api(f'releases/assets/{ident}', 'DELETE')
    def delete_release(self, ident): self.api(f'releases/{ident}', 'DELETE')
    def publish(self, ident, latest): return self.api(f'releases/{ident}', 'PATCH', {'draft': False, 'make_latest': 'true' if latest else 'false'})

    def get_release(self, ident): return self.api(f'releases/{ident}', missing=True)
    def latest(self): return self.api('releases/latest', missing=True)
    def set_latest(self, ident): return self.api(f'releases/{ident}', 'PATCH', {'make_latest': 'true'})

    def upload(self, release_id, path):
        from urllib.parse import quote
        path = Path(path)
        url = f'https://uploads.github.com/repos/{self.repo}/releases/{release_id}/assets?name={quote(path.name, safe="")}'
        try:
            asset = self.call(['api', '-i', '--method', 'POST', '-H', 'Content-Type: application/octet-stream', '--input', str(path), url], timeout=1800)
        except OSError:
            release = self.get_release(release_id)
            matches = [a for a in (release or {}).get('assets', []) if a.get('name') == path.name and a.get('size') == path.stat().st_size and a.get('state') == 'uploaded']
            if len(matches) != 1: raise
            return matches[0]
        if not isinstance(asset, dict) or asset.get('name') != path.name or asset.get('size') != path.stat().st_size or asset.get('state') != 'uploaded':
            raise OSError('자산 업로드 확인 실패')
        return asset

    def download_asset(self, ident, path):
        env = os.environ.copy()
        env.pop('LAW_API_KEY', None)
        try:
            with Path(path).open('wb') as output:
                p = self.run(['gh', 'api', '-H', 'Accept: application/octet-stream', f'repos/{self.repo}/releases/assets/{ident}'], stdout=output, stderr=subprocess.PIPE, timeout=1800, env=env)
        except (OSError, subprocess.TimeoutExpired): raise OSError('자산 다운로드 실패') from None
        if p.returncode: raise OSError('자산 다운로드 실패')

    def read_state(self):
        obj = self.api(f'contents/state.json?ref={STATE_BRANCH}', missing=True)
        if obj is None: return None, None
        try: return json.loads(base64.b64decode(obj['content'])), obj['sha']
        except (ValueError, KeyError, TypeError): raise StateError('상태 형식 오류') from None

    def write_state(self, state, blob_sha, message):
        obj = {'message': message, 'content': base64.b64encode(json.dumps(state, ensure_ascii=False, indent=2).encode()).decode(), 'branch': STATE_BRANCH}
        if blob_sha: obj['sha'] = blob_sha
        self.api('contents/state.json', 'PUT', obj, conflict='contents')

    def state_branch_exists(self):
        return self.api('git/ref/heads/' + STATE_BRANCH, missing=True) is not None

    def create_state_branch(self, state):
        if not self.state_branch_exists():
            repo = self.call(['api', '-i', f'repos/{self.repo}'])
            ref = self.api('git/ref/heads/' + repo['default_branch'])
            try: self.api('git/refs', 'POST', {'ref': 'refs/heads/' + STATE_BRANCH, 'sha': ref['object']['sha']}, conflict='ref')
            except Conflict:
                if not self.state_branch_exists(): raise
        self.write_state(state, None, 'Initialize law sync state')

    def legacy_workflow(self): return self.api('actions/workflows/update.yml')
    def legacy_runs(self, status=None, created=None, page=1):
        from urllib.parse import quote
        query = f'per_page={1 if status else 100}&page={page}'
        if status: query += '&status=' + quote(status)
        if created: query += '&created=' + quote('>=' + created)
        return self.api('actions/workflows/update.yml/runs?' + query)


class Sync:
    def __init__(self, gh, body_source, transport, sleep, clock, env, workdir, token, inspect=None, rules=None):
        self.gh, self.body_source, self.transport = gh, body_source, transport
        self.sleep, self.clock, self.env = sleep, clock, env
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.token = token
        self.inspect = inspect or inspect_body
        self.rules = rules if rules is not None else json.loads((ROOT / 'config/law_publish_rules.json').read_text(encoding='utf-8'))
        self.reservation = None
        self.saved = False
        self.quick_failed = False
        self.quick_checked = None

    def day(self):
        now = self.clock()
        if now.tzinfo is None: raise ValueError('시계 시간대 필요')
        return now.astimezone(KST).date().isoformat()

    def commit(self, change):
        for attempt in range(3):
            state, blob = self.gh.read_state()
            if state is None: raise StateError('상태 없음')
            new = change(copy.deepcopy(state))
            if new is None: return False
            lf.scan_private(json.dumps(new, ensure_ascii=False).encode(), [self.env.get('LAW_API_KEY', '')])
            try: self.gh.write_state(new, blob, 'Update law sync state')
            except (Conflict, OSError): pass
            try:
                actual, _ = self.gh.read_state()
                if actual == new:
                    self.saved = True
                    return True
            except OSError: pass
            if attempt < 2: self.sleep(2)
        raise StateError('상태 저장 확인 실패')

    def legacy_clear(self):
        try:
            if not str(self.gh.legacy_workflow().get('state', '')).startswith('disabled'): return False
            for status in ('queued', 'in_progress', 'waiting', 'pending', 'requested'):
                if self.gh.legacy_runs(status=status)['total_count'] != 0: return False
            since = (dt.date.fromisoformat(self.day()) - dt.timedelta(days=35)).isoformat()
            runs, page, total = [], 1, None
            while True:
                result = self.gh.legacy_runs(created=since, page=page)
                if total is None: total = result['total_count']
                if total > 1000 or result['total_count'] != total: return False
                rows = result['workflow_runs']
                runs.extend(rows)
                if len(runs) >= total or not rows: break
                page += 1
            if len(runs) != total: return False
            for run in runs:
                if run['status'] != 'completed': return False
                times = [dt.datetime.fromisoformat(run[k].replace('Z', '+00:00')) for k in ('created_at', 'run_started_at', 'updated_at') if run.get(k)]
                if not times or any(t.tzinfo is None for t in times) or max(times).astimezone(KST).date().isoformat() >= self.day(): return False
            return True
        except (OSError, AttributeError, KeyError, TypeError, ValueError): return False

    def legacy_quick(self):
        if self.quick_failed: return False
        try:
            ok = str(self.gh.legacy_workflow().get('state', '')).startswith('disabled')
            now = self.clock()
            if ok and (self.quick_checked is None or (now - self.quick_checked).total_seconds() >= 60):
                ok = all(self.gh.legacy_runs(status=s)['total_count'] == 0 for s in ('in_progress', 'queued'))
                self.quick_checked = now
        except (OSError, AttributeError, KeyError, TypeError, ValueError): ok = False
        self.quick_failed = not ok
        return ok

    def public(self, kind):
        found = []
        for release in self.gh.releases():
            m = TAG.fullmatch(release.get('tag_name', ''))
            if m and m[1] == kind and not release.get('draft') and not release.get('prerelease'):
                found.append((int(m[2]), release))
        found.sort(key=lambda x: x[0], reverse=True)
        if len({n for n, _ in found}) != len(found): raise Invalid('릴리스 순번 중복')
        return [r for _, r in found]

    def verify_release(self, release, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        tag = TAG.fullmatch(release.get('tag_name', ''))
        if not tag: raise Invalid('태그 오류')
        assets = release.get('assets', [])
        names = [a.get('name') for a in assets]
        if len(names) != len(set(names)) or 'manifest.json' not in names: raise Invalid('자산 목록 오류')
        manifest_path = directory / 'manifest.json'
        self.gh.download_asset(next(a['id'] for a in assets if a['name'] == 'manifest.json'), manifest_path)
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
            lf.scan_private(manifest_path.read_bytes(), [self.env.get('LAW_API_KEY', '')])
            kind = tag[1]
            expected = {'laws_data.json', 'laws_txt.zip'} if kind == 'body' else {'law-files.zip'}
            if manifest['schema'] != SCHEMA or manifest['kind'] != kind or manifest['seq'] != int(tag[2]) or not re.fullmatch('[0-9a-f]{64}', manifest['digest']) or manifest['digest'][:12] != tag[3]: raise ValueError()
            if set(manifest['assets']) != expected or set(names) != expected | {'manifest.json'}: raise ValueError()
            for name in expected:
                asset = next(a for a in assets if a['name'] == name)
                if asset['size'] != manifest['assets'][name]['size']: raise ValueError()
        except (ValueError, TypeError, KeyError, UnicodeError): raise Invalid('manifest 오류') from None
        for name in expected:
            self.gh.download_asset(next(a['id'] for a in assets if a['name'] == name), directory / name)
        try:
            for name in expected:
                spec, path = manifest['assets'][name], directory / name
                if path.stat().st_size != spec['size'] or sha(path) != spec['sha256']: raise ValueError()
            if kind == 'body':
                laws = json.loads((directory / 'laws_data.json').read_text(encoding='utf-8'))
                if canonical_body_digest(laws) != manifest['digest'] or canonical_body_entries(laws) != manifest['laws']: raise ValueError()
                with zipfile.ZipFile(directory / 'laws_txt.zip') as z:
                    names = []
                    for name in z.namelist():
                        if not re.fullmatch(r'laws_txt/[^/\\]+\.txt', name) or '..' in name: raise ValueError()
                    for row in laws['data']:
                        name = 'laws_txt/' + re.sub(r'[\\/:*?"<>|]', '', row['title']) + '.txt'
                        names.append(name)
                        if json.loads(z.read(name)) != row['raw_data']: raise ValueError()
                    if len(z.namelist()) != len(names) or set(z.namelist()) != set(names): raise ValueError()
                    shutil.rmtree(directory / 'laws_txt', ignore_errors=True)
                    z.extractall(directory)
                self.inspect(directory)
                lf.scan_private((directory / 'laws_data.json').read_bytes(), [self.env.get('LAW_API_KEY', '')])
            else:
                if lf.files_digest(manifest['items']) != manifest['digest']: raise ValueError()
                lf.verify_zip(manifest['items'], directory / 'law-files.zip', self.rules)
                with zipfile.ZipFile(directory / 'law-files.zip') as z:
                    lf.scan_private(z.read('index.csv'), [self.env.get('LAW_API_KEY', '')])
        except (ValueError, TypeError, KeyError, UnicodeError, zipfile.BadZipFile, OSError): raise Invalid('자산 검증 실패') from None
        return manifest

    def pointer(self, release, manifest, directory, checked_day=None):
        result = {'id': release['id'], 'tag': release['tag_name'], 'seq': manifest['seq'], 'manifest_sha256': sha(Path(directory) / 'manifest.json'), 'digest': manifest['digest'], 'assets': copy.deepcopy(manifest['assets'])}
        if manifest['kind'] == 'body':
            result['checked_day'] = checked_day
            stats = self.inspect(directory)
            result['stats'] = {key: {field: row[field] for field in ('version', 'date', 'articles', 'annexes', 'links')} for key, row in stats.items()}
        return result

    def reconcile(self, kind):
        state, _ = self.gh.read_state()
        if not state: raise Missing('상태 없음')
        releases = self.public(kind)
        record = (state.get('drafts') or {}).get(kind)
        owned = self.gh.get_release(record['id']) if record else None
        if owned and owned.get('draft') is False and owned.get('tag_name') == record.get('tag') and record.get('mark') in owned.get('body', ''):
            if all(r['id'] != owned['id'] for r in releases): releases.append(owned)
            releases.sort(key=lambda r: int(TAG.fullmatch(r['tag_name'])[2]), reverse=True)
        pointer = state.get(kind) or {}
        current = next((r for r in releases if r.get('id') == pointer.get('id')), None)
        if pointer.get('id') and current is None:
            for attempt in range(3):
                current = self.gh.get_release(pointer['id'])
                if current is not None: break
                if attempt < 2: self.sleep(5)
        elif current:
            current = self.gh.get_release(current['id'])
        current_valid = False
        if current and not current.get('draft') and current.get('tag_name') == pointer.get('tag'):
            assets = {a['name']: a for a in current.get('assets', [])}
            expected = {'laws_data.json', 'laws_txt.zip'} if kind == 'body' else {'law-files.zip'}
            specs = pointer.get('assets', {})
            current_valid = (set(assets) == expected | {'manifest.json'} and set(specs) == expected and
                bool(pointer.get('manifest_sha256')) and bool(pointer.get('digest')) and
                current['tag_name'].endswith(pointer['digest'][:12]) and
                all(assets[n].get('size') == specs[n].get('size') and
                    (assets[n].get('digest') is None or assets[n]['digest'] == 'sha256:' + specs[n].get('sha256', '')) for n in expected))
            remote = assets.get('manifest.json', {}).get('digest')
            current_valid = current_valid and (remote is None or remote == 'sha256:' + pointer['manifest_sha256'])
            if current_valid and any(not a.get('digest') for a in assets.values()):
                try:
                    path = self.workdir / ('current-' + kind)
                    manifest = self.verify_release(current, path)
                    current_valid = sha(path / 'manifest.json') == pointer['manifest_sha256'] and manifest['digest'] == pointer['digest']
                except Invalid: current_valid = False
        directory = self.workdir / ('reconcile-' + kind)
        candidates = [r for r in releases if not current_valid or int(TAG.fullmatch(r['tag_name'])[2]) > pointer.get('seq', 0)]
        manifest = None
        for candidate in candidates:
            try:
                candidate = self.gh.get_release(candidate['id'])
                if not candidate or candidate.get('draft') or candidate.get('prerelease'): continue
                manifest = self.verify_release(candidate, directory)
                newest = candidate
                break
            except Invalid:
                if current_valid: return False, current
        if manifest is None:
            if current_valid: return True, current
            raise Missing('검증된 공개본 없음')
        checked_day = pointer.get('checked_day') if kind == 'body' and manifest['seq'] >= pointer.get('seq', 0) else None
        point = self.pointer(newest, manifest, directory, checked_day)
        def update(s):
            s[kind] = point
            if owned and newest['id'] == owned['id']:
                history = s.setdefault('history', {}).setdefault(kind, [])
                history[:] = [entry for entry in history if entry.get('id') != newest['id']]
                specs = copy.deepcopy(manifest['assets'])
                specs['manifest.json'] = {'size': (directory / 'manifest.json').stat().st_size, 'sha256': point['manifest_sha256']}
                history.insert(0, {'id': newest['id'], 'tag': newest['tag_name'], 'seq': manifest['seq'], 'manifest_sha256': point['manifest_sha256'], 'assets': specs})
                del history[20:]
                s.setdefault('drafts', {}).pop(kind, None)
            if kind == 'files':
                ids = {str(x['id']): x for x in manifest['items']}
                s['attempts'] = {i: v for i, v in s.get('attempts', {}).items() if i in ids and v.get('source_version') != ids[i].get('source_version')}
                s['rechecked'] = {i: v for i, v in s.get('rechecked', {}).items() if i in ids and isinstance(v, dict) and v.get('sha') == ids[i].get('sha')}
            return s
        self.commit(update)
        return bool(current_valid), newest

    def ensure_latest(self, release):
        latest = self.gh.latest()
        if latest and latest.get('id') == release['id']: return
        self.verify_release(release, self.workdir / 'latest-check')
        self.gh.set_latest(release['id'])
        latest = self.gh.latest()
        if not latest or latest.get('id') != release['id']: raise StateError('latest 확인 실패')

    def compare_body(self, old, new, laws, state):
        raw = {r['source_key']: r['raw_sha256'] for r in canonical_body_entries(laws)}
        holds = {}
        pending = False
        previous = (state.get('hold') or {}).get('body', {})
        for key, row in new.items():
            if self.rules.get('approved_body_changes', {}).get(key) == raw[key]: continue
            before = old[key]
            old_version = (before['date'], int(before['version']))
            new_version = (row['date'], int(row['version']))
            if new_version < old_version or (new_version == old_version and any(row[x] < before[x] for x in ('articles', 'annexes', 'links'))):
                raise Invalid(row['title'] + ': 이전 본문보다 후퇴')
            if new_version > old_version and any(row[x] * 2 < before[x] for x in ('articles', 'links')):
                prior = previous.get(key, {})
                if prior.get('sha256') == raw[key]: holds[key] = prior
                if prior.get('sha256') != raw[key] or prior.get('day', self.day()) >= self.day():
                    holds[key] = {'sha256': raw[key], 'day': prior.get('day', self.day()) if prior.get('sha256') == raw[key] else self.day()}
                    pending = True
                    print(row['title'] + ': 본문 대량 감소 보류')
        if pending:
            self.commit(lambda s: (s.setdefault('hold', {}).__setitem__('body', holds), s)[1])
            raise Invalid('본문 대량 감소 보류')

    def check_files_hold(self, previous, items, state):
        archived = [str(r['id']) for r in previous if r['status'] == 'ARCHIVED']
        missing = sorted(i for i in archived if i not in items or items[i]['status'] != 'ARCHIVED')
        if len(missing) < 20 or len(missing) * 10 < len(archived):
            return
        digest = hashlib.sha256(json.dumps(missing, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        prior = (state.get('hold') or {}).get('files', {})
        if prior.get('sha256') == digest and prior.get('day', self.day()) < self.day():
            return
        hold = {'sha256': digest, 'day': prior.get('day', self.day()) if prior.get('sha256') == digest else self.day()}
        self.commit(lambda s: (s.setdefault('hold', {}).__setitem__('files', hold), s)[1])
        raise Invalid('첨부 대량 감소 보류')

    def publish(self, kind, manifest_base, paths, checked_day=None):
        releases = self.gh.releases()
        state, _ = self.gh.read_state()
        seqs = [int(m[2]) for r in releases if not r.get('draft') and (m := TAG.fullmatch(r.get('tag_name', ''))) and m[1] == kind]
        draft_tag = ((state or {}).get('drafts', {}).get(kind) or {}).get('tag', '')
        draft_match = TAG.fullmatch(draft_tag)
        if draft_match and draft_match[1] == kind: seqs.append(int(draft_match[2]))
        seqs.extend(int(x.get('seq', 0)) for x in (state or {}).get('history', {}).get(kind, []))
        seq = max(seqs + [int((state or {}).get(kind, {}).get('seq', 0))]) + 1
        if seq > 999999: raise StateError('순번 초과')
        manifest = dict(manifest_base, schema=SCHEMA, kind=kind, seq=seq)
        manifest['assets'] = {Path(p).name: {'size': Path(p).stat().st_size, 'sha256': sha(p)} for p in paths}
        tag = f"law-{kind}-{seq:06d}-{manifest['digest'][:12]}"
        secrets = [self.env.get('LAW_API_KEY', '')]
        if kind == 'files':
            lf.check_public(manifest['items'], self.rules, paths[0])
            with zipfile.ZipFile(paths[0]) as z: lf.scan_private(z.read('index.csv'), secrets)
        for path in paths:
            if str(path).endswith('.json'): lf.scan_private(Path(path).read_bytes(), secrets)
        lf.scan_private(json.dumps(manifest, ensure_ascii=False).encode(), secrets)
        record = (state or {}).get('drafts', {}).get(kind)
        release = self.gh.get_release(record['id']) if record else None
        if not (release and release.get('draft') is True and release.get('tag_name') == record['tag'] and record['mark'] in release.get('body', '')):
            release = None
            if record:
                self.commit(lambda s: (s.setdefault('drafts', {}).pop(kind, None), s)[1])
        if release:
            for asset in release.get('assets', []):
                fresh = self.gh.get_release(release['id'])
                if not fresh or fresh.get('draft') is not True: raise StateError('초안 확인 실패')
                self.gh.delete_asset(asset['id'])
            release = self.gh.retag_draft(release['id'], tag, SCHEMA + ' ' + record['mark'])
            record['tag'] = tag
        else:
            mark = uuid.uuid4().hex
            release = self.gh.create_draft(tag, SCHEMA + ' ' + mark)
            record = {'id': release['id'], 'tag': tag, 'mark': mark}
        self.commit(lambda s: (s.setdefault('drafts', {}).__setitem__(kind, record), s)[1])
        for path in paths: self.gh.upload(release['id'], path)
        manifest_path = self.workdir / ('manifest-' + kind) / 'manifest.json'
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        dump(manifest_path, manifest)
        self.gh.upload(release['id'], manifest_path)
        expected = {Path(p).name: (Path(p).stat().st_size, sha(p)) for p in [*paths, manifest_path]}
        def matches(row):
            assets = row.get('assets', []) if row else []
            return len(assets) == len(expected) and len({a.get('name') for a in assets}) == len(expected) and all(a.get('name') in expected and a.get('size') == expected[a['name']][0] and (a.get('digest') is None or a['digest'] == 'sha256:' + expected[a['name']][1]) and a.get('state') == 'uploaded' for a in assets)
        for attempt in range(5):
            release = self.gh.get_release(record['id'])
            if release and release.get('draft') is True and matches(release): break
            if attempt < 4: self.sleep(5)
        else: raise StateError('초안 자산 확인 실패')
        directory = self.workdir / ('verify-' + kind)
        self.verify_release(release, directory)
        if sha(directory / 'manifest.json') != sha(manifest_path): raise Invalid('manifest 해시 불일치')
        release = self.gh.get_release(record['id'])
        if not release or release.get('draft') is not True or not matches(release): raise StateError('공개 직전 확인 실패')
        try: self.gh.publish(release['id'], kind == 'body')
        except OSError:
            actual = self.gh.get_release(release['id'])
            if not actual or actual.get('draft') is not False: raise
        point = self.pointer(release, manifest, directory)
        if state is not None:
            def update(s):
                if kind == 'body':
                    point['checked_day'] = checked_day
                    s.setdefault('health', {})['body_day'] = point['checked_day']
                s[kind] = point
                s.setdefault('hold', {}).pop(kind, None)
                s.setdefault('drafts', {}).pop(kind, None)
                history = s.setdefault('history', {}).setdefault(kind, [])
                history.insert(0, {'id': release['id'], 'tag': tag, 'seq': seq, 'manifest_sha256': point['manifest_sha256'], 'assets': {a['name']: {'size': a['size'], 'sha256': expected[a['name']][1]} for a in release['assets']}})
                del history[20:]
                if kind == 'files':
                    rows = {str(row['id']): row for row in manifest['items']}
                    s['attempts'] = {i: v for i, v in s.get('attempts', {}).items() if i in rows and rows[i]['status'] == 'PENDING'}
                    s['rechecked'] = {i: v for i, v in s.get('rechecked', {}).items() if i in rows and isinstance(v, dict) and rows[i].get('sha') == v.get('sha')}
                lf.scan_private(json.dumps(s, ensure_ascii=False).encode(), secrets)
                return s
            self.commit(update)
        return point

    def reserve(self):
        day = self.day()
        reservation = {}
        reason = ['상태 이상']
        def change(s):
            u = s.get('usage')
            if s.get('schema') != SCHEMA or not isinstance(u, dict) or not isinstance(u.get('day'), str) or not isinstance(u.get('used'), int) or isinstance(u['used'], bool) or not 0 <= u['used'] <= LIMIT or not isinstance(u.get('blocked'), bool) or 'token' not in u or (u['token'] is not None and not isinstance(u['token'], str)): return None
            try: dt.date.fromisoformat(u['day'])
            except ValueError: return None
            if u['day'] > day: return None
            if u['day'] == day and u['blocked']: reason[0] = '당일 중지'; return None
            if u['day'] == day and u['used'] == LIMIT: reason[0] = '소진'; return None
            old = u['used'] if u['day'] == day else 0
            reservation.update(day=day, old=old)
            s['usage'] = {'day': day, 'used': LIMIT, 'token': self.token, 'blocked': False}
            return s
        try:
            if not self.commit(change): return 0, reason[0]
        except (StateError, OSError): return 0, '저장 미확인'
        self.reservation = reservation
        return LIMIT - reservation['old'], '정상'

    def settle(self, actual, blocked):
        if self.reservation is None: return False
        def change(s):
            u = s.get('usage', {})
            if u.get('token') != self.token or u.get('day') != self.reservation['day']: return None
            u.update(used=self.reservation['old'] + actual, blocked=bool(blocked))
            return s
        try: return self.commit(change)
        except (StateError, OSError): return False

    def run(self):
        self.quick_failed = False
        self.quick_checked = None
        self.summary = {'body': '변화 없음', 'body_day': '없음', 'requested': 0, 'received': 0, 'failures': 0, 'missing': 0, 'remaining': 0, 'cycle': 0, 'unavailable': 0, 'tags': [], 'reason': '없음'}
        try:
            result = self._run()
            if result and self.summary['reason'] == '없음': self.summary['reason'] = '실패'
            return result
        finally:
            s = self.summary
            print(f"회차 요약: 본문={s['body']}, 마지막 본문 성공일={s['body_day']}, 첨부 요청={s['requested']}, 성공={s['received']}, 실패={s['failures']}, 404={s['missing']}, 남은={s['remaining']}, 순환={s['cycle']}, 공식 링크 없음={s['unavailable']}, 게시 태그={','.join(s['tags']) or '없음'}, 중지 사유={s['reason']}")

    def _run(self):
        self.saved = False
        if self.env.get('LAW_SYNC_LIVE') != 'on':
            print('수집 비활성화')
            return 0
        if self.env.get('LAW_SYNC_PUBLISH') == 'on':
            try:
                initial_state, _ = self.gh.read_state()
            except (OSError, StateError):
                print('상태 확인 실패')
                return 1
            if not initial_state:
                print('상태 없음. 이관 명령으로 복구')
                return 1
            if initial_state.get('phase') != 'ready':
                print('이관 미완료' if initial_state.get('phase') == 'seeding' else '상태 이상')
                return 1
        if not self.legacy_clear():
            print('기존 작업 확인 실패')
            return 1
        if self.env.get('LAW_SYNC_PUBLISH') != 'on':
            try:
                self.body_source(self.workdir / 'body', self.legacy_quick)
                self.inspect(self.workdir / 'body')
            except Exception as e:
                print('본문 실패:', str(e) if isinstance(e, (RuntimeError, Invalid)) else type(e).__name__)
                self.summary['body'] = '실패'
                return 1
            return 0
        failed = False
        body_ok = files_ok = False
        body_release = files_release = None
        try: body_ok, body_release = self.reconcile('body')
        except Missing as e: print('본문 대조 실패:', str(e))
        except Exception as e:
            print('본문 대조 확인 불가:', type(e).__name__)
            self.summary.update(body='실패', reason='본문 대조 확인 불가: ' + type(e).__name__)
            return 1
        try:
            if body_release: self.ensure_latest(body_release)
        except Exception:
            self.summary['reason'] = 'latest 확인 실패'
            return 1
        files_unconfirmed = False
        try: files_ok, files_release = self.reconcile('files')
        except Exception as e:
            print('첨부 대조 실패:', str(e) if isinstance(e, Missing) else type(e).__name__)
            failed = True
            if not isinstance(e, Missing):
                files_unconfirmed = True
                self.summary['reason'] = '첨부 대조 확인 불가: ' + type(e).__name__
        reconciled = body_ok and files_ok
        try: state, _ = self.gh.read_state()
        except Exception as e:
            self.summary.update(body='실패', reason='상태 확인 불가: ' + type(e).__name__)
            return 1
        if not state:
            self.summary['reason'] = '상태 없음'
            return 1
        body_dir = self.workdir / 'body'
        laws = None
        if not body_ok or state['body'].get('checked_day') != self.day():
            try:
                collection_day = self.day()
                self.body_source(body_dir, self.legacy_quick)
                laws = json.loads((body_dir / 'laws_data.json').read_text(encoding='utf-8'))
                digest = canonical_body_digest(laws)
                new_stats = self.inspect(body_dir)
                if digest != state['body'].get('digest'):
                    old_stats = state['body'].get('stats')
                    if old_stats is None and body_release:
                        old_dir = self.workdir / 'body-previous'
                        self.verify_release(body_release, old_dir)
                        old_stats = self.inspect(old_dir)
                    if old_stats is not None: self.compare_body(old_stats, new_stats, laws, state)
                if not body_ok or digest != state['body'].get('digest'):
                    with zipfile.ZipFile(body_dir / 'laws_txt.zip', 'w', zipfile.ZIP_DEFLATED) as z:
                        for path in sorted((body_dir / 'laws_txt').iterdir()): z.write(path, 'laws_txt/' + path.name)
                    point = self.publish('body', {'digest': digest, 'laws': canonical_body_entries(laws)}, [body_dir / 'laws_data.json', body_dir / 'laws_txt.zip'], checked_day=collection_day)
                    self.summary['body'] = '게시'
                    self.summary['tags'].append(point['tag'])
                    body_ok = True
                    body_release = self.gh.get_release(point['id'])
                    self.ensure_latest(body_release)
                else:
                    def checked(s):
                        s['body']['checked_day'] = collection_day
                        s.setdefault('health', {})['body_day'] = collection_day
                        return s
                    self.commit(checked)
            except Exception as e:
                print('본문 실패:', str(e) if isinstance(e, (RuntimeError, Invalid)) else type(e).__name__)
                self.summary['body'] = '실패'
                laws, failed = None, True
        self.summary['body_day'] = (self.gh.read_state()[0].get('body') or {}).get('checked_day') or '없음'
        if files_unconfirmed:
            return 1
        if not body_release: return 1
        try:
            if laws is None:
                self.verify_release(body_release, body_dir)
                laws = json.loads((body_dir / 'laws_data.json').read_text(encoding='utf-8'))
            if files_release is None: raise Missing('최초 이관 필요')
            files_dir = self.workdir / 'files'
            # manifest alone is sufficient to plan; the large ZIP is fetched only if rebuilding.
            files_dir.mkdir(parents=True, exist_ok=True)
            asset = next(a for a in files_release['assets'] if a['name'] == 'manifest.json')
            self.gh.download_asset(asset['id'], files_dir / 'manifest.json')
            state, _ = self.gh.read_state()
            if sha(files_dir / 'manifest.json') != state['files']['manifest_sha256']: raise Invalid('첨부 manifest 불일치')
            manifest = json.loads((files_dir / 'manifest.json').read_text(encoding='utf-8'))
            rules = self.rules
            attempts, rechecked = copy.deepcopy(state.get('attempts', {})), copy.deepcopy(state.get('rechecked', {}))
            items, queue = lf.plan(lf.extract(laws, rules), manifest['items'], attempts, rechecked, day=self.day())
            self.check_files_hold(manifest['items'], items, state)
            pending = list(queue)
            scheduled_day = self.day()
            cycle = copy.deepcopy(state.get('cycle') or {})
            due = cycle.get('last_day') != self.day() and (not cycle.get('done') or not cycle.get('started') or (dt.date.fromisoformat(self.day()) - dt.date.fromisoformat(cycle['started'])).days >= 60)
            if due:
                if cycle.get('done') or not cycle.get('started'): cycle = {'cursor': None, 'started': self.day(), 'done': False}
                cycle_ids = lf.cycle_queue(items, queue, cycle.get('cursor'))
                if cycle.get('cursor') is not None:
                    cycle_ids = [i for i in cycle_ids if int(i) > int(cycle['cursor'])]
                queue += cycle_ids
                if not cycle_ids and cycle.get('cursor') is not None:
                    cycle['done'] = True
                    cycle['last_day'] = scheduled_day
                    self.commit(lambda s: (s.__setitem__('cycle', cycle), s)[1])
            else: cycle_ids = []
            self.summary['remaining'] = len(pending)
            self.summary['unavailable'] = sum(lf.unavailable(row, attempts, self.day()) for row in items.values())
            if queue:
                if not self.legacy_clear():
                    print('첨부 다운로드 전 기존 작업 확인 실패')
                    self.summary['reason'] = '첨부 다운로드 전 기존 작업 확인 실패'
                    return 1
                allowance, reason = self.reserve()
                if reason != '정상':
                    self.summary['reason'] = reason
                    if reason in ('상태 이상', '저장 미확인', '당일 중지'): failed = True
                if allowance:
                    used = [0]
                    def allow():
                        if self.day() != self.reservation['day'] or used[0] >= allowance or not self.legacy_quick(): return False
                        used[0] += 1
                        return True
                    result = lf.download(queue, items, files_dir / 'store', allow, self.transport, self.sleep, lambda: time.monotonic(), rules, day=self.reservation['day'], previous_attempts=attempts)
                    self.summary.update(requested=result['requests'], received=len(result['received']), failures=result['failures'], missing=result['missing'], remaining=len(pending)-sum(i in pending for i in result['received']))
                    if result['stop_reason']: self.summary['reason'] = result['stop_reason']
                    if not self.settle(result['requests'], result['stop_reason'] == 'RATE_LIMIT'): raise StateError('사용량 저장 미확인')
                    for ident in result['received']: attempts.pop(ident, None)
                    attempts.update(result['attempts'])
                    rechecked.update(result['rechecked'])
                    for ident in result['replaced']: rechecked.pop(ident, None)
                    cycle_tried = [i for i in result['tried'] if i in cycle_ids]
                    if cycle_tried: cycle['cursor'] = cycle_tried[-1]
                    if cycle_tried and cycle_tried[-1] == cycle_ids[-1]: cycle['done'] = True
                    if cycle_tried: cycle['last_day'] = self.reservation['day']
                    self.summary['cycle'] = len(cycle_tried)
                    if self.quick_failed: failed = True; self.summary['reason'] = '기존 작업 재활성화'
                    health = copy.deepcopy(state.get('health') or {})
                    active_pending = [i for i in pending if not lf.unavailable(items[i], attempts, self.reservation['day'])]
                    if active_pending and any(i in active_pending for i in result['tried']) and not any(i in active_pending for i in result['received']):
                        day = self.reservation['day']
                        if health.get('idle_last_day') != day:
                            yesterday = (dt.date.fromisoformat(day) - dt.timedelta(days=1)).isoformat()
                            health['idle_days'] = health.get('idle_days', 0) + 1 if health.get('idle_last_day') == yesterday else 1
                            health['idle_last_day'] = day
                        if health['idle_days'] >= 2: failed = True
                        else: print('::warning::첨부 수집 진척 없음')
                    elif any(i in pending for i in result['received']) or not pending: health['idle_days'] = 0
                    if result['replaced'] and cycle_tried:
                        cycle = copy.deepcopy(state.get('cycle') or {})
                    self.commit(lambda s: (s.__setitem__('cycle', cycle), s.__setitem__('health', health), s)[2])
                    if result['stop_reason'] in ('ERRORS', 'RATE_LIMIT'): failed = True
            def save_attempts(s):
                s['attempts'], s['rechecked'] = attempts, rechecked
                return s
            if attempts != state.get('attempts', {}) or rechecked != state.get('rechecked', {}): self.commit(save_attempts)
            digest = lf.files_digest(items)
            if not files_ok or digest != manifest['digest']:
                for ident, version in rechecked.items():
                    if ident in items and isinstance(version, dict) and items[ident].get('source_version') == version.get('version') and items[ident].get('sha') == version.get('sha'):
                        items[ident]['verified_version'] = version['version']
                self.verify_release(files_release, files_dir / 'previous')
                out = files_dir / 'law-files.zip'
                lf.build_zip(items, files_dir / 'previous/law-files.zip', files_dir / 'store', out, rules)
                point = self.publish('files', {'digest': digest, 'items': list(items.values())}, [out])
                self.summary['tags'].append(point['tag'])
                files_ok = True
                if queue and 'result' in locals() and result['replaced'] and cycle_tried:
                    cycle['cursor'] = cycle_tried[-1]
                    cycle['done'] = cycle_tried[-1] == cycle_ids[-1]
                    cycle['last_day'] = self.reservation['day']
                    self.commit(lambda s: (s.__setitem__('cycle', cycle), s)[1])
        except Exception as e:
            print('첨부 실패:', str(e) if isinstance(e, (Missing, Invalid, StateError)) else type(e).__name__)
            failed = True
        if not failed and reconciled and body_ok and files_ok and self.saved:
            try: self.cleanup()
            except Exception as e:
                print('보존 처리 실패:', type(e).__name__)
                failed = True
        return int(failed)

    def cleanup(self):
        state, _ = self.gh.read_state()
        releases = self.gh.releases()
        targets = cleanup_targets(state, releases)
        print(f'보존 정책 대상: {len(targets)}개')
        if self.env.get('LAW_SYNC_CLEANUP') != 'on': return
        for release in targets:
            fresh = self.gh.get_release(release['id'])
            if fresh and any(r['id'] == fresh['id'] for r in cleanup_targets(state, [fresh] + [r for r in releases if r['id'] != fresh['id']])):
                self.gh.delete_release(fresh['id'])

    def seed(self, folder):
        if self.env.get('LAW_SYNC_PUBLISH') != 'on': raise StateError('게시 비활성화')
        folder = Path(folder)
        state, _ = self.gh.read_state()
        if state and state.get('phase') == 'ready':
            print('이미 완료')
            return
        if state and state.get('phase') != 'seeding': raise StateError('상태 이상')
        seed = json.loads((folder / 'state.json').read_text(encoding='utf-8'))
        inputs = [('body', ['laws_data.json', 'laws_txt.zip']), ('files', ['law-files.zip'])]
        for kind, names in inputs:
            directory = folder / kind
            fake = {'id': 0, 'tag_name': seed[kind]['tag'], 'assets': [{'id': n, 'name': n, 'size': (directory / n).stat().st_size} for n in names + ['manifest.json']]}
            class Local:
                def download_asset(_, ident, path): Path(path).write_bytes((directory / ident).read_bytes())
            original = self.gh
            try:
                self.gh = Local()
                checked = self.verify_release(fake, self.workdir / ('seed-check-' + kind))
            finally: self.gh = original
            if sha(directory / 'manifest.json') != seed[kind]['manifest_sha256'] or checked['digest'] != seed[kind]['digest'] or checked['seq'] != seed[kind]['seq']:
                raise Invalid('이관 상태 불일치')
        usage = {'day': self.day(), 'used': LIMIT, 'token': None, 'blocked': False}
        if state is None:
            state = {'schema': SCHEMA, 'phase': 'seeding', 'usage': usage}
            self.gh.create_state_branch(state)
            if self.gh.read_state()[0] != state: raise StateError('초기 상태 확인 실패')
        else:
            self.commit(lambda s: (s.__setitem__('usage', usage), s)[1])
        for kind, names in inputs:
            releases = self.public(kind)
            state, _ = self.gh.read_state()
            record = (state.get('drafts') or {}).get(kind)
            owned = self.gh.get_release(record['id']) if record else None
            if owned and owned.get('draft') is False and owned.get('tag_name') == record.get('tag') and record.get('mark') in owned.get('body', ''):
                if all(r['id'] != owned['id'] for r in releases): releases.append(owned)
                releases.sort(key=lambda r: int(TAG.fullmatch(r['tag_name'])[2]), reverse=True)
            if releases:
                verified = None
                for row in releases:
                    row = self.gh.get_release(row['id'])
                    if not row or row.get('draft') is not False: continue
                    try:
                        directory = self.workdir / ('seed-existing-' + kind)
                        verified = self.verify_release(row, directory)
                        break
                    except Invalid: continue
                if verified is None: raise Invalid('검증된 공개본 없음')
                point = self.pointer(row, verified, directory, None)
                def adopt(s):
                    s[kind] = point
                    if kind == 'body': s.setdefault('health', {})['body_day'] = None
                    if owned and row['id'] == owned['id']:
                        specs = copy.deepcopy(verified['assets'])
                        specs['manifest.json'] = {'size': (directory / 'manifest.json').stat().st_size, 'sha256': point['manifest_sha256']}
                        history = s.setdefault('history', {}).setdefault(kind, [])
                        history[:] = [entry for entry in history if entry.get('id') != row['id']]
                        history.insert(0, {'id': row['id'], 'tag': row['tag_name'], 'seq': verified['seq'], 'manifest_sha256': point['manifest_sha256'], 'assets': specs})
                        del history[20:]
                        s.setdefault('drafts', {}).pop(kind, None)
                    return s
                self.commit(adopt)
            else:
                directory = folder / kind
                manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
                point = self.publish(kind, manifest, [directory / n for n in names])
                row = self.gh.get_release(point['id'])
            if kind == 'body': self.ensure_latest(row)
        self.commit(lambda s: (s.__setitem__('phase', 'ready'), s)[1])
        if self.gh.read_state()[0].get('phase') != 'ready': raise StateError('이관 완료 확인 실패')


def cleanup_targets(state, releases):
    targets = []
    for kind in PREFIX:
        by_id = {r['id']: r for r in releases if not r.get('draft') and not r.get('prerelease')}
        valid = []
        for entry in (state.get('history') or {}).get(kind, []):
            row = by_id.get(entry.get('id'))
            if not row or row.get('tag_name') != entry.get('tag'): continue
            assets = {a.get('name'): a for a in row.get('assets', [])}
            specs = entry.get('assets', {})
            if not specs or set(assets) != set(specs) or 'manifest.json' not in specs or specs['manifest.json'].get('sha256') != entry.get('manifest_sha256'): continue
            if all(assets[n].get('size') == spec.get('size') and assets[n].get('digest') == 'sha256:' + spec.get('sha256', '') for n, spec in specs.items()):
                valid.append((entry['seq'], row))
        valid.sort(key=lambda pair: pair[0], reverse=True)
        current = (state.get(kind) or {}).get('id')
        kept = [row for _, row in valid if row['id'] == current]
        others = [row for _, row in valid if row['id'] != current]
        targets.extend(others[max(0, KEEP - len(kept)):])
    return targets


def inspect_body(directory):
    try:
        env = os.environ.copy()
        env.pop('GH_TOKEN', None)
        env.pop('LAW_API_KEY', None)
        p = subprocess.run(['node', str(ROOT / 'law_body.cjs'), 'inspect', str(directory)], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120, env=env)
        if p.returncode: raise Invalid('본문 inspect 실패')
        result = json.loads(p.stdout)
        if not isinstance(result, dict) or len(result) != 178: raise Invalid('등록 법령 수 불일치')
        return result
    except (OSError, subprocess.TimeoutExpired): raise RuntimeError('본문 inspect 실행 확인 불가') from None
    except ValueError: raise Invalid('본문 inspect 실패') from None


def body_source(directory, allow):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.pop('GH_TOKEN', None)
    try:
        p = subprocess.Popen(['node', str(ROOT / 'law_body.cjs'), 'collect', str(directory)], cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError: raise RuntimeError('본문 수집 실행 실패') from None
    events = queue.Queue()
    errors = []
    def read_stdout():
        try:
            for line in iter(p.stdout.readline, b''): events.put(line)
        finally: events.put(None)
    def read_stderr():
        errors.append(p.stderr.read())
    threading.Thread(target=read_stdout, daemon=True).start()
    stderr_thread = threading.Thread(target=read_stderr, daemon=True)
    stderr_thread.start()
    deadline = time.monotonic() + 2700
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0: raise subprocess.TimeoutExpired('collect', 2700)
            try: line = events.get(timeout=remaining)
            except queue.Empty: raise subprocess.TimeoutExpired('collect', 2700) from None
            if line is None: break
            if line.strip() == b'LAW_SYNC_NEXT':
                decision = queue.Queue(maxsize=1)
                def decide():
                    try: decision.put(bool(allow()))
                    except Exception: decision.put(False)
                threading.Thread(target=decide, daemon=True).start()
                try: permitted = decision.get(timeout=max(0.001, deadline-time.monotonic()))
                except queue.Empty: raise subprocess.TimeoutExpired('collect', 2700) from None
                p.stdin.write(b'GO\n' if permitted else b'STOP\n')
                p.stdin.flush()
                if not permitted: p.stdin.close()
        if not p.stdin.closed: p.stdin.close()
        p.wait(timeout=max(0.001, deadline-time.monotonic()))
        stderr_thread.join(timeout=max(0.001, deadline-time.monotonic()))
    except (subprocess.TimeoutExpired, OSError):
        p.kill(); p.wait()
        raise RuntimeError('본문 수집 시간 초과 또는 통신 실패') from None
    finally:
        if not p.stdin.closed: p.stdin.close()
        p.stdout.close()
        p.stderr.close()
    if p.returncode:
        message = (errors[0] if errors else b'').decode('utf-8', errors='replace').splitlines()
        line = next((x for x in message if x.startswith('본문 처리 실패: ')), '본문 collect 실패')
        key = env.get('LAW_API_KEY')
        if key: line = line.replace(key, '[REDACTED]')
        raise RuntimeError(re.sub(r'(?i)(?:oc|key|api_key)=[^\s&]+', '[REDACTED]', line))


def transport(url):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl): return None
    try: return urllib.request.build_opener(NoRedirect()).open(url, timeout=15)
    except urllib.error.HTTPError as e: return e


def main():
    args = sys.argv[1:]
    if not args or args[0] not in ('run', 'seed') or (args[0] == 'seed' and len(args) != 2): return 2
    if args[0] == 'run' and os.environ.get('LAW_SYNC_LIVE') != 'on':
        print('수집 비활성화')
        return 0
    repo = os.environ.get('GITHUB_REPOSITORY', '')
    with tempfile.TemporaryDirectory(prefix='law-sync-') as tmp:
        sync = Sync(GitHub(repo), body_source, transport, time.sleep, lambda: dt.datetime.now(dt.timezone.utc), os.environ, tmp, uuid.uuid4().hex)
        try: return sync.run() if args[0] == 'run' else (sync.seed(args[1]) or 0)
        except Exception as e:
            print('실행 실패:', type(e).__name__)
            return 1

if __name__ == '__main__': sys.exit(main())
