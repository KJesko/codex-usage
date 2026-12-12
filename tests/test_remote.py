import copy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from codex_usage.remote import (validate_remotes, collector_script, merge_snapshot,
                               fetch_remote, RemoteSync, read_snapshot)
from codex_usage.reader import UsageIndex
from codex_usage.analytics import report
from test_usage import header, context, token, usage, write_log


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'codex'
        self.log = self.root / 'sessions/one.jsonl'
        self.rows = [header('one'), context(), token('2026-10-12T07:00:00Z', usage(100, 40, 10))]
        write_log(self.log, self.rows)
        (self.root / 'auth.json').write_text('AUTH_MUST_NOT_TRANSFER')
        self.remote = validate_remotes([{'host': 'example-host', 'name': '101', 'path': '/codex'}])[0]
        self.config = {'timezone': 'UTC', 'prices': {}}

    def collect(self, previous=None):
        script = collector_script({**self.remote, 'path': str(self.root)}, previous or {})
        result = subprocess.run([sys.executable, '-X', 'utf8', '-'], input=script.encode(),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
        return json.loads(result.stdout)

    def store(self, snapshot):
        directory = self.base / 'remote'
        directory.mkdir(exist_ok=True)
        (directory / (self.remote['id'] + '.json')).write_text(json.dumps(snapshot), encoding='utf-8')
        return directory

    def sync(self, directory, reply):
        changes = []
        manager = RemoteSync(directory, lambda: changes.append(True))
        def runner(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, json.dumps(reply).encode(), b'')
        def fetch(remote, previous):
            return fetch_remote(remote, previous, runner)
        with patch('codex_usage.remote.shutil.which', return_value='ssh'), \
                patch('codex_usage.remote.fetch_remote', side_effect=fetch):
            manager.request([self.remote], force=True)
            for thread in manager.threads:
                thread.join(5)
                self.assertFalse(thread.is_alive())
        self.assertEqual(changes, [True])
        status = manager.statuses([self.remote])[0]
        self.assertFalse(status['busy'])
        return status

    def test_malformed_success_cannot_replace_working_snapshot(self):
        reply = self.collect()
        previous = merge_snapshot(reply, {})
        directory = self.store(previous)
        path = directory / (self.remote['id'] + '.json')
        before = path.read_bytes()
        row = next(iter(reply['files'].values()))
        data = row['data']
        event = data['events'][0]
        invalid_rows = [
            None, {'data': data}, {**row, 'signature': [1, 2]},
            {**row, 'data': None}, {**row, 'data': {}},
            {**row, 'data': {**data, 'meta': {'id': []}}},
            {**row, 'data': {**data, 'events': [None]}},
            {**row, 'data': {**data, 'events': [{**event, 'at': 'bad'}]}},
            {**row, 'data': {**data, 'events': [{**event, 'total': '110'}]}},
            {**row, 'data': {**data, 'limits': {'codex': {}}}},
            {**row, 'data': {**data, 'warnings': {'bad': []}}},
        ]
        invalid = [[], {**reply, 'metadata': {'one': None}}, {**reply, 'issues': None},
                   {**reply, 'metadata': {'one': {'parent': []}}}]
        invalid.extend({**reply, 'files': {**reply['files'], 'other': bad}} for bad in invalid_rows)
        for i, bad in enumerate(invalid):
            with self.subTest(case=i), self.assertRaises(ValueError):
                merge_snapshot(bad, previous)
        broken = copy.deepcopy(reply)
        next(iter(broken['files'].values()))['data'] = None
        status = self.sync(directory, broken)
        self.assertTrue(status['error'])
        self.assertEqual(status['synced_at'], previous['synced_at'])
        self.assertEqual(path.read_bytes(), before)
        index = UsageIndex([], self.base / 'cache.sqlite', [self.remote], directory)
        self.assertEqual(report(index.snapshot(), {}, self.config)['summary']['total'], 110)

    def test_transient_cache_io_failures_preserve_history_and_allow_retry(self):
        previous = merge_snapshot(self.collect(), {})
        directory = self.store(previous)
        path = directory / (self.remote['id'] + '.json')
        before = path.read_bytes()
        empty = {'version': 1, 'files': {}, 'metadata': {}}
        for operation in ('read_text', 'write_text', 'replace'):
            original = getattr(Path, operation)
            def fail_snapshot_io(target, *args, **kwargs):
                if target == path or target.suffix == '.tmp':
                    if operation == 'write_text':
                        original(target, '{', encoding='utf-8')
                    raise PermissionError('temporarily busy')
                return original(target, *args, **kwargs)
            with self.subTest(operation=operation):
                with patch.object(Path, operation, fail_snapshot_io):
                    status = self.sync(directory, empty)
                self.assertTrue(status['error'])
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(list(directory.glob('*.tmp')), [])
        self.assertFalse(self.sync(directory, empty)['error'])
        saved = read_snapshot(directory, self.remote)
        self.assertTrue(next(iter(saved['files'].values()))['retained'])
        restored = self.collect(saved)
        self.assertIn('data', next(iter(restored['files'].values())))
        self.assertFalse(self.sync(directory, restored)['error'])
        self.assertEqual(read_snapshot(directory, self.remote)['files'], previous['files'])

    def test_invalid_saved_json_cannot_break_reports_or_status(self):
        for invalid in ([], {'version': 1, 'metadata': {}, 'files': {'invalid': {}}}):
            with self.subTest(invalid=invalid):
                directory = self.store(invalid)
                self.assertEqual(read_snapshot(directory, self.remote), {})
                self.assertEqual(RemoteSync(directory, lambda: None).statuses([self.remote])[0]['files'], 0)
                status = self.sync(directory, {'version': 1, 'files': {}, 'metadata': {}})
                self.assertTrue(status['error'])
                path = directory / (self.remote['id'] + '.json')
                self.assertEqual(json.loads(path.read_text(encoding='utf-8')), invalid)

    def test_status_reuses_summary_until_snapshot_changes(self):
        previous = merge_snapshot(self.collect(), {})
        directory = self.store(previous)
        manager = RemoteSync(directory, lambda: None)
        with patch('codex_usage.remote.read_snapshot', wraps=read_snapshot) as read:
            for _ in range(10):
                self.assertEqual(manager.statuses([self.remote])[0]['files'], 1)
            self.assertEqual(read.call_count, 1)
            self.store({**previous, 'files': {}})
            self.assertEqual(manager.statuses([self.remote])[0]['files'], 0)
            self.assertEqual(read.call_count, 2)
            (directory / (self.remote['id'] + '.json')).unlink()
            self.assertIsNone(manager.statuses([self.remote])[0]['synced_at'])

    def test_collector_no_messages_or_auth_and_incremental(self):
        rows = self.rows + [{'type': 'response_item', 'payload': {'message': 'PRIVATE_CHAT_MUST_NOT_TRANSFER'}}]
        write_log(self.log, rows)
        first = merge_snapshot(self.collect(), {})
        encoded = json.dumps(first)
        self.assertNotIn('AUTH_MUST_NOT_TRANSFER', encoded)
        self.assertNotIn('PRIVATE_CHAT_MUST_NOT_TRANSFER', encoded)
        again = self.collect(first)
        self.assertTrue(all('data' not in f for f in again['files'].values()))
        merged = merge_snapshot(again, first)
        self.assertEqual(merged['files'], first['files'])
        write_log(self.log, rows + [token('2026-10-12T08:00:00Z', usage(200, 60, 20))])
        changed = merge_snapshot(self.collect(first), first)
        self.assertEqual(sum(e['total'] for f in changed['files'].values() for e in f['data']['events']), 220)

    def test_index_and_collector_agree_on_archive_and_metadata_paths(self):
        archive = self.root / 'archived_sessions' / 'archive.jsonl'
        external = self.base / 'external.jsonl'
        for path in (archive, external):
            write_log(path, [header(path.stem), *self.rows[1:]])
        db = sqlite3.connect(self.root / 'state_5.sqlite')
        try:
            db.execute('CREATE TABLE threads(id TEXT, rollout_path TEXT)')
            db.executemany('INSERT INTO threads VALUES (?, ?)',
                           [('external', str(external)), ('one', str(self.log))])
            db.commit()
        finally:
            db.close()
        local = UsageIndex([self.root], self.base / 'local.sqlite').snapshot()
        directory = self.store(merge_snapshot(self.collect(), {}))
        with patch('codex_usage.reader.project_path', wraps=lambda cwd: cwd) as resolve:
            remote = UsageIndex([], self.base / 'remote.sqlite', [self.remote], directory).snapshot()
        for snapshot in (local, remote):
            self.assertEqual(snapshot['coverage']['files'], 3)
            self.assertEqual({e['session'] for e in snapshot['events']}, {'one', 'archive', 'external'})
            self.assertEqual(sum(e['total'] for e in snapshot['events']), 330)
        resolve.assert_not_called()

    def test_unreadable_rewrite_retains_only_affected_file_until_repaired(self):
        local = UsageIndex([self.root], self.base / 'index.sqlite')
        previous = merge_snapshot(self.collect(), {})
        local.snapshot()
        other = self.root / 'sessions' / 'other.jsonl'
        write_log(other, [header('other'), *self.rows[1:]])
        for body in (b'not-json\n', b'{"type":"event_msg"'):
            with self.subTest(body=body):
                self.log.write_bytes(body)
                merged = merge_snapshot(self.collect(previous), previous)
                row = merged['files'][str(self.log.resolve())]
                self.assertTrue(row['retained'])
                self.assertTrue(merged['issues'])
                self.assertEqual(sum(e['total'] for e in row['data']['events']), 110)
                self.assertFalse(merged['files'][str(other.resolve())]['retained'])
                snapshot = local.snapshot()
                self.assertTrue(snapshot['coverage']['issues'])
                self.assertEqual(sum(e['total'] for e in snapshot['events']), 220)
                previous = merged
        write_log(self.log, self.rows + [token('2026-10-12T08:00:00Z', usage(200, 60, 20))])
        repaired = merge_snapshot(self.collect(previous), previous)
        self.assertEqual(sum(e['total'] for f in repaired['files'].values() for e in f['data']['events']), 330)
        self.assertEqual(sum(e['total'] for e in local.snapshot()['events']), 330)
        write_log(self.log, [header()])
        empty = merge_snapshot(self.collect(repaired), repaired)
        self.assertEqual(empty['files'][str(self.log.resolve())]['data']['events'], [])
        self.assertEqual(sum(e['total'] for e in local.snapshot()['events']), 110)

    def test_copies_deduplicated_machine_filter_and_offline_retention(self):
        saved = merge_snapshot(self.collect(), {})
        directory = self.store(saved)
        index = UsageIndex([self.root], self.base/'index.sqlite', [self.remote], directory)
        data = report(index.snapshot(), {}, self.config)
        self.assertEqual(data['summary']['total'], 110)  # local and remote copy, only once
        self.assertEqual(data['projects'][0]['source_name'], '101')
        self.assertTrue(data['projects'][0]['id'].startswith('ssh:'))
        self.assertEqual(report(index.snapshot(), {'source':'local'}, self.config)['summary']['total'], 0)
        source = 'ssh:' + self.remote['id']
        self.assertEqual(report(index.snapshot(), {'source':source}, self.config)['summary']['total'], 110)
        self.log.unlink()
        retained = merge_snapshot(self.collect(saved), saved)
        self.store(retained)
        data = report(index.snapshot(), {}, self.config)
        self.assertEqual(data['summary']['total'], 110)
        self.assertGreater(data['coverage']['retained_files'], 0)
        disabled = UsageIndex([], self.base/'disabled.sqlite', [{**self.remote,'enabled':False}], directory)
        self.assertEqual(disabled.snapshot()['events'], [])

    def test_missing_history_is_separate_from_dated_usage(self):
        db = sqlite3.connect(self.root/'state_5.sqlite')
        db.execute('CREATE TABLE threads(id TEXT, cwd TEXT, title TEXT, tokens_used INTEGER)')
        db.execute('INSERT INTO threads VALUES(?,?,?,?)', ('lost','/project/lost','Old',999999))
        db.commit(); db.close()
        directory = self.store(merge_snapshot(self.collect(), {}))
        index = UsageIndex([], self.base/'index.sqlite', [self.remote], directory)
        data = report(index.snapshot(), {'since':'2026-10-15'}, self.config)
        self.assertEqual(data['summary']['total'], 0)
        self.assertEqual(data['missing_projects'][0]['metadata_tokens'], 999999)
        self.assertEqual(data['missing_projects'][0]['source_name'], '101')
        self.assertEqual(data['missing_projects'][0]['sessions'], 1)

    def test_bad_config_and_argument_injection(self):
        for host in ('-oProxyCommand=bad','host;touch','host\nother','$(bad)','user host'):
            with self.assertRaises(ValueError): validate_remotes([{'host':host}])
        for row in ({'host':'ok','path':'relative'}, {'host':'ok','interval':True}, {'host':'ok','enabled':'yes'}):
            with self.assertRaises(ValueError): validate_remotes([row])
        with self.assertRaises(ValueError): validate_remotes([self.remote,self.remote])
        evil = {**self.remote, 'path': "/tmp/'; touch X; #"}
        called = []
        def runner(command, **kwargs):
            called.append(command)
            self.assertNotIn(evil['path'], command)
            self.assertIn('StrictHostKeyChecking=yes',command)
            self.assertIn('BatchMode=yes',command)
            return subprocess.CompletedProcess(command, 255, b'', b'Permission denied (publickey).')
        with patch('codex_usage.remote.shutil.which', return_value='ssh'):
            with self.assertRaisesRegex(ValueError, 'Permission denied'): fetch_remote(evil, {}, runner)
        self.assertEqual(called[0][-3:], ['example-host','python3','-'])

    def test_sync_error_preserves_cache_and_reports_failure(self):
        previous = merge_snapshot(self.collect(), {})
        directory = self.store(previous)
        changed=[]
        manager = RemoteSync(directory,lambda:changed.append(True))
        with patch('codex_usage.remote.fetch_remote',side_effect=ValueError('offline')):
            manager.request([self.remote],force=True)
            for thread in manager.threads:thread.join(5)
        self.assertEqual(read_snapshot(directory,self.remote), previous)
        status=manager.statuses([self.remote])[0]
        self.assertEqual(status['error'],'offline')
        self.assertFalse(status['busy'])
        self.assertTrue(status['synced_at'])
        self.assertTrue(changed)

    def test_incomplete_delta_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'不完整'):
            merge_snapshot({'version':1,'metadata':{},'files':{'missing':{'signature':[1,2,3]}}},{})


if __name__ == '__main__':
    unittest.main()
