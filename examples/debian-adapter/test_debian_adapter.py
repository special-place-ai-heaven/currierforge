"""Offline tests for the Debian adapter and importer."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest


ADAPTER = Path(__file__).resolve().parent
REPO = ADAPTER.parents[1]
RUNTIME = Path(os.environ.get("CF_TEST_RUNTIME", ADAPTER)).resolve()
CORE = REPO / "currierforge.py"
WAKE = REPO / "tools" / "wake" / "wake_check.py"
SOURCE = "QA_SOURCE"
READER = "QA_READER"
OTHER = "QA_OTHER"
ORIGINAL = "MSG-2026-01-03T11:00:00+00:00-QA_SOURCE-111"
MISSING = "MSG-2026-01-03T11:00:00+00:00-QA_SOURCE-999"
MESSAGE_ID = re.compile(rb"(?m)^MSG-[^\r\n]+$")
HOUR = "BUS-2026-01-03-11.md"
NEXT = "MSG-2026-01-03T11:01:00+00:00-QA_SOURCE-222"
QUEUED = "MSG-2026-01-03T11:02:00+00:00-QA_SOURCE-333"
BODY_MARKER = "SYNTHETIC_BODY_MUST_STAY_PRIVATE"
DB_NAME = "currierforge.sqlite3"


def task_frame(message_id=ORIGINAL, body="Fixture: café", extra_headers=""):
    return (
        f"### {message_id}\nFROM: {SOURCE}\nTO: {READER}\n"
        "THREAD: synthetic\nTYPE: TASK\nPRIORITY: normal\n"
        f"STATUS: OPEN\n{extra_headers}---\n{body}\n===\n"
    ).encode()


def snapshot(path):
    return {
        entry.relative_to(path): hashlib.sha256(entry.read_bytes()).hexdigest()
        for entry in path.rglob("*")
        if entry.is_file()
    }


@unittest.skipUnless(sys.platform == "linux", "the Debian adapter requires Linux")
class DebianAdapterTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="currierforge-debian-", dir="/var/tmp")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.store = self.root / "store"
        self.legacy = self.root / "legacy"
        self.legacy.mkdir()
        self.private = self.root / "private"
        self.private.mkdir(mode=0o700)
        (self.legacy / HOUR).write_bytes(task_frame())

    def launch(self, argv, *, wake=None, core=None, store=None, tz="UTC", stdout=subprocess.PIPE):
        env = {
            "PATH": os.defpath,
            "HOME": str(self.root),
            "LANG": "C.UTF-8",
            "TZ": tz,
            "BUS_DIR": str(store or self.store),
        }
        if core is not None or RUNTIME != ADAPTER:
            env["CF_CORE"] = str(core or CORE)
        if wake is not None or RUNTIME != ADAPTER:
            env["CF_WAKE_CHECK"] = str(wake or WAKE)
        return subprocess.run(
            [str(part) for part in argv], cwd=self.root, env=env,
            stdout=stdout, stderr=subprocess.PIPE, timeout=30, check=False,
        )

    def import_store(self, operation="import", *, core=CORE, wake=WAKE, legacy=None, store=None, private=None):
        return self.launch([
            sys.executable, "-I", "-B", RUNTIME / "cf_import_debian.py", operation,
            "--legacy", legacy or self.legacy, "--store", store or self.store,
            "--private-dir", private or self.private,
            "--source", core, "--source-sha256", hashlib.sha256(CORE.read_bytes()).hexdigest(),
            "--wake-check", wake,
        ])

    def bus(self, *args, **kwargs):
        return self.launch(["/bin/bash", RUNTIME / "bus.sh", *args], **kwargs)

    def result(self, process, expected=0):
        self.assertEqual(process.returncode, expected, process)
        return process.stdout

    def legacy_digest(self):
        return snapshot(self.legacy)

    def fresh_original(self, kind="TASK"):
        self.store.mkdir()
        process = self.bus("post", "--type", kind, "--from", SOURCE, "--to", READER,
                           "--wake", READER, "--thread", "synthetic",
                           "--request-id", "original", "--body", "Synthetic original")
        return self.message_id(self.result(process))

    def message_id(self, output):
        message = MESSAGE_ID.search(output)
        self.assertIsNotNone(message, output)
        return message.group().decode("ascii")

    def answer(self, original, *, sender=READER, recipient=SOURCE, wake=None):
        return self.bus("post", "--type", "ANSWER", "--from", sender, "--to", recipient,
                        "--wake", wake or recipient, "--re", original, "--request-id", "qareply",
                        "--body", "Synthetic answer")

    def test_import_never_removes_unowned_dead_pid_stage(self):
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)
        sibling = self.root / f"store.partial-{pid}"
        for valid in (False, True):
            with self.subTest(valid_source=valid):
                sibling.mkdir(exist_ok=True)
                marker = sibling / "owner"
                marker.write_bytes(b"synthetic independent owner")
                original_inode = sibling.stat().st_ino
                if valid:
                    self.result(self.import_store())
                    self.assertTrue((self.store / DB_NAME).is_file())
                else:
                    failed = self.import_store(legacy=self.root / "missing-history")
                    self.assert_rejected(failed, "missing-history")
                    self.assertFalse(self.store.exists())
                self.assertTrue(sibling.is_dir(), "import deleted an unrelated directory")
                self.assertEqual(sibling.stat().st_ino, original_inode)
                self.assertEqual(marker.read_bytes(), b"synthetic independent owner")

    def test_torn_uncounted_body_cannot_absorb_reordered_task(self):
        hour = self.legacy / HOUR
        for fields in (
            f"TO: {READER}\nFROM: {SOURCE}\nTYPE: TASK\n",
            f"TYPE:TASK\nTHREAD: alternate\nTO:{READER}\nFROM:{SOURCE}\n",
        ):
            with self.subTest(fields=fields), tempfile.TemporaryDirectory(dir=self.root) as scratch:
                target = Path(scratch) / "control-store"
                alternate = f"### {NEXT}\n{fields}---\nSecond real task\n===\n"
                hour.write_bytes(alternate.encode())
                imported = json.loads(self.result(self.import_store(store=target)))
                self.assertEqual(imported["events_imported"], 1)
                self.assertEqual(json.loads(self.result(self.import_store("reconcile", store=target)))[
                    "open_assignments_after"
                ], 1)

                quote = "Quoted verbatim\n" + alternate.removesuffix("\n")
                hour.write_bytes(task_frame(ORIGINAL, quote, f"BODY-LINES: {quote.count(chr(10)) + 1}\n"))
                quoted_store = Path(scratch) / "counted-store"
                imported = json.loads(self.result(self.import_store(store=quoted_store)))
                self.assertEqual(imported["events_imported"], 1)
                self.assertEqual(json.loads(self.result(self.import_store("reconcile", store=quoted_store)))[
                    "open_assignments_after"
                ], 1)

                torn = task_frame(ORIGINAL, BODY_MARKER).removesuffix(b"===\n")
                hour.write_bytes(torn + alternate.encode())
                self.check_rejected_source(self.legacy, HOUR, target)

    def test_retained_copy_controls_status_before_and_after_reconciliation(self):
        original = task_frame(body="Authoritative open café")
        invalid_done = task_frame(body="Rejected sender's closed copy").replace(
            f"FROM: {SOURCE}".encode(), f"FROM: {OTHER}".encode(),
        ).replace(b"STATUS: OPEN", b"STATUS: DONE")
        duplicate_done = task_frame(body="Second valid-looking closed copy").replace(
            b"STATUS: OPEN", b"STATUS: DONE",
        )
        invalid = "bad-id-shape-or-sender"
        duplicate = "duplicate-id"
        for label, frames, status, body, dispute in (
            ("invalid sender last", (original, invalid_done), "OPEN", "Authoritative open café", invalid),
            ("invalid sender first", (invalid_done, original), "OPEN", "Authoritative open café", invalid),
            ("valid duplicate last", (original, duplicate_done), "OPEN", "Authoritative open café", duplicate),
            ("valid closed copy first", (duplicate_done, original), "DONE", "Second valid-looking closed copy", duplicate),
            ("identical copies", (original, original), "OPEN", "Authoritative open café", duplicate),
        ):
            with self.subTest(case=label):
                self.check_retained_task(
                    frames, (READER,), status, body, {dispute},
                    legacy_open=int(status == "OPEN"),
                )

    def test_retained_audience_controls_ledger_completion_for_all_actual_recipients(self):
        second = "QA_SECOND"
        recipients = (READER, second)
        body = "Original for two recipients"
        original = task_frame(body=body).replace(
            f"TO: {READER}".encode(), f"TO: {','.join(recipients)}".encode(),
        )
        rejected = task_frame(body="Rejected copy addressed elsewhere").replace(
            f"FROM: {SOURCE}".encode(), f"FROM: {OTHER}".encode(),
        ).replace(f"TO: {READER}".encode(), f"TO: {OTHER}".encode())
        invalid = "bad-id-shape-or-sender"
        duplicate = task_frame(body="Duplicate addressed elsewhere").replace(
            f"TO: {READER}".encode(), f"TO: {OTHER}".encode(),
        )
        ledger_path = self.legacy / "status.log"
        for label, frames, disputes in (
            ("no ledger, invalid audience last", (original, rejected), {invalid}),
            ("no ledger, invalid audience first", (rejected, original), {invalid}),
            ("no ledger, duplicate audience last", (original, duplicate), {"duplicate-id"}),
        ):
            with self.subTest(case=label):
                self.assertFalse(ledger_path.exists())
                self.check_retained_task(frames, recipients, "OPEN", body, disputes, legacy_open=len(recipients))
                self.assertFalse(ledger_path.exists())

        rejected_receipt = "receipt-sender-not-recipient"
        for label, frames, actor, verb, status, disputes in (
            ("actual recipient with no duplicate", (original,), second, "DONE", "DONE", set()),
            ("out of audience with no duplicate", (original,), OTHER, "DONE", "OPEN", {rejected_receipt}),
            ("ack with no duplicate", (original,), READER, "ACK", "OPEN", set()),
            ("invalid audience last, actual recipient", (original, rejected), second, "DONE", "DONE", {invalid}),
            ("invalid audience first, actual recipient", (rejected, original), second, "DONE", "DONE", {invalid}),
            ("invalid audience last, outside recipient", (original, rejected), OTHER, "DONE", "OPEN",
             {invalid, rejected_receipt}),
            ("invalid audience first, outside recipient", (rejected, original), OTHER, "DONE", "OPEN",
             {invalid, rejected_receipt}),
        ):
            with self.subTest(case=label):
                self.check_retained_task(
                    frames, recipients, status, body, disputes, legacy_open=0, ledger=(actor, verb),
                )

    def check_retained_task(self, frames, recipients, status, body, disputes, *, legacy_open, ledger=None):
        archive = self.legacy / "archive"
        archive.mkdir(exist_ok=True)
        archived_hour = archive / HOUR
        if len(frames) == 2:
            archived_hour.write_bytes(frames[0])
        else:
            archived_hour.unlink(missing_ok=True)
        (self.legacy / HOUR).write_bytes(frames[-1])
        if ledger:
            actor, verb = ledger
            (self.legacy / "status.log").write_text(
                f"{ORIGINAL} | {verb} | {actor} | 2026-01-03T11:00:30+00:00\n", encoding="ascii",
            )
        legacy_before = self.legacy_digest()
        with tempfile.TemporaryDirectory(dir=self.root) as scratch:
            store = Path(scratch) / "store"
            result = json.loads(self.result(self.import_store(store=store)))
            with self.subTest(observation="disputes"):
                report = [
                    json.loads(line) for line in (self.private / "disputes.jsonl").read_text().splitlines()
                ]
                self.assertEqual(result["disputed"], len(disputes))
                self.assertEqual({row["category"] for row in report}, disputes)
                self.assertTrue(all(row.get("id", row.get("ref")) == ORIGINAL for row in report))
            with self.subTest(observation="stored task"):
                uri = (store / DB_NAME).as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    rows = db.execute(
                        "SELECT message_id, sender, audience, status, body FROM events "
                        "WHERE operation = 'post' AND parent IS NULL"
                    ).fetchall()
                self.assertEqual(rows, [(ORIGINAL, SOURCE, ",".join(recipients), status, body)])
            for reader in (*recipients, OTHER):
                with self.subTest(observation="open recovery", reader=reader):
                    recovered = self.result(self.bus("read", "--to", reader, "--recover-open", store=store))
                    expected = status == "OPEN" and reader in recipients
                    self.assertEqual(b"### " + ORIGINAL.encode() in recovered, expected)
                    if expected:
                        self.assertIn(body.encode(), recovered)
            with self.subTest(observation="reconciliation"):
                target_before = snapshot(store)
                compared = json.loads(self.result(self.import_store("reconcile", store=store)))
                self.assertEqual(
                    (compared["open_assignments_before"], compared["open_assignments_after"]),
                    (legacy_open, len(recipients) if status == "OPEN" else 0),
                )
                self.assertEqual(compared["unexplained_differences"], 0)
                self.assertIs(compared["provenance_matches"], True)
                self.assertEqual(snapshot(store), target_before)
        self.assertEqual(self.legacy_digest(), legacy_before)

    def test_duplicate_dispute_cannot_excuse_missing_retained_task(self):
        archive = self.legacy / "archive"
        archive.mkdir()
        (archive / HOUR).write_bytes(task_frame())
        imported = json.loads(self.result(self.import_store()))
        self.assertEqual((imported["events_imported"], imported["disputed"]), (1, 1))
        self.assertEqual(self.stored_posts(), {ORIGINAL: "Fixture: café"})
        report = json.loads(self.result(self.import_store("reconcile")))
        self.assertEqual((report["open_assignments_after"], report["unexplained_differences"]), (1, 0))

        separate_history = self.root / "independent-legacy"
        separate_history.mkdir()
        (separate_history / HOUR).write_text(
            f"READ {ORIGINAL} BY {READER} @ 2026-01-03T11:00:15+00:00\n", encoding="ascii",
        )
        separate_private = self.root / "independent-private"
        separate_private.mkdir(mode=0o700)
        swapped = self.root / "swapped-store"
        empty = json.loads(self.result(self.import_store(
            legacy=separate_history, store=swapped, private=separate_private,
        )))
        self.assertEqual(empty["events_imported"], 0)

        with closing(sqlite3.connect(self.store / DB_NAME)) as db, db:
            db.execute("DELETE FROM events WHERE message_id = ?", (ORIGINAL,))
        for target in (self.store, swapped):
            with self.subTest(target=target.name):
                before = snapshot(target), snapshot(self.private)
                result = self.import_store("reconcile", store=target)
                self.assertEqual(snapshot(target), before[0])
                self.assertEqual(snapshot(self.private), before[1])
                self.assertNotEqual(result.returncode, 0, result)
                if result.stdout:
                    report = json.loads(result.stdout)
                    self.assertGreater(report["unexplained_differences"], 0)
                else:
                    self.assertTrue(result.stderr)

    def test_migrated_cursor_with_no_visible_anchor_preserves_older_work(self):
        cursors = self.legacy / ".cursor"
        cursors.mkdir()
        hour = self.legacy / HOUR
        invisible = task_frame().replace(f"TO: {READER}".encode(), f"TO: {OTHER}".encode())
        for earlier in (b"", invisible, task_frame()):
            with self.subTest(earlier=bool(earlier), visible=earlier == task_frame()), \
                    tempfile.TemporaryDirectory(dir=self.root) as scratch:
                store = Path(scratch) / "store"
                hour.write_bytes(earlier + task_frame(NEXT, "Unread older work"))
                (cursors / READER).write_text(f"2026-01-03-11 {len(earlier)}\n", encoding="ascii")
                self.result(self.import_store(store=store))
                with self.subTest(command="wakecheck"):
                    self.assertEqual(self.result(self.bus("wakecheck", "--to", READER, store=store)), b"1\n")
                with self.subTest(command="read"):
                    read = self.result(self.bus("read", "--to", READER, store=store))
                    self.assertIn(b"### " + NEXT.encode(), read)
                    self.assertNotIn(b"### " + ORIGINAL.encode(), read)
                    self.result(self.bus("wakecheck", "--to", READER, store=store), 1)

    def test_fresh_window_follows_utc_hours_across_spring_forward(self):
        old = "MSG-2026-03-08T00:50:00-05:00-QA_SOURCE-111"
        recent = "MSG-2026-03-08T01:50:00-05:00-QA_SOURCE-222"
        (self.legacy / HOUR).unlink()
        (self.legacy / "BUS-2026-03-08-00.md").write_bytes(task_frame(old, "Before window"))
        (self.legacy / "BUS-2026-03-08-01.md").write_bytes(task_frame(recent, "Previous UTC hour"))
        self.result(self.import_store())
        # A fresh adapter reader has no saved position or migrated cursor.
        for saved in (self.store / ".positions").glob("*.pos"):
            saved.unlink()

        with self.subTest(command="wakecheck"):
            self.assertEqual(self.result(self.bus_with_clock("wakecheck", "--to", READER)), b"1\n")
        with self.subTest(command="read"):
            page = self.result(self.bus_with_clock("read", "--to", READER))
            self.assertIn(b"### " + recent.encode(), page)
            self.assertNotIn(b"### " + old.encode(), page)

    def bus_with_clock(self, *args):
        return self.launch([
            sys.executable, "-I", "-B", "-c",
            "import runpy, sys; from datetime import datetime; "
            "module = runpy.run_path(sys.argv[1]); "
            "instant = datetime.fromisoformat('2026-03-08T07:10:00+00:00'); "
            "clock = type('Clock', (datetime,), {'now': classmethod("
            "lambda cls, tz=None: instant.astimezone(tz) if tz else instant.astimezone().replace(tzinfo=None))}); "
            "module['in_window'].__globals__['datetime'] = clock; "
            "raise SystemExit(module['main'](sys.argv[2:]))",
            RUNTIME / "cf_bus.py", *args,
        ], tz="America/New_York")

    def test_normal_reads_escape_controls_and_raw_recovery_requires_redirect(self):
        from errno import EIO
        import tty

        body = "Before\rAfter"
        anchor = task_frame(ORIGINAL, "Already closed").replace(b"STATUS: OPEN", b"STATUS: DONE")
        (self.legacy / HOUR).write_bytes(anchor + task_frame(NEXT, body))
        cursors = self.legacy / ".cursor"
        cursors.mkdir()
        (cursors / READER).write_text(f"2026-01-03-11 {len(anchor)}\n", encoding="ascii")
        imported = json.loads(self.result(self.import_store()))
        self.assertEqual(imported["stats"]["pos:cursor_mapped_by_hour_offset"], 1)
        self.assertEqual(self.stored_posts(), {ORIGINAL: "Already closed", NEXT: body})
        read_args = ("read", "--to", READER)
        ordinary = self.result(self.bus(*read_args, "--all", "--open", "--all-hours"))
        self.assertIn(b"### " + NEXT.encode(), ordinary)
        self.assertNotIn(body.encode(), ordinary)
        for options in ((), ("--recover-open",)):
            with self.subTest(options=options):
                displayed = self.result(self.bus(*read_args, *options))
                self.assertIn(b"### " + NEXT.encode(), displayed)
                self.assertEqual(displayed, ordinary)
        with self.subTest(mode="redirected exact recovery"):
            raw = self.result(self.bus(*read_args, "--recover-open", "--raw"))
            self.assertIn(b"\n" + body.encode() + b"\n", raw)
        with self.subTest(mode="ordinary --raw is rejected"):
            failure = self.bus(*read_args, "--raw")
            self.assertNotEqual(failure.returncode, 0)
            self.assertNotIn(body.encode(), failure.stdout)
        with self.subTest(mode="terminal raw recovery is rejected"):
            master, slave = os.openpty()
            try:
                tty.setraw(slave)
                try:
                    denied = self.bus(*read_args, "--recover-open", "--raw", stdout=slave)
                finally:
                    os.close(slave)
                try:
                    displayed = os.read(master, 8192)
                except OSError as error:
                    if error.errno != EIO:
                        raise
                    displayed = b""
            finally:
                os.close(master)
            self.assertNotEqual(denied.returncode, 0)
            self.assertEqual(displayed, b"")
        report = json.loads(self.result(self.import_store("reconcile")))
        self.assertEqual(report["open_assignments_after"], 1)
        self.assertEqual(report["unexplained_differences"], 0)

    def test_bad_pid_suffixes_are_neither_probed_nor_deleted(self):
        for suffix in ("99999999999999999999", "4194304", "0", "000001", "-1", "other"):
            partial = self.root / f"store.partial-{suffix}"
            partial.mkdir()
            (partial / "marker").write_text(suffix, encoding="ascii")
        before = snapshot(self.root)
        summary = json.loads(self.result(self.import_store()))
        self.assertEqual(summary["events_imported"], 1)
        for path, digest in before.items():
            self.assertEqual(hashlib.sha256((self.root / path).read_bytes()).hexdigest(), digest)

    def test_failed_dispute_write_cleans_own_partial_and_retry_works(self):
        other = self.root / f"store.partial-{os.getpid()}"
        other.mkdir()
        marker = other / "owner"
        marker.write_bytes(b"synthetic sibling")
        (self.private / "disputes.jsonl").mkdir()
        before = self.legacy_digest()

        failed = self.import_store()
        self.assertNotEqual(failed.returncode, 0, failed)
        self.assertIn(b"disputes", failed.stderr)
        self.assertFalse(self.store.exists())
        self.assertEqual(set(self.root.glob("store.partial-*")), {other})
        self.assertEqual(marker.read_bytes(), b"synthetic sibling")
        self.assertEqual(self.legacy_digest(), before)

        (self.private / "disputes.jsonl").rmdir()
        self.result(self.import_store())
        self.assertEqual(set(self.root.glob("store.partial-*")), {other})
        published = snapshot(self.store)
        overwrite = self.import_store()
        self.assertNotEqual(overwrite.returncode, 0, overwrite)
        self.assertEqual(snapshot(self.store), published)

    def test_contended_import_does_not_unlink_lock(self):
        import fcntl

        path = self.root / "store.lock"
        with path.open("wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            inode = path.stat().st_ino
            blocked = self.import_store()
            self.assertNotEqual(blocked.returncode, 0, blocked)
            self.assertIn(b"holds the store lock", blocked.stderr)
            self.assertEqual(path.stat().st_ino, inode)
            self.assertFalse(self.store.exists())
            self.assertEqual(list(self.root.glob("store.partial-*")), [])
        self.result(self.import_store())
        self.assertEqual(path.stat().st_ino, inode)

    def test_import_reconcile_and_explicit_public_reader(self):
        before = self.legacy_digest()
        summary = json.loads(self.result(self.import_store()))
        self.assertEqual(summary["events_imported"], 1)
        self.assertEqual(summary["disputed"], 0)
        reconciled = json.loads(self.result(self.import_store("reconcile")))
        self.assertEqual(reconciled["unexplained_differences"], 0)
        self.assertEqual(reconciled["open_assignments_after"], 1)
        recovered = self.result(self.bus("read", "--to", READER, "--recover-open", wake=WAKE))
        self.assertIn(ORIGINAL.encode(), recovered)
        self.assertIn("Fixture: café".encode(), recovered)
        self.assertEqual(self.legacy_digest(), before)

    def assert_rejected(self, process, location):
        self.assertNotEqual(process.returncode, 0, process)
        self.assertIn(os.fsencode(location), process.stderr, process)
        self.assertNotIn(BODY_MARKER.encode(), process.stdout + process.stderr)

    def check_rejected_source(self, legacy, location, target):
        before = snapshot(target)
        private_before = snapshot(self.private)
        with tempfile.TemporaryDirectory(dir=self.root) as scratch:
            dest = Path(scratch) / "store"
            for operation, store in (("import", dest), ("reconcile", target)):
                with self.subTest(operation=operation, location=str(location)):
                    self.assert_rejected(self.import_store(operation, legacy=legacy, store=store),
                                         location)
                    self.assertFalse(dest.exists())
                    self.assertEqual(list(Path(scratch).glob("*.partial-*")), [])
                    self.assertEqual(snapshot(target), before)
                    self.assertEqual(snapshot(self.private), private_before)

    def test_unavailable_and_empty_sources_are_rejected(self):
        target = self.root / "valid-target"
        self.result(self.import_store(store=target))
        missing = self.root / "misspelled-source"
        not_directory = self.root / "not-a-directory"
        not_directory.write_text("Synthetic decoy", encoding="utf-8")
        no_matches = self.root / "no-matching-input"
        no_matches.mkdir()
        (no_matches / "unrelated.txt").write_text("Synthetic decoy", encoding="utf-8")
        self.check_rejected_source(missing, missing.name, target)
        self.check_rejected_source(not_directory, not_directory.name, target)
        self.check_rejected_source(no_matches, no_matches.name, target)
        hour = self.legacy / HOUR
        hour.write_bytes(b"")
        self.check_rejected_source(self.legacy, self.legacy.name, target)

    def test_unreadable_input_is_rejected(self):
        target = self.root / "valid-target"
        self.result(self.import_store(store=target))
        hour = self.legacy / HOUR
        hour.chmod(0)
        try:
            if os.access(hour, os.R_OK):
                self.skipTest("the test process can read a mode-000 fixture")
            self.check_rejected_source(self.legacy, hour.name, target)
        finally:
            hour.chmod(0o600)

    def test_incomplete_records_are_rejected_at_each_physical_boundary(self):
        target = self.root / "valid-target"
        self.result(self.import_store(store=target))
        hour = self.legacy / HOUR
        truncated = task_frame(NEXT, BODY_MARKER).removesuffix(b"===\n")
        hour.write_bytes(truncated)
        self.check_rejected_source(self.legacy, HOUR, target)
        hour.write_bytes(task_frame() + truncated)
        self.check_rejected_source(self.legacy, HOUR, target)
        hour.write_bytes(task_frame() + f"### {NEXT}\nFROM: {SOURCE}\n".encode())
        self.check_rejected_source(self.legacy, HOUR, target)

        hour.write_bytes(task_frame())
        archive = self.legacy / "archive"
        archive.mkdir()
        archived_hour = archive / HOUR
        archived_hour.write_bytes(truncated)
        self.check_rejected_source(self.legacy, f"archive/{HOUR}", target)
        archived_hour.unlink()

        queue = self.legacy / "queue"
        queue.mkdir()
        interrupted = queue / "one.msg"
        interrupted.write_bytes(truncated)
        self.check_rejected_source(self.legacy, "queue/one.msg", target)

    def test_corrected_source_can_retry_at_the_same_paths(self):
        hour = self.legacy / HOUR
        hour.write_bytes(task_frame(ORIGINAL, BODY_MARKER).removesuffix(b"===\n"))
        self.assert_rejected(self.import_store(), HOUR)
        self.assertFalse(self.store.exists())
        self.assertEqual(list(self.root.glob("store.partial-*")), [])
        hour.write_bytes(task_frame())
        imported = json.loads(self.result(self.import_store()))
        self.assertEqual(imported["events_imported"], 1)
        reconciled = json.loads(self.result(self.import_store("reconcile")))
        self.assertEqual(reconciled["open_assignments_after"], 1)
        self.assertEqual(reconciled["unexplained_differences"], 0)

    def test_mixed_input_preserves_receipts_metadata_and_combined_cursor(self):
        archive = self.legacy / "archive"
        archive.mkdir()
        cursor = self.legacy / ".cursor"
        cursor.mkdir()
        queue = self.legacy / "queue"
        queue.mkdir()
        archived = task_frame() + (
            f"READ {ORIGINAL} BY {READER} @ 2026-01-03T11:00:15+00:00\n"
        ).encode()
        (archive / HOUR).write_bytes(archived)
        (self.legacy / HOUR).write_bytes(task_frame(NEXT))
        (queue / "one.msg").write_bytes(task_frame(QUEUED))
        (cursor / READER).write_text(f"2026-01-03-11 {len(archived)}\n", encoding="ascii")
        (self.legacy / "status.log").write_text(
            f"{ORIGINAL} | ACK | {READER} | 2026-01-03T11:00:30+00:00\n", encoding="ascii",
        )
        before = self.legacy_digest()

        imported = json.loads(self.result(self.import_store()))
        self.assertEqual(imported["events_imported"], 5)
        self.assertEqual(imported["disputed"], 0)
        self.assertEqual(imported["stats"]["receipts_ack"], 1)
        self.assertEqual(imported["stats"]["receipts_seen"], 1)
        self.assertEqual(imported["stats"]["pos:cursor_mapped_by_hour_offset"], 1)
        page = self.result(self.bus("read", "--to", READER))
        self.assertNotIn(b"### " + ORIGINAL.encode(), page)
        self.assertIn(b"### " + NEXT.encode(), page)
        self.assertIn(b"### " + QUEUED.encode(), page)
        reconciled = json.loads(self.result(self.import_store("reconcile")))
        self.assertEqual(reconciled["open_assignments_after"], 3)
        self.assertEqual(reconciled["unexplained_differences"], 0)
        self.assertEqual(self.legacy_digest(), before)

    def test_counted_frames_preserve_body_and_combined_byte_cursor(self):
        quote = "### MSG-2026-01-03T11:05:00+00:00-QA_SOURCE-abcdef0123456789abcdef0123456789"
        three_lines = "café\n===\nThird line"
        five_lines = f"Quoted heading follows\n\n{quote}\n### MSG-example\n"
        archive = self.legacy / "archive"
        archive.mkdir()
        cursors = self.legacy / ".cursor"
        cursors.mkdir()
        (self.legacy / "queue").mkdir()
        archived = task_frame(ORIGINAL, three_lines, "BODY-LINES: 3\n").replace(b"\n", b"\r\n")
        active = task_frame(NEXT, five_lines, "BODY-LINES: 5\n")
        (archive / HOUR).write_bytes(archived)
        (self.legacy / HOUR).write_bytes(active)
        (self.legacy / "queue" / "one.msg").write_bytes(task_frame(QUEUED))
        (cursors / READER).write_text(f"2026-01-03-11 {len(archived)}\n", encoding="ascii")
        before = self.legacy_digest()

        imported = json.loads(self.result(self.import_store()))
        self.assertEqual(imported["events_imported"], 3)
        self.assertEqual(imported["stats"]["pos:cursor_mapped_by_hour_offset"], 1)
        self.assertEqual(self.stored_posts(), {
            ORIGINAL: three_lines, NEXT: five_lines, QUEUED: "Fixture: café",
        })
        page = self.result(self.bus("read", "--to", READER))
        self.assertNotIn(b"### " + ORIGINAL.encode(), page)
        self.assertIn(b"### " + NEXT.encode(), page)
        self.assertIn(b"### " + QUEUED.encode(), page)
        report = json.loads(self.result(self.import_store("reconcile")))
        self.assertEqual((report["open_assignments_before"], report["open_assignments_after"]), (3, 3))
        self.assertEqual(report["unexplained_differences"], 0)
        self.assertEqual(self.legacy_digest(), before)

    def test_plain_quoted_headings_do_not_hide_genuine_reconcile_differences(self):
        quoted_id = "MSG-2026-01-03T11:05:00+00:00-QA_SOURCE-abcdef0123456789abcdef0123456789"
        body = f"Quoted below:\n### MSG-example\n### {quoted_id}\nContinued text"
        hour = self.legacy / HOUR
        hour.write_bytes(task_frame(ORIGINAL, body) + task_frame(NEXT))
        self.result(self.import_store())
        self.assertEqual(self.stored_posts(), {ORIGINAL: body, NEXT: "Fixture: café"})
        report = json.loads(self.result(self.import_store("reconcile")))
        self.assertEqual((report["open_assignments_before"], report["open_assignments_after"]), (2, 2))
        self.assertEqual(report["unexplained_differences"], 0)

        hour.write_bytes(task_frame(ORIGINAL, body) + task_frame(quoted_id))
        before = snapshot(self.store)
        report = json.loads(self.result(self.import_store("reconcile"), 1))
        self.assertEqual(report["unexplained_differences"], 2)
        self.assertEqual(report["difference_categories"], {
            "missing_after:UNEXPLAINED": 1, "extra_after:UNEXPLAINED": 1,
        })
        self.assertEqual(snapshot(self.store), before)

    def stored_posts(self):
        uri = (self.store / DB_NAME).as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as db:
            return dict(db.execute("SELECT message_id, body FROM events WHERE operation = 'post'"))

    def test_malformed_body_counts_and_wrong_boundaries_are_rejected(self):
        target = self.root / "valid-target"
        hour = self.legacy / HOUR
        hour.write_bytes(task_frame() + task_frame(NEXT, BODY_MARKER))
        self.result(self.import_store(store=target))
        values = ("", "0", "03", "+3", "-3", "3.0", "3 ", "٣", "1234567890123456789")
        cases = {
            f"count={count!r}": task_frame(NEXT, BODY_MARKER, f"BODY-LINES: {count}\n")
            for count in values
        }
        cases.update({
            "duplicate count": task_frame(NEXT, BODY_MARKER, "BODY-LINES: 1\nBODY-LINES: 1\n"),
            "underflow at internal delimiter": task_frame(
                NEXT, f"{BODY_MARKER}\n===\nThird line", "BODY-LINES: 3\n"
            ).split(b"===\n", 1)[0] + b"===\n",
            "overflow": task_frame(NEXT, f"{BODY_MARKER}\nUncounted line", "BODY-LINES: 1\n"),
            "missing final delimiter": task_frame(
                NEXT, f"{BODY_MARKER}\n===\nThird line", "BODY-LINES: 3\n"
            ).removesuffix(b"===\n"),
        })
        for case, frame in cases.items():
            with self.subTest(case=case):
                hour.write_bytes(task_frame() + frame)
                before = self.legacy_digest()
                self.check_rejected_source(self.legacy, HOUR, target)
                self.assertEqual(self.legacy_digest(), before)

    def test_counted_frame_cannot_borrow_terminator_from_later_record_or_file(self):
        target = self.root / "valid-target"
        self.result(self.import_store(store=target))
        hour = self.legacy / HOUR
        archive = self.legacy / "archive"
        archive.mkdir()
        queue = self.legacy / "queue"
        queue.mkdir()
        torn = task_frame(NEXT, f"{BODY_MARKER}\n===\nThird line", "BODY-LINES: 3\n")
        torn = torn.removesuffix(b"===\n")
        actual_id = "MSG-2026-01-03T11:05:00+00:00-QA_SOURCE-abcdef0123456789abcdef0123456789"
        actual_frame = task_frame(actual_id, "Later record", "RE: -\n")

        hour.write_bytes(task_frame(ORIGINAL, BODY_MARKER).removesuffix(b"===\n") + actual_frame)
        self.check_rejected_source(self.legacy, HOUR, target)
        hour.write_bytes(torn + actual_frame)
        self.check_rejected_source(self.legacy, HOUR, target)

        hour.write_bytes(task_frame())
        (archive / HOUR).write_bytes(torn)
        self.check_rejected_source(self.legacy, f"archive/{HOUR}", target)
        (archive / HOUR).unlink()
        (queue / "one.msg").write_bytes(torn)
        (queue / "two.msg").write_bytes(task_frame(QUEUED))
        self.check_rejected_source(self.legacy, "queue/one.msg", target)

    def test_reconcile_validates_target_even_when_no_recipients(self):
        # A complete READ line with an archived-away target has no inbox labels.
        (self.legacy / HOUR).write_text(
            f"READ {ORIGINAL} BY {READER} @ 2026-01-03T11:00:15+00:00\n", encoding="ascii",
        )
        target = self.root / "sound-store"
        imported = json.loads(self.result(self.import_store(store=target)))
        self.assertEqual((imported["recipients"], imported["events_imported"]), (0, 0))
        target_before = snapshot(target)
        report = json.loads(self.result(self.import_store("reconcile", store=target)))
        self.assertEqual((report["recipients_checked"], report["unexplained_differences"]), (0, 0))
        self.assertEqual(snapshot(target), target_before)

        for case in ("missing-store", "missing-database", "invalid-header",
                     "truncated-database", "unrelated-sqlite"):
            bad = self.root / case
            database = bad / DB_NAME
            if case != "missing-store":
                bad.mkdir()
            if case == "invalid-header":
                database.write_bytes(b"not sqlite\n" * 20)
            if case == "truncated-database":
                database.write_bytes((target / DB_NAME).read_bytes()[:-1])
            if case == "unrelated-sqlite":
                connection = sqlite3.connect(database)
                try:
                    connection.execute("CREATE TABLE unrelated (value TEXT)")
                finally:
                    connection.close()

            with self.subTest(case=case):
                result_before = snapshot(self.root)
                failure = self.import_store("reconcile", store=bad)
                self.assertNotEqual(failure.returncode, 0, failure)
                self.assertTrue(failure.stderr, failure)
                self.assertEqual(snapshot(self.root), result_before)
                self.assertEqual(bad.exists(), case != "missing-store")
                self.assertEqual(database.exists(), case not in {"missing-store", "missing-database"})

    def test_reader_failure_preserves_cursor_and_does_not_report_idle(self):
        original = self.fresh_original()
        self.result(self.bus("wakecheck", "--to", READER))
        self.assertIn(original.encode(), self.result(self.bus("read", "--to", READER)))
        position_path = self.store / ".positions"
        before = snapshot(position_path)
        self.assertTrue(any(path.suffix == ".pos" for path in before))
        idle = self.result(self.bus("wakecheck", "--to", READER), 1)
        self.assertIn(b"nothing new", idle)

        marker = self.root / "executed"
        corrupt = self.root / "unreviewed.py"
        corrupt.write_text(
            f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8",
        )
        for command in ("wakecheck", "read"):
            for override in ({"wake": corrupt}, {"core": corrupt}):
                with self.subTest(command=command, override=tuple(override)):
                    rejected = self.bus(command, "--to", READER, **override)
                    self.result(rejected, 2)
                    self.assertNotIn(b"nothing new", rejected.stdout)
                    self.assertFalse(marker.exists())
                    self.assertEqual(snapshot(position_path), before)
        missing = self.bus("done", MISSING, "--from", READER)
        self.result(missing, 3)
        self.assertEqual(snapshot(position_path), before)

    def check_answer_round_trip(self, kind):
        original = self.fresh_original(kind)
        ack = self.result(self.bus("ack", original, "--from", READER))
        self.assertIn(b"NO WAKE", ack)
        self.assertNotIn(b"\nWAKE ", ack)
        initial = self.result(self.answer(original))
        message = self.message_id(initial).encode("ascii")
        self.assertEqual(initial.count(f"WAKE {SOURCE} ".encode()), 1)
        wakes = (self.store / "wakes.log").read_bytes()

        retried = self.result(self.answer(original))
        self.assertEqual(self.message_id(retried).encode("ascii"), message)
        self.assertNotIn(b"\nWAKE ", retried)
        self.assertEqual((self.store / "wakes.log").read_bytes(), wakes)
        history = self.result(self.bus("read", "--to", SOURCE, "--all", "--all-hours"))
        self.assertEqual(history.count(b"### " + message), 1)
        self.assertIn(b"RE: " + original.encode(), history)
        done = self.result(self.bus("done", original, "--from", READER))
        self.assertIn(b"NO WAKE", done)
        self.assertEqual((self.store / "wakes.log").read_bytes(), wakes)

    def test_named_answer_links_to_task_and_retry_does_not_wake_again(self):
        self.check_answer_round_trip("TASK")

    def test_named_answer_links_to_direct_question_and_retry_does_not_wake_again(self):
        self.check_answer_round_trip("QUESTION")

    def test_named_answer_rejects_bad_link_and_wrong_audience(self):
        original = self.fresh_original()
        fyi = self.message_id(self.result(self.bus(
            "post", "--type", "FYI", "--from", SOURCE, "--to", "@ALL",
            "--wake", "none", "--body", "Synthetic notice",
        )))
        before = snapshot(self.store)
        for link, options in (
            ("not-a-message", {}),
            ("-", {}),
            (MISSING, {}),
            (fyi, {}),
            (original, {"sender": OTHER}),
            (original, {"recipient": OTHER}),
            (original, {"wake": "none"}),
            (original, {"wake": OTHER}),
        ):
            with self.subTest(link=link, options=options):
                rejected = self.answer(link, **options)
                self.assertNotEqual(rejected.returncode, 0, rejected)
                self.assertNotIn(b"\nWAKE ", rejected.stdout)
                self.assertEqual(snapshot(self.store), before)


if __name__ == "__main__":
    unittest.main()
