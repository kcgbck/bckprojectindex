import copy
import datetime as dt
import json
import hashlib
import shutil
import os
import uuid
import unittest
import zipfile
from pathlib import Path

import law_files as lf
import law_sync as sync


class Crash(BaseException):
    pass


class FakeGitHub:
    def __init__(self):
        self.rows = []
        self.blobs = {}
        self.state = None
        self.version = 0
        self.next_id = 1
        self.writes = 0
        self.published = 0
        self.workflow = {'state': 'disabled_manually'}
        self.runs = []
        self.failure = None
        self.count = 0

    def hook(self, phase):
        self.count += 1
        if self.failure and self.failure[0] == self.count and self.failure[1] == phase:
            if phase == 'before': raise Crash()
            if self.failure[2] == 'crash': raise Crash()
            raise OSError('response lost')

    def write(self, fn):
        self.hook('before')
        self.writes += 1
        result = fn()
        self.hook('after')
        return copy.deepcopy(result)

    def releases(self): return copy.deepcopy(self.rows)
    def legacy_workflow(self):
        if isinstance(self.workflow, Exception): raise self.workflow
        return copy.deepcopy(self.workflow)
    def legacy_runs(self, status=None, created=None, page=1):
        rows = [r for r in self.runs if not status or r.get('status') == status]
        return {'total_count': len(rows), 'workflow_runs': copy.deepcopy(rows[(page-1)*100:page*100])}
    def get_release(self, ident): return next((copy.deepcopy(r) for r in self.rows if r['id'] == ident), None)
    def latest(self): return next((copy.deepcopy(r) for r in self.rows if r.get('latest') and not r.get('draft')), None)
    def set_latest(self, ident):
        for r in self.rows: r['latest'] = r['id'] == ident
    def read_state(self): return copy.deepcopy(self.state), str(self.version) if self.state is not None else None

    def write_state(self, state, blob_sha, message):
        def op():
            if blob_sha != str(self.version): raise sync.Conflict()
            self.state = copy.deepcopy(state)
            self.version += 1
        return self.write(op)

    def state_branch_exists(self): return self.state is not None

    def create_state_branch(self, state):
        def op(): self.state = copy.deepcopy(state); self.version += 1
        return self.write(op)

    def create_draft(self, tag, notes):
        def op():
            row = {'id': self.next_id, 'tag_name': tag, 'body': notes, 'draft': True, 'prerelease': False, 'assets': []}
            self.next_id += 1
            self.rows.append(row)
            return row
        return self.write(op)

    def retag_draft(self, ident, tag, notes):
        def op():
            row = next(r for r in self.rows if r['id'] == ident)
            row['tag_name'] = tag
            row['body'] = notes
            return row
        return self.write(op)

    def delete_asset(self, ident):
        def op():
            for r in self.rows: r['assets'] = [a for a in r['assets'] if a['id'] != ident]
        return self.write(op)

    def upload(self, release, path):
        def op():
            row = next(r for r in self.rows if r['id'] == (release['id'] if isinstance(release, dict) else release))
            data = Path(path).read_bytes()
            ident = self.next_id
            self.next_id += 1
            self.blobs[ident] = data
            row['assets'].append({'id': ident, 'name': Path(path).name, 'size': len(data), 'state': 'uploaded', 'digest': 'sha256:' + hashlib.sha256(data).hexdigest()})
        return self.write(op)

    def download_asset(self, ident, path): Path(path).write_bytes(self.blobs[ident])

    def publish(self, ident, latest):
        def op():
            row = next(r for r in self.rows if r['id'] == ident)
            row['draft'] = False
            if latest:
                for r in self.rows: r['latest'] = False
            row['latest'] = latest
            self.published += 1
        return self.write(op)

    def delete_release(self, ident):
        def op(): self.rows = [r for r in self.rows if r['id'] != ident]
        return self.write(op)


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path('.agent-state/law-sync/test-tmp') / uuid.uuid4().hex
        self.dir.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.dir)
        self.gh = FakeGitHub()
        self.now = dt.datetime(2026, 12, 22, 3, tzinfo=dt.timezone.utc)
        self.requests = 0
        self.body_calls = 0
        self.law = {'source_key': 'law:1', 'source_version': '1', 'title': '법', 'raw_data': {}}
        self.engine = sync.Sync(self.gh, self.body, self.transport, lambda _: None, lambda: self.now,
                                {'LAW_SYNC_LIVE': 'on', 'LAW_SYNC_PUBLISH': 'on'}, self.dir / 'work', 'run-token', inspect=self.inspect, rules={'allowed_source_keys': ['law:1']})
        self.rules = sync.ROOT / 'config/law_publish_rules.json'
        self.original_extract = lf.extract
        lf.extract = lambda laws, rules: self.original_extract(laws, {'allowed_source_keys': ['law:1']})
        self.addCleanup(setattr, lf, 'extract', self.original_extract)
        self.initial()

    def inspect(self, directory):
        rows = json.loads((Path(directory) / 'laws_data.json').read_text(encoding='utf-8'))['data']
        return {r['source_key']: {'title': r['title'], 'date': '2026-01-01', 'version': r['source_version'], 'articles': 1, 'annexes': 0, 'links': 0} for r in rows}

    def body(self, directory, allow=lambda: True):
        if not allow(): raise RuntimeError('기존 작업 확인 실패')
        self.body_calls += 1
        directory = Path(directory)
        (directory / 'laws_txt').mkdir(parents=True, exist_ok=True)
        sync.dump(directory / 'laws_data.json', {'data': [self.law]})
        sync.dump(directory / 'laws_txt/법.txt', self.law['raw_data'])

    def transport(self, url):
        self.requests += 1
        class Response:
            status = 200
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, n): return b'%PDF-1.4\ncontent\nstartxref\n0\n%%EOF\n'
        return Response()

    def initial(self):
        folder = self.dir / 'seed'
        body, files = folder / 'body', folder / 'files'
        body.mkdir(parents=True)
        files.mkdir()
        self.body(body)
        self.body_calls = 0
        with zipfile.ZipFile(body / 'laws_txt.zip', 'w') as z: z.write(body / 'laws_txt/법.txt', 'laws_txt/법.txt')
        lf.build_zip({}, None, files, files / 'law-files.zip', {'allowed_source_keys': ['law:1']})
        for kind, path, extra in [('body', body, {'digest': sync.canonical_body_digest({'data': [self.law]}), 'laws': sync.canonical_body_entries({'data': [self.law]})}), ('files', files, {'digest': lf.files_digest({}), 'items': []})]:
            names = ['laws_data.json', 'laws_txt.zip'] if kind == 'body' else ['law-files.zip']
            manifest = dict(schema=sync.SCHEMA, kind=kind, seq=1, assets={n: {'sha256': sync.sha(path / n), 'size': (path / n).stat().st_size} for n in names}, **extra)
            sync.dump(path / 'manifest.json', manifest)
        self.gh.state = {'schema': sync.SCHEMA, 'phase': 'ready', 'usage': {'day': '2026-12-21', 'used': 96, 'token': None, 'blocked': False}, 'body': {}, 'files': {}, 'attempts': {}, 'rechecked': {}}
        for kind, path in [('body', body), ('files', files)]:
            m = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
            tag = f"law-{kind}-000001-{m['digest'][:12]}"
            row = self.gh.create_draft(tag, sync.SCHEMA)
            for p in ([path / 'laws_data.json', path / 'laws_txt.zip'] if kind == 'body' else [path / 'law-files.zip']): self.gh.upload(row, p)
            self.gh.upload(row, path / 'manifest.json')
            self.gh.publish(row['id'], kind == 'body')
            self.gh.state[kind] = {'id': row['id'], 'tag': tag, 'seq': 1, 'digest': m['digest'], 'manifest_sha256': sync.sha(path / 'manifest.json'), 'assets': m['assets']}
            if kind == 'body': self.gh.state[kind]['checked_day'] = None
        self.gh.writes = self.gh.published = self.gh.count = 0

    def test_foreign_draft_and_stale_publication_remain_untouched(self):
        foreign = self.gh.create_draft('law-body-000077-aaaaaaaaaaaa', 'foreign')
        item = self.dir / 'foreign.bin'
        item.write_bytes(b'foreign')
        self.gh.upload(foreign['id'], item)
        current = self.gh.state['body']['id']
        assets = copy.deepcopy(self.gh.get_release(current)['assets'])
        original_list = self.gh.releases
        def stale():
            rows = original_list()
            next(r for r in rows if r['id'] == current)['draft'] = True
            return rows
        self.gh.releases = stale
        self.gh.upload = lambda *args: (_ for _ in ()).throw(OSError('upload failure'))
        self.law['raw_data'] = {'changed': True}
        self.assertEqual(self.engine.run(), 1)
        self.assertEqual(self.gh.get_release(current)['assets'], assets)
        self.assertEqual(self.gh.get_release(foreign['id'])['assets'][0]['name'], 'foreign.bin')
        self.assertTrue(self.gh.get_release(foreign['id'])['draft'])

    def test_cleanup_six_and_corrupted_manifest_and_disabled(self):
        self.engine.env['LAW_SYNC_CLEANUP'] = 'off'
        for i in range(6):
            self.law['raw_data'] = {'version': i}
            self.now += dt.timedelta(days=1)
            self.assertEqual(self.engine.run(), 0)
        releases = self.gh.releases()
        bodies = sorted((r for r in releases if r['tag_name'].startswith('law-body-') and not r['draft']), key=lambda r: r['tag_name'])
        self.assertEqual(len(bodies), 7)
        self.assertEqual(len(sync.cleanup_targets(self.gh.state, releases)), 1)
        target = next(r for r in self.gh.rows if r['id'] == bodies[2]['id'])
        manifest = next(a for a in target['assets'] if a['name'] == 'manifest.json')
        manifest['digest'] = 'sha256:' + '0' * 64
        self.assertEqual(sync.cleanup_targets(self.gh.state, self.gh.releases()), [])
        self.assertEqual(len([r for r in self.gh.rows if r['tag_name'].startswith('law-body-')]), 7)

    def test_recovery_after_daily_budget_exhausted(self):
        self.law['raw_data'] = {'attachment': ' '.join('/flDownload.do?flSeq='+str(i) for i in range(150))}
        sync.dump(self.dir / 'seed/state.json', self.gh.state)
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.requests, 96)
        self.gh.state = None
        self.assertEqual(self.engine.run(), 1)
        self.engine.seed(self.dir / 'seed')
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.requests, 96)
        self.now += dt.timedelta(days=1)
        self.assertEqual(self.engine.run(), 0)
        self.assertGreater(self.requests, 96)

    def test_legacy_dates_active_run_and_lookup_failure(self):
        def run(created, updated, status='completed'):
            return {'status': status, 'created_at': created, 'run_started_at': created, 'updated_at': updated}
        for row in (run('2026-12-21T14:58:00Z', '2026-12-21T15:03:00Z'),
                    run('2026-12-01T00:00:00Z', '2026-12-21T15:03:00Z')):
            self.gh.runs = [row]
            self.assertFalse(self.engine.legacy_clear())
        self.gh.runs = [run('2026-12-01T00:00:00Z', '2026-12-01T00:01:00Z') for _ in range(100)] + [run('2026-12-01T00:00:00Z', '2026-12-01T00:01:00Z', 'in_progress')]
        self.assertFalse(self.engine.legacy_clear())
        self.gh.workflow = OSError('lookup failure')
        self.assertFalse(self.engine.legacy_clear())
        self.assertFalse(self.engine.legacy_quick())

    def test_legacy_reactivated_during_body_and_files(self):
        def stopped_body(directory, allow):
            self.assertTrue(allow())
            self.gh.workflow = {'state': 'active'}
            self.assertFalse(allow())
            raise RuntimeError('stopped')
        self.engine.body_source = stopped_body
        self.assertEqual(self.engine.run(), 1)
        self.assertEqual(self.requests, 0)
        self.gh.workflow = {'state': 'disabled_manually'}
        self.engine.body_source = self.body
        self.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=1 /flDownload.do?flSeq=2'}
        def first(url):
            result = self.transport(url)
            self.gh.workflow = {'state': 'active'}
            return result
        self.engine.transport = first
        self.assertEqual(self.engine.run(), 1)
        self.assertEqual(self.requests, 1)

    def test_missing_list_entry_and_digestless_corrupt_zip(self):
        ident = self.gh.state['files']['id']
        original = self.gh.releases
        calls = [0]
        def hidden_once():
            calls[0] += 1
            return [r for r in original() if calls[0] != 1 or r['id'] != ident]
        self.gh.releases = hidden_once
        ok, release = self.engine.reconcile('files')
        self.assertTrue(ok)
        self.assertEqual(release['id'], ident)
        row = next(r for r in self.gh.rows if r['id'] == ident)
        asset = next(a for a in row['assets'] if a['name'] == 'law-files.zip')
        data = bytearray(self.gh.blobs[asset['id']]); data[len(data)//2] ^= 255
        self.gh.blobs[asset['id']] = bytes(data)
        for a in row['assets']: a.pop('digest', None)
        with self.assertRaises(sync.Missing): self.engine.reconcile('files')

    def test_body_regression_and_normal_revision(self):
        old = {'law:1': {'date': '2026-01-01', 'version': '2', 'articles': 10, 'annexes': 3, 'links': 2}}
        laws = {'data': [self.law]}
        for change in ({'version': '1'}, {'articles': 9}, {'annexes': 2}, {'links': 1}):
            new = {'law:1': dict(old['law:1'], title='법', **change)}
            with self.assertRaises(sync.Invalid): self.engine.compare_body(old, new, laws, self.gh.state)
        new = {'law:1': dict(old['law:1'], title='법', version='3', articles=7)}
        self.engine.compare_body(old, new, laws, self.gh.state)

    def test_main_disabled_variants_never_construct_clients(self):
        import sys
        from unittest.mock import patch
        for value in (None, '', 'ON', 'On', 'on ', 'true', 'off'):
            env = {'LAW_SYNC_PUBLISH': 'on'}
            if value is not None: env['LAW_SYNC_LIVE'] = value
            with self.subTest(value=value), patch.dict(os.environ, env, clear=True), patch.object(sys, 'argv', ['law_sync.py', 'run']), patch.object(sync, 'GitHub') as gh, patch.object(sync, 'body_source') as body, patch.object(sync, 'transport') as transport:
                self.assertEqual(sync.main(), 0)
                gh.assert_not_called(); body.assert_not_called(); transport.assert_not_called()

    def test_cycle_restarts_after_sixty_days(self):
        self.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=1'}
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.requests, 1)
        self.now += dt.timedelta(days=1)
        self.assertEqual(self.engine.run(), 0)
        self.assertTrue(self.gh.state['cycle']['done'])
        first = self.requests
        self.now += dt.timedelta(days=58)
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.requests, first)
        self.now += dt.timedelta(days=1)
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.requests, first + 1)

    def test_404_two_days_single_error_and_bad_usage(self):
        self.law['raw_data'] = {'attachment': ' '.join('/flDownload.do?flSeq='+str(i) for i in range(120))}
        class Missing:
            status = 404
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *args): pass
        def missing(url):
            self.requests += 1
            return Missing()
        self.engine.transport = missing
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.requests, 96)
        self.now += dt.timedelta(days=1)
        self.assertEqual(self.engine.run(), 1)
        self.assertEqual(self.requests, 192)
        self.gh.state['usage'] = {'day': 'bad'}
        self.now += dt.timedelta(days=1)
        self.assertEqual(self.engine.run(), 1)
        self.assertEqual(self.requests, 192)

    def test_single_transport_error_is_recorded(self):
        self.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=1'}
        def fail(url):
            self.requests += 1
            raise OSError('offline')
        self.engine.transport = fail
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.requests, 1)
        self.assertEqual(self.gh.state['attempts']['1']['result'], 'ERROR')

    def test_live_only_ignores_all_state_conditions(self):
        from unittest.mock import Mock
        self.engine.env['LAW_SYNC_PUBLISH'] = 'off'
        for state in (None, {'phase': 'seeding'}, {'phase': 'invalid'}, OSError('offline')):
            with self.subTest(state=state):
                self.gh.read_state = Mock(side_effect=state if isinstance(state, Exception) else None,
                                          return_value=(state, None))
                self.engine.inspect = Mock(wraps=self.inspect)
                before = self.body_calls
                self.assertEqual(self.engine.run(), 0)
                self.gh.read_state.assert_not_called()
                self.engine.inspect.assert_called_once()
                self.assertEqual(self.body_calls, before + 1)
                self.assertEqual((self.gh.writes, self.requests), (0, 0))

    def test_live_only_legacy_and_body_failures(self):
        from unittest.mock import Mock
        self.engine.env['LAW_SYNC_PUBLISH'] = 'off'
        self.gh.read_state = Mock(side_effect=AssertionError('state read'))
        self.engine.legacy_clear = Mock(return_value=False)
        self.assertEqual(self.engine.run(), 1)
        self.assertEqual(self.body_calls, 0)
        self.engine.legacy_clear.return_value = True
        self.engine.legacy_quick = Mock(return_value=False)
        self.assertEqual(self.engine.run(), 1)
        self.engine.legacy_quick.assert_called_once()
        self.assertEqual(self.body_calls, 0)
        self.engine.legacy_quick.return_value = True
        self.engine.body_source = Mock(side_effect=RuntimeError('body failed'))
        self.assertEqual(self.engine.run(), 1)
        self.assertEqual((self.gh.writes, self.requests), (0, 0))
        self.gh.read_state.assert_not_called()

    def test_publish_rejects_bad_state_before_legacy_and_collection(self):
        from unittest.mock import Mock
        self.engine.legacy_clear = Mock(side_effect=AssertionError('legacy check'))
        for state in (None, {'phase': 'seeding'}, {'phase': 'invalid'}, OSError('offline'), sync.StateError('invalid')):
            with self.subTest(state=state):
                self.gh.read_state = Mock(side_effect=state if isinstance(state, Exception) else None,
                                          return_value=(state, None))
                self.assertEqual(self.engine.run(), 1)
                self.gh.read_state.assert_called_once()
                self.engine.legacy_clear.assert_not_called()
                self.assertEqual((self.body_calls, self.gh.writes, self.requests), (0, 0, 0))

    def test_disabled_modes_and_legacy(self):
        self.engine.env['LAW_SYNC_LIVE'] = 'off'
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual((self.gh.writes, self.requests, self.body_calls), (0, 0, 0))
        self.engine.env['LAW_SYNC_LIVE'] = 'on'
        self.engine.env['LAW_SYNC_PUBLISH'] = 'off'
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual((self.gh.writes, self.requests, self.body_calls), (0, 0, 1))
        for workflow, runs in [({'state':'active'}, []), ({'state':'disabled_manually'}, [{'status':'in_progress','created_at':'2026-12-21T00:00:00Z'}]), ({'state':'disabled_manually'}, [{'status':'completed','created_at':'2026-12-22T00:00:00Z'}]), (OSError(), [])]:
            self.gh.workflow, self.gh.runs = workflow, runs
            self.assertEqual(self.engine.run(), 1)
            self.assertEqual((self.gh.writes, self.requests), (0, 0))

    def test_first_and_next_run(self):
        self.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=1'}
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual((self.gh.published, self.requests, self.gh.state['usage']['used']), (2, 1, 1))
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual((self.gh.published, self.requests), (2, 2))

    def test_recovery_after_publication_crash(self):
        self.law['raw_data'] = {'changed': True}
        original = self.gh.publish
        def crash_after(ident, latest):
            original(ident, latest)
            raise Crash()
        self.gh.publish = crash_after
        with self.assertRaises(Crash): self.engine.run()
        self.gh.publish = original
        count = self.gh.published
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.gh.published, count)
        self.assertEqual(self.gh.state['body']['seq'], 2)

    def test_reserve_and_settle(self):
        self.gh.state['usage'] = {'day': '2026-12-22', 'used': 20, 'token': None, 'blocked': False}
        self.assertEqual(self.engine.reserve(), (76, '정상'))
        self.assertEqual(self.gh.state['usage']['used'], 96)
        self.assertTrue(self.engine.settle(0, False))
        self.assertEqual(self.gh.state['usage']['used'], 20)
        self.gh.state['usage']['day'] = '2026-12-23'
        self.assertEqual(self.engine.reserve()[0], 0)
        self.gh.state['usage'] = {'day': '2026-12-22', 'used': 0, 'blocked': False}
        self.assertEqual(self.engine.reserve()[0], 0)

    def test_unconfirmed_reconciliation_stops_appropriate_work(self):
        from unittest.mock import patch
        for method, error in [('releases', OSError('unavailable')), ('read_state', sync.StateError('unavailable')), ('releases', sync.Invalid('duplicate'))]:
            with self.subTest(method=method, error=type(error).__name__):
                with patch.object(self.gh, method, side_effect=error):
                    self.assertEqual(self.engine.run(), 1)
                self.assertEqual((self.body_calls, self.requests, self.gh.published, self.gh.writes), (0, 0, 0, 0))
                self.assertNotEqual('없음', self.engine.summary['reason'])

    def test_files_reconciliation_unconfirmed_body_continues(self):
        from unittest.mock import patch
        original = self.engine.reconcile
        def reconcile(kind):
            if kind == 'files': raise OSError('unavailable')
            return original(kind)
        with patch.object(self.engine, 'reconcile', side_effect=reconcile):
            self.assertEqual(self.engine.run(), 1)
        self.assertEqual(self.body_calls, 1)
        self.assertEqual((self.requests, self.gh.published), (0, 0))
        self.assertIn('확인 불가', self.engine.summary['reason'])

    def test_seed_completed_retry_validates_releases(self):
        seed = copy.deepcopy(self.gh.state)
        sync.dump(self.dir / 'seed/state.json', seed)
        self.engine.seed(self.dir / 'seed')
        self.assertEqual((self.gh.state, self.gh.writes), (seed, 0))
        self.gh.state['usage']['used'] = 1
        self.engine.seed(self.dir / 'seed')
        self.assertEqual(self.gh.state['usage']['used'], 1)
        self.gh.state = seed
        self.gh.rows[0]['assets'].pop()
        self.engine.seed(self.dir / 'seed')
        self.assertEqual(self.gh.state, seed)

    def test_published_rounds_cleanup_latest_five(self):
        self.engine.env['LAW_SYNC_CLEANUP'] = 'on'
        for i in range(7):
            self.law['raw_data'] = {'version': i}
            self.now += dt.timedelta(days=1)
            self.assertEqual(self.engine.run(), 0)
        bodies = [r for r in self.gh.rows if r['tag_name'].startswith('law-body-') and not r['draft']]
        self.assertEqual(sorted(int(r['tag_name'].split('-')[2]) for r in bodies), [1, 4, 5, 6, 7, 8])
        self.assertTrue(all(a.get('digest', '').startswith('sha256:') for r in bodies for a in r['assets']))

    def test_seed_and_resume(self):
        self.gh.state['body']['checked_day'] = None
        seed = copy.deepcopy(self.gh.state)
        sync.dump(self.dir / 'seed/state.json', seed)
        self.gh.state = None
        # Both snapshots already exist: a resumed seed verifies and reuses them.
        self.engine.seed(self.dir / 'seed')
        self.assertEqual(self.gh.state['phase'], 'ready')
        self.assertEqual(self.gh.state['usage']['used'], 96)
        self.assertEqual(self.gh.state['usage']['day'], self.engine.day())
        self.assertEqual(self.gh.published, 0)
        self.assertIsNone(self.gh.state['body']['checked_day'])
        self.assertIsNone(self.gh.state['health']['body_day'])

    def test_bad_seed_does_not_publish(self):
        seed = copy.deepcopy(self.gh.state)
        sync.dump(self.dir / 'seed/state.json', seed)
        self.gh.state = None
        self.gh.rows = []
        (self.dir / 'seed/files/law-files.zip').write_bytes(b'broken')
        with self.assertRaises(sync.Invalid):
            self.engine.seed(self.dir / 'seed')
        self.assertEqual(self.gh.published, 0)
        self.assertEqual(self.gh.writes, 0)

    def test_digest_compatibility(self):
        import hashlib
        rows = sync.canonical_body_entries({'data': [self.law]})
        old = hashlib.sha256(json.dumps(sorted(rows, key=lambda x: x['source_key']), ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        self.assertEqual(sync.canonical_body_digest({'data': [self.law]}), old)

    def test_commit_lost_response(self):
        self.gh.failure = (2, 'after', 'lost')
        self.assertTrue(self.engine.commit(lambda s: dict(s, example=True)))
        self.assertTrue(self.gh.state['example'])

    def test_commit_waits_between_conflicts(self):
        waits = []
        self.engine.sleep = waits.append
        original = self.gh.write_state
        calls = [0]
        def conflict_once(*args):
            calls[0] += 1
            if calls[0] == 1: raise sync.Conflict()
            return original(*args)
        self.gh.write_state = conflict_once
        self.assertTrue(self.engine.commit(lambda s: dict(s, example=True)))
        self.assertEqual(waits, [2])

    def test_draft_does_not_increment_sequence(self):
        self.gh.state = {'schema': sync.SCHEMA, 'phase': 'seeding'}
        self.gh.rows = []
        m = json.loads((self.dir / 'seed/body/manifest.json').read_text(encoding='utf-8'))
        self.gh.create_draft('law-body-000001-' + m['digest'][:12], sync.SCHEMA)
        point = self.engine.publish('body', m, [self.dir / 'seed/body/laws_data.json', self.dir / 'seed/body/laws_txt.zip'])
        self.assertEqual(point['seq'], 1)

    def test_pointer_contains_assets(self):
        release = self.engine.public('body')[0]
        directory = self.dir / 'verify-point'
        manifest = self.engine.verify_release(release, directory)
        point = self.engine.pointer(release, manifest, directory)
        self.assertEqual(point['assets']['laws_data.json'], manifest['assets']['laws_data.json'])

    def test_cleanup_keeps_current_within_five(self):
        releases, manifests = [], {}
        for seq in range(1, 8):
            digest = f'{seq:064x}'
            tag = f'law-files-{seq:06d}-{digest[:12]}'
            spec = {'sha256': 'a' * 64, 'size': 1}
            releases.append({'id': seq, 'tag_name': tag, 'draft': False, 'assets': [
                {'name': 'manifest.json', 'size': 1, 'digest': 'sha256:' + 'c' * 64}, {'name': 'law-files.zip', 'size': 1, 'digest': 'sha256:' + 'a' * 64}]})
            manifests[seq] = {'schema': sync.SCHEMA, 'kind': 'files', 'seq': seq, 'digest': digest, 'assets': {'law-files.zip': spec}}
        state = {'files': {'id': 7, 'tag': releases[-1]['tag_name']}, 'history': {'files': [{'id': r['id'], 'tag': r['tag_name'], 'seq': r['id'], 'manifest_sha256': 'c' * 64, 'assets': {'manifest.json': {'size': 1, 'sha256': 'c' * 64}, 'law-files.zip': {'size': 1, 'sha256': 'a' * 64}}} for r in releases]}}
        self.assertEqual({r['id'] for r in sync.cleanup_targets(state, releases)}, {1, 2})
        state['files']['tag'] = releases[0]['tag_name']
        state['files']['id'] = 1
        self.assertEqual({r['id'] for r in sync.cleanup_targets(state, releases)}, {2, 3})
        body_releases, body_manifests = [], {}
        for seq in range(1, 8):
            digest = f'{seq:064x}'
            names = ['laws_data.json', 'laws_txt.zip']
            specs = {name: {'sha256': 'b' * 64, 'size': 1} for name in names}
            body_releases.append({'id': 10 + seq, 'tag_name': f'law-body-{seq:06d}-{digest[:12]}', 'draft': False,
                                  'assets': [{'name': 'manifest.json', 'size': 1, 'digest': 'sha256:' + 'c' * 64}] + [{'name': name, 'size': 1, 'digest': 'sha256:' + 'b' * 64} for name in names]})
            body_manifests[10 + seq] = {'schema': sync.SCHEMA, 'kind': 'body', 'seq': seq, 'digest': digest, 'assets': specs}
        state['body'] = {'id': 17, 'tag': body_releases[-1]['tag_name']}
        state['history']['body'] = [{'id': r['id'], 'tag': r['tag_name'], 'seq': r['id'] - 10, 'manifest_sha256': 'c' * 64, 'assets': {a['name']: {'size': a['size'], 'sha256': a['digest'][7:]} for a in r['assets']}} for r in body_releases]
        body_releases += [{'id': 90, 'tag_name': 'law-attachments-ce9c5b61-r3'},
                          {'id': 91, 'tag_name': 'law-body-000008-000000000000', 'draft': True},
                          {'id': 92, 'tag_name': 'law-body-000009-000000000000', 'draft': False}]
        self.assertEqual({r['id'] for r in sync.cleanup_targets(state, releases + body_releases)}, {2, 3, 11, 12})

    def test_resume_when_branch_exists_without_state(self):
        self.gh.state['body']['checked_day'] = None
        seed = copy.deepcopy(self.gh.state)
        sync.dump(self.dir / 'seed/state.json', seed)
        self.gh.state = None
        self.gh.state_branch_exists = lambda: True
        self.engine.seed(self.dir / 'seed')
        self.assertEqual(self.gh.state['phase'], 'ready')
        self.assertEqual(self.gh.state['usage']['used'], 96)

    def test_corrupt_newer_body_republishes_same_digest(self):
        old = copy.deepcopy(self.gh.state['body'])
        path = self.dir / 'seed/body'
        m = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
        self.engine.publish('body', m, [path / 'laws_data.json', path / 'laws_txt.zip'])
        self.gh.state['body'] = old
        newer = next(r for r in self.gh.rows if r['tag_name'].startswith('law-body-000002-'))
        newer['assets'] = [a for a in newer['assets'] if a['name'] != 'laws_txt.zip']
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.gh.state['body']['seq'], 3)

    def test_current_body_corrupt_without_fallback_collects(self):
        current = next(r for r in self.gh.rows if r['tag_name'] == self.gh.state['body']['tag'])
        current['assets'] = [a for a in current['assets'] if a['name'] != 'laws_txt.zip']
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.gh.state['body']['seq'], 2)

    def test_quick_checks_workflow_each_time_and_runs_every_minute(self):
        counts = {'workflow': 0, 'runs': 0}
        workflow, runs = self.gh.legacy_workflow, self.gh.legacy_runs
        def check_workflow():
            counts['workflow'] += 1
            return workflow()
        def check_runs(**kwargs):
            counts['runs'] += 1
            return runs(**kwargs)
        self.gh.legacy_workflow, self.gh.legacy_runs = check_workflow, check_runs
        self.assertTrue(self.engine.legacy_quick())
        self.assertTrue(self.engine.legacy_quick())
        self.assertEqual(counts, {'workflow': 2, 'runs': 2})
        self.now += dt.timedelta(seconds=60)
        self.assertTrue(self.engine.legacy_quick())
        self.assertEqual(counts, {'workflow': 3, 'runs': 4})
        self.gh.workflow['state'] = 'active'
        self.assertFalse(self.engine.legacy_quick())
        self.gh.workflow['state'] = 'disabled_manually'
        self.assertFalse(self.engine.legacy_quick())

    def test_seq_respects_hidden_draft_and_history(self):
        self.gh.state['drafts'] = {'body': {'id': 999, 'tag': 'law-body-000005-000000000000', 'mark': 'x'}}
        self.gh.state['history'] = {'body': [{'seq': 7}]}
        path = self.dir / 'seed/body'
        manifest = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
        point = self.engine.publish('body', manifest, [path / 'laws_data.json', path / 'laws_txt.zip'])
        self.assertEqual(point['seq'], 8)

    def test_published_owned_draft_hidden_from_list_is_adopted(self):
        path = self.dir / 'seed/body'
        manifest = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
        old = copy.deepcopy(self.gh.state['body'])
        point = self.engine.publish('body', manifest, [path / 'laws_data.json', path / 'laws_txt.zip'])
        release = self.gh.get_release(point['id'])
        mark = release['body'].split()[-1]
        self.gh.state['body'] = old
        self.gh.state['drafts'] = {'body': {'id': point['id'], 'tag': point['tag'], 'mark': mark}}
        self.gh.state['history'] = {}
        releases = self.gh.releases
        self.gh.releases = lambda: [r for r in releases() if r['id'] != point['id']]
        self.engine.reconcile('body')
        self.assertEqual(self.gh.state['body']['id'], point['id'])
        self.assertEqual(self.gh.state['history']['body'][0]['id'], point['id'])
        self.assertNotIn('body', self.gh.state['drafts'])

    def test_digest_absent_during_publish_is_verified(self):
        original = self.gh.get_release
        def without_digest(ident):
            row = original(ident)
            if row:
                for asset in row['assets']: asset.pop('digest', None)
            return row
        self.gh.get_release = without_digest
        path = self.dir / 'seed/body'
        manifest = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(self.engine.publish('body', manifest, [path / 'laws_data.json', path / 'laws_txt.zip'])['seq'], 2)

    def test_inspect_execution_failure_is_not_corruption_and_filters_env(self):
        from unittest.mock import patch
        import subprocess
        with patch('law_sync.subprocess.run', side_effect=subprocess.TimeoutExpired('node', 120)) as run:
            with self.assertRaises(RuntimeError): sync.inspect_body(self.dir)
            self.assertNotIn('GH_TOKEN', run.call_args.kwargs['env'])
            self.assertNotIn('LAW_API_KEY', run.call_args.kwargs['env'])

    def test_verify_body_removes_previous_extracted_files(self):
        directory = self.dir / 'verify-stale'
        (directory / 'laws_txt').mkdir(parents=True)
        (directory / 'laws_txt/stale.txt').write_text('stale', encoding='utf-8')
        release = self.gh.get_release(self.gh.state['body']['id'])
        self.engine.verify_release(release, directory)
        self.assertFalse((directory / 'laws_txt/stale.txt').exists())

    def test_live_only_requires_inspection(self):
        self.engine.env['LAW_SYNC_PUBLISH'] = 'off'
        def invalid(_): raise sync.Invalid('invalid')
        self.engine.inspect = invalid
        self.assertEqual(self.engine.run(), 1)

    def test_body_holds_survive_crossed_confirmation(self):
        old = {'a': {'date': '2026-01-01', 'version': '1', 'articles': 10, 'annexes': 0, 'links': 0},
               'b': {'date': '2026-01-01', 'version': '1', 'articles': 10, 'annexes': 0, 'links': 0}}
        new = {key: dict(value, date='2026-02-01', version='2', articles=1, title=key) for key, value in old.items()}
        laws = {'data': [{'source_key': k, 'source_version': '2', 'raw_data': {}} for k in old]}
        raw = {r['source_key']: r['raw_sha256'] for r in sync.canonical_body_entries(laws)}
        self.gh.state['hold'] = {'body': {'a': {'sha256': raw['a'], 'day': '2026-12-21'}}}
        with self.assertRaises(sync.Invalid): self.engine.compare_body(old, new, laws, self.gh.state)
        self.assertEqual(self.gh.state['hold']['body']['a']['day'], '2026-12-21')
        self.assertEqual(self.gh.state['hold']['body']['b']['day'], '2026-12-22')

    def test_confirmed_files_hold_survives_until_publish(self):
        previous = [{'id': str(i), 'status': 'ARCHIVED'} for i in range(20)]
        with self.assertRaises(sync.Invalid): self.engine.check_files_hold(previous, {}, self.gh.state)
        self.now += dt.timedelta(days=1)
        self.engine.check_files_hold(previous, {}, self.gh.state)
        self.assertIn('files', self.gh.state['hold'])

    def test_body_pointer_has_comparison_stats(self):
        path = self.dir / 'seed/body'
        manifest = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
        point = self.engine.publish('body', manifest, [path / 'laws_data.json', path / 'laws_txt.zip'])
        self.assertEqual(point['stats']['law:1']['version'], '1')
        self.assertEqual(point['stats']['law:1']['articles'], 1)

    def test_cycle_with_no_ids_after_cursor_finishes(self):
        from unittest.mock import patch
        self.gh.state['body']['checked_day'] = self.engine.day()
        self.gh.state['cycle'] = {'cursor': '1', 'started': '2026-12-21', 'done': False}
        with patch.object(lf, 'plan', return_value=({}, [])), patch.object(lf, 'cycle_queue', return_value=[]):
            self.assertEqual(self.engine.run(), 0)
        self.assertTrue(self.gh.state['cycle']['done'])
        self.assertEqual(self.gh.state['cycle']['last_day'], '2026-12-22')
        self.assertEqual(self.engine.summary['remaining'], 0)

    def test_unavailable_404_does_not_cause_weekly_idle_failure(self):
        self.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=50'}
        class NotFound:
            status = 404
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, n): return b''
        self.engine.transport = lambda url: NotFound()
        results = []
        for _ in range(30):
            results.append(self.engine.run())
            self.now += dt.timedelta(days=1)
        self.assertTrue(all(result == 0 for result in results[4:]))

    def test_cycle_changed_bytes_do_not_advance_on_publish_failure(self):
        self.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=1'}
        self.assertEqual(self.engine.run(), 0)
        self.now += dt.timedelta(days=61)
        class Changed:
            status = 200
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, n): return b'%PDF-1.4\nchanged\nstartxref\n0\n%%EOF\n'
        self.engine.transport = lambda url: Changed()
        publish = self.gh.publish
        self.gh.publish = lambda *args: (_ for _ in ()).throw(OSError('failure'))
        before = copy.deepcopy(self.gh.state.get('cycle') or {})
        self.assertEqual(self.engine.run(), 1)
        self.assertEqual(self.gh.state.get('cycle') or {}, before)
        self.gh.publish = publish
        self.now += dt.timedelta(days=1)
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.engine.summary['cycle'], 1)
        self.assertEqual(self.engine.summary['remaining'], 0)

    def test_idle_count_restarts_after_a_missing_day(self):
        self.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=1'}
        self.engine.transport = lambda url: (_ for _ in ()).throw(OSError('network'))
        self.engine.run()
        self.assertEqual(self.gh.state['health']['idle_days'], 1)
        self.now += dt.timedelta(days=2)
        self.engine.run()
        self.assertEqual(self.gh.state['health']['idle_days'], 1)

    def test_checked_day_uses_collection_start(self):
        original = self.body
        def across_midnight(directory, allow):
            original(directory, allow)
            self.now += dt.timedelta(days=1)
        self.engine.body_source = across_midnight
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.gh.state['body']['checked_day'], '2026-12-22')

    def test_second_legacy_check_and_run_summary(self):
        import io
        from contextlib import redirect_stdout
        self.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=1'}
        answers = iter([True, False])
        self.engine.legacy_clear = lambda: next(answers)
        output = io.StringIO()
        with redirect_stdout(output): self.assertEqual(self.engine.run(), 1)
        self.assertIn('첨부 다운로드 전 기존 작업 확인 실패', output.getvalue())
        self.assertIn('회차 요약:', output.getvalue())
        self.assertEqual(self.requests, 0)

    def test_150_items_two_days_with_redirect_and_prior_usage(self):
        self.law['raw_data'] = {'attachment': ' '.join('/flDownload.do?flSeq='+str(i) for i in range(150))}
        self.gh.state['usage'] = {'day': self.engine.day(), 'used': 20, 'token': None, 'blocked': False}
        original = self.transport
        def redirect_once(url):
            if not self.requests:
                self.requests += 1
                class Redirect:
                    status = 302
                    headers = {'Location': '/flDownload.do?flSeq=999'}
                    def __enter__(self): return self
                    def __exit__(self, *args): pass
                return Redirect()
            return original(url)
        self.engine.transport = redirect_once
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual((self.requests, self.gh.state['usage']['used']), (76, 96))
        self.now += dt.timedelta(days=1)
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual((self.requests, self.gh.state['usage']['used']), (172, 96))

    def test_files_corruption_does_not_block_body(self):
        import io
        from contextlib import redirect_stdout
        self.law['raw_data'] = {'changed': True}
        row = next(r for r in self.gh.rows if r['tag_name'] == self.gh.state['files']['tag'])
        row['assets'] = [a for a in row['assets'] if a['name'] != 'law-files.zip']
        output = io.StringIO()
        with redirect_stdout(output): self.assertEqual(self.engine.run(), 1)
        self.assertIn('최초 이관 필요', output.getvalue())
        self.assertEqual(self.gh.state['body']['seq'], 2)
        self.assertEqual(self.requests, 0)

    def test_body_failure_uses_previous_body_for_files(self):
        self.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=1'}
        path = self.dir / 'old-body'
        self.body(path)
        with zipfile.ZipFile(path / 'laws_txt.zip', 'w') as z: z.write(path / 'laws_txt/법.txt', 'laws_txt/법.txt')
        self.engine.publish('body', {'digest': sync.canonical_body_digest({'data': [self.law]}), 'laws': sync.canonical_body_entries({'data': [self.law]})}, [path / 'laws_data.json', path / 'laws_txt.zip'])
        self.gh.state['body']['checked_day'] = None
        self.engine.body_source = lambda *args: (_ for _ in ()).throw(RuntimeError('본문 실패'))
        self.assertEqual(self.engine.run(), 1)
        self.assertEqual(self.requests, 1)
        self.assertEqual(self.gh.state['files']['seq'], 2)

    def test_missing_state_stops_without_writes(self):
        self.gh.state = None
        self.assertEqual(self.engine.run(), 1)
        self.assertEqual((self.gh.writes, self.requests), (0, 0))

    def test_midnight_stops_attachment_requests(self):
        self.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=1 /flDownload.do?flSeq=2'}
        original = self.transport
        def midnight(url):
            result = original(url)
            self.now += dt.timedelta(days=1)
            return result
        self.engine.transport = midnight
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.requests, 1)
        self.assertEqual(self.gh.state['usage']['used'], 1)

    def test_reservation_crash_and_unconfirmed_write_block_requests(self):
        self.gh.state['usage'] = {'day': self.engine.day(), 'used': 0, 'token': None, 'blocked': False}
        self.assertEqual(self.engine.reserve(), (96, '정상'))
        self.assertEqual(self.engine.reserve()[0], 0)
        self.assertEqual(self.requests, 0)
        self.gh.state['usage']['used'] = 0
        self.gh.write_state = lambda *args: (_ for _ in ()).throw(sync.Conflict())
        self.assertEqual(self.engine.reserve()[0], 0)
        self.assertEqual(self.requests, 0)

    def test_corrupt_newer_files_republishes_same_digest(self):
        old = copy.deepcopy(self.gh.state['files'])
        path = self.dir / 'seed/files'
        m = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
        self.engine.publish('files', m, [path / 'law-files.zip'])
        self.gh.state['files'] = old
        newer = next(r for r in self.gh.rows if r['tag_name'].startswith('law-files-000002-'))
        newer['assets'] = [a for a in newer['assets'] if a['name'] != 'law-files.zip']
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.gh.state['files']['seq'], 3)

    def test_links_only_never_request(self):
        self.engine.rules = {'allowed_source_keys': []}
        lf.extract = lambda laws, rules: self.original_extract(laws, rules)
        self.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=1'}
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.requests, 0)
        release = self.engine.public('files')[0]
        manifest = self.engine.verify_release(release, self.dir / 'links-only')
        self.assertEqual(manifest['items'][0]['status'], 'LINK_ONLY')
        with zipfile.ZipFile(self.dir / 'links-only/law-files.zip') as z:
            self.assertEqual(set(z.namelist()), {'index.csv', 'SHA256SUMS'})

    def test_identical_body_does_not_publish(self):
        self.assertEqual(self.engine.run(), 0)
        self.assertEqual(self.gh.published, 0)
        self.assertEqual(self.gh.state['body']['seq'], 1)

    def test_missing_current_rolls_back_to_verified_release(self):
        self.law['raw_data'] = {'changed': True}
        path = self.dir / 'new-body'
        self.body(path)
        with zipfile.ZipFile(path / 'laws_txt.zip', 'w') as z: z.write(path / 'laws_txt/법.txt', 'laws_txt/법.txt')
        self.engine.publish('body', {'digest': sync.canonical_body_digest({'data': [self.law]}), 'laws': sync.canonical_body_entries({'data': [self.law]})}, [path / 'laws_data.json', path / 'laws_txt.zip'])
        tag = self.gh.state['body']['tag']
        self.gh.rows = [r for r in self.gh.rows if r['tag_name'] != tag]
        ok, release = self.engine.reconcile('body')
        self.assertFalse(ok)
        self.assertEqual(self.gh.state['body']['seq'], 1)
        self.assertEqual(release['tag_name'], self.gh.state['body']['tag'])
        self.assertIsNone(self.gh.state['body']['checked_day'])

    def test_corrupt_current_rolls_back_to_verified_release(self):
        self.law['raw_data'] = {'changed': True}
        path = self.dir / 'new-body'
        self.body(path)
        with zipfile.ZipFile(path / 'laws_txt.zip', 'w') as z: z.write(path / 'laws_txt/법.txt', 'laws_txt/법.txt')
        self.engine.publish('body', {'digest': sync.canonical_body_digest({'data': [self.law]}), 'laws': sync.canonical_body_entries({'data': [self.law]})}, [path / 'laws_data.json', path / 'laws_txt.zip'])
        row = next(r for r in self.gh.rows if r['tag_name'] == self.gh.state['body']['tag'])
        row['assets'] = [a for a in row['assets'] if a['name'] != 'laws_txt.zip']
        ok, release = self.engine.reconcile('body')
        self.assertFalse(ok)
        self.assertEqual(self.gh.state['body']['seq'], 1)
        self.assertEqual(release['tag_name'], self.gh.state['body']['tag'])
        self.assertIsNone(self.gh.state['body']['checked_day'])

    def test_unresolved_corruption_does_not_cleanup(self):
        old = copy.deepcopy(self.gh.state['body'])
        path = self.dir / 'seed/body'
        m = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
        self.engine.publish('body', m, [path / 'laws_data.json', path / 'laws_txt.zip'])
        self.gh.state['body'] = old
        newer = next(r for r in self.gh.rows if r['tag_name'].startswith('law-body-000002-'))
        newer['assets'] = [a for a in newer['assets'] if a['name'] != 'laws_txt.zip']
        self.engine.body_source = lambda *args: (_ for _ in ()).throw(RuntimeError('수집 실패'))
        self.engine.cleanup = lambda: self.fail('불일치가 남은 상태에서 보존 정책 실행')
        self.assertEqual(self.engine.run(), 1)

    def test_dry_run_failure_summary(self):
        import io
        from contextlib import redirect_stdout
        self.engine.env['LAW_SYNC_PUBLISH'] = 'off'
        self.engine.body_source = lambda *args: (_ for _ in ()).throw(RuntimeError('수집 실패'))
        output = io.StringIO()
        with redirect_stdout(output): self.assertEqual(self.engine.run(), 1)
        self.assertIn('본문=실패', output.getvalue())

