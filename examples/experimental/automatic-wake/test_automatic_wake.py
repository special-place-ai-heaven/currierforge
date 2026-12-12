"""Independent black-box fixtures for the CurrierForge automatic-wake pilot."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest

DRAFT = Path(__file__).resolve().parent
IS_WINDOWS = os.name == "nt"
CORE = DRAFT.parents[2] / "currierforge.py"
WAKE_SENDER = DRAFT / "wake_sender.py"
PYTHON = [sys.executable, "-I", "-B", "-X", "utf8"]
HIDE = subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0
DB_NAME = "currierforge.sqlite3"
AUTHOR = "QA_SYNTHETIC_AUTHOR"
TARGET = "QA_SYNTHETIC_TARGET"
OTHER = "QA_SYNTHETIC_UNRELATED"
BODY = b"inert body fixture, never an instruction: caf\xc3\xa9\r\n===\n### MSG-inert\n"
ID_LINE = re.compile(rb"MSG-[^\s]+")


def digest(data):
    return sha256(data).hexdigest()


def file_snapshot(path):
    if not path.exists():
        return None
    status = path.stat()
    return [digest(path.read_bytes()), status.st_ino, status.st_size, status.st_mtime_ns]


class WakeFixtures(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="currierforge-automatic-test-")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.store = self.root / "bus"
        self.database = self.store / DB_NAME
        self.checkpoint = self.root / "caller.pos"
        self.body = self.root / "synthetic-body.txt"
        self.signal = self.store / "wake-recordings.sqlite3"
        self.state = self.store / "wake-state.sqlite3"
        self.body.write_bytes(BODY)

    def run_child(self, args, *, overlay=None):
        self.assertTrue(self.store.resolve().is_relative_to(self.root))
        env = dict(os.environ, BUS_DIR=str(self.store))
        args = [str(x) for x in args]
        if overlay:
            env.update(overlay)
        return subprocess.run(args, env=env, capture_output=True,
                              creationflags=HIDE, timeout=30, check=False)

    def core(self, *args):
        return self.run_child([*PYTHON, CORE, *args])

    def successful(self, result):
        self.assertEqual((result.returncode, result.stderr), (0, b""), result)
        return result.stdout

    def post_args(self, key, *, recipient=TARGET, sender=AUTHOR, kind="TASK", thread=None):
        return ["post", "--from", sender, "--to", recipient, "--thread", key if thread is None else thread,
                "--type", kind, "--request-id", key, "--body-file", self.body]

    def original_post(self, key, **options):
        stdout = self.successful(self.core(*self.post_args(key, **options)))
        lines = stdout.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIsNotNone(ID_LINE.fullmatch(lines[0]))
        return lines[0].decode("ascii")

    def read_page(self, after=None, recipient=TARGET):
        args = ["inbox", "--to", recipient]
        if after is not None:
            args += ["--after", after]
        stdout = self.successful(self.core(*args))
        return json.loads(stdout) if stdout else {"events": [], "position": after}

    def save_seed_position(self):
        seed = self.original_post("completed-seed")
        self.successful(self.core("done", seed, "--from", TARGET))
        position = self.read_page()["position"]
        self.checkpoint.write_text(position + "\n", encoding="ascii")
        return file_snapshot(self.checkpoint)

    def rows(self):
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            return db.execute(
                "SELECT message_id, operation, sender, audience, thread, parent FROM events "
                "ORDER BY sequence"
            ).fetchall()

    def records(self):
        if not self.signal.exists():
            return []
        raw = self.signal.read_bytes()
        self.assertNotIn(BODY, raw)
        self.assertNotIn(b"inert body fixture", raw)
        return self.inspect_db(
            self.signal, "SELECT idempotency_key, event_id, contact FROM recordings ORDER BY rowid"
        )

    def test_pinned_standalone_post_leaves_only_the_task(self):
        checkpoint_before = self.save_seed_position()
        before = self.rows()
        message_id = self.original_post("standalone-control")
        after = self.rows()
        self.assertEqual(after[:-1], before)
        self.assertEqual(after[-1][:5],
                         (message_id, "post", AUTHOR, TARGET, "standalone-control"))
        self.assertEqual(file_snapshot(self.checkpoint), checkpoint_before)
        self.assertEqual(self.records(), [])


    def sender(self, *args, overlay=None):
        result = self.run_child([*PYTHON, WAKE_SENDER, "--store", self.store,
                               "--source", CORE, "--source-sha256", digest(CORE.read_bytes()), *args], overlay=overlay)
        self.assertNotIn(b"inert body fixture", result.stdout + result.stderr)
        return result

    def json_result(self, result):
        payload = json.loads(self.successful(result))
        self.assertIsInstance(payload, dict)
        return payload

    def initialize(self):
        self.assertFalse(self.store.exists())
        return self.json_result(self.sender(
            "init", "--from", AUTHOR, "--to", TARGET, "--thread", "wake-pilot"
        ))

    def wrapped_post(self, key, *, hold=False, expected_exit=0):
        args = ["post", "--request-id", key, "--body-file", self.body]
        if hold:
            args.append("--hold")
        result = self.sender(*args)
        if expected_exit == 0:
            return self.json_result(result)
        self.assertEqual((result.returncode, result.stderr), (expected_exit, b""))
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "uncertain")
        return payload

    def drain_page(self, events):
        page = self.root / "supplied-page.json"
        payload = {"status": "idle"} if not events else {
            "status": "work", "events": events,
            "suggested_position": self.read_page()["position"],
        }
        page.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        return self.json_result(self.sender("drain", "--page", page))

    def test_idle_receipts_and_untracked_task_cannot_authorize_signal(self):
        self.initialize()
        self.drain_page([])
        old = self.original_post("normal-done")
        other = self.original_post("shared-done", recipient=f"{TARGET},{OTHER}")
        old_position = self.read_page()["position"]
        self.successful(self.core("done", old, "--from", TARGET))
        self.successful(self.core("ack", other, "--from", OTHER))
        receipts = self.read_page(old_position)["events"]
        self.assertEqual([x["op"] for x in receipts], ["done", "ack"])
        self.assertEqual({x["from"] for x in receipts}, {TARGET, OTHER})
        before = self.rows()
        self.drain_page(receipts)
        self.assertEqual(self.rows(), before)
        unknown = self.original_post("untracked-task", thread="wake-pilot")
        unknown_rows = self.rows()
        unknown_page = self.read_page(old_position)["events"]
        self.assertIn(unknown, [event["id"] for event in unknown_page])
        self.drain_page(unknown_page)
        self.assertEqual(self.rows(), unknown_rows)
        self.assert_signal_counts(0, 0)

    def test_wrapped_post_automatically_accepts_once_and_retry_keeps_one_row(self):
        self.initialize()
        before_position = self.save_seed_position()
        before = self.rows()
        self.wrapped_post("explicit-post")
        message_id = self.check_receipts_and_wake_are_distinct(before_position, before)
        after = self.rows()
        self.assertEqual(after[-1][1:5], ("post", AUTHOR, TARGET, "wake-pilot"))
        self.assert_signal_counts(1, 1)
        self.assertEqual(self.records()[0][1:], (message_id, TARGET))
        self.wrapped_post("explicit-post")
        events = self.read_page(self.checkpoint.read_text().strip())["events"]
        self.assertEqual([event["id"] for event in events], [message_id])
        self.assertEqual(self.rows(), after)
        changed = self.root / "different-fixture-body.txt"
        changed.write_bytes(b"synthetic differing content")
        conflict = self.sender("post", "--request-id", "explicit-post", "--body-file", changed)
        self.assertEqual((conflict.returncode, conflict.stdout), (1, b""))
        self.assertIn(b"conflicts", conflict.stderr)
        self.assertEqual(self.rows(), after)
        self.assert_signal_counts(1, 1)
        self.assertEqual(file_snapshot(self.checkpoint), before_position)

    def test_hold_survives_mixed_and_duplicate_pages_and_restart(self):
        self.initialize()
        before_position = self.save_seed_position()
        seed = self.rows()[0][0]
        self.successful(self.core("ack", seed, "--from", TARGET))
        foreign = self.original_post("foreign", recipient=OTHER)
        self.wrapped_post("held-task", hold=True)
        self.assert_signal_counts(0, 0, held=1)
        anchor = self.checkpoint.read_text().strip()
        page = self.read_page(anchor)["events"]
        self.assertNotIn(foreign, [event["id"] for event in page])
        self.assertEqual([event["op"] for event in page], ["ack", "post"])
        before = self.rows()
        self.drain_page(page)
        self.drain_page(page)
        self.json_result(self.sender("drain"))
        self.assert_signal_counts(0, 0, held=1)
        self.assertEqual(self.rows(), before)
        self.assertEqual(file_snapshot(self.checkpoint), before_position)



    def inspect_db(self, path, sql, args=()):
        self.assertTrue(path.resolve().is_relative_to(self.root))
        self.assertTrue(path.is_file())
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            return db.execute(sql, args).fetchall()

    def fixture_sql(self, path, operation):
        self.assertTrue(path.resolve().is_relative_to(self.root))
        self.assertTrue(path.is_file())
        with closing(sqlite3.connect(path)) as db:
            db.execute(operation)
            db.commit()

    def check_receipts_and_wake_are_distinct(self, checkpoint_before, rows_before):
        self.assertEqual(file_snapshot(self.checkpoint), checkpoint_before)
        appended = self.rows()[len(rows_before):]
        self.assertEqual([x[1] for x in appended], ["post"])
        self.assertEqual(self.rows()[:len(rows_before)], rows_before)
        return appended[0][0]

    def test_absent_store_drain_is_silent_and_creates_nothing(self):
        result = self.sender("drain")
        self.assertEqual(result.stdout, b"")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr)
        self.assertFalse(self.store.exists())



    def assert_signal_counts(self, attempts, accepted, *, pending=0, held=0):
        status = self.json_result(self.sender("status"))
        expected = {
            "attempted": attempts, "unique_recorded": accepted, "pending": pending,
            "held": held, "delivery": "unverified", "handling": "unverified",
        }
        self.assertEqual({name: status[name] for name in expected}, expected)
        self.assertEqual(len(self.records()), accepted)
        self.assertEqual(self.inspect_db(
            self.state, "SELECT COALESCE(SUM(attempts), 0) FROM requests"), [(attempts,)])

    def test_failed_signal_retries_from_mixed_page_after_process_restart(self):
        self.initialize()
        checkpoint_before = self.save_seed_position()
        seed = self.rows()[0][0]
        self.successful(self.core("ack", seed, "--from", TARGET))
        self.fixture_sql(self.signal, """
            CREATE TRIGGER reject_accept BEFORE INSERT ON recordings
            BEGIN SELECT RAISE(ABORT, 'synthetic rejected local acceptance'); END
        """)
        before = self.rows()
        failed = self.wrapped_post("missed-local", expected_exit=1)
        message = self.check_receipts_and_wake_are_distinct(checkpoint_before, before)
        self.assertEqual(failed["event_id"], message)
        self.assertEqual((failed["post_status"], failed["recording"]), ("confirmed", "unknown"))
        self.assert_signal_counts(1, 0, pending=1)

        anchor = self.checkpoint.read_text().strip()
        mixed = self.read_page(anchor)["events"]
        self.assertEqual([x["op"] for x in mixed], ["ack", "post"])
        self.assertEqual(mixed[1]["id"], message)
        self.fixture_sql(self.signal, "DROP TRIGGER reject_accept")

        before = self.rows()
        self.drain_page(mixed[:1])
        self.assert_signal_counts(1, 0, pending=1)
        sent = self.drain_page([*mixed, mixed[1]])
        self.assertEqual(sent["outcomes"], {"missed-local": "recorded"})
        self.assert_signal_counts(2, 1)
        self.assertEqual(self.records()[0][1:], (message, TARGET))
        self.drain_page(mixed)
        self.assert_signal_counts(2, 1)
        self.assertEqual(self.rows(), before)
        self.assertEqual(file_snapshot(self.checkpoint), checkpoint_before)

    def test_accepted_record_survives_unknown_sender_outcome(self):
        self.initialize()
        checkpoint_before = self.save_seed_position()
        before = self.rows()
        self.fixture_sql(self.state, """
            CREATE TRIGGER forget_accept BEFORE UPDATE OF settled ON requests
            WHEN NEW.settled = 'recorded'
            BEGIN SELECT RAISE(ABORT, 'synthetic settlement failure after acceptance'); END
        """)
        result = self.wrapped_post("uncertain-local", expected_exit=1)
        message = self.check_receipts_and_wake_are_distinct(checkpoint_before, before)
        self.assertEqual(result["event_id"], message)
        self.assertEqual(result["recording"], "unknown")
        self.assert_signal_counts(1, 1, pending=1)
        accepted = self.records()
        self.assertEqual(accepted[0][1:], (message, TARGET))
        self.assertEqual(self.inspect_db(
            self.state, "SELECT attempts, settled FROM requests WHERE request_id = ?",
            ("uncertain-local",)), [(1, None)])

        self.fixture_sql(self.state, "DROP TRIGGER forget_accept")
        after = self.rows()
        restart = self.json_result(self.sender("drain"))
        self.assertEqual(restart["outcomes"], {"uncertain-local": "recorded"})
        self.assert_signal_counts(2, 1)
        self.assertEqual(self.records(), accepted)
        self.assertEqual(self.rows(), after)
        self.assertEqual(file_snapshot(self.checkpoint), checkpoint_before)

    def test_recovers_a_committed_post_after_unconfirmed_sender_attempt(self):
        self.initialize()
        checkpoint_before = self.save_seed_position()
        before = self.rows()
        with closing(sqlite3.connect(self.database)) as blocker:
            blocker.execute("BEGIN EXCLUSIVE")
            failed = self.wrapped_post("unconfirmed-core", expected_exit=1)
            blocker.rollback()
        self.assertEqual(failed["post_status"], "unconfirmed")
        self.assertEqual(self.rows(), before)
        self.assert_signal_counts(0, 0, pending=1)
        self.assertEqual(self.inspect_db(
            self.state, "SELECT event_id, attempts FROM requests WHERE request_id = ?",
            ("unconfirmed-core",)), [(None, 0)])
        self.assertEqual(self.json_result(self.sender("drain"))["outcomes"], {})

        message = self.original_post("unconfirmed-core", thread="wake-pilot")
        self.assertEqual(self.records(), [])
        result = self.json_result(self.sender("drain"))
        self.assertEqual(result["outcomes"], {"unconfirmed-core": "recorded"})
        self.assert_signal_counts(1, 1)
        self.assertEqual(self.records()[0][1:], (message, TARGET))
        self.assertEqual(self.check_receipts_and_wake_are_distinct(checkpoint_before, before),
                         message)



if __name__ == "__main__":
    unittest.main()
