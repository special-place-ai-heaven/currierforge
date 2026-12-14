"""Pins the local sender-identity guard.

Before tools/identity/claim.py exists, the checks call the unchanged core.
They fail because that core accepts and stores another session's ack, post
and done under a label it does not hold. The failure is that assertion, not
a missing import. When the guard is present, the same checks go through it.
"""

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
    path = pathlib.Path(__file__).resolve().with_name('claim.py')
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


if __name__ == '__main__':
    unittest.main()