class FailureMatrixTest(unittest.TestCase):
    def test_all_write_interruption_points(self):
        def fixture():
            case = SyncTest('test_first_and_next_run')
            case.setUp()
            case.law['raw_data'] = {'attachment': '/flDownload.do?flSeq=1'}
            return case
        probe = fixture()
        try:
            self.assertEqual(probe.engine.run(), 0)
            total = probe.gh.count // 2
        finally: probe.doCleanups()
        self.assertGreater(total, 0)
        for n in range(1, total + 1):
            for phase, mode in [('before', 'crash'), ('after', 'crash'), ('after', 'lost')]:
                with self.subTest(write=n, phase=phase, mode=mode):
                    case = fixture()
                    try:
                        original_tags = {r['tag_name'] for r in case.gh.rows}
                        case.gh.failure = (2*n - (phase == 'before'), phase, mode)
                        try: case.engine.run()
                        except Crash: pass
                        case.gh.failure = None
                        for _ in range(2): case.engine.run()
                        self.assertLessEqual(case.requests, 96)
                        self.assertGreaterEqual(case.gh.state['usage']['used'], case.requests)
                        self.assertTrue(original_tags.issubset({r['tag_name'] for r in case.gh.rows}))
                        for kind in ('body', 'files'):
                            releases = case.engine.public(kind)
                            digests = []
                            for release in releases:
                                manifest = case.engine.verify_release(release, case.dir / ('matrix-' + str(release['id'])))
                                digests.append(manifest['digest'])
                            self.assertEqual(len(digests), len(set(digests)))
                            self.assertEqual(releases[0]['tag_name'], case.gh.state[kind]['tag'])
                    finally: case.doCleanups()

    def test_seed_all_write_interruption_points(self):
        def fixture():
            case = SyncTest('test_seed_and_resume')
            case.setUp()
            sync.dump(case.dir / 'seed/state.json', case.gh.state)
            case.gh = FakeGitHub()
            case.engine.gh = case.gh
            return case
        probe = fixture()
        try:
            probe.engine.seed(probe.dir / 'seed')
            total = probe.gh.count // 2
        finally: probe.doCleanups()
        for n in range(1, total + 1):
            for phase in ('before', 'after'):
                with self.subTest(write=n, phase=phase):
                    case = fixture()
                    try:
                        case.gh.failure = (2*n - (phase == 'before'), phase, 'crash')
                        try: case.engine.seed(case.dir / 'seed')
                        except Crash: pass
                        case.gh.failure = None
                        case.engine.seed(case.dir / 'seed')
                        self.assertEqual(case.gh.state['phase'], 'ready')
                        self.assertEqual(case.gh.state['usage']['used'], 96)
                        for kind in ('body', 'files'):
                            self.assertEqual(case.engine.public(kind)[0]['id'], case.gh.state[kind]['id'])
                    finally: case.doCleanups()

    @unittest.skipUnless(os.environ.get('LAW_SYNC_SEED_TEST') == '1', '실제 이관본 시험은 명시적으로 실행')
    def test_real_seed_with_mock_requests(self):
        import shutil
        folder = Path('.agent-state/law-sync/seed')
        gh = FakeGitHub()
        work = Path('.agent-state/law-sync/test-tmp') / uuid.uuid4().hex
        work.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, work)
        calls = []
        def body(directory, allow):
            shutil.copytree(folder / 'body', directory, dirs_exist_ok=True)
        class Response:
            status = 404
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *args): pass
        def transport(url):
            calls.append(url)
            return Response()
        now = dt.datetime(2026, 12, 23, 3, tzinfo=dt.timezone.utc)
        engine = sync.Sync(gh, body, transport, lambda _: None, lambda: now,
                           {'LAW_SYNC_LIVE': 'on', 'LAW_SYNC_PUBLISH': 'on'}, work, 'seed-test')
        engine.seed(folder)
        self.assertEqual(engine.run(), 0)
        self.assertLessEqual(len(calls), 96)
        self.assertEqual(len(calls), 0)
        self.assertEqual(gh.state['usage']['used'], 96)



