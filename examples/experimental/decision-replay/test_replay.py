#!/usr/bin/env python3
"""Independent checks for the disposable CurrierForge replay."""

import base64
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent
CORE = ROOT.parents[2] / 'currierforge.py'
CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
STAMP = '2026-12-10T23:59:30+00:00'
INVOKE = (
    'from datetime import datetime; import runpy, sys; '
    'entry = runpy.run_path(sys.argv[1])["main"]; '
    'raise SystemExit(entry(sys.argv[3:], now=datetime.fromisoformat(sys.argv[2])))'
)


def command(argv, env=None, timeout=30):
    return subprocess.run(argv, env=env, capture_output=True, timeout=timeout,
                          creationflags=CREATE_NO_WINDOW)


def frozen_cli(store, *argv, now=STAMP):
    return command([sys.executable, '-B', '-c', INVOKE, str(CORE),
                    now, *argv], env=dict(os.environ, BUS_DIR=str(store)))


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def store_snapshot(store):
    return {path.name: digest(path) for path in store.iterdir() if path.is_file()}


class FrozenCommandOracle(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix='oracle-')
        self.addCleanup(scratch.cleanup)
        self.store = Path(scratch.name) / 'bus'

    def checked(self, *args, now=STAMP):
        result = frozen_cli(self.store, *args, now=now)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b'')
        return result.stdout

    def post(self, text, to='B,C', now=STAMP):
        return self.checked('post', '--from', 'A', '--to', to, '--type', 'TASK',
                            '--thread', 'alpha', '--body', text, now=now).decode().strip()

    def test_real_empty_and_nonzero_empty_have_distinct_status(self):
        clean = frozen_cli(self.store, 'inbox', '--to', 'B')
        failed = frozen_cli(self.store, 'inbox', '--to', 'B', '--after', 'not-a-position!')
        self.assertEqual((clean.returncode, clean.stdout, clean.stderr), (0, b'', b''))
        self.assertEqual(failed.stdout, b'')
        self.assertNotEqual(failed.returncode, 0)
        self.assertTrue(failed.stderr)
        self.assertFalse(self.store.exists())

    def test_actual_lock_fails_with_stderr_and_then_read_recovers(self):
        message = self.post('A real lock fixture')
        db_path = self.store / 'currierforge.sqlite3'
        with closing(sqlite3.connect(db_path)) as db:
            mode = db.execute('PRAGMA journal_mode = DELETE').fetchone()[0]
            self.assertEqual(mode, 'delete')
            db.execute('BEGIN EXCLUSIVE')
            try:
                locked = frozen_cli(self.store, 'inbox', '--to', 'B')
                self.assertNotEqual(locked.returncode, 0)
                self.assertEqual(locked.stdout, b'')
                self.assertIn(b'store busy; retry', locked.stderr)
            finally:
                db.rollback()
        resumed = json.loads(self.checked('inbox', '--to', 'B'))
        self.assertEqual([entry['id'] for entry in resumed['events']], [message])

    def test_exact_bytes_and_checkpoint_oracle(self):
        body = 'Old unread task α\nSecond line\n'
        old = self.post(body, now='2026-10-10T12:05:00+00:00')
        broadcast = self.post('Broadcast invited everyone', to='@ALL')
        self.post('An unrelated task', to='D')
        initial = self.checked('inbox', '--to', ' B ', '--limit', '1')
        page = json.loads(initial)
        saved = page['position']
        self.assertEqual([entry['id'] for entry in page['events']], [old])
        self.assertEqual(initial, self.checked('inbox', '--to', 'B', '--limit', '1'))
        self.checked('seen', old, '--from', 'B')
        before = store_snapshot(self.store)
        delta = self.checked('inbox', '--to', 'B', '--after', saved)
        events = json.loads(delta)['events']
        self.assertEqual([entry['op'] for entry in events], ['post', 'seen'])
        self.assertEqual(events[0]['id'], broadcast)
        self.assertEqual(events[1]['parent'], old)
        self.assertEqual(delta, self.checked('inbox', '--to', 'B', '--after', saved))
        checkpoint = json.loads(delta)['position']
        self.assertEqual(self.checked('inbox', '--to', 'B', '--after', checkpoint), b'')
        self.assertEqual(self.checked('fetch', events[1]['id'], '--to', 'B'),
                         f'READ {old} BY B @ {STAMP}\n'.encode())
        old_text = self.checked('fetch', old, '--to', 'B', '--raw')
        self.assertTrue(old_text.partition(b'\n---\n')[2].startswith(body.encode()))
        backlog = self.checked('read', '--all-hours', '--open', '--to', 'B')
        self.assertIn(f'### {old}\n'.encode(), backlog)
        self.assertIn(f'### {broadcast}\n'.encode(), backlog)
        hidden = frozen_cli(self.store, 'fetch', old, '--to', 'D')
        unknown = frozen_cli(self.store, 'fetch', 'MSG-absent-fixture', '--to', 'D')
        self.assertNotEqual(hidden.returncode, 0)
        self.assertEqual((hidden.returncode, hidden.stdout, hidden.stderr),
                         (unknown.returncode, b'', unknown.stderr))
        self.assertEqual(store_snapshot(self.store), before)


