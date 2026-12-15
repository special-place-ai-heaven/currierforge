import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


CLI = Path(__file__).with_name('currierforge.py')
NOW = '2026-12-10T23:59:30+00:00'
SHARED_ROOT = os.environ.get('CURRIERFORGE_TEST_SHARED_ROOT')
SHARED_STRESS = os.environ.get('CURRIERFORGE_TEST_SHARED_STRESS') == '1'
CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0


def command(argv, env):
    return subprocess.run(argv, env=env, capture_output=True, timeout=30,
                          creationflags=CREATE_NO_WINDOW)


def wsl_path(path):
    drive, tail = os.path.splitdrive(str(path.resolve()))
    return '/mnt/' + drive[0].lower() + tail.replace('\\', '/')


class CurrierForge(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix='currier forge ')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.bus = self.root / 'bus with spaces'

    def call(self, *args, now=NOW, store=None, linux=False, check=True):
        store = self.bus if store is None else store
        env = dict(os.environ, BUS_DIR=str(store), TZ='UTC')
        script = CLI if now is None else Path(__file__).resolve()
        options = [] if now is None else ['--invoke-cli', now]
        if linux:
            argv = ['wsl.exe', '-d', 'Ubuntu-24.04', '--exec', 'env',
                    'BUS_DIR=' + wsl_path(store), 'TZ=UTC',
                    'python3', '-X', 'utf8', wsl_path(script), *options, *args]
        else:
            argv = [sys.executable, '-X', 'utf8', script, *options, *args]
        result = command(argv, env)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
        return result

    def post(self, payload, *, to='B', thread='alpha', kind='TASK', option='--body', **opts):
        return self.call('post', '--from', 'A', '--to', to, '--thread', thread,
                         '--type', kind, option, payload, **opts)

    def read(self, to, *filters, **opts):
        return self.call('read', '--to', to, *filters, **opts).stdout

    def message_id(self, post):
        self.assertRegex(post.stdout, rb'^MSG-[^\s]+\n$')
        return post.stdout.strip().decode('ascii')

    def assert_busy(self, result):
        self.assertEqual((result.returncode, result.stdout, result.stderr.strip()),
                         (1, b'', b'currierforge: store busy; retry'))

    def assert_message(self, inbox, message, body):
        heading = f'### {message}\n'.encode('ascii')
        self.assertEqual(inbox.count(heading), 1)
        record_body = inbox.split(heading, 1)[1].partition(b'\n---\n')[2]
        self.assertTrue(record_body.startswith(body + b'\n===\n'), record_body[:200])

    def inbox_page(self, recipient, *options, **kwargs):
        output = self.call('inbox', '--to', recipient, *options, **kwargs).stdout
        self.assertTrue(output.endswith(b'\n'))
        self.assertEqual(output.count(b'\n'), 1)
        page = json.loads(output.decode('utf-8'))
        self.assertEqual(set(page), {'events', 'position'})
        self.assertIsInstance(page['position'], str)
        self.assertTrue(page['position'])
        self.assertTrue(page['events'])
        return page

    def test_inbox_resume_uses_insertion_order_and_delivers_late_receipts(self):
        old = '2026-11-01T04:30:00+00:00'
        first = self.message_id(self.post('Archived task', to='B,C', now=old))
        second = self.message_id(self.post('Same timestamp', to='B', now=old))
        self.post('Private to D', to='D', now=old)
        third = self.message_id(self.post('Backdated', to='B',
                                          now='2026-10-01T04:30:00+00:00'))
        before = self.stored_rows(self.bus)
        page = self.inbox_page(' B ', '--limit', '2')
        self.assertEqual([event['id'] for event in page['events']], [first, second])
        self.assertEqual(self.inbox_page('B', '--limit', '2'), page)
        tail = self.inbox_page('B', '--after', page['position'], '--limit', '2')
        self.assertEqual([event['id'] for event in tail['events']], [third])
        self.assertEqual(self.inbox_page('B', '--after', page['position'], '--limit', '2'),
                         tail)
        self.assertEqual(self.call('inbox', '--to', 'B', '--after', tail['position']).stdout,
                         b'')
        self.assertEqual(self.stored_rows(self.bus), before)
        self.call('done', first, '--from', 'B')
        saved = self.stored_rows(self.bus)
        following = self.inbox_page('B', '--after', tail['position'])
        self.assertEqual(len(following['events']), 1)
        receipt = following['events'][0]
        self.assertEqual(receipt, {'id': saved[1][-1][1], 'op': 'done', 'from': 'B',
                                   'thread': '-', 'type': 'STATUS', 'status': 'DONE',
                                   'parent': first})
        self.assertEqual(self.inbox_page('B', '--after', tail['position']), following)
        self.assertEqual(self.call('inbox', '--to', 'B', '--after',
                                   following['position']).stdout, b'')
        self.assertEqual(self.stored_rows(self.bus), saved)
        def heading(message):
            return f'### {message}\n'.encode()

        self.assertNotIn(heading(first), self.read('B', '--all-hours', '--open'))
        self.assertIn(heading(second), self.read('B', '--all-hours', '--open'))
        self.assertIn(heading(first), self.read('C', '--all-hours', '--open'))
        self.assertNotIn(heading(first), self.read('C', '--open'))

    def test_inbox_rejects_bad_positions_and_recovers_saved_shared_prefix(self):
        empty_store = self.root / 'absent store'
        with self.subTest(observation='uninitialized store stays absent'):
            self.assertEqual(self.call('inbox', '--to', 'B', store=empty_store).stdout, b'')
            self.assert_cli_unavailable('fetch', 'MSG-absent-fixture', '--to', 'B',
                                        store=empty_store)
            self.assertFalse(empty_store.exists())
        anchor = self.message_id(self.post('Anchor', to='B,C'))
        saved = self.inbox_page('B')['position']
        self.assertNotEqual(self.inbox_page('C')['position'], saved)
        next_id = self.message_id(self.post('Next', to='B'))
        database = self.bus / 'currierforge.sqlite3'
        clone = self.root / 'cloned store'
        clone.mkdir()
        shutil.copyfile(database, clone / database.name)
        continued = self.inbox_page('B', '--after', saved, store=clone)
        self.assertEqual([event['id'] for event in continued['events']], [next_id])
        with closing(sqlite3.connect(clone / database.name)) as db, db:
            db.execute("UPDATE events SET audience = 'C' WHERE message_id = ?", (anchor,))
        self.assert_cli_unavailable('inbox', '--to', 'B', '--after', saved, store=clone)
        with closing(sqlite3.connect(clone / database.name)) as db, db:
            db.execute('DELETE FROM events WHERE message_id = ?', (anchor,))
        self.assert_cli_unavailable('inbox', '--to', 'B', '--after', saved, store=clone)
        before = self.stored_rows(self.bus)
        for recipient, position in [('C', saved), ('b', saved), ('B', '!invalid!'),
                                    ('B', ''), ('B', ' ')]:
            with self.subTest(recipient=recipient, position=position):
                self.assert_cli_unavailable('inbox', '--to', recipient, '--after', position)
        for bad_label in ('@ALL', 'B,C', ' '):
            with self.subTest(label=bad_label):
                self.assert_cli_unavailable('inbox', '--to', bad_label)
        for limit in ('0', '201', '-1', 'many'):
            with self.subTest(limit=limit):
                self.assert_cli_unavailable('inbox', '--to', 'B', '--limit', limit)
        self.assertEqual(self.stored_rows(self.bus), before)

    def assert_cli_unavailable(self, *args, **kwargs):
        result = self.call(*args, check=False, **kwargs)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'')
        return result

    def test_inbox_limits_bound_visible_events_across_filtered_pages(self):
        self.post('Seed', to='D')
        expected = [f'MSG-fixture-B-{index:032x}' for index in range(210)]
        hidden = [f'MSG-fixture-D-{index:032x}' for index in range(210)]
        with closing(sqlite3.connect(self.bus / 'currierforge.sqlite3')) as db, db:
            db.executemany("""
                INSERT INTO events (message_id, operation, timestamp, hour, sender, audience,
                                    thread, kind, priority, status, reference, parent, body)
                SELECT ?, operation, timestamp, hour, sender, ?,
                       thread, kind, priority, status, reference, parent, body
                FROM events WHERE sequence = 1
            """, [(message, recipient) for pair in zip(expected, hidden)
                  for message, recipient in zip(pair, ('B', 'D'))])
        position = None
        ids = []
        for remaining in (50, 50, 50, 50, 10):
            options = ('--after', position) if position else ()
            page = self.inbox_page('B', *options)
            self.assertEqual(len(page['events']), remaining)
            ids.extend(event['id'] for event in page['events'])
            position = page['position']
        self.assertEqual(ids, expected)
        self.assertEqual(self.call('inbox', '--to', 'B', '--after', position).stdout, b'')
        largest = self.inbox_page('B', '--limit', '200')
        self.assertEqual([event['id'] for event in largest['events']], expected[:200])
        single = self.inbox_page('B', '--limit', '1')
        self.assertEqual([event['id'] for event in single['events']], expected[:1])

    def test_fetch_matches_normal_and_raw_output_without_bulk_body_delivery(self):
        body = 'Long standalone body Ł ' * 3500 + '\nUTF-8 raw control \x1b[31mred\x1b[0m\n'
        source = self.root / 'long body.txt'
        source.write_bytes(body.encode('utf-8'))
        message = self.message_id(self.post(source, option='--body-file'))
        before = self.stored_rows(self.bus)
        for options in ((), ('--raw',)):
            expected = self.read('B', '--all-hours', *options)
            actual = self.call('fetch', message, '--to', ' B ', *options).stdout
            self.assertEqual(actual, expected)
            self.assertIn(b'Long standalone body', actual)
            self.assertEqual(b'\x1b[31m' in actual, bool(options))
        metadata = self.inbox_page('B')
        self.assertEqual(metadata['events'], [{'id': message, 'op': 'post', 'from': 'A',
                                              'thread': 'alpha', 'type': 'TASK',
                                              'status': 'OPEN'}])
        output = self.call('inbox', '--to', 'B').stdout
        self.assertNotIn(b'Long standalone body', output)
        self.assertLess(len(output), 1024)
        denied = self.assert_cli_unavailable('fetch', message, '--to', 'C')
        absent = self.assert_cli_unavailable('fetch', 'MSG-absent-fixture', '--to', 'C')
        self.assertEqual(denied.returncode, absent.returncode)
        self.assertEqual(denied.stderr, absent.stderr)
        self.assertTrue(denied.stderr)
        self.assert_cli_unavailable('fetch', message[:-1], '--to', 'B')
        self.assert_cli_unavailable('fetch', message, '--to', '@ALL')
        self.assertEqual(self.stored_rows(self.bus), before)

    def test_incremental_visibility_follows_legacy_parent_routing(self):
        first = self.message_id(self.post('Directed task', to='B,C'))
        broadcast = self.message_id(self.post('Broadcast task', to='@ALL',
                                              thread='broadcast'))
        self.call('ack', first, '--from', 'B')
        self.call('seen', first, '--from', 'B')
        ack, seen = (row[1] for row in self.stored_rows(self.bus)[1][-2:])
        invalid = 'MSG-fixture-D-invalid-receipt'
        with closing(sqlite3.connect(self.bus / 'currierforge.sqlite3')) as db, db:
            db.execute("""
                INSERT INTO events (message_id, operation, timestamp, hour, sender, audience,
                                    thread, kind, priority, status, reference, parent, body)
                SELECT ?, operation, timestamp, hour, 'D', audience,
                       thread, kind, priority, status, reference, parent, body
                FROM events WHERE message_id = ?
            """, (invalid, ack))
        before = self.stored_rows(self.bus)
        for recipient, expected in [('A', [broadcast, ack, seen]),
                                    ('B', [first, broadcast, ack, seen]),
                                    ('C', [first, broadcast, ack, seen]),
                                    ('D', [broadcast])]:
            with self.subTest(recipient=recipient):
                events = self.inbox_page(recipient)['events']
                self.assertEqual([event['id'] for event in events], expected)
                status = self.read(recipient, '--all-hours', '--thread', 'alpha',
                                   '--type', 'STATUS')
                self.assertNotIn(b' BY D ', status)
                self.assert_cli_unavailable('fetch', invalid, '--to', recipient)
                if ack in expected:
                    self.assertEqual([event['parent'] for event in events[-2:]], [first] * 2)
                    ack_text = self.call('fetch', ack, '--to', recipient).stdout
                    seen_text = self.call('fetch', seen, '--to', recipient).stdout
                    self.assertIn(f'### {ack}\n'.encode(), ack_text)
                    self.assertEqual(ack_text + seen_text, status)
                    self.assertRegex(seen_text, rb'^READ [^ ]+ BY B @ [^\n]+\n$')
                else:
                    self.assertNotIn(f'READ {first} BY B '.encode(), status)
                    self.assert_cli_unavailable('fetch', ack, '--to', recipient)
        self.assertEqual(self.stored_rows(self.bus), before)

    def test_exact_unicode_crlf_and_trailing_lf_from_native_body_file(self):
        path = self.root / 'źródło hello 世界.txt'
        body = (
            'Zażółć 世界 🧪\r\n===\r\n'
            'Example heading ### MSG-example\r\n'
            'FROM: EXAMPLE\r\nTO: STRANGER\r\nTHREAD: example\r\nTYPE: TASK\r\n'
            'READ example line\nKoniec\n\n\n'
        ).encode('utf-8')
        path.write_bytes(body)

        message = self.message_id(self.post(path, option='--body-file'))
        inbox = self.read('B', '--raw', '--thread', 'alpha', '--type', 'TASK')
        self.assertTrue(inbox.startswith(f'### {message}\n'.encode('ascii')))
        self.assertEqual(inbox.partition(b'\n---\n')[2], body + b'\n===\n')
        self.assertNotIn(message.encode(), self.read('STRANGER', '--all-hours'))
        self.assertEqual(self.read('B', '--raw', '--thread', 'alpha', '--type', 'TASK'), inbox)

    def test_default_output_escapes_controls_and_raw_preserves_bytes(self):
        body = 'Accent ż 世界\r\n\x1b[32mstyle\x1b[0m\x07\x85\x7f\rEnd\n\n'.encode('utf-8')
        path = self.root / 'input body.txt'
        path.write_bytes(body)
        message = self.message_id(self.post(path, option='--body-file'))
        safe = self.read('B')
        self.assertIn(f'### {message}\n'.encode('ascii'), safe)
        self.assertIn('Accent ż 世界'.encode('utf-8'), safe)
        for control in (b'\x1b', b'\x07', b'\xc2\x85', b'\x7f'):
            with self.subTest(control=control):
                self.assertNotIn(control, safe)
        with self.subTest(output='visible escapes'):
            self.assertIn(rb'\x1b[32mstyle\x1b[0m\x07\x85\x7f\x0dEnd', safe)
        raw = self.read('B', '--raw')
        self.assert_message(raw, message, body)
        self.assertEqual(raw.partition(b'\n---\n')[2], body + b'\n===\n')

    def test_filters_are_independent_and_reads_do_not_consume_records(self):
        first = self.message_id(self.post('Alpha task', to='B,C'))
        other = self.message_id(self.post('Other thread', thread='beta', to='B'))
        fyi = self.message_id(self.post('Alpha FYI', kind='FYI', to='C'))
        alpha = self.read('B', '--thread', 'alpha', '--type', 'TASK')
        self.assert_message(alpha, first, b'Alpha task')
        self.assertNotIn(other.encode(), alpha)
        self.assertNotIn(fyi.encode(), alpha)
        self.assert_message(self.read('B', '--thread', 'beta'), other, b'Other thread')
        self.assert_message(self.read('C', '--type', 'FYI'), fyi, b'Alpha FYI')
        self.assertNotIn(other.encode(), self.read('C', '--all-hours'))
        self.assertNotIn(first.encode(), self.read('STRANGER', '--all-hours'))
        self.assertEqual(self.read('B', '--thread', 'alpha', '--type', 'TASK'), alpha)

    def test_recipient_receipts_preserve_independent_open_state(self):
        body = b'Work for both recipients'
        message = self.message_id(self.post(body, to='B,C'))
        self.assertEqual(self.call('seen', message, '--from', 'C').stdout, b'ok\n')
        self.assertEqual(self.call('ack', message, '--from', 'B').stdout, b'ok\n')
        self.assert_message(self.read('B', '--open'), message, body)
        self.assert_message(self.read('C', '--open'), message, body)
        self.assertEqual(self.call('done', message, '--from', 'B').stdout, b'ok\n')
        self.assertNotIn(message.encode(), self.read('B', '--open'))
        self.assert_message(self.read('C', '--open'), message, body)
        self.assertEqual(self.call('done', message, '--from', 'C').stdout, b'ok\n')
        self.assertNotIn(message.encode(), self.read('C', '--open'))

        status = self.read('A', '--thread', 'alpha', '--type', 'STATUS')
        self.assertEqual(status.count(f'READ {message} BY B '.encode()), 2)
        self.assertEqual(status.count(f'READ {message} BY C '.encode()), 2)
        self.assertEqual(status.count(b'STATUS: ACK\n'), 1)
        self.assertEqual(status.count(b'STATUS: DONE\n'), 2)
        self.assertNotIn(message.encode(), self.read('A', '--thread', 'beta', '--type', 'STATUS'))
        self.assertNotIn(message.encode(), self.read('STRANGER', '--type', 'STATUS'))

    def test_unroutable_posts_and_invalid_receipts_do_not_create_rows(self):
        original = self.message_id(self.post('Original'))
        self.call('ack', original, '--from', 'B')
        with closing(sqlite3.connect(self.bus / 'currierforge.sqlite3')) as db:
            receipt = db.execute("SELECT message_id FROM events WHERE operation = 'ack'").fetchone()[0]
            accepted = db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
            unknown = original.rsplit('-', 1)[0] + '-' + '0' * 32
            for to in (' , , ', 'B, ,C', ',B', 'B,'):
                with self.subTest(to=to):
                    result = self.post('Unroutable', to=to, check=False)
                    self.assert_failed_without_success(result)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone()[0], accepted)
            for operation in ('seen', 'ack', 'done'):
                for target in ('not-a-message-id', unknown, receipt):
                    with self.subTest(operation=operation, target=target):
                        result = self.call(operation, target, '--from', 'B', check=False)
                        self.assert_failed_without_success(result)
                        self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone()[0], accepted)
                with self.subTest(operation=operation, sender='STRANGER'):
                    result = self.call(operation, original, '--from', ' STRANGER ', check=False)
                    self.assert_failed_without_success(result)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone()[0], accepted)
        self.assert_message(self.read('B', '--open'), original, b'Original')

    def assert_failed_without_success(self, result):
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'')
        self.assertTrue(result.stderr)

    def stored_rows(self, store):
        database = store / 'currierforge.sqlite3'
        if not database.exists():
            return None, []
        with closing(sqlite3.connect(database)) as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            rows = db.execute('SELECT * FROM events ORDER BY sequence').fetchall()
        return version, rows

    @unittest.skipUnless(os.name == 'posix', 'requires closing POSIX stdout before exec')
    def test_receipt_with_closed_stdout_leaves_no_rows(self):
        original = self.message_id(self.post('Task awaiting a receipt'))
        before = self.stored_rows(self.bus)
        env = dict(os.environ, BUS_DIR=str(self.bus), TZ='UTC')
        for verb in ('ack', 'done', 'seen'):
            argv = ['/bin/sh', '-c', 'exec 1>&-; exec "$@"', 'sh', sys.executable,
                    '-X', 'utf8', CLI, verb, original, '--from', 'B']
            result = command(argv, env)
            with self.subTest(verb=verb, observation='no mutation'):
                self.assertEqual(self.stored_rows(self.bus), before)
            with self.subTest(verb=verb, observation='clean failure'):
                self.assert_failed_without_success(result)
                self.assertIn(b'stdout', result.stderr.lower())
                self.assertNotIn(b'Traceback', result.stderr)

    def assert_receipt_recovers_after_output_failure(self, verb, sink, store):
        original = self.message_id(self.post('Task awaiting a receipt', store=store))
        before = self.stored_rows(store)[1]
        env = dict(os.environ, BUS_DIR=str(store), TZ='UTC')
        result = subprocess.run(
            [sys.executable, '-X', 'utf8', CLI, verb, original, '--from', ' B '],
            env=env, stdout=sink, stderr=subprocess.PIPE, timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        committed = self.stored_rows(store)[1]
        with self.subTest(verb=verb, observation='committed before output failure'):
            self.assertEqual(committed[:len(before)], before)
            self.assertEqual(len(committed), len(before) + 1)
            with closing(sqlite3.connect(store / 'currierforge.sqlite3')) as db:
                self.assertEqual(db.execute("""
                    SELECT operation, sender, parent FROM events WHERE operation != 'post'
                """).fetchall(), [(verb, 'B', original)])
        with self.subTest(verb=verb, observation='clean committed diagnostic'):
            self.assertNotIn(result.returncode, (0, 120), result.stderr)
            self.assertIn(b'committed', result.stderr.lower())
            self.assertNotIn(b'Traceback', result.stderr)
            self.assertNotIn(b'Exception ignored', result.stderr)
        with self.subTest(verb=verb, observation='retry returns ok without another receipt'):
            self.assertEqual(self.call(verb, original, '--from', 'B', store=store).stdout, b'ok\n')
            self.assertEqual(self.stored_rows(store)[1], committed)
            self.assertEqual(self.read('A', '--type', 'STATUS', '--all-hours', store=store)
                             .count(f'READ {original} BY B '.encode()), 1)

    def test_receipt_broken_pipe_reports_commit_and_retry_keeps_one_row(self):
        for verb in ('ack', 'done', 'seen'):
            with self.subTest(verb=verb):
                reader, writer = os.pipe()
                os.close(reader)
                with os.fdopen(writer, 'wb') as sink:
                    self.assert_receipt_recovers_after_output_failure(verb, sink, self.root / verb)

    @unittest.skipUnless(Path('/dev/full').is_char_device(), 'requires /dev/full')
    def test_receipt_full_device_reports_commit_and_retry_keeps_one_row(self):
        for verb in ('ack', 'done', 'seen'):
            with self.subTest(verb=verb), Path('/dev/full').open('wb') as sink:
                self.assert_receipt_recovers_after_output_failure(verb, sink, self.root / verb)

    def test_concurrent_retries_of_one_receipt_store_one_row(self):
        original = self.message_id(self.post('Shared task', to='B,C'))
        barrier = threading.Barrier(6, timeout=10)

        def finish(index):
            barrier.wait()
            return self.call('done', original, '--from', ('B', ' B ')[index % 2], check=False)

        self.assertIn(original.encode(), self.read('B', '--open'))
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(finish, range(6)))
        outcomes = [(result.returncode, result.stdout) for result in results]
        self.assertEqual(outcomes, [(0, b'ok\n')] * 6)
        self.assertEqual(len(self.stored_rows(self.bus)[1]), 2)
        self.assertEqual(self.read('A', '--type', 'STATUS').count(f'READ {original} BY B '.encode()), 1)
        self.assertNotIn(original.encode(), self.read('B', '--open'))
        self.assertIn(original.encode(), self.read('C', '--open'))

    def test_receipt_retries_require_valid_stored_fields(self):
        cases = (
            ('status', 'done', 'ACK'),
            ('reference', 'seen', None),
            ('kind', 'ack', 'FYI'),
        )
        for field, verb, damaged in cases:
            store = self.root / field
            original = self.message_id(self.post('Shared task', to='B,C', store=store))
            another = self.message_id(self.post('Other task', to='B,C', store=store))
            self.call(verb, original, '--from', 'B', store=store)
            with closing(sqlite3.connect(store / 'currierforge.sqlite3')) as db, db:
                # Damage only one field while leaving the stored lookup key intact.
                db.execute(f'UPDATE events SET {field} = ? WHERE operation = ? AND parent = ?',
                           (another if field == 'reference' else damaged, verb, original))
            before = self.stored_rows(store)[1]
            original_heading = f'### {original}\n'.encode()
            audit = f'READ {original} BY B '.encode()
            old_audit = f'READ {another} BY B '.encode()
            with self.subTest(field=field, observation='damaged row before retry'):
                if verb == 'done':
                    self.assertIn(original_heading, self.read('B', '--open', store=store))
                if verb == 'seen':
                    status = self.read('A', '--type', 'STATUS', store=store)
                    self.assertEqual(status.count(audit), 0)
                    self.assertEqual(status.count(old_audit), 1)

            barrier = threading.Barrier(6, timeout=10)

            def retry(index):
                barrier.wait()
                return self.call(verb, original, '--from', ('B', ' B ')[index % 2],
                                 store=store, check=False)

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(retry, range(6)))
            with self.subTest(field=field, observation='all callers confirmed'):
                self.assertEqual([(result.returncode, result.stdout) for result in results],
                                 [(0, b'ok\n')] * 6)
            after = self.stored_rows(store)[1]
            with self.subTest(field=field, observation='historical rows preserved'):
                self.assertEqual(after[:len(before)], before)
            with self.subTest(field=field, observation='one valid receipt added'):
                with closing(sqlite3.connect(store / 'currierforge.sqlite3')) as db:
                    new_receipts = db.execute("""
                        SELECT operation, sender, parent, kind, status, reference
                        FROM events WHERE sequence > ? ORDER BY sequence
                    """, (before[-1][0],)).fetchall()
                self.assertEqual(new_receipts,
                                 [(verb, 'B', original, 'STATUS', verb.upper(), original)])
            with self.subTest(field=field, observation='sequential retry keeps all rows'):
                self.assertEqual(self.call(verb, original, '--from', ' B ', store=store).stdout,
                                 b'ok\n')
                self.assertEqual(self.stored_rows(store)[1], after)
            if verb == 'done':
                with self.subTest(field=field, observation='completion applies only to B'):
                    open_for_b = self.read('B', '--open', store=store)
                    self.assertNotIn(original_heading, open_for_b)
                    self.assertIn(f'### {another}\n'.encode(), open_for_b)
                    self.assertIn(original_heading, self.read('C', '--open', store=store))
            if verb == 'seen':
                with self.subTest(field=field, observation='correct audit line with history retained'):
                    status = self.read('A', '--type', 'STATUS', store=store)
                    self.assertEqual(status.count(audit), 1)
                    self.assertEqual(status.count(old_audit), 1)
                with self.subTest(field=field, observation='audit follows original audience'):
                    self.assertNotIn(audit, self.read('D', '--type', 'STATUS', store=store))
                    self.assertEqual(self.read('C', '--type', 'STATUS', store=store).count(audit), 1)

    def test_receipt_retries_preserve_legacy_rows_and_distinct_commands(self):
        original = self.message_id(self.post('Shared task', to='B,C'))
        another = self.message_id(self.post('Another task', to='B'))
        self.call('ack', original, '--from', 'B')
        with closing(sqlite3.connect(self.bus / 'currierforge.sqlite3')) as db, db:
            # Reproduce two command receipts written before retries were deduplicated.
            legacy_id = original.rsplit('-', 1)[0] + '-' + '0' * 32
            db.execute("""
                INSERT INTO events (message_id, operation, timestamp, hour, sender, audience,
                                    thread, kind, priority, status, reference, parent, body)
                SELECT ?, operation, timestamp, hour, sender, audience,
                       thread, kind, priority, status, reference, parent, body
                FROM events WHERE operation = 'ack' AND parent = ?
            """, (legacy_id, original))
            db.execute("UPDATE events SET sender = ' B ' WHERE operation = 'ack' AND parent = ?",
                       (original,))
        manual = self.message_id(self.call('post', '--from', 'B', '--to', '@ALL', '--type',
                                           'STATUS', '--status', 'DONE', '--re', original,
                                           '--body', 'Manual completion'))
        before = self.stored_rows(self.bus)[1]
        self.assertEqual(self.call('ack', original, '--from', ' B ').stdout, b'ok\n')
        with self.subTest(observation='no additional ACK and no historical changes'):
            self.assertEqual(self.stored_rows(self.bus)[1], before)
        distinct = [('ack', 'C', original), ('seen', 'B', original),
                    ('done', 'B', original), ('ack', 'B', another)]
        for verb, sender, target in distinct:
            self.assertEqual(self.call(verb, target, '--from', sender).stdout, b'ok\n')
        with closing(sqlite3.connect(self.bus / 'currierforge.sqlite3')) as db:
            self.assertEqual(db.execute("""
                SELECT operation, sender, parent FROM events
                WHERE operation != 'post' OR message_id = ? ORDER BY sequence
            """, (manual,)).fetchall(),
                [('ack', ' B ', original)] * 2 + [('post', 'B', original)] + distinct)
        self.assertEqual(self.stored_rows(self.bus)[1][:len(before)], before)

    def restore_preview_schema(self, db, version):
        db.execute('DROP TABLE IF EXISTS post_requests')
        db.execute(f'PRAGMA user_version = {version}')

    def test_closed_stdout_rejects_post_before_creating_store(self):
        if os.name != 'posix':
            self.skipTest('requires closing POSIX stdout before exec')
        env = dict(os.environ, BUS_DIR=str(self.bus), TZ='UTC')
        argv = ['/bin/sh', '-c', 'exec 1>&-; exec "$@"', 'sh', sys.executable,
                '-X', 'utf8', CLI, 'post', '--from', 'A', '--to', 'B', '--body', 'closed']
        result = command(argv, env)
        with self.subTest(observation='clean failure'):
            self.assertEqual(result.returncode, 1)
            self.assert_failed_without_success(result)
            self.assertNotIn(b'Traceback', result.stderr)
        with self.subTest(observation='no store mutation'):
            self.assertFalse(self.bus.exists())

    def post_with_failed_output(self, sink, *, request_id=None):
        env = dict(os.environ, BUS_DIR=str(self.bus), TZ='UTC')
        body = 'Recoverable output failure'
        args = ['post', '--from', 'A', '--to', 'B', '--body', body]
        if request_id is not None:
            args.extend(('--request-id', request_id))
        result = subprocess.run(
            [sys.executable, '-X', 'utf8', CLI, *args],
            env=env, stdout=sink, stderr=subprocess.PIPE, timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(result.stderr)
        self.assertNotIn(b'Traceback', result.stderr)
        self.assertNotIn(b'Exception ignored', result.stderr)
        _, rows = self.stored_rows(self.bus)
        if request_id is not None:
            self.assertEqual(len(rows), 1, 'full output device must fail after the keyed commit')
        if not rows:
            self.assertIn(b'not attempted', result.stderr.lower())
            self.assertNotIn(b'MSG-', result.stderr)
            return
        self.assertEqual(len(rows), 1)
        with closing(sqlite3.connect(self.bus / 'currierforge.sqlite3')) as db:
            message, stored_body = db.execute('SELECT message_id, body FROM events').fetchone()
        self.assertEqual(stored_body, body)
        self.assertIn(b'committed', result.stderr.lower())
        self.assertIn(message.encode(), result.stderr)
        if request_id is not None:
            self.assertEqual(self.message_id(self.call(*args)), message)
        view = self.read('B', '--all-hours')
        self.assertEqual(view.count(b'### MSG-'), 1)
        self.assert_message(view, message, body.encode())

    def test_post_with_unread_pipe_reports_storage_outcome(self):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, 'wb') as sink:
            self.post_with_failed_output(sink)

    @unittest.skipUnless(Path('/dev/full').is_char_device(), 'requires /dev/full')
    def test_post_with_full_output_device_reports_storage_outcome(self):
        with Path('/dev/full').open('wb') as sink:
            self.post_with_failed_output(sink)

    @unittest.skipUnless(Path('/dev/full').is_char_device(), 'requires /dev/full')
    def test_request_id_recovers_post_when_output_was_lost(self):
        with Path('/dev/full').open('wb') as sink:
            self.post_with_failed_output(sink, request_id='recover-lost-output')

    def test_request_id_replays_identical_posts_and_is_scoped_to_sender(self):
        def keyed(sender, body, now=NOW, request_id='job-1', **opts):
            return self.call('post', '--from', sender, '--to', 'B', '--body', body,
                             '--request-id', request_id, now=now, **opts)

        original = self.message_id(keyed('A', 'Original request'))
        self.assertEqual(self.message_id(keyed('A', 'Original request',
                                               now='2026-12-11T00:01:00+00:00',
                                               request_id=' job-1 ')), original)
        body = self.root / 'same-request.txt'
        body.write_bytes(b'Original request')
        replay = self.call('post', '--from', 'A', '--to', 'B', '--body-file', body,
                           '--request-id', 'job-1')
        self.assertEqual(self.message_id(replay), original)
        before = self.stored_rows(self.bus)
        for change in (('--body', 'Original request\n'), ('--to', 'C'), ('--thread', 'different')):
            with self.subTest(changed_field=change[0]):
                base = ['--to', 'B', '--body', 'Original request']
                if change[0] in base:
                    base[base.index(change[0]) + 1] = change[1]
                else:
                    base.extend(change)
                conflict = self.call('post', '--from', 'A', '--request-id', 'job-1', *base,
                                     check=False)
                self.assertEqual(conflict.returncode, 1)
                self.assert_failed_without_success(conflict)
                self.assertIn(b'request', conflict.stderr.lower())
        self.assertEqual(self.stored_rows(self.bus), before)
        other = self.message_id(keyed('C', 'Other sender'))
        self.assertNotEqual(other, original)
        first = self.message_id(self.post('Unkeyed', thread='-'))
        second = self.message_id(self.post('Unkeyed', thread='-'))
        self.assertNotEqual(first, second)
        self.assertEqual(self.read('B', '--all-hours').count(b'### MSG-'), 4)

    def test_concurrent_retries_of_one_request_id_store_one_post(self):
        barrier = threading.Barrier(6, timeout=10)

        def submit(_):
            barrier.wait()
            return self.call('post', '--from', 'A', '--to', 'B', '--body', 'One post',
                             '--request-id', 'concurrent-job', check=False)

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(submit, range(6)))
        self.assertEqual([result.returncode for result in results], [0] * len(results),
                         [result.stderr for result in results])
        ids = {self.message_id(result) for result in results}
        self.assertEqual(len(ids), 1)
        view = self.read('B', '--all-hours')
        self.assertEqual(view.count(b'### MSG-'), 1)
        self.assert_message(view, ids.pop(), b'One post')

    def test_standalone_status_and_orphan_receipt_routing_survives_upgrades(self):
        original = self.message_id(self.post('Directed task'))
        orphan_target = self.message_id(self.post('Broadcast task', to='@ALL'))
        for verb in ('ack', 'done'):
            self.call(verb, orphan_target, '--from', 'B')
        manual = self.message_id(self.call('post', '--from', 'B', '--to', '@ALL',
                                          '--type', 'STATUS', '--status', 'DONE', '--re',
                                          orphan_target, '--body', 'Manual receipt'))
        standalone = self.message_id(self.post('Standalone status', to='@ALL', kind='STATUS'))
        legacy_statuses = {
            status: self.message_id(self.post(f'Legacy standalone {status}', to='@ALL',
                                             kind='STATUS', thread='-'))
            for status in ('ACK', 'DONE', 'REJECTED')
        }
        self.call('ack', original, '--from', 'B')
        database = self.bus / 'currierforge.sqlite3'
        with closing(sqlite3.connect(database)) as db, db:
            # Preview posts used a dash reference and no parent for these statuses.
            db.executemany('UPDATE events SET status = ? WHERE message_id = ?',
                           legacy_statuses.items())
            preview_shape = db.execute("""
                SELECT operation, status, reference, parent FROM events
                WHERE body LIKE 'Legacy standalone %' ORDER BY sequence
            """).fetchall()
            self.assertEqual(preview_shape,
                             [('post', status, '-', None) for status in legacy_statuses])
            orphans = [row[0].encode() for row in db.execute(
                'SELECT message_id FROM events WHERE parent = ?', (orphan_target,))]
            self.assertEqual(len(orphans), 3)
            db.execute('UPDATE events SET parent = NULL WHERE parent = ?', (orphan_target,))
        before = self.stored_rows(self.bus)
        stores = [self.bus]
        for version in (1, 2):
            preview = self.root / f'orphan v{version}'
            shutil.copytree(self.bus, preview)
            with closing(sqlite3.connect(preview / database.name)) as db, db:
                self.restore_preview_schema(db, version)
            stores.append(preview)
        for store in stores:
            for flags in ((), ('--raw', '--all-hours')):
                stranger = self.read('STRANGER', '--type', 'STATUS', *flags, store=store)
                with self.subTest(store=store.name, flags=flags):
                    self.assertIn(standalone.encode(), stranger)
                    self.assertEqual([mid for mid in orphans if mid in stranger], [])
                    author = self.read('A', '--type', 'STATUS', *flags, store=store)
                    self.assertIn(f'B ACK on {original}'.encode(), author)
                    self.assertNotIn(orphan_target.encode(), author)
                    opened = self.read('B', '--open', *flags, store=store)
                    self.assertIn(original.encode(), opened)
                    self.assertIn(orphan_target.encode(), opened)
                    self.assertEqual([mid for mid in orphans if mid in opened], [])
                for status, message in legacy_statuses.items():
                    with self.subTest(store=store.name, flags=flags, standalone=status):
                        self.assert_message(stranger, message, f'Legacy standalone {status}'.encode())
                        record = stranger.split(f'### {message}\n'.encode(), 1)[1]
                        header = record.partition(b'\n---\n')[0]
                        self.assertIn(f'STATUS: {status}\nRE: -'.encode(), header)
            with self.subTest(store=store.name, observation='reject child receipt'):
                failed = self.call('done', manual, '--from', 'B', store=store, check=False)
                self.assert_failed_without_success(failed)
                self.assertIn(b'original', failed.stderr.lower())
            with self.subTest(store=store.name, observation='retain all rows'):
                self.assertEqual(self.stored_rows(store), before)
            for status, message in legacy_statuses.items():
                with self.subTest(store=store.name, ack_target=status):
                    receipt = self.call('ack', message, '--from', 'B', store=store)
                    self.assertEqual(receipt.stdout, b'ok\n')
                    author = self.read('A', '--type', 'STATUS', '--raw', store=store)
                    self.assertEqual(author.count(f'READ {message} BY B '.encode()), 1)

    def test_timestamp_errors_are_clean_and_leave_store_intact(self):
        for version in (1, 'current'):
            for stamp in ('malformed timestamp', '2026-12-12T09:46:00'):
                with self.subTest(version=version, stored_timestamp=stamp):
                    store = self.root / f'bad time {version} {stamp[:4]}'
                    self.post('Valid first row', now='2026-12-12T15:15:00+05:30', store=store)
                    invalid = self.message_id(self.post('Invalid second row',
                                                       now='2026-12-12T15:16:00+05:30',
                                                       store=store))
                    with closing(sqlite3.connect(store / 'currierforge.sqlite3')) as db, db:
                        if version == 1:
                            self.restore_preview_schema(db, version)
                            db.execute("UPDATE events SET hour = '2026-12-12-15'")
                        db.execute('UPDATE events SET timestamp = ? WHERE message_id = ?',
                                   (stamp, invalid))
                    before = self.stored_rows(store)
                    args = () if version == 1 else ('--since', '09:00')
                    result = self.call('read', '--all-hours', *args, now='2026-12-12T10:00:00+00:00',
                                       store=store, check=False)
                    self.assertEqual(self.stored_rows(store), before)
                    self.assert_failed_without_success(result)
                    self.assertNotIn(b'Traceback', result.stderr)
                    self.assertEqual(len(result.stderr.splitlines()), 1)
                    self.assertIn(b'timestamp', result.stderr.lower())
                    self.assertIn(invalid.encode(), result.stderr)

    def test_routing_labels_reject_invisible_and_multiline_characters(self):
        target = self.message_id(self.post('Existing broadcast', to='@ALL'))
        for char in ('\u200b', '\u202e', '\u2028', '\u2029'):
            name = f'Left{char}Right'
            cases = (
                ('post', '--from', name, '--to', 'B', '--body', 'New row'),
                ('post', '--from', 'A', '--to', name, '--body', 'New row'),
                ('post', '--from', 'A', '--to', 'B', '--thread', name, '--body', 'New row'),
                ('read', '--to', name),
                ('read', '--thread', name),
                ('ack', target, '--from', name),
            )
            for args in cases:
                with self.subTest(character=ascii(char), operation=args):
                    self.assert_failed_without_success(self.call(*args, check=False))
        self.assertEqual(len(self.stored_rows(self.bus)[1]), 1)

    def test_legacy_suspect_labels_are_visible_without_changing_routing(self):
        label = 'legacy\u202ethread\u2028split'
        sender = 'AL\u200bICE'
        recipient = 'B\u200bOB'
        legacy = self.message_id(self.post('Historic private body', to='BOB', thread='legacy'))
        control = self.call('post', '--from', '  Åsa  ', '--to', ' 李 ', '--thread', ' café ',
                            '--body', 'Ordinary Unicode')
        self.assertRegex(control.stdout.decode('utf-8'), r'^MSG-\S+-Åsa-[0-9a-f]{32}\n$')
        healthy = self.read(' 李 ', '--thread', ' café ')
        self.assertIn('FROM: Åsa\nTO: 李\nTHREAD: café\n'.encode(), healthy)
        with closing(sqlite3.connect(self.bus / 'currierforge.sqlite3')) as db, db:
            db.execute('UPDATE events SET sender = ?, audience = ?, thread = ? WHERE message_id = ?',
                       (sender, recipient, label, legacy))
        before = self.stored_rows(self.bus)
        self.assertNotIn(legacy.encode(), self.read('BOB', '--all-hours'))
        normal = self.call('read', '--all-hours').stdout
        self.assertIn(legacy.encode(), normal)
        for text, prefix in ((label, b'THREAD: '), (sender, b'FROM: '), (recipient, b'TO: ')):
            with self.subTest(header=prefix):
                header = next(line for line in normal.split(b'\n') if line.startswith(prefix))
                self.assertNotIn(text.encode(), header)
                for char in (char for char in text if ord(char) > 127):
                    self.assertIn(f'{ord(char):04x}'.encode(), header.lower())
        self.assertEqual(self.stored_rows(self.bus), before)

    def test_raw_body_framing_has_no_false_boundary_and_preserves_bytes(self):
        path = self.root / 'framed.txt'
        separators = ('\r', '\u2028', '\u2029', '\x85', '\v', '\f',
                      '\x1c', '\x1d', '\x1e', '\n', '\r\n')
        for count, separator in enumerate(separators):
            with self.subTest(separator=ascii(separator)):
                recipient = f'CASE-{count}'
                body = f'prefix{separator}===\r\nsuffix\r\n'.encode()
                path.write_bytes(body)
                first = self.message_id(self.post(path, to=recipient, option='--body-file'))
                next_message = self.message_id(self.post('Next body', to=recipient))
                raw = self.read(recipient, '--raw')
                header, _, payload = raw.partition(b'\n---\n')
                self.assertIn(first.encode(), header)
                framing = [line for line in header.split(b'\n') if line.startswith(b'BODY-LINES: ')]
                self.assertEqual(len(framing), 1, header)
                line_count = int(framing[0].split(b': ')[1])
                lines = payload.split(b'\n')
                self.assertEqual(b'\n'.join(lines[:line_count]), body)
                self.assertEqual(lines[line_count:line_count + 2],
                                 [b'===', f'### {next_message}'.encode()])

    def test_all_hours_recovers_pending_work_until_an_addressed_sender_finishes(self):
        older = self.message_id(self.post('Older pending work', to='B,C',
                                          now='2026-12-12T12:59:59+00:00'))
        recent = self.message_id(self.post('First current bucket', now='2026-12-12T13:00:00+00:00'))
        now = '2026-12-12T14:00:00+00:00'
        self.assertNotIn(older.encode(), self.read('B', '--open', now=now))
        self.assertIn(recent.encode(), self.read('B', '--open', now=now))
        self.assertIn(older.encode(), self.read('B', '--open', '--all-hours', now=now))
        before = self.stored_rows(self.bus)
        refused = self.call('done', older, '--from', 'A', now=now, check=False)
        self.assert_failed_without_success(refused)
        self.assertEqual(self.stored_rows(self.bus), before)
        self.call('done', older, '--from', 'B', now=now)
        self.assertNotIn(older.encode(), self.read('B', '--open', '--all-hours', now=now))
        self.assertIn(older.encode(), self.read('C', '--open', '--all-hours', now=now))
        own = self.message_id(self.post('Self-addressed pending work', to='A', now=now))
        self.assertIn(own.encode(), self.read('A', '--open', '--all-hours', now=now))
        self.call('done', own, '--from', 'A', now=now)
        self.assertNotIn(own.encode(), self.read('A', '--open', '--all-hours', now=now))

    def test_since_uses_latest_local_cutoff_inclusively(self):
        cases = (
            ('2026-12-12T10:00:00+00:00', '14:00', '2026-12-11T14:00:00+00:00'),
            ('2026-12-12T01:00:00+00:00', '23:00', '2026-12-11T23:00:00+00:00'),
            ('2026-12-12T00:15:00+00:00', '23:00', '2026-12-11T23:00:00+00:00'),
            ('2026-12-12T00:15:00+05:30', '00:15', '2026-12-11T18:45:00+00:00'),
        )
        for number, (now, cutoff, at) in enumerate(cases):
            with self.subTest(now=now, cutoff=cutoff):
                to = f'CUTOFF-{number}'
                earlier = datetime.fromisoformat(at) - timedelta(seconds=1)
                before = self.message_id(self.post('Before cutoff', to=to, now=earlier.isoformat()))
                match = self.message_id(self.post('At cutoff', to=to, now=at))
                all_hours = self.read(to, '--all-hours', '--since', cutoff, now=now)
                self.assertNotIn(before.encode(), all_hours)
                self.assertIn(match.encode(), all_hours)
                if number in (0, 1):
                    self.assertNotIn(match.encode(), self.read(to, '--since', cutoff, now=now))

    def test_since_selects_correct_occurrence_in_repeated_local_hour(self):
        zone = 'America/New_York'
        try:
            ZoneInfo(zone)
        except ZoneInfoNotFoundError:
            self.skipTest('requires IANA tzdata for America/New_York')
        first = self.message_id(self.post('First 01:45', now='2026-11-01T01:45:00-04:00'))
        second = self.message_id(self.post('Second 01:45', now='2026-11-01T01:45:00-05:00'))
        between = self.read('B', '--since', '01:45', '--all-hours',
                            now=f'2026-11-01T01:30:00-05:00[{zone}]')
        self.assertIn(first.encode(), between)
        after = self.read('B', '--since', '01:45', '--all-hours',
                          now=f'2026-11-01T01:46:00-05:00[{zone}]')
        self.assertNotIn(first.encode(), after)
        self.assertIn(second.encode(), after)

    def test_padded_addresses_filters_and_broadcast_keep_recipient_scope(self):
        original = self.message_id(self.call(
            'post', '--from', ' A ', '--to', ' B , C ', '--thread', ' alpha ',
            '--type', ' TASK ', '--body', 'Addressed to B and C'))
        addressed = self.read(' B ', '--thread', ' alpha ', '--type', ' TASK ')
        self.assert_message(addressed, original, b'Addressed to B and C')
        self.assertEqual(addressed, self.read('B', '--thread', 'alpha', '--type', 'TASK'))
        self.assertNotIn(original.encode(), self.read('STRANGER'))
        self.assertEqual(self.call('done', original, '--from', ' B ').stdout, b'ok\n')
        self.assertNotIn(original.encode(), self.read('B', '--open'))
        self.assert_message(self.read('C', '--open'), original, b'Addressed to B and C')
        self.assertEqual(self.call('done', original, '--from', ' C ').stdout, b'ok\n')
        self.assertNotIn(original.encode(), self.read('C', '--open'))
        receipts = self.read(' A ', '--thread', ' alpha ', '--type', ' STATUS ')
        for recipient in ('B', 'C'):
            self.assertEqual(receipts.count(f'READ {original} BY {recipient} '.encode()), 1)
        self.assertNotIn(original.encode(), self.read('STRANGER', '--type', 'STATUS'))

        broadcast = self.message_id(self.post('Broadcast', to=' @ALL '))
        self.assert_message(self.read('STRANGER', '--open'), broadcast, b'Broadcast')
        self.call('done', broadcast, '--from', ' B ')
        self.assertNotIn(broadcast.encode(), self.read('B', '--open'))
        self.assert_message(self.read('STRANGER', '--open'), broadcast, b'Broadcast')

    def test_receipts_accept_default_type_original_posts(self):
        original = self.message_id(self.call('post', '--from', 'A', '--to', 'B',
                                             '--body', 'Default type'))
        self.assert_message(self.read('B', '--type', 'FYI'), original, b'Default type')
        for operation in ('seen', 'ack'):
            with self.subTest(operation=operation):
                self.assertEqual(self.call(operation, original, '--from', 'B').stdout, b'ok\n')
        receipts = self.read('A', '--type', 'STATUS')
        self.assertEqual(receipts.count(f'READ {original} BY B '.encode()), 2)
        self.assertIn(f'B ACK on {original}\n'.encode(), receipts)

    def test_legacy_post_options_and_cli_outputs(self):
        parent = self.message_id(self.post('Parent'))
        result = self.call('post', '--from', 'A', '--to', 'B', '--thread', 'alpha',
                           '--type', 'ANSWER', '--prio', 'high', '--status', 'DONE',
                           '--re', parent, '--body', 'Legacy options')
        response = self.message_id(result)
        view = self.read('B', '--type', 'ANSWER')
        self.assert_message(view, response, b'Legacy options')
        self.assertIn(b'PRIORITY: high\nSTATUS: DONE\nRE: ' + parent.encode() + b'\n', view)
        self.assertNotIn(response.encode(), self.read('B', '--open'))
        self.assertEqual(self.call('archive').stdout, b'archived\n')

    def test_native_script_entry_point_uses_explicit_store(self):
        result = self.post('Started through the native entry point', now=None)
        message = self.message_id(result)
        actual = self.read('B', '--all-hours', now=None)
        self.assert_message(actual, message, b'Started through the native entry point')
        self.assertTrue((self.bus / 'currierforge.sqlite3').is_file())

    def test_repeated_hour_since_and_archived_receipt_recovery(self):
        first = self.message_id(self.post('Before clock rollback'))
        after_midnight = '2026-12-11T00:01:00+00:00'
        last_day = '2026-12-10T23:59:50+00:00'
        self.assertEqual(self.call('archive', now=after_midnight).stdout, b'archived\n')
        second = self.message_id(self.post('Written during repeated hour', now=last_day))
        repeated = self.read('B', '--thread', 'alpha', '--type', 'TASK', now=last_day)
        self.assert_message(repeated, first, b'Before clock rollback')
        self.assert_message(repeated, second, b'Written during repeated hour')
        third = self.message_id(self.post('After midnight', now=after_midnight))
        midnight = self.read('B', '--since', '00:01', now=after_midnight)
        self.assert_message(midnight, third, b'After midnight')
        self.assertNotIn(first.encode(), midnight)
        self.assertNotIn(second.encode(), midnight)
        self.assertIn(first.encode(), self.read('B', '--since', '23:59', now=after_midnight))
        invalid = self.call('read', '--since', '25:04', now=after_midnight, check=False)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertTrue(invalid.stderr)

        late = '2026-12-11T10:00:00+00:00'
        self.assertEqual(self.call('done', first, '--from', 'B', now=late).stdout, b'ok\n')
        self.assertIn(f'B DONE on {first}\n'.encode(),
                      self.read('A', '--thread', 'alpha', '--type', 'STATUS', now=late))
        self.assertNotIn(f'### {first}\n'.encode(), self.read('B', now=late))
        self.assert_message(self.read('B', '--all-hours', now=late), first, b'Before clock rollback')

    def test_inbox_and_cutoff_use_absolute_time_across_offsets(self):
        before = self.message_id(self.post('One second before cutoff', now='2026-12-10T08:29:59+00:00'))
        recent = self.message_id(self.post('At cutoff', now='2026-12-10T08:30:00+00:00'))
        read_time = '2026-12-10T16:30:01+08:00'
        inbox = self.read('B', now=read_time)
        self.assert_message(inbox, before, b'One second before cutoff')
        self.assert_message(inbox, recent, b'At cutoff')
        cutoff = self.read('B', '--since', '16:30', now=read_time)
        self.assert_message(cutoff, recent, b'At cutoff')
        self.assertNotIn(f'### {before}\n'.encode(), cutoff)

    def test_previous_and_current_hour_include_both_repeated_local_hours(self):
        first = self.message_id(self.post('First occurrence', now='2026-11-01T01:15:00-04:00'))
        second = self.message_id(self.post('Second occurrence', now='2026-11-01T01:15:00-05:00'))
        after = '2026-11-01T07:01:00+00:00'
        late = self.read('B', now=after)
        self.assert_message(late, second, b'Second occurrence')
        self.assertNotIn(f'### {first}\n'.encode(), late)
        repeated = self.read('B', now='2026-11-01T01:16:00-05:00')
        self.assert_message(repeated, first, b'First occurrence')
        self.assert_message(repeated, second, b'Second occurrence')

    def test_version_one_store_reindexes_local_hours_without_losing_receipts(self):
        posted_at = '2026-12-10T13:59:30+05:30'
        receipt_at = '2026-12-10T13:59:40+05:30'
        body = b'Before the hour index changed'
        original = self.message_id(self.post(body, now=posted_at, to='B,C'))
        self.call('done', original, '--from', 'B', now=receipt_at)
        database = self.bus / 'currierforge.sqlite3'
        with closing(sqlite3.connect(database)) as db:
            # Version 1 used the same table with the writer's local hour in each row.
            with db:
                db.execute("UPDATE events SET hour = '2026-12-10-13'")
                self.restore_preview_schema(db, 1)
            preserved = db.execute(
                'SELECT message_id, timestamp, body, parent FROM events ORDER BY sequence'
            ).fetchall()
        read_at = '2026-12-10T08:30:01+00:00'
        self.assert_message(self.read('C', '--open', now=read_at), original, body)
        self.assertNotIn(original.encode(), self.read('B', '--open', now=read_at))
        self.assertIn(f'B DONE on {original}\n'.encode(), self.read('A', '--type', 'STATUS', now=read_at))
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 3)
            self.assertEqual(db.execute('SELECT DISTINCT hour FROM events').fetchall(),
                             [('2026-12-10-08',)])
            self.assertEqual(db.execute(
                'SELECT message_id, timestamp, body, parent FROM events ORDER BY sequence'
            ).fetchall(), preserved)

    def test_historical_receipts_obey_routing_rules_in_both_schema_versions(self):
        stored_at = '2026-12-10T13:59:30+05:30'
        read_at = '2026-12-10T08:30:01+00:00'
        addressed = self.message_id(self.post('Directed FYI', to='B,C', kind='FYI', now=stored_at))
        broadcast = self.message_id(self.post('Broadcast task', to='@ALL', thread='broadcast',
                                              now=stored_at))
        database = self.bus / 'currierforge.sqlite3'
        stored_rows = []

        def receipt(operation, sender, status, parent, body):
            number = len(stored_rows) + 1
            message = f'MSG-{stored_at}-{sender.strip()}-{number:032x}'
            stored_rows.append((message, operation, stored_at, '2026-12-10-08', sender,
                                '@ALL', '-', 'STATUS', 'normal', status, parent, parent, body))
            return message

        valid_ack = receipt('ack', 'B', 'ACK', addressed, 'Valid FYI acknowledgment')
        valid_done = receipt('post', ' B ', 'DONE', addressed, 'Valid manual padded completion')
        valid_broadcast = receipt('done', 'C', 'DONE', broadcast, 'Valid broadcast completion')
        nested = receipt('post', 'B', 'DONE', valid_ack, 'Invalid receipt of a receipt')
        missing = receipt('ack', 'B', 'ACK', 'MSG-missing', 'Invalid receipt of a missing post')
        outsider = receipt('done', 'OUTSIDER', 'DONE', addressed, 'Invalid outsider completion')
        pseudo_sender = receipt('done', '@ALL', 'DONE', broadcast, 'Invalid broadcast sender')
        invalid_ids = (nested, missing, outsider, pseudo_sender)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE events SET audience = ' B , C ' WHERE message_id = ?", (addressed,))
            db.executemany('''
                INSERT INTO events (message_id, operation, timestamp, hour, sender, audience,
                                    thread, kind, priority, status, reference, parent, body)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', stored_rows)

        def stored_history(connection):
            connection.row_factory = sqlite3.Row
            rows = [dict(row) for row in connection.execute('SELECT * FROM events ORDER BY sequence')]
            for row in rows:
                row.pop('hour')
            return rows

        with closing(sqlite3.connect(database)) as db:
            original_history = stored_history(db)

        for version in (1, 2):
            store = self.root / f'preview-schema-{version}'
            store.mkdir()
            test_database = store / database.name
            shutil.copyfile(database, test_database)
            with closing(sqlite3.connect(test_database)) as db, db:
                self.restore_preview_schema(db, version)
                if version == 1:
                    db.execute("UPDATE events SET hour = '2026-12-10-13'")
            read_options = dict(store=store, now=read_at)

            for output in ((), ('--raw',)):
                for recipient, thread, expected in (
                    ('A', 'alpha', (valid_ack, valid_done)),
                    (' C ', ' alpha ', (valid_ack, valid_done)),
                    ('STRANGER', '-', ()),
                    ('OUTSIDER', 'alpha', ()),
                    ('STRANGER', 'broadcast', (valid_broadcast,)),
                ):
                    with self.subTest(version=version, raw=bool(output), to=recipient, thread=thread):
                        inbox = self.read(recipient, '--thread', thread, '--type', 'STATUS',
                                          *output, **read_options)
                        headings = tuple(line[4:].decode('ascii') for line in inbox.splitlines()
                                         if line.startswith(b'### '))
                        self.assertEqual(headings, expected)
                        for rejected in invalid_ids:
                            self.assertNotIn(f'### {rejected}\n'.encode('ascii'), inbox)
                        self.assertNotIn(b'Invalid ', inbox)

            with self.subTest(version=version, scope='completion and retained history'):
                self.assertNotIn(addressed.encode(), self.read('B', '--open', **read_options))
                self.assert_message(self.read('C', '--open', **read_options), addressed, b'Directed FYI')
                self.assertNotIn(broadcast.encode(), self.read('C', '--open', **read_options))
                self.assert_message(self.read('OUTSIDER', '--open', **read_options), broadcast, b'Broadcast task')
                self.assert_message(self.read('@ALL', '--open', **read_options), broadcast, b'Broadcast task')
                all_open = self.call('read', '--open', **read_options).stdout
                self.assert_message(all_open, addressed, b'Directed FYI')
                with closing(sqlite3.connect(test_database)) as db:
                    self.assertEqual(stored_history(db), original_history)
                    self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 3)
                    self.assertEqual([row[0] for row in db.execute('SELECT DISTINCT hour FROM events')],
                                     ['2026-12-10-08'])

    def test_bad_store_and_missing_body_file_report_failure_without_an_id(self):
        earlier = self.message_id(self.post('Stored before failures'))
        bad_store = self.root / 'not a directory'
        bad_store.write_text('leave me alone', encoding='utf-8')
        failed_store = self.post('Cannot be written', store=bad_store, check=False)
        failed_body = self.post(self.root / 'absent.txt', option='--body-file', check=False)
        for result in (failed_store, failed_body):
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b'')
            self.assertTrue(result.stderr)
        self.assertEqual(bad_store.read_text(encoding='utf-8'), 'leave me alone')
        recovered = self.message_id(self.post('Valid retry after failure'))
        view = self.read('B')
        self.assertEqual(view.count(b'### MSG-'), 2)
        self.assert_message(view, earlier, b'Stored before failures')
        self.assert_message(view, recovered, b'Valid retry after failure')
        self.assertEqual(self.read('B'), view)

    def test_locked_transaction_does_not_accept_post_and_retry_succeeds(self):
        earlier = self.message_id(self.post('Committed before lock contention'))
        path = self.bus / 'currierforge.sqlite3'
        self.assertTrue(path.is_file())
        with closing(sqlite3.connect(path)) as holder:
            holder.execute('BEGIN IMMEDIATE')
            try:
                blocked = self.post('Retry after lock is released', check=False)
                self.assert_busy(blocked)
            finally:
                holder.rollback()
        before_retry = self.read('B')
        self.assert_message(before_retry, earlier, b'Committed before lock contention')
        self.assertNotIn(b'Retry after lock is released', before_retry)

        retried = self.message_id(self.post('Retry after lock is released'))
        view = self.read('B')
        self.assertEqual(view.count(b'### MSG-'), 2)
        self.assert_message(view, retried, b'Retry after lock is released')
        self.assertEqual(self.read('B'), view)

    def test_post_waits_out_a_short_lock(self):
        self.post('Committed before the short lock')
        env = dict(os.environ, BUS_DIR=str(self.bus), TZ='UTC')
        for attempt in range(5):
            reached = self.root / f'reached the lock {attempt}'
            argv = [sys.executable, '-X', 'utf8', str(Path(__file__).resolve()), '--announce-lock', str(reached),
                    'post', '--from', 'A', '--to', 'B', '--body', 'Sent while the store was locked']
            with closing(sqlite3.connect(self.bus / 'currierforge.sqlite3')) as holder, ThreadPoolExecutor(1) as pool:
                holder.execute('BEGIN IMMEDIATE')
                waiting = pool.submit(command, argv, env)
                while not reached.exists() and not waiting.done():
                    time.sleep(0.01)
                locked = time.monotonic()
                time.sleep(1)
                finished_early = waiting.done()
                holder.rollback()
                held = time.monotonic() - locked
                posted = waiting.result()
            self.assertTrue(reached.exists(), posted.stderr)
            # A stalled machine can hold the lock past the promised wait of two seconds. Then a refusal is right.
            if held < 2:
                break
        else:
            self.fail('this machine never released the lock within two seconds')
        self.assertFalse(finished_early, posted.stderr)
        self.assert_message(self.read('B'), self.message_id(posted), b'Sent while the store was locked')

    def test_write_fault_after_insert_rolls_back_partial_row(self):
        earlier = self.message_id(self.post('Committed before injected failure'))
        path = self.bus / 'currierforge.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            db.execute('''
                CREATE TRIGGER test_fail_after_insert AFTER INSERT ON events
                WHEN NEW.body = 'Retry transaction after failure'
                BEGIN SELECT RAISE(FAIL, 'injected post-insert failure'); END
            ''')
            db.commit()
            failed = self.post('Retry transaction after failure', check=False)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertEqual(failed.stdout, b'')
            self.assertIn(b'injected post-insert failure', failed.stderr)
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0], 1)
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            db.execute('DROP TRIGGER test_fail_after_insert')
            db.commit()
        retried = self.message_id(self.post('Retry transaction after failure'))
        view = self.read('B')
        self.assertEqual(view.count(b'### MSG-'), 2)
        self.assert_message(view, earlier, b'Committed before injected failure')
        self.assert_message(view, retried, b'Retry transaction after failure')
        self.assertEqual(self.read('B'), view)

    def concurrent_posts(self, bodies, store=None, linux_for=()):
        barrier = threading.Barrier(len(bodies), timeout=10)

        def publish(job):
            index, body = job
            barrier.wait()
            return self.post(body, store=store, linux=index in linux_for, check=False)

        with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
            results = list(pool.map(publish, enumerate(bodies)))
        # A writer that waits too long may be refused. A refusal must say so, store nothing and allow a retry.
        refused = [index for index, result in enumerate(results) if result.returncode]
        for index in refused:
            self.assert_busy(results[index])
        self.assertLess(len(refused), len(bodies), 'no writer got through')
        stored = self.read('B', '--all-hours', store=store)
        self.assertEqual(stored.count(b'### MSG-'), len(bodies) - len(refused))
        for index in refused:
            results[index] = self.post(bodies[index], store=store, linux=index in linux_for)
        ids = [self.message_id(result) for result in results]
        self.assertEqual(len(set(ids)), len(bodies))
        return ids

    def test_concurrent_posts_are_unique_and_visible_once_after_restart(self):
        bodies = [f'Native concurrent {index:02d}\nČez mejo' for index in range(12)]
        ids = self.concurrent_posts(bodies)
        view = self.read('B', '--all-hours')
        self.assertEqual(view.count(b'### MSG-'), len(bodies))
        for message, body in zip(ids, bodies):
            self.assert_message(view, message, body.encode('utf-8'))
        self.assertEqual(self.read('B', '--all-hours'), view)

    @unittest.skipUnless(os.name == 'nt' and SHARED_ROOT, 'requires a Windows NTFS scratch root')
    def test_windows_and_wsl_share_updates_and_receipts(self):
        scratch = tempfile.TemporaryDirectory(dir=SHARED_ROOT, prefix='cross runtime ')
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        store = root / 'shared bus'
        bodyfile = root / 'Windows ß body.txt'
        source = 'Windows native ψ\r\nKoniec\n\n'.encode('utf-8')
        bodyfile.write_bytes(source)
        from_windows = self.message_id(self.post(bodyfile, to='B,C', option='--body-file',
                                                 store=store, now='2026-12-10T08:30:00+00:00'))
        self.assert_message(self.read('B', '--raw', store=store, linux=True,
                                      now='2026-12-10T16:30:01+08:00'), from_windows, source)
        self.assertEqual(self.call('done', from_windows, '--from', 'B', store=store,
                                  linux=True, now='2026-12-10T16:30:02+08:00').stdout, b'ok\n')
        self.assertNotIn(from_windows.encode(), self.read('B', '--open', store=store,
                                                         now='2026-12-10T08:30:03+00:00'))
        self.assert_message(self.read('C', '--raw', '--open', store=store,
                                      now='2026-12-10T08:30:03+00:00'), from_windows, source)

        from_linux = self.message_id(self.post('Linux native 世界', to='C', store=store, linux=True))
        self.assert_message(self.read('C', store=store), from_linux, 'Linux native 世界'.encode())
        self.assertEqual(self.call('ack', from_linux, '--from', 'C', store=store).stdout, b'ok\n')
        self.assertEqual(self.call('done', from_linux, '--from', 'C', store=store).stdout, b'ok\n')
        receipts = self.read('A', '--thread', 'alpha', '--type', 'STATUS', store=store, linux=True)
        self.assertEqual(receipts.count(f'RE: {from_linux}\n'.encode()), 2)
        self.assertIn(f'C DONE on {from_linux}\n'.encode(), receipts)
        self.assertNotIn(from_linux.encode(), self.read('C', '--open', store=store, linux=True))

    @unittest.skipUnless(os.name == 'nt' and SHARED_ROOT and SHARED_STRESS,
                         'requires the opt-in mixed-runtime NTFS probe')
    def test_concurrent_windows_and_wsl_posts_on_shared_ntfs(self):
        scratch = tempfile.TemporaryDirectory(dir=SHARED_ROOT, prefix='concurrent cross runtime ')
        self.addCleanup(scratch.cleanup)
        store = Path(scratch.name) / 'shared bus'
        self.call('archive', store=store)
        bodies = [f'Cross-runtime concurrent {index:02d}' for index in range(12)]
        ids = self.concurrent_posts(bodies, store=store, linux_for=range(1, len(bodies), 2))
        windows = self.read('B', '--all-hours', store=store)
        linux = self.read('B', '--all-hours', store=store, linux=True)
        self.assertEqual(windows, linux)
        self.assertEqual(windows.count(b'### MSG-'), len(bodies))
        for message, body in zip(ids, bodies):
            self.assert_message(windows, message, body.encode('utf-8'))

    @unittest.skipUnless(os.name == 'nt' and SHARED_ROOT and SHARED_STRESS,
                         'requires the opt-in mixed-runtime NTFS probe')
    def test_windows_write_lock_excludes_wsl_post_on_shared_ntfs(self):
        scratch = tempfile.TemporaryDirectory(dir=SHARED_ROOT, prefix='cross runtime lock ')
        self.addCleanup(scratch.cleanup)
        store = Path(scratch.name) / 'shared bus'
        self.call('archive', store=store)
        with closing(sqlite3.connect(store / 'currierforge.sqlite3')) as holder:
            holder.execute('BEGIN IMMEDIATE')
            try:
                blocked = self.post('Should wait for Windows write lock', store=store, linux=True,
                                    check=False)
                self.assertEqual(blocked.returncode, 1, (blocked.stdout, blocked.stderr))
                self.assertEqual(blocked.stdout, b'')
                self.assertTrue(blocked.stderr)
            finally:
                holder.rollback()
        body = b'First post after Windows releases its lock'
        message = self.message_id(self.post(body.decode(), store=store, linux=True))
        self.assert_message(self.read('B', store=store), message, body)

    @unittest.skipUnless(os.name == 'nt' and SHARED_ROOT and SHARED_STRESS,
                         'requires the opt-in mixed-runtime NTFS probe')
    def test_wsl_write_lock_excludes_windows_post_on_shared_ntfs(self):
        scratch = tempfile.TemporaryDirectory(dir=SHARED_ROOT, prefix='cross runtime lock ')
        self.addCleanup(scratch.cleanup)
        store = Path(scratch.name) / 'shared bus'
        self.call('archive', store=store, linux=True)
        argv = ['wsl.exe', '-d', 'Ubuntu-24.04', '--exec', 'python3', wsl_path(Path(__file__)),
                '--hold-sqlite-lock',
                wsl_path(store / 'currierforge.sqlite3')]
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, creationflags=CREATE_NO_WINDOW) as holder:
            with ThreadPoolExecutor(max_workers=1) as reader:
                ready = reader.submit(holder.stdout.readline)
                try:
                    self.assertEqual(ready.result(timeout=10), b'ready\n')
                    blocked = self.post('Should wait for WSL write lock', store=store, check=False)
                    self.assertEqual(blocked.returncode, 1, (blocked.stdout, blocked.stderr))
                    self.assertEqual(blocked.stdout, b'')
                    self.assertTrue(blocked.stderr)
                finally:
                    try:
                        holder.communicate(input=b'x', timeout=10)
                    except subprocess.TimeoutExpired:
                        holder.kill()
                        holder.communicate(timeout=10)
        self.assertEqual(holder.returncode, 0)
        body = b'First post after WSL releases its lock'
        message = self.message_id(self.post(body.decode(), store=store))
        self.assert_message(self.read('B', store=store, linux=True), message, body)

    @staticmethod
    def files(store):
        if not store.exists():
            return None
        return {str(path.relative_to(store)): path.read_bytes() for path in sorted(store.rglob('*')) if path.is_file()}

    POST_REFUSALS = (
        ('--to', 'B|C', b'|'),
        ('--to', 'B,C|D', b'|'),
        ('--from', 'A|B', b'|'),
        ('--to', 'B;C', b';'),
        ('--from', 'A;B', b';'),
        ('--to', '@all', b'@ALL'),
        ('--to', '@Team', b'@ALL'),
        ('--to', 'B,@ALL', b'@ALL'),
    )

    def test_post_refuses_pipe_semicolon_and_other_at_names_and_writes_nothing(self):
        for index, (option, value, hint) in enumerate(self.POST_REFUSALS):
            for existing in (False, True):
                with self.subTest(option=option, value=value, existing=existing):
                    store = self.root / f'refused {index} {existing}'
                    if existing:
                        self.post('seed', store=store)
                    before = self.files(store)
                    names = {'--from': 'A', '--to': 'B', option: value}
                    result = self.call('post', '--from', names['--from'], '--to', names['--to'], '--thread', 'alpha',
                                       '--type', 'TASK', '--body', 'never stored', store=store, check=False)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(hint, result.stderr)
                    self.assertEqual(result.stdout, b'')
                    self.assertEqual(self.files(store), before)

    def test_comma_list_reaches_each_recipient_and_pipes_stay_allowed_in_thread_and_body(self):
        message = self.message_id(self.post('to both | left as text', to='B,C', thread='left|right'))
        for name in ('B', 'C'):
            self.assert_message(self.read(name), message, b'to both | left as text')
            self.assertEqual(self.call('ack', message, '--from', name).stdout, b'ok\n')

    def store_for_literal_name(self, name, body):
        """Store a message for `name` through the unchanged storage path, as a piped --to was stored before."""
        code = ("import sys\nfrom datetime import datetime\nimport currierforge as cf\n"
                "args = cf.cli().parse_args(['post', '--from', 'A', '--to', 'B', '--thread', 'alpha',"
                " '--type', 'TASK', '--body', sys.argv[2]])\n"
                "args.to = cf.audience_value(sys.argv[1])\n"
                "with cf.open_store() as db:\n"
                "    event = cf.add_event(db, args, datetime.fromisoformat(sys.argv[3]))\n"
                "sys.stdout.buffer.write(event.encode() + b'\\n')\n")
        env = dict(os.environ, BUS_DIR=str(self.bus), PYTHONPATH=str(CLI.parent), TZ='UTC')
        result = command([sys.executable, '-X', 'utf8', '-c', code, name, body, NOW], env)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
        return self.message_id(result)

    def test_message_stored_for_a_literal_pipe_name_stays_readable_and_ackable(self):
        message = self.store_for_literal_name('B|C', 'stored before the fix')
        self.assert_message(self.read('B|C'), message, b'stored before the fix')
        self.assertEqual(self.call('ack', message, '--from', 'B|C').stdout, b'ok\n')
        _, rows = self.stored_rows(self.bus)
        self.assertEqual(sum('B|C' in row and 'ACK' in row for row in rows), 1)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--invoke-cli']:
        from currierforge import main

        stamp, separator, zone = sys.argv[2].partition('[')
        now = datetime.fromisoformat(stamp)
        if separator:
            now = now.astimezone(ZoneInfo(zone.removesuffix(']')))
        raise SystemExit(main(sys.argv[3:], now=now))
    if sys.argv[1:2] == ['--announce-lock']:
        from currierforge import main

        connect = sqlite3.connect

        def announcing(*args, **options):
            db = connect(*args, **options)
            db.set_trace_callback(lambda sql: sql.startswith('BEGIN IMMEDIATE') and Path(sys.argv[2]).touch())
            return db

        sqlite3.connect = announcing
        raise SystemExit(main(sys.argv[3:], now=datetime.fromisoformat(NOW)))
    if sys.argv[1:2] == ['--hold-sqlite-lock']:
        with closing(sqlite3.connect(sys.argv[2])) as db:
            db.execute('BEGIN IMMEDIATE')
            print('ready', flush=True)
            sys.stdin.buffer.read(1)
            db.rollback()
        raise SystemExit(0)
    unittest.main(verbosity=2)