class RealBodySourceTest(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        self.dir = Path('.agent-state/law-sync/test-tmp') / uuid.uuid4().hex
        self.dir.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.dir)
        self.counter = self.dir / 'calls'
        mock = self.dir / 'mock.cjs'
        mock.write_text(r"""
const fs = require('fs');
const registry = require(process.cwd() + '/config/law_registry.json');
const rows = process.env.MOCK_SEED ? JSON.parse(fs.readFileSync(process.env.MOCK_SEED, 'utf8')).data : [];
global.setTimeout = (fn, ms, ...args) => require('timers').setTimeout(fn, Math.min(ms, 1), ...args);
global.fetch = async address => {
  fs.appendFileSync(process.env.MOCK_COUNTER, 'x');
  if (process.env.MOCK_FAIL === '1') throw Error('network');
  const u = new URL(address);
  const item = registry.find(i => {
    const a = new URL(i.api);
    return a.searchParams.get('target') === u.searchParams.get('target') &&
      (a.searchParams.get('ID') === u.searchParams.get('ID') && u.searchParams.has('ID') && !u.searchParams.has('LID') ||
       a.searchParams.get('MST') === u.searchParams.get('MST') && u.searchParams.has('MST') ||
       i.source_key.split(':')[1] === (u.searchParams.get('LID') || u.searchParams.get('ID')));
  });
  if (!item) throw Error('unknown fixture');
  const kind = item.source_key.split(':')[0], id = item.source_key.split(':')[1];
  let raw;
  if (rows.length) raw = structuredClone(rows.find(r => r.source_key === item.source_key).raw_data);
  else if (kind === 'law') raw = {법령:{법령키:'123',기본정보:{법령ID:id,법령명_한글:item.name,시행일자:'20200101'},조문:{조문단위:{조문여부:'조문',조문내용:'본문'}},부칙:[],개정문:'',제개정이유:''}};
  else if (kind === 'admrul') raw = {AdmRulService:{행정규칙기본정보:{행정규칙ID:id,행정규칙일련번호:'123',행정규칙명:item.name,시행일자:'20200101',현행여부:'Y'},조문내용:['본문'],부칙:[],첨부파일:[]}};
  else raw = {OrdinService:{자치법규기본정보:{자치법규ID:id,자치법규일련번호:'123',자치법규명:item.name,시행일자:'20200101'},조문:{조:{조내용:'본문'}},부칙:[]}};
  if (kind === 'admrul') {
    const info = raw.AdmRulService.행정규칙기본정보;
    if (u.searchParams.has('ID')) {info.행정규칙일련번호 = u.searchParams.get('ID'); info.행정규칙ID = (item.previous_source_key || item.source_key).split(':')[1];}
    else info.현행여부 = 'Y';
  } else if (kind === 'ordin' && u.searchParams.has('MST')) {
    const info = (raw.OrdinService || raw.LawService).자치법규기본정보;
    info.자치법규일련번호 = u.searchParams.get('MST'); info.자치법규ID = (item.previous_source_key || item.source_key).split(':')[1];
  }
  return {ok:true, text:async()=>JSON.stringify(raw)};
};
""", encoding='utf-8')
        values = {'NODE_OPTIONS': '--require ' + mock.resolve().as_posix(), 'MOCK_COUNTER': str(self.counter.resolve()),
                  'LAW_SYNC_LIVE': 'on', 'LAW_API_KEY': 'test-key'}
        self.patch = patch.dict(os.environ, values)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def count(self):
        return len(self.counter.read_text()) if self.counter.exists() else 0

    def test_node_exits_with_input_pipe_open(self):
        import subprocess
        for mode in ('stop', 'failure'):
            env = os.environ.copy()
            if mode == 'failure': env['LAW_API_KEY'] = ''
            proc = subprocess.Popen(['node', str(sync.ROOT / 'law_body.cjs'), 'collect', str(self.dir / mode)],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            try:
                if mode == 'stop':
                    self.assertEqual(proc.stdout.readline().strip(), b'LAW_SYNC_NEXT')
                    proc.stdin.write(b'STOP\n'); proc.stdin.flush()
                self.assertEqual(proc.wait(timeout=10), 1)
                lines = proc.stderr.read().decode('utf-8').splitlines()
                self.assertEqual(len(lines), 1)
                self.assertIn('수집 중지' if mode == 'stop' else 'API 키 누락', lines[0])
            finally:
                if proc.poll() is None: proc.kill(); proc.wait()
                proc.stdin.close(); proc.stdout.close(); proc.stderr.close()

    def test_real_node_refuses_before_fetch(self):
        import time
        started = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, '수집 중지'):
            sync.body_source(self.dir / 'body', lambda: False)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(self.count(), 0)

    def test_real_node_refuses_after_allowed_fetches(self):
        count = iter([True, True, True, False])
        with self.assertRaisesRegex(RuntimeError, '수집 중지'):
            sync.body_source(self.dir / 'body', lambda: next(count))
        self.assertEqual(self.count(), 3)

    def test_real_node_three_connection_errors(self):
        import time
        os.environ['MOCK_FAIL'] = '1'
        started = time.monotonic()
        with self.assertRaises(RuntimeError) as error:
            sync.body_source(self.dir / 'body', lambda: True)
        self.assertIn(json.loads((sync.ROOT / 'config/law_registry.json').read_text(encoding='utf-8'))[0]['name'], str(error.exception))
        self.assertEqual(self.count(), 3)
        self.assertLess(time.monotonic() - started, 10)

    @unittest.skipUnless(os.environ.get('LAW_SYNC_SEED_TEST') == '1', '실제 이관본 시험은 명시적으로 실행')
    def test_real_node_collects_seed_and_inspects_digest(self):
        seed = sync.ROOT / '.agent-state/law-sync/seed/body/laws_data.json'
        os.environ['MOCK_SEED'] = seed.resolve().as_posix()
        body = self.dir / 'body'
        sync.body_source(body, lambda: True)
        self.assertEqual(len(sync.inspect_body(body)), 178)
        self.assertEqual(sync.canonical_body_digest(json.loads(seed.read_text(encoding='utf-8'))),
                         sync.canonical_body_digest(json.loads((body / 'laws_data.json').read_text(encoding='utf-8'))))