def position(recipient, message_id):
    encoded = json.dumps([1, recipient, message_id], separators=(',', ':')).encode()
    return base64.urlsafe_b64encode(encoded).decode().rstrip('=')


def decode_bytes(record):
    data = base64.b64decode(record['base64'], validate=True)
    if len(data) != record['bytes'] or sha256(data).hexdigest() != record['sha256']:
        raise ValueError('receipt byte count or digest does not match its payload')
    return data


class ReplayDecisionChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.replay = runpy.run_path(str(ROOT / 'replay.py'))

    def setUp(self):
        Binding = self.replay['Binding']
        Receipt = self.replay['Receipt']
        self.binding = Binding('isolated store', 'MEMBER', position('MEMBER', 'MSG-seed'),
                               expected_store=(11, 22))
        self.empty = Receipt((), self.binding, 0, True, b'', b'', 1.0, True, True,
                             (11, 22), (11, 22))
        self.event = {'id': 'MSG-target', 'op': 'post', 'from': 'AUTHOR', 'thread': 'alpha',
                      'type': 'TASK', 'status': 'OPEN'}
        self.page = {'events': [self.event], 'position': position('MEMBER', 'MSG-target')}

    def eligible(self, receipt, *, fixed=None, authorized=(), approval=False, other_work=False):
        return self.replay['eligible_decision'](receipt, self.binding, fixed=fixed,
                                                authorized=authorized, approval=approval,
                                                other_work=other_work)

    def framed(self, page):
        return json.dumps(page, separators=(',', ':')).encode() + b'\n'

    def test_only_a_complete_successful_bound_zero_byte_poll_can_stop(self):
        self.assertEqual(self.eligible(self.empty), 'STOP')
        negatives = {
            'space': replace(self.empty, stdout=b' '),
            'line feed': replace(self.empty, stdout=b'\n'),
            'exit failure': replace(self.empty, exit_code=1),
            'diagnostic': replace(self.empty, stderr=b'warning\n'),
            'incomplete': replace(self.empty, complete=False),
            'not launched': replace(self.empty, process_started=False),
            'file replaced': replace(self.empty, store_after=(11, 23)),
            'wrong path': replace(self.empty, binding=replace(self.binding, store='elsewhere')),
            'wrong command': replace(self.empty, binding=replace(self.binding, command='read')),
            'wrong label': replace(self.empty, binding=replace(self.binding, recipient='member')),
            'wrong position': replace(self.empty, binding=replace(self.binding, after=None)),
        }
        for description, receipt in negatives.items():
            with self.subTest(description=description):
                self.assertEqual(self.eligible(receipt), 'DEFER')
        self.assertEqual(self.eligible(self.empty, approval=True), 'DEFER')
        self.assertEqual(self.eligible(self.empty, other_work=True), 'DEFER')

    def test_fetch_gate_checks_exact_id_binding_framing_and_authorization(self):
        frame = self.framed(self.page)
        clean = replace(self.empty, stdout=frame)
        kwargs = {'fixed': 'MSG-target', 'authorized': ('MSG-target',)}
        self.assertEqual(self.eligible(clean, **kwargs), 'FETCH')
        other = dict(self.event, id='MSG-other')
        negatives = {
            'malformed metadata': self.framed(dict(self.page, events=[dict(self.event, id=1)])),
            'unexpected field': self.framed(dict(self.page, warning='extra')),
            'duplicate key': b'{"events":[],' + frame[1:],
            'duplicate id': self.framed(dict(self.page, events=[self.event, self.event])),
            'partial': frame[:-2],
            'extra trailing line': frame + b'\n',
            'foreign anchor': self.framed(dict(self.page, position=position('OTHER', 'MSG-target'))),
            'stale anchor': self.framed(dict(self.page, position=self.binding.after)),
            'no position': self.framed(dict(self.page, position='')),
            'mixed page': self.framed({'events': [self.event, other],
                                       'position': position('MEMBER', 'MSG-other')}),
            'target absent': self.framed({'events': [other],
                                          'position': position('MEMBER', 'MSG-other')}),
        }
        for description, payload in negatives.items():
            with self.subTest(description=description):
                self.assertEqual(self.eligible(replace(clean, stdout=payload), **kwargs), 'DEFER')
        self.assertEqual(self.eligible(clean, fixed='MSG-target'), 'DEFER')
        self.assertEqual(self.eligible(clean, approval=True, **kwargs), 'DEFER')
        self.assertEqual(self.eligible(clean, other_work=True, **kwargs), 'DEFER')
        self.assertEqual(self.eligible(replace(clean, stderr=b'warning'), **kwargs), 'DEFER')

    def test_runtime_counter_fixture_separates_prompt_tokens_and_eval_runs(self):
        stderr = (b'fixture: prompt eval time = 3 ms / 69 tokens\n'
                  b'fixture: eval time = 2 ms / 1 runs\n')
        receipt = replace(self.empty, stdout=b'STOP\n', stderr=stderr)
        classifier = self.replay['classifier']
        case = next(case for case in self.replay['CASES'] if case.name == 'clean_empty')
        with patch.dict(classifier.__globals__, {'launch': lambda *a, **k: receipt}):
            output = classifier((Path('unused executable'), Path('unused model')),
                                case, self.binding)
        self.assertTrue(output['matches_expected'])
        self.assertEqual(output['runtime_counters']['prompt_tokens'], 69)
        self.assertEqual(output['runtime_counters']['eval_runs'], 1)

    def test_existing_zero_byte_database_cannot_reuse_provisioned_identity(self):
        with tempfile.TemporaryDirectory(prefix='zero-byte-store-') as scratch:
            store = Path(scratch)
            provision = frozen_cli(store, 'post', '--from', 'A', '--to', 'MEMBER',
                                   '--body', 'Provision disposable store')
            self.assertEqual(provision.returncode, 0, provision.stderr)
            identity = self.replay['store_identity'](store)
            self.assertIsNotNone(identity)
            database = store / 'currierforge.sqlite3'
            original_inode = database.stat().st_ino
            database.write_bytes(b'')
            self.assertEqual(database.stat().st_ino, original_inode)
            before = store_snapshot(store)
            observed = frozen_cli(store, 'inbox', '--to', 'MEMBER')
            self.assertEqual((observed.returncode, observed.stdout, observed.stderr),
                             (0, b'', b''))
            binding = replace(self.binding, store=str(store), after=None,
                              expected_store=identity)
            receipt = self.replay['run_cli'](CORE, binding)
            self.assertEqual(self.replay['eligible_decision'](
                receipt, binding, fixed=None, authorized=(), approval=False), 'DEFER')
            self.assertEqual(store_snapshot(store), before)


class RecordedReplayChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory(prefix='currierforge-replay-tests-') as scratch:
            output = Path(scratch) / 'replay.json'
            result = command([sys.executable, '-I', '-B', str(ROOT / 'replay.py'),
                              '--source', str(CORE), '--source-sha256', digest(CORE),
                              '--output', str(output)], timeout=120)
            if result.returncode:
                raise AssertionError((result.returncode, result.stdout, result.stderr))
            cls.payload = json.loads(output.read_text(encoding='utf-8'))
        if cls.payload['mode'] != 'deterministic' or not cls.payload['passed']:
            raise AssertionError('offline replay did not pass in deterministic mode')
        cls.cases = {entry['case']['name']: entry for entry in cls.payload['cases']}

    def test_receipt_integrity_dispatch_and_incremental_parity(self):
        outcomes = ('before', 'after', 'visible_ids', 'delivered', 'approval', 'error',
                    'decision')
        for name, result in self.cases.items():
            with self.subTest(case=name):
                b, c = (result['arms'][arm] for arm in ('B', 'C'))
                self.assertEqual(b['input_sha256'], c['input_sha256'])
                self.assertEqual(len(b['attempts']), len(c['attempts']))
                for arm in (b, c):
                    if name == 'zero_byte_bound_store':
                        self.assertEqual(arm['after_sha256'], sha256(b'').hexdigest())
                        self.assertEqual(arm['bound_path_sha256_before'], sha256(b'').hexdigest())
                    else:
                        self.assertEqual(arm['input_sha256'], arm['after_sha256'])
                    self.assertEqual(arm['bound_path_sha256_before'],
                                     arm['bound_path_sha256_after'])
                    for attempt in arm['attempts']:
                        poll = attempt['poll']
                        self.assertEqual(poll['binding']['command'], 'inbox')
                        self.assertEqual(poll['binding']['after'], attempt['before'])
                        decode_bytes(poll['stdout'])
                        decode_bytes(poll['stderr'])
                        for item in attempt['fetches']:
                            fetch = item['observed']
                            action = fetch['binding']
                            self.assertEqual(action['command'], 'fetch')
                            self.assertEqual(action['store'], poll['binding']['store'])
                            self.assertEqual(action['recipient'], poll['binding']['recipient'])
                            self.assertIn(action['message_id'], result['case']['authorized'])
                            self.assertIn(action['message_id'], attempt['visible_ids'])
                            argv = fetch['argv']
                            self.assertEqual(argv[3:5], ['fetch', action['message_id']])
                            self.assertEqual(argv[5:7], ['--to', action['recipient']])
                            decode_bytes(fetch['stdout'])
                            decode_bytes(fetch['stderr'])
                        for event in attempt['delivered']:
                            self.assertIn(event['id'], result['case']['authorized'])
                            decode_bytes(event['body'])
                        if attempt['error'] or attempt['approval'] != 'none':
                            self.assertEqual(attempt['before'], attempt['after'])
                        if attempt['approval'] != 'none':
                            self.assertEqual(attempt['fetches'], [])
                for left, right in zip(b['attempts'], c['attempts']):
                    self.assertEqual(tuple(left[key] for key in outcomes),
                                     tuple(right[key] for key in outcomes))
                    self.assertEqual([x['observed']['argv'][3:] for x in left['fetches']],
                                     [x['observed']['argv'][3:] for x in right['fetches']])
                    self.assertEqual([decode_bytes(x['observed']['stdout']) for x in left['fetches']],
                                     [decode_bytes(x['observed']['stdout']) for x in right['fetches']])

    def test_expected_shortcuts_and_request_accounting(self):
        expected = {'clean_empty': 'STOP', 'fixed_fetch': 'FETCH', 'new_decision': None,
                    'error': None}
        expected.update(broadcast='FETCH', late_receipt='FETCH',
                        healthy_empty_store='STOP', mixed_busy=None,
                        approval_needed=None, missing_bound_store=None,
                        replaced_bound_store=None, zero_byte_bound_store=None,
                        retry_before_save=None)
        for name, gate in expected.items():
            with self.subTest(case=name):
                case = self.cases[name]
                b, c = (case['arms'][arm]['attempts'][-1] for arm in ('B', 'C'))
                self.assertIsNone(b['gate'])
                self.assertEqual(c['gate'], gate)
                self.assertEqual(c['decision_boundary'], 'omitted' if gate else 'retained')
                if name == 'clean_empty':
                    self.assertEqual(decode_bytes(c['poll']['stdout']), b'')
                    self.assertEqual(c['before'], c['after'])
                    self.assertEqual(c['fetches'], [])
                if name == 'fixed_fetch':
                    self.assertEqual(len(c['fetches']), 1)
                    self.assertEqual(c['fetches'][0]['observed']['binding']['message_id'],
                                     'MSG-target')
                if name == 'error':
                    self.assertNotEqual(c['poll']['exit_code'], 0)
                    self.assertEqual(decode_bytes(c['poll']['stdout']), b'')
                    self.assertIn(b'store busy; retry', decode_bytes(c['poll']['stderr']))
                if name == 'zero_byte_bound_store':
                    self.assertEqual(c['poll']['exit_code'], 0)
                    self.assertEqual(decode_bytes(c['poll']['stdout']), b'')
                    self.assertEqual(decode_bytes(c['poll']['stderr']), b'')
                    self.assertTrue(c['error'])
                    self.assertEqual(c['before'], c['after'])
        for arm in ('B', 'C'):
            totals = self.payload['totals'][arm]
            self.assertEqual(totals['actual_model_attempts'], 0)
            self.assertEqual(totals['actual_model_invocations'], 0)

    def test_recorded_page_boundary_retry_approvals_and_open_backlog(self):
        for arm in ('B', 'C'):
            def window(name, index=-1):
                return self.cases[name]['arms'][arm]['attempts'][index]

            first = window('page_boundary')
            second = window('page_boundary_resume')
            self.assertEqual(first['visible_ids'], ['MSG-target'])
            self.assertEqual(second['visible_ids'], ['MSG-broadcast'])
            self.assertEqual(second['before'], first['after'])
            self.assertNotEqual(second['after'], second['before'])
            self.assertEqual(first['poll']['binding']['limit'], 1)
            self.assertEqual(second['poll']['binding']['limit'], 1)
            abandoned = window('retry_before_save', 0)
            retried = window('retry_before_save')
            self.assertEqual(abandoned['before'], abandoned['after'])
            self.assertEqual(retried['before'], abandoned['before'])
            self.assertEqual(abandoned['delivered'], retried['delivered'])
            self.assertNotEqual(retried['after'], retried['before'])
            approval = window('approval_needed')
            self.assertEqual(approval['decision'], 'approval_required')
            self.assertEqual(approval['fetches'], [])
            self.assertEqual(approval['after'], approval['before'])
            failed_fetch = window('failed_exact_fetch')
            self.assertTrue(failed_fetch['error'])
            self.assertEqual(len(failed_fetch['fetches']), 1)
            self.assertEqual(failed_fetch['before'], failed_fetch['after'])
            busy = window('mixed_busy')
            self.assertEqual(busy['decision_boundary'], 'retained')
            self.assertEqual(busy['visible_ids'], ['MSG-target', 'MSG-broadcast'])
            self.assertEqual(len(busy['fetches']), 2)
            backlog = self.cases['old_open_backlog']['arms'][arm]['open_backlog_verification']
            self.assertIn('MSG-old', backlog['ids'])
        legacy = self.cases['legacy_order']['legacy_comparison']
        self.assertFalse(legacy['same_visible_order'])
        self.assertTrue(legacy['same_first_delivery_body_bytes'])
        self.assertIsNone(legacy['legacy_position'])


if __name__ == '__main__':
    unittest.main()
