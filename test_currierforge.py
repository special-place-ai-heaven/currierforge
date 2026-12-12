import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path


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

    def assert_message(self, inbox, message, body):
        heading = f'### {message}\n'.encode('ascii')
        self.assertEqual(inbox.count(heading), 1)
        record_body = inbox.split(heading, 1)[1].partition(b'\n---\n')[2]
        self.assertTrue(record_body.startswith(body + b'\n===\n'), record_body[:200])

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
                db.execute('PRAGMA user_version = 1')
            preserved = db.execute(
                'SELECT message_id, timestamp, body, parent FROM events ORDER BY sequence'
            ).fetchall()
        read_at = '2026-12-10T08:30:01+00:00'
        self.assert_message(self.read('C', '--open', now=read_at), original, body)
        self.assertNotIn(original.encode(), self.read('B', '--open', now=read_at))
        self.assertIn(f'B DONE on {original}\n'.encode(), self.read('A', '--type', 'STATUS', now=read_at))
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 2)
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
            if version == 1:
                with closing(sqlite3.connect(test_database)) as db, db:
                    db.execute("UPDATE events SET hour = '2026-12-10-13'")
                    db.execute('PRAGMA user_version = 1')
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
                    self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 2)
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
                self.assertEqual(blocked.returncode, 1, blocked.stderr)
                self.assertEqual(blocked.stdout, b'')
                self.assertTrue(blocked.stderr)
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
        failures = [(index, result.returncode, result.stderr.decode('utf-8', 'replace'))
                    for index, result in enumerate(results) if result.returncode]
        self.assertEqual(failures, [])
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


if __name__ == '__main__':
    if sys.argv[1:2] == ['--invoke-cli']:
        from currierforge import main

        raise SystemExit(main(sys.argv[3:], now=datetime.fromisoformat(sys.argv[2])))
    if sys.argv[1:2] == ['--hold-sqlite-lock']:
        with closing(sqlite3.connect(sys.argv[2])) as db:
            db.execute('BEGIN IMMEDIATE')
            print('ready', flush=True)
            sys.stdin.buffer.read(1)
            db.rollback()
        raise SystemExit(0)
    unittest.main(verbosity=2)
