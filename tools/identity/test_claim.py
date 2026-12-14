"""Pins the local sender-identity guard.

Before tools/identity/claim.py exists, the checks call the unchanged core.
They fail because that core accepts and stores another session's ack, post
and done under a label it does not hold. The failure is that assertion, not
a missing import. When the guard is present, the same checks go through it.
"""

import hashlib
import importlib.util
import io
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout


ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import currierforge


STAMP = re.compile(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}')
CORE_FILES = {
    'currierforge.sqlite3',
    'currierforge.sqlite3-journal',
    'currierforge.sqlite3-wal',
    'currierforge.sqlite3-shm',
}


def load_claim():
    # CURRIERFORGE_CLAIM_PY pins a copy for the red run while claim.py changes.
    override = os.environ.get('CURRIERFORGE_CLAIM_PY', '')
    path = pathlib.Path(override) if override else pathlib.Path(__file__).resolve().with_name('claim.py')
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location('currierforge_identity_claim', path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class IdentityClaim(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix='cf-identity-')
        self.addCleanup(scratch.cleanup)
        self.root = pathlib.Path(scratch.name)
        self.store = self.root / 'store'
        self.store.mkdir()
        self.saved_bus = os.environ.get('BUS_DIR')
        os.environ['BUS_DIR'] = str(self.store)
        self.addCleanup(self.restore_bus)
        self.claim = load_claim()

    def restore_bus(self):
        if self.saved_bus is None:
            os.environ.pop('BUS_DIR', None)
        else:
            os.environ['BUS_DIR'] = self.saved_bus

    def invoke(self, function, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = function(list(argv))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        self.assertIsInstance(code, int)
        return code, stdout.getvalue(), stderr.getvalue()

    def core(self, argv):
        return self.invoke(currierforge.main, argv)

    def identity(self, argv):
        self.assertIsNotNone(self.claim)
        return self.invoke(self.claim.main, argv)

    def store_rows(self):
        path = self.store / 'currierforge.sqlite3'
        if not path.exists():
            return [], []
        uri = path.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            events = db.execute(
                'SELECT operation, sender, status, reference FROM events ORDER BY sequence'
            ).fetchall()
            requests = db.execute(
                'SELECT sender, request_id FROM post_requests ORDER BY sender, request_id'
            ).fetchall()
        return events, requests

    def sidecar_files(self):
        found = []
        for path in self.store.rglob('*'):
            if path.is_file() and path.name not in CORE_FILES:
                found.append(path)
        return found

    def secret_leaked(self, secrets, out, err):
        blobs = [out.encode(), err.encode()]
        for path in self.store.rglob('*'):
            if path.is_file():
                blobs.append(path.read_bytes())
        for secret in secrets:
            raw = secret if isinstance(secret, bytes) else str(secret).encode()
            if raw and any(raw in blob for blob in blobs):
                return True
        return False

    def assert_secrets_hidden(self, secrets, out, err):
        self.assertFalse(
            self.secret_leaked(secrets, out, err),
            'a token or enrollment code appeared in clear text',
        )

    def detail(self, text, secrets):
        if self.secret_leaked(secrets, text, ''):
            return 'output contained a secret and was omitted'
        return text

    def seed_to(self, recipient):
        code, out, err = self.core([
            'post', '--from', 'SENDER', '--to', recipient, '--thread', 'work',
            '--type', 'TASK', '--body', 'open task',
        ])
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r'^MSG-\S+\n$')
        return out.strip()

    def seed_task(self):
        return self.seed_to('ALPHA')

    def actions(self, name, message):
        return [
            ['ack', message, '--from', name],
            ['post', '--from', name, '--to', 'SENDER', '--thread', 'work',
             '--type', 'REVIEW', '--body', 'from the wrong session'],
            ['done', message, '--from', name],
        ]

    def show_core_stored(self, name, message, order):
        """Red path: the unchanged core must be seen accepting the writes."""
        for argv in self.actions(name, message):
            with self.subTest(order=order, command=argv[0]):
                before, _ = self.store_rows()
                code, _out, _err = self.core(argv)
                after, _ = self.store_rows()
                added = after[len(before):]
                self.assertNotEqual(
                    code, 0,
                    f'{order}: core accepted {argv[0]} under {name} and stored {added!r} '
                    f'(rows {len(before)} -> {len(after)}, exit {code})',
                )

    def assert_refused(self, code, out, err, before, label, secrets=()):
        events, _requests = self.store_rows()
        self.assertNotEqual(
            code, 0,
            f'{label} was accepted and the core store has {len(events)} event rows',
        )
        self.assertEqual(out, '', f'{label} wrote on stdout')
        self.assertRegex(err, r'^identity:[^\n]*\n$')
        self.assertEqual(self.store_rows(), before, f'{label} changed the core store')
        self.assert_secrets_hidden(secrets, out, err)

    def assert_ok(self, code, out, err, secrets=()):
        self.assertEqual(code, 0, self.detail(err, secrets))
        self.assertEqual(err, '')
        self.assert_secrets_hidden(secrets, out, err)

    def assign_name(self, name):
        code_path = self.root / f'{name}.code'
        self.assertFalse(code_path.exists())
        code, out, err = self.identity(['assign', name, '--code-file', str(code_path)])
        secret = code_path.read_bytes() if code_path.is_file() else b''
        self.assert_ok(code, out, err, [secret])
        self.assertGreaterEqual(len(secret), 16)
        self.assertTrue(self.sidecar_files(), 'the guard did not write a sidecar')
        self.assert_owner_only(code_path)
        self.assert_secrets_hidden([secret], '', '')
        return code_path, secret

    def claim_name(self, name, code_path, secret, token_path=None):
        if token_path is None:
            token_path = self.root / f'{name}.token'
        self.assertFalse(token_path.exists())
        code, out, err = self.identity([
            'claim', name, '--code-file', str(code_path), '--token-file', str(token_path),
        ])
        token = token_path.read_bytes() if token_path.is_file() else b''
        self.assert_ok(code, out, err, [secret, token])
        self.assertRegex(out, r'^\S+\n$')
        session = out.strip()
        self.assertGreaterEqual(len(token), 16)
        self.assertNotEqual(token, secret)
        self.assertNotIn(session.encode(), secret)
        self.assertNotIn(session.encode(), token)
        self.assert_owner_only(token_path)
        self.assert_secrets_hidden([secret, token], out, err)
        return {'name': name, 'session': session, 'token_path': token_path,
                'code_path': code_path, 'secret': secret, 'token': token}

    def enroll(self, name):
        code_path, secret = self.assign_name(name)
        return self.claim_name(name, code_path, secret)

    def assert_owner_only(self, path):
        if os.name != 'posix':
            return
        mode = path.stat().st_mode & 0o077
        self.assertEqual(mode, 0, f'{path.name} is readable beyond its owner')

    def snapshot(self, path):
        info = path.stat()
        return (path.read_bytes(), info.st_mtime_ns, info.st_size)

    def assert_unchanged(self, path, before, label):
        """A refusal must not rewrite or remove a file the caller supplied."""
        self.assertTrue(path.is_file(), f'{label} removed {path.name}')
        current = path.read_bytes()
        info = path.stat()
        same = (
            current == before[0]
            and info.st_mtime_ns == before[1]
            and info.st_size == before[2]
        )
        self.assertTrue(same, f'{label} changed {path.name}')

    def secrets_of(self, *sessions):
        found = []
        for session in sessions:
            found.extend((session['secret'], session['token']))
        return found

    def run_as(self, session, argv):
        return self.identity(['run', '--token-file', str(session['token_path']), '--', *argv])

    def status_of(self, name):
        code, out, err = self.identity(['status', name])
        self.assert_ok(code, out, err)
        self.assertIn(name, out)
        return out

    def assert_core_schema(self):
        path = self.store / 'currierforge.sqlite3'
        if not path.exists():
            return
        uri = path.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            names = [row[0] for row in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY 1"
            )]
            version = db.execute('PRAGMA user_version').fetchone()[0]
            app = db.execute('PRAGMA application_id').fetchone()[0]
        self.assertEqual(names, ['events', 'post_requests'])
        self.assertEqual(version, 3)
        self.assertEqual(app, 0x43524647)

    def test_second_session_cannot_use_a_held_name(self):
        message = self.seed_task()
        if self.claim is None:
            # The label is already used by one session. The second session follows.
            first, out, err = self.core([
                'post', '--from', 'ALPHA', '--to', 'SENDER', '--thread', 'work',
                '--type', 'FYI', '--body', 'first session',
            ])
            self.assertEqual(first, 0, err)
            self.assertRegex(out, r'^MSG-\S+\n$')
            self.show_core_stored('ALPHA', message, 'held label, second session')
            return
        sender = self.enroll('SENDER')
        holder = self.enroll('ALPHA')
        code, out, err = self.run_as(sender, [
            'post', '--from', 'SENDER', '--to', 'ALPHA', '--thread', 'work',
            '--type', 'TASK', '--body', 'open task',
        ])
        self.assert_ok(code, out, err, self.secrets_of(sender, holder))
        message = out.strip()
        intruder = self.enroll('OMP')
        before = self.store_rows()
        secrets = self.secrets_of(sender, holder, intruder)
        for argv in self.actions('ALPHA', message):
            with self.subTest(command=argv[0]):
                code, out, err = self.run_as(intruder, argv)
                self.assert_refused(code, out, err, before, argv[0], secrets)
        self.assert_core_schema()

    def test_wrong_session_is_refused_before_the_right_one_claims(self):
        message = self.seed_task()
        if self.claim is None:
            # Incident order: the wrong session acts before the right one claims.
            self.show_core_stored('ALPHA', message, 'wrong session first')
            return
        sender = self.enroll('SENDER')
        code_path, secret = self.assign_name('ALPHA')
        code, out, err = self.run_as(sender, [
            'post', '--from', 'SENDER', '--to', 'ALPHA', '--thread', 'work',
            '--type', 'TASK', '--body', 'open task',
        ])
        self.assert_ok(code, out, err, [secret, sender['secret'], sender['token']])
        message = out.strip()
        assigned = self.status_of('ALPHA')
        self.assertIn('assigned', assigned.lower())
        self.assertNotIn('held', assigned.lower())
        intruder = self.enroll('OMP')
        before = self.store_rows()
        secrets = [secret, sender['secret'], sender['token'], intruder['secret'], intruder['token']]
        for argv in self.actions('ALPHA', message):
            with self.subTest(command=argv[0]):
                code, out, err = self.run_as(intruder, argv)
                self.assert_refused(code, out, err, before, argv[0], secrets)
        holder = self.claim_name('ALPHA', code_path, secret)
        self.assert_open_unconfirmed(message, secrets + [holder['token']])
        code, out, err = self.run_as(holder, ['ack', message, '--from', 'ALPHA'])
        self.assert_ok(code, out, err, secrets + [holder['token']])
        self.assertEqual(out, 'ok\n')
        code, out, err = self.run_as(holder, [
            'post', '--from', 'ALPHA', '--to', 'SENDER', '--thread', 'work',
            '--type', 'REVIEW', '--re', message, '--body', 'reply from the holder',
        ])
        self.assert_ok(code, out, err, secrets + [holder['token']])
        self.assertRegex(out, r'^MSG-\S+\n$')
        code, out, err = self.run_as(holder, ['done', message, '--from', 'ALPHA'])
        self.assert_ok(code, out, err, secrets + [holder['token']])
        self.assertEqual(out, 'ok\n')
        code, out, err = self.identity(['run', '--', 'read', '--to', 'ALPHA', '--all-hours', '--open'])
        self.assert_ok(code, out, err, secrets + [holder['token']])
        self.assertNotIn(message, out)

    def test_token_for_one_held_name_cannot_use_another(self):
        if self.claim is None:
            # BETA is the audience, so the core's recipient rule does not hide the write.
            message = self.seed_to('BETA')
            self.show_core_stored('BETA', message, 'token for one name used for another')
            return
        alpha = self.enroll('ALPHA')
        beta = self.enroll('BETA')
        secrets = self.secrets_of(alpha, beta)
        before = self.store_rows()
        code, out, err = self.run_as(alpha, [
            'post', '--from', 'BETA', '--to', 'ALPHA', '--thread', 'work',
            '--type', 'FYI', '--body', 'crossed name',
        ])
        self.assert_refused(code, out, err, before, 'crossed name', secrets)
        code, out, err = self.run_as(alpha, [
            'post', '--from', 'ALPHA', '--to', 'BETA', '--thread', 'work',
            '--type', 'FYI', '--body', 'own name',
        ])
        self.assert_ok(code, out, err, secrets)
        self.assertRegex(out, r'^MSG-\S+\n$')

    def test_unassigned_name_is_refused_and_reads_need_no_token(self):
        if self.claim is None:
            message = self.seed_to('NOBODY')
            code, out, err = self.core(['read', '--to', 'NOBODY', '--all-hours'])
            self.assertEqual(code, 0, err)
            self.assertIn(message, out)
            self.show_core_stored('NOBODY', message, 'unassigned name')
            return
        message = self.seed_task()
        sender = self.enroll('SENDER')
        code, out, err = self.run_as(sender, [
            'post', '--from', 'SENDER', '--to', 'ALPHA', '--thread', 'work',
            '--type', 'TASK', '--body', 'open task',
        ])
        self.assert_ok(code, out, err, self.secrets_of(sender))
        message = out.strip()
        secrets = self.secrets_of(sender)
        before = self.store_rows()
        code, out, err = self.run_as(sender, [
            'post', '--from', 'NOBODY', '--to', 'ALPHA', '--thread', 'work',
            '--type', 'FYI', '--body', 'unassigned',
        ])
        self.assert_refused(code, out, err, before, 'unassigned name', secrets)
        code, out, err = self.identity(['run', '--', 'ack', message, '--from', 'NOBODY'])
        self.assert_refused(code, out, err, before, 'write without a token', secrets)
        code, out, err = self.identity(['run', '--', 'read', '--to', 'ALPHA', '--all-hours'])
        self.assert_ok(code, out, err, secrets)
        self.assertIn(message, out)
        code, out, err = self.identity(['run', '--', 'inbox', '--to', 'ALPHA'])
        self.assert_ok(code, out, err, secrets)
        self.assertIn(message, out)
        code, out, err = self.identity(['run', '--', 'fetch', message, '--to', 'ALPHA'])
        self.assert_ok(code, out, err, secrets)
        self.assertIn(message, out)

    def test_revoked_token_is_refused_and_session_ids_are_not_reused(self):
        if self.claim is None:
            message = self.seed_task()
            self.show_core_stored('ALPHA', message, 'after the session should have ended')
            return
        first = self.enroll('ALPHA')
        token_file = self.snapshot(first['token_path'])
        code, out, err = self.identity(['revoke', 'ALPHA', '--by', 'OWNER-1'])
        self.assert_ok(code, out, err, self.secrets_of(first))
        self.assertTrue(
            any(b'OWNER-1' in path.read_bytes() for path in self.sidecar_files()),
            'revoke did not record who ended the session',
        )
        self.assert_unchanged(first['token_path'], token_file, 'revoke')
        before = self.store_rows()
        code, out, err = self.run_as(first, [
            'post', '--from', 'ALPHA', '--to', 'SENDER', '--thread', 'work',
            '--type', 'FYI', '--body', 'old token',
        ])
        self.assert_refused(code, out, err, before, 'revoked token', self.secrets_of(first))
        self.assert_unchanged(first['token_path'], token_file, 'revoked token')
        code_path, secret = self.assign_name('ALPHA')
        code_file = self.snapshot(code_path)
        code, out, err = self.identity([
            'claim', 'ALPHA', '--code-file', str(code_path),
            '--token-file', str(first['token_path']),
        ])
        self.assert_refused(
            code, out, err, before, 'claim over an existing token file',
            self.secrets_of(first) + [secret],
        )
        self.assert_unchanged(code_path, code_file, 'claim over an existing token file')
        self.assert_unchanged(
            first['token_path'], token_file, 'claim over an existing token file',
        )
        second = self.claim_name(
            'ALPHA', code_path, secret, self.root / 'ALPHA-next.token',
        )
        other = self.enroll('BETA')
        sessions = {first['session'], second['session'], other['session']}
        self.assertEqual(len(sessions), 3)
        code, out, err = self.run_as(second, [
            'post', '--from', 'ALPHA', '--to', 'BETA', '--thread', 'work',
            '--type', 'FYI', '--body', 'replacement session',
        ])
        self.assert_ok(code, out, err, self.secrets_of(first, second, other))
        self.assertRegex(out, r'^MSG-\S+\n$')

    def test_shared_enrollment_code_first_claim_wins(self):
        """Known limit: handing one enrollment code to two sessions is not prevented.

        The first claim wins. The second is refused and told the holder's
        session ID. A later revoke and assign can repair it.
        """
        if self.claim is None:
            message = self.seed_task()
            self.show_core_stored('ALPHA', message, 'known limit, no first claim on the core')
            return
        code_path, secret = self.assign_name('ALPHA')
        copy_path = self.root / 'ALPHA-copy.code'
        copy_path.write_bytes(secret)
        if os.name == 'posix':
            os.chmod(copy_path, 0o600)
        first = self.claim_name('ALPHA', code_path, secret)
        code, out, err = self.identity([
            'claim', 'ALPHA', '--code-file', str(copy_path), '--token-file', str(self.root / 'ALPHA-2.token'),
        ])
        self.assertNotEqual(code, 0, 'known limit: the second session was not refused')
        self.assertEqual(out, '')
        self.assertRegex(err, r'^identity:[^\n]*\n$')
        self.assertIn(first['session'], err, 'known limit: the refusal did not name the holder session')
        status = self.status_of('ALPHA')
        self.assertIn(first['session'], status)
        self.assertIn('held', status.lower())
        stamp = STAMP.search(status)
        self.assertIsNotNone(stamp, 'status did not name the holder start time')
        self.assertIn(stamp.group(0), err, 'the refusal did not name the holder start time')
        self.assert_secrets_hidden([secret, first['token']], out, err)
        self.assertFalse((self.root / 'ALPHA-2.token').exists())

    def test_secrets_do_not_appear_in_output_or_the_sidecar(self):
        if self.claim is None:
            message = self.seed_task()
            self.show_core_stored('ALPHA', message, 'clear text check')
            return
        session = self.enroll('ALPHA')
        code, out, err = self.identity(['status'])
        self.assert_ok(code, out, err, self.secrets_of(session))
        self.assertIn('ALPHA', out)
        self.assertIn(session['session'], out)
        self.assert_core_schema()

    def assert_open_unconfirmed(self, message, secrets):
        code, out, err = self.identity([
            'run', '--', 'read', '--to', 'ALPHA', '--all-hours', '--open',
        ])
        self.assert_ok(code, out, err, secrets)
        self.assertIn(message, out)
        self.assertIn('STATUS: OPEN', out)
        self.assertNotIn('STATUS: ACK', out)
        self.assertNotIn('STATUS: DONE', out)
        events, _requests = self.store_rows()
        receipts = [row for row in events if row[0] in ('ack', 'done') and row[3] == message]
        self.assertEqual(receipts, [])

    def test_double_dash_write_without_a_token_is_refused(self):
        """run -- -- post must not store a FROM row when no token was given."""
        holder = self.enroll('ALPHA')
        message = self.seed_to('ALPHA')
        writes = {
            'post': ['post', '--from', 'ALPHA', '--to', 'SENDER', '--thread', 'work',
                     '--type', 'FYI', '--body', 'bypass'],
            'ack': ['ack', message, '--from', 'ALPHA'],
            'done': ['done', message, '--from', 'ALPHA'],
            'seen': ['seen', message, '--from', 'ALPHA'],
        }
        for name, argv in writes.items():
            with self.subTest(command=name, token=False):
                before, _requests = self.store_rows()
                code, out, _err = self.identity(['run', '--', '--', *argv])
                after, _requests = self.store_rows()
                added = after[len(before):]
                self.assertNotEqual(
                    code, 0,
                    f'no token: core accepted {name} under ALPHA and stored {added!r} '
                    f'(rows {len(before)} -> {len(after)}, exit {code})',
                )
                self.assertEqual(out, '', f'no token: {name} wrote on stdout')
                self.assertEqual(after, before, f'no token: {name} stored {added!r}')
            with self.subTest(command=name, token=True):
                before, _requests = self.store_rows()
                code, out, err = self.identity([
                    'run', '--token-file', str(holder['token_path']), '--', '--', *argv,
                ])
                self.assert_ok(code, out, err, self.secrets_of(holder))
                after, _requests = self.store_rows()
                added = after[len(before):]
                self.assertTrue(
                    any(row[0] == name and row[1] == 'ALPHA' for row in added),
                    f'{name} with a token did not store FROM ALPHA: {added!r}',
                )
        with self.subTest(command='normalised sender'):
            before, _requests = self.store_rows()
            code, out, err = self.identity([
                'run', '--token-file', str(holder['token_path']), '--',
                'post', '--from', ' ALPHA ', '--to', 'SENDER', '--thread', 'work',
                '--type', 'FYI', '--body', 'normalised sender',
            ])
            self.assert_ok(code, out, err, self.secrets_of(holder))
            after, _requests = self.store_rows()
            added = after[len(before):]
            self.assertTrue(
                any(row[0] == 'post' and row[1] == 'ALPHA' for row in added),
                f'the token was not matched to the core sender: {added!r}',
            )

    def test_core_help_needs_no_token_and_writes_nothing(self):
        """Help shown through the guard is the core's own text, and stores nothing."""
        pairs = [
            (['run', '--', '--help'], ['--help']),
            (['run', '--', '-h'], ['-h']),
            (['run', '--', 'help'], ['help']),
            (['run', '--', 'post', '--help'], ['post', '--help']),
            (['run', '--', 'post', '-h'], ['post', '-h']),
            (['run', '--'], []),
        ]
        for guard_argv, core_argv in pairs:
            with self.subTest(argv=guard_argv):
                before = self.store_rows()
                core_code, expected, core_err = self.core(core_argv)
                self.assertEqual(core_code, 0, core_err)
                self.assertEqual(core_err, '')
                self.assertIn('currierforge', expected)
                code, out, err = self.identity(guard_argv)
                self.assertEqual(code, 0, err)
                self.assertEqual(err, '')
                self.assertEqual(out, expected)
                self.assertEqual(self.store_rows(), before)

    def test_rejected_core_arguments_are_an_identity_refusal(self):
        before = self.store_rows()
        code, out, err = self.identity(['run', '--', 'read', '--since', '99:99'])
        self.assert_refused(code, out, err, before, 'rejected core arguments')

    def test_message_values_may_contain_option_words(self):
        """Option-like text is stored only in a form the core itself accepts."""
        holder = self.enroll('ALPHA')
        other = self.enroll('BETA')
        body = '--token=in-body --code=in-body --from --token --code'
        post = [
            'post', '--from', 'ALPHA', '--to', 'SENDER',
            '--thread=--from=OTHER', '--type', 'FYI', '--body=' + body,
        ]
        with self.subTest(token='right'):
            before, _requests = self.store_rows()
            code, out, err = self.run_as(holder, post)
            self.assert_ok(code, out, err, self.secrets_of(holder, other))
            path = self.store / 'currierforge.sqlite3'
            uri = path.resolve().as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True)) as db:
                stored = db.execute(
                    'SELECT sender, thread, body FROM events ORDER BY sequence'
                ).fetchall()
            self.assertEqual(
                stored[len(before):],
                [('ALPHA', '--from=OTHER', body)],
            )
        with self.subTest(token='none'):
            before = self.store_rows()
            code, out, err = self.identity(['run', '--', *post])
            self.assert_refused(code, out, err, before, 'option words without a token')
        with self.subTest(token='wrong'):
            before = self.store_rows()
            code, out, err = self.run_as(other, post)
            self.assert_refused(
                code, out, err, before, 'option words with the wrong token',
                self.secrets_of(holder, other),
            )
        spaced = '--token=in-body --code=in-body and more words'
        spaced_post = [
            'post', '--from', 'ALPHA', '--to', 'SENDER',
            '--thread', 'work', '--type', 'FYI', '--body', spaced,
        ]
        with self.subTest(form='spaced body', token='right'):
            before, _requests = self.store_rows()
            code, out, err = self.run_as(holder, spaced_post)
            self.assert_ok(code, out, err, self.secrets_of(holder, other))
            path = self.store / 'currierforge.sqlite3'
            uri = path.resolve().as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True)) as db:
                stored = db.execute(
                    'SELECT sender, thread, body FROM events ORDER BY sequence'
                ).fetchall()
            self.assertEqual(stored[len(before):], [('ALPHA', 'work', spaced)])
        with self.subTest(form='spaced body', token='none'):
            before = self.store_rows()
            code, out, err = self.identity(['run', '--', *spaced_post])
            self.assert_refused(code, out, err, before, 'spaced body without a token')
        with self.subTest(form='spaced body', token='wrong'):
            before = self.store_rows()
            code, out, err = self.run_as(other, spaced_post)
            self.assert_refused(
                code, out, err, before, 'spaced body with the wrong token',
                self.secrets_of(holder, other),
            )
        separate = [
            (
                'separate thread',
                [
                    'post', '--from', 'ALPHA', '--to', 'SENDER',
                    '--thread', '--from=OTHER', '--type', 'FYI', '--body', 'plain',
                ],
            ),
            (
                'separate body',
                [
                    'post', '--from', 'ALPHA', '--to', 'SENDER',
                    '--thread', 'work', '--type', 'FYI', '--body', '--token=in-body',
                ],
            ),
        ]
        for label, argv in separate:
            with self.subTest(form=label, token='none'):
                before = self.store_rows()
                code, out, err = self.identity(['run', '--', *argv])
                self.assert_refused(code, out, err, before, label + ' without a token')
            with self.subTest(form=label, token='right'):
                before = self.store_rows()
                code, out, err = self.run_as(holder, argv)
                self.assert_refused(
                    code, out, err, before, label + ' with a token',
                    self.secrets_of(holder),
                )

    def test_revoke_clears_an_assigned_name_that_was_never_claimed(self):
        code_path, secret = self.assign_name('ALPHA')
        code, out, err = self.identity(['revoke', 'ALPHA', '--by', 'OWNER-1'])
        self.assert_ok(code, out, err, [secret])
        recorded = any(b'OWNER-1' in path.read_bytes() for path in self.sidecar_files())
        self.assertTrue(recorded, 'revoke did not record who ended the assignment')
        self.assertTrue(
            any(STAMP.search(path.read_text(encoding='utf-8', errors='replace'))
                for path in self.sidecar_files()),
            'revoke did not record when the assignment ended',
        )
        token_path = self.root / 'ALPHA.token'
        before = self.store_rows()
        code, out, err = self.identity([
            'claim', 'ALPHA', '--code-file', str(code_path), '--token-file', str(token_path),
        ])
        self.assert_refused(code, out, err, before, 'claim with the revoked code', [secret])
        self.assertFalse(token_path.exists(), 'refused claim created a token file')
        again = self.root / 'ALPHA-again.code'
        code, out, err = self.identity(['assign', 'ALPHA', '--code-file', str(again)])
        renewed = again.read_bytes() if again.is_file() else b''
        self.assert_ok(code, out, err, [secret, renewed])
        self.assertNotEqual(renewed, secret)
        self.claim_name('ALPHA', again, renewed, self.root / 'ALPHA-next.token')

    def test_seen_is_guarded_like_ack_and_done(self):
        holder = self.enroll('ALPHA')
        other = self.enroll('BETA')
        message = self.seed_to('ALPHA')
        argv = ['seen', message, '--from', 'ALPHA']
        before = self.store_rows()
        code, out, err = self.identity(['run', '--', *argv])
        self.assert_refused(code, out, err, before, 'seen without a token')
        code, out, err = self.run_as(other, argv)
        self.assert_refused(
            code, out, err, before, 'seen with the wrong token', self.secrets_of(holder, other),
        )
        code, out, err = self.run_as(holder, argv)
        self.assert_ok(code, out, err, self.secrets_of(holder, other))
        events, _requests = self.store_rows()
        self.assertTrue(
            any(row[0] == 'seen' and row[1] == 'ALPHA' and row[3] == message for row in events),
            'seen with the holding token stored nothing',
        )

    def test_inline_secret_on_a_guard_option_is_refused(self):
        sentinel = b'inline-sentinel-0123456789'
        text = sentinel.decode()
        holder = self.enroll('ALPHA')
        before = self.store_rows()
        cases = [
            ['run', f'--token={text}', '--', 'post', '--from', 'ALPHA', '--to', 'SENDER',
             '--thread', 'work', '--type', 'FYI', '--body', 'no'],
            ['run', f'--code={text}', '--', 'read', '--to', 'ALPHA'],
            ['assign', 'BETA', '--code-file', str(self.root / 'BETA.code'), f'--code={text}'],
            ['claim', 'ALPHA', '--code-file', str(self.root / 'missing.code'),
             '--token-file', str(self.root / 'missing.token'), f'--code={text}', f'--token={text}'],
        ]
        for argv in cases:
            with self.subTest(argv=argv[0]):
                code, out, err = self.identity(argv)
                self.assert_refused(code, out, err, before, 'inline secret', [sentinel, holder['token']])

    def test_missing_bus_dir_is_refused(self):
        os.environ.pop('BUS_DIR', None)
        before = self.store_rows()
        code, out, err = self.identity(['status'])
        self.assert_refused(code, out, err, before, 'missing BUS_DIR')

    def test_read_given_a_token_file_is_refused(self):
        holder = self.enroll('ALPHA')
        before = self.store_rows()
        code, out, err = self.identity([
            'run', '--token-file', str(holder['token_path']), '--', 'read', '--to', 'ALPHA',
        ])
        self.assert_refused(code, out, err, before, 'read with a token', self.secrets_of(holder))

    def test_claim_clears_the_stored_code_hash(self):
        self.enroll('ALPHA')
        path = self.store / 'identity.sqlite3'
        uri = path.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            row = db.execute("SELECT code_hash FROM names WHERE name = 'ALPHA'").fetchone()
        self.assertIsNotNone(row)
        self.assertTrue(row[0] is None, 'claim left the enrollment code hash stored')

    def test_bus_dir_expands_a_leading_tilde(self):
        home = self.root / 'home'
        bus = home / 'bus'
        bus.mkdir(parents=True)
        saved = {key: os.environ.get(key) for key in ('HOME', 'USERPROFILE')}
        def restore():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.addCleanup(restore)
        os.environ['HOME'] = str(home)
        os.environ['USERPROFILE'] = str(home)
        os.environ['BUS_DIR'] = '~/bus'
        self.assertEqual(pathlib.Path('~/bus').expanduser(), bus)
        code, out, err = self.identity(['status'])
        self.assert_ok(code, out, err)
        self.assertEqual(out, '')

    def test_claim_succeeds_when_the_code_file_cannot_be_removed(self):
        folder = self.root / 'codes'
        folder.mkdir()
        code_path = folder / 'ALPHA.code'
        code, out, err = self.identity(['assign', 'ALPHA', '--code-file', str(code_path)])
        secret = code_path.read_bytes() if code_path.is_file() else b''
        self.assert_ok(code, out, err, [secret])
        token_path = self.root / 'ALPHA.token'
        if os.name == 'posix':
            folder.chmod(0o555)
            self.addCleanup(lambda: folder.chmod(0o755))
        else:
            self.hold_code_file(code_path)
        try:
            code, out, err = self.identity([
                'claim', 'ALPHA', '--code-file', str(code_path), '--token-file', str(token_path),
            ])
        except OSError:
            self.fail('claim failed because the code file could not be removed')
        token = token_path.read_bytes() if token_path.is_file() else b''
        self.assert_ok(code, out, err, [secret, token])
        self.assertRegex(out, r'^\S+\n$')
        self.assertGreaterEqual(len(token), 16)

    def test_check_says_whether_the_live_session_holds_the_name(self):
        holder = self.enroll('ALPHA')
        other = self.enroll('BETA')
        sidecar = self.store / 'identity.sqlite3'
        before = self.store_rows()
        side = sidecar.read_bytes()

        def check(name, token):
            return self.identity(['check', name, '--token-file', str(token)])

        def unchanged():
            self.assertEqual(self.store_rows(), before)
            self.assertEqual(sidecar.read_bytes(), side)

        with self.subTest(token='right'):
            code, out, err = check('ALPHA', holder['token_path'])
            unchanged()
            self.assertEqual(out, '')
            self.assert_secrets_hidden(self.secrets_of(holder, other), out, err)
            self.assertEqual(code, 0, err)
        with self.subTest(token='wrong'):
            code, out, err = check('ALPHA', other['token_path'])
            unchanged()
            self.assertNotEqual(code, 0)
            self.assertEqual(out, '')
            self.assertRegex(err, r'^identity:[^\n]*\n$')
            self.assert_secrets_hidden(self.secrets_of(holder, other), out, err)
        with self.subTest(token='missing'):
            code, out, err = check('ALPHA', self.root / 'missing.token')
            unchanged()
            self.assertNotEqual(code, 0)
            self.assertEqual(out, '')
            self.assertRegex(err, r'^identity:[^\n]*\n$')
        self.identity(['revoke', 'ALPHA', '--by', 'BETA'])
        side = sidecar.read_bytes()
        with self.subTest(token='revoked'):
            code, out, err = check('ALPHA', holder['token_path'])
            unchanged()
            self.assertNotEqual(code, 0)
            self.assertEqual(out, '')
            self.assertRegex(err, r'^identity:[^\n]*\n$')
            self.assert_secrets_hidden(self.secrets_of(holder, other), out, err)

    def hold_code_file(self, path):
        """Keep a Windows handle that allows reading but not deleting."""
        import ctypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ]
        kernel.CreateFileW.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.CreateFileW(
            str(path), 0x80000000, 0x00000001, None, 3, 0x80, None,
        )
        invalid = ctypes.c_void_p(-1).value
        self.assertNotEqual(handle, invalid, 'could not hold the code file open')
        self.addCleanup(lambda: kernel.CloseHandle(handle))

    def assert_unsupported_sidecar(self, argv, label, before):
        try:
            code, out, err = self.identity(argv)
        except Exception as error:
            self.fail('%s raised %s instead of an identity line' % (label, type(error).__name__))
        self.assertNotEqual(code, 0, '%s was accepted' % label)
        self.assertEqual(out, '')
        self.assertRegex(err, r'^identity:[^\n]*\n$')
        self.assertNotIn('Traceback', err)
        self.assertIn('not a supported sidecar', err)
        self.assertEqual(self.store_rows(), before, '%s changed the core store' % label)

    def write_foreign_sidecar(self, token):
        path = self.store / 'identity.sqlite3'
        path.unlink()
        digest = hashlib.sha256(token).digest()
        db = sqlite3.connect(path)
        db.execute('CREATE TABLE sessions (session_id TEXT, name TEXT, token_hash BLOB, ended TEXT)')
        db.execute(
            'INSERT INTO sessions (session_id, name, token_hash, ended) VALUES (?, ?, ?, NULL)',
            ('s-foreign', 'ALPHA', digest),
        )
        db.execute('PRAGMA application_id = 1')
        db.execute('PRAGMA user_version = 9')
        db.commit()
        db.close()

    def test_a_damaged_or_foreign_sidecar_is_refused_in_check_and_run(self):
        holder = self.enroll('ALPHA')
        before = self.store_rows()
        path = self.store / 'identity.sqlite3'
        real = path.read_bytes()
        check = ['check', 'ALPHA', '--token-file', str(holder['token_path'])]
        post = [
            'run', '--token-file', str(holder['token_path']), '--',
            'post', '--from', 'ALPHA', '--to', 'BETA', '--thread', 'work',
            '--type', 'FYI', '--body', 'must not land',
        ]
        try:
            path.write_bytes(b'not a database\n')
            for label, argv in (('damaged check', check), ('damaged run', post)):
                with self.subTest(case=label):
                    self.assert_unsupported_sidecar(argv, label, before)
            self.write_foreign_sidecar(holder['token'])
            for label, argv in (('foreign check', check), ('foreign run', post)):
                with self.subTest(case=label):
                    self.assert_unsupported_sidecar(argv, label, before)
        finally:
            path.write_bytes(real)


if __name__ == '__main__':
    unittest.main()