class GitHubTest(unittest.TestCase):
    def test_invalid_phase_stops_before_legacy_or_collection(self):
        class GH:
            def read_state(self): return {'phase': 'invalid'}, 'sha'
            def legacy_workflow(self): raise AssertionError('legacy 조회 금지')
        engine = sync.Sync(GH(), lambda *args: self.fail('본문 요청 금지'), None,
                           lambda _: None, lambda: dt.datetime.now(dt.timezone.utc),
                           {'LAW_SYNC_LIVE': 'on', 'LAW_SYNC_PUBLISH': 'on'}, self.workdir(), 'test')
        self.assertEqual(engine.run(), 1)

    def test_http_status_is_taken_only_from_headers(self):
        import subprocess
        def runner(args, **kwargs):
            return subprocess.CompletedProcess(args, 1, b'HTTP/1.1 403 Forbidden\r\n\r\n{"message":"404 409"}', b'404 409')
        gh = sync.GitHub('owner/repo', run=runner)
        with self.assertRaisesRegex(OSError, '403'):
            gh.read_state()

    def test_http_conflicts_and_missing_status(self):
        import subprocess
        response = [404, '{"message":"missing"}']
        def runner(args, **kwargs):
            return subprocess.CompletedProcess(args, 1, f'HTTP/1.1 {response[0]} Error\r\n\r\n{response[1]}'.encode(), b'')
        gh = sync.GitHub('owner/repo', run=runner)
        self.assertEqual(gh.read_state(), (None, None))
        response[:] = [409, '{}']
        with self.assertRaises(sync.Conflict): gh.write_state({}, 'old', 'test')
        response[:] = [422, '{"message":"sha was not supplied"}']
        with self.assertRaises(sync.Conflict): gh.write_state({}, 'old', 'test')
        response[:] = [422, '{"message":"validation failed"}']
        with self.assertRaisesRegex(OSError, '422'): gh.write_state({}, 'old', 'test')
        response[:] = [422, '{"message":"Reference already exists"}']
        with self.assertRaises(sync.Conflict): gh.api('git/refs', 'POST', {}, conflict='ref')
        gh.run = lambda args, **kw: subprocess.CompletedProcess(args, 1, b'no status', b'HTTP 404')
        with self.assertRaises(OSError): gh.read_state()

    def test_upload_by_id_and_lost_response(self):
        import subprocess
        path = self.workdir() / 'asset.txt'
        path.write_bytes(b'abc')
        calls = []
        def runner(args, **kwargs):
            calls.append(args)
            if len(calls) == 1: raise subprocess.TimeoutExpired(args, 1)
            return subprocess.CompletedProcess(args, 0, b'HTTP/2 200 OK\r\n\r\n{"assets":[{"name":"asset.txt","size":3,"state":"uploaded"}]}', b'')
        gh = sync.GitHub('owner/repo', run=runner)
        self.assertEqual(gh.upload(42, path)['name'], 'asset.txt')
        self.assertIn('https://uploads.github.com/repos/owner/repo/releases/42/assets?name=asset.txt', calls[0])
        self.assertIn('-i', calls[0])

    def workdir(self):
        path = Path('.agent-state/law-sync/test-tmp') / uuid.uuid4().hex
        path.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, path)
        return path

    def test_gh_commands_and_lost_response(self):
        import subprocess
        calls = []
        def runner(args, **kwargs):
            calls.append((args, kwargs))
            if len(calls) == 1:
                return subprocess.CompletedProcess(args, 0, b'HTTP/2 201 Created\r\n\r\n{"id":1,"tag_name":"law-body-test"}', b'')
            raise subprocess.TimeoutExpired(args, 120)
        gh = sync.GitHub('owner/repo', run=runner)
        self.assertEqual(gh.create_draft('law-body-test', sync.SCHEMA)['id'], 1)
        self.assertEqual(calls[0][0][:6], ['gh', 'api', '-i', '--method', 'POST', 'repos/owner/repo/releases'])
        self.assertEqual(json.loads(calls[0][1]['input'])['draft'], True)
        with self.assertRaises(OSError): gh.write_state({'schema': sync.SCHEMA}, 'old-sha', 'update')
        self.assertIn('repos/owner/repo/contents/state.json', calls[1][0])
        self.assertEqual(json.loads(calls[1][1]['input'])['sha'], 'old-sha')

    def test_workflow_configuration(self):
        text = (sync.ROOT / '.github/workflows/law-sync.yml').read_text(encoding='utf-8')
        for value in ("'10 15 * * *'", "'45 15 * * *'", "'10 21 * * *'", 'workflow_dispatch:', 'contents: write', 'actions: read', 'cancel-in-progress: false', 'group: law-sync', 'timeout-minutes: 90', 'vars.LAW_SYNC_LIVE', 'vars.LAW_SYNC_PUBLISH', "github.ref == 'refs/heads/main'", "github.repository == 'kcgbck/bckprojectindex'"):
            self.assertIn(value, text)

    def test_body_error_is_redacted_and_has_timeout(self):
        import os
        import subprocess
        from unittest.mock import patch
        old = os.environ.get('LAW_API_KEY')
        os.environ['LAW_API_KEY'] = 'private-test-key'
        try:
            import io
            from unittest.mock import Mock
            proc = Mock(returncode=1, stdin=io.BytesIO(), stdout=io.BytesIO(b''), stderr=io.BytesIO('본문 처리 실패: 법령: 연결 오류 private-test-key'.encode()))
            with patch.object(sync.subprocess, 'Popen', return_value=proc):
                with self.assertRaises(RuntimeError) as error:
                    sync.body_source(self.workdir() / 'body', lambda: True)
                self.assertIn('법령: 연결 오류', str(error.exception))
                self.assertNotIn('private-test-key', str(error.exception))
                self.assertLessEqual(proc.wait.call_args.kwargs['timeout'], 2700)
        finally:
            if old is None: os.environ.pop('LAW_API_KEY', None)
            else: os.environ['LAW_API_KEY'] = old

    def test_transfer_timeout_and_streamed_download(self):
        import subprocess
        calls = []
        def runner(args, **kwargs):
            calls.append(kwargs)
            if hasattr(kwargs.get('stdout'), 'write'): kwargs['stdout'].write(b'asset')
            return subprocess.CompletedProcess(args, 0, b'HTTP/2 201 Created\r\n\r\n{"name":"upload","size":3,"state":"uploaded"}', b'')
        gh = sync.GitHub('owner/repo', run=runner)
        path = self.workdir()
        (path / 'upload').write_bytes(b'abc')
        gh.upload(1, path / 'upload')
        gh.download_asset(1, path / 'download')
        self.assertEqual([x['timeout'] for x in calls], [1800, 1800])
        self.assertNotEqual(calls[1]['stdout'], subprocess.PIPE)
        self.assertEqual((path / 'download').read_bytes(), b'asset')

    def test_status_and_secret_boundaries(self):
        import os
        import subprocess
        captured = []
        def runner(args, **kwargs):
            captured.append((args, kwargs))
            return subprocess.CompletedProcess(args, 1, b'HTTP/2 404 Not Found\r\n\r\n{}', b'HTTP 404: missing')
        old = os.environ.get('LAW_API_KEY')
        os.environ['LAW_API_KEY'] = 'private-value'
        try:
            gh = sync.GitHub('owner/repo', run=runner)
            self.assertEqual(gh.read_state(), (None, None))
            self.assertNotIn('LAW_API_KEY', captured[0][1]['env'])
            self.assertNotIn('private-value', str(captured[0][0]))
            self.assertGreater(captured[0][1]['timeout'], 0)
            def fail(args, **kwargs):
                return subprocess.CompletedProcess(args, 1, b'HTTP/2 403 Forbidden\r\n\r\n{}', b'HTTP 403: private-value')
            gh.run = fail
            with self.assertRaises(OSError) as error:
                gh.read_state()
            self.assertNotIn('private-value', str(error.exception))
        finally:
            if old is None: os.environ.pop('LAW_API_KEY', None)
            else: os.environ['LAW_API_KEY'] = old

if __name__ == '__main__': unittest.main()
