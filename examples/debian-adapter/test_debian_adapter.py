"""Offline tests for the Debian adapter and importer."""

from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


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
            "TMPDIR": str(self.root),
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

    def test_post_counts_utf8_after_file_normalization_and_preserves_inline(self):
        self.store.mkdir()
        path = self.root / "body.txt"
        post = ["post", "--from", SOURCE, "--to", "@ALL", "--wake", "none", "--type", "TASK"]
        adapter = ["/bin/bash", ADAPTER / "bus.sh", *post]
        for size in (2999, 3000, 3001):
            with self.subTest(size=size):
                text = "é" * (size // 2) + "x" * (size % 2)
                self.assertEqual(len(text.encode("utf-8")), size)
                path.write_bytes(text.encode("utf-8"))
                for option, value in (("--body", text), ("--body-file", path)):
                    proc = self.launch([*adapter, option, value], core=CORE)
                    if size > 3000:
                        self.result(proc, 2)
                        self.assertIn(b"3001 > 3000 bytes", proc.stderr)
                    else:
                        mid = self.message_id(self.result(proc))
                        self.assertEqual(self.stored_posts()[mid], text)
        self.assertEqual(len(self.stored_posts()), 4)

        # The file exceeds the cap on disk, but its normalized body fits exactly.
        original = "é" * 1499 + "\r\nx\n\n"
        normalized = "é" * 1499 + "\nx"
        path.write_bytes(original.encode("utf-8"))
        mid = self.message_id(self.result(self.launch([*adapter, "--body-file", path], core=CORE)))
        self.assertEqual(self.stored_posts()[mid], normalized)
        self.result(self.launch([*adapter, "--body", original], core=CORE), 2)
        path.write_bytes(("é" * 1499 + "\r\nxy\n\n").encode("utf-8"))
        too_big = self.launch([*adapter, "--body-file", path], core=CORE)
        self.result(too_big, 2)
        self.assertIn(b"3001 > 3000 bytes", too_big.stderr)
        self.assertEqual(len(self.stored_posts()), 5)
        inline = "é\r\nx\ry\n\n"
        mid = self.message_id(self.result(self.launch([*adapter, "--body", inline], core=CORE)))
        self.assertEqual(self.stored_posts()[mid], inline)
        path.write_bytes(inline.encode("utf-8"))
        mid = self.message_id(self.result(self.launch([*adapter, "--body-file", path], core=CORE)))
        self.assertEqual(self.stored_posts()[mid], "é\nx\ny")
        path.write_bytes(original.encode("utf-8"))
        core = [sys.executable, "-IB", CORE, "post", "--from", SOURCE, "--to", READER,
                "--type", "TASK", "--thread", "bytes", "--body-file", path]
        mid = self.message_id(self.result(self.launch(core)))
        self.assertEqual(self.stored_posts()[mid].encode("utf-8"), path.read_bytes())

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
                hour.write_bytes(torn.removesuffix(b"\n") + alternate.encode())
                self.check_rejected_source(self.legacy, HOUR, target)

    def test_literal_message_marker_in_legacy_body_is_preserved(self):
        body = "Syntax: ### MSG-\nFROM: EXAMPLE_SOURCE\nTO: EXAMPLE_READER\nTYPE: TASK\n---\nSample: café"
        for counted in (False, True):
            with self.subTest(counted=counted), tempfile.TemporaryDirectory(dir=self.root) as scratch:
                root = Path(scratch)
                store, private = root / "store", root / "private"
                private.mkdir(mode=0o700)
                headers = f"BODY-LINES: {len(body.splitlines())}\n" if counted else ""
                (self.legacy / HOUR).write_bytes(task_frame(body=body, extra_headers=headers))
                legacy_before = self.legacy_digest()
                imported = json.loads(self.result(self.import_store(store=store, private=private)))
                self.assertEqual((imported["events_imported"], imported["disputed"]), (1, 0))
                recovery = self.result(self.bus("read", "--to", READER, "--recover-open", "--raw", store=store))
                self.assertEqual(recovery.partition(b"\n---\n")[2], body.encode() + b"\n===\n")
                before = snapshot(store), snapshot(private)
                report = json.loads(self.result(self.import_store("reconcile", store=store, private=private)))
                self.assertTrue(report["provenance_matches"])
                self.assertEqual((report["open_assignments_before"], report["open_assignments_after"]), (1, 1))
                self.assertEqual(report["unexplained_differences"], 0)
                self.assertEqual((snapshot(store), snapshot(private)), before)
                self.assertEqual(self.legacy_digest(), legacy_before)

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
                output = self.result(result, 1)
                self.assertTrue(output, result.stderr)
                report = json.loads(output)
                self.assertEqual(report["difference_categories"], {"missing_after:UNEXPLAINED": 1})
                self.assertEqual(report["unexplained_differences"], 1)

    def test_rejected_receipt_frame_does_not_claim_valid_task_id(self):
        archive = self.legacy / "archive"
        archive.mkdir()
        original = task_frame(body="Canonical recovered task")
        target = task_frame(NEXT, "An independent open task")
        stub = self.legacy_ack_frame(NEXT)
        for category, earlier, receipt, open_count in (
            ("stub-target-missing", b"", self.legacy_ack_frame(MISSING), 1),
            ("stub-sender-not-recipient", target, stub, 2),
            ("cf-shape-collision-hidden-by-core", b"", self.legacy_ack_frame(NEXT, "Not a receipt"), 1),
        ):
            for rejected_first in (True, False):
                with self.subTest(category=category, rejected_first=rejected_first), (
                    tempfile.TemporaryDirectory(dir=self.root)
                ) as scratch:
                    store = Path(scratch) / "store"
                    first, last = (receipt, original) if rejected_first else (original, receipt)
                    (archive / HOUR).write_bytes(earlier + first)
                    (self.legacy / HOUR).write_bytes(last)
                    imported = json.loads(self.result(self.import_store(store=store)))
                    with self.subTest(observation="disputes"):
                        self.assertEqual(imported["disputed"], 1)
                        [dispute] = [json.loads(row) for row in
                                     (self.private / "disputes.jsonl").read_text().splitlines()]
                        self.assertEqual(dispute["id"], ORIGINAL)
                        allowed = {category} if rejected_first else {category, "duplicate-id"}
                        self.assertIn(dispute["category"], allowed)
                    with self.subTest(observation="recovered task"):
                        recovered = self.result(self.bus("read", "--to", READER, "--recover-open", store=store))
                        self.assertIn(b"### " + ORIGINAL.encode() + b"\n", recovered)
                        self.assertIn(b"Canonical recovered task", recovered)
                    with self.subTest(observation="reconciliation"):
                        self.check_fresh_reconciliation(store, open_count, before=open_count)

    def test_legitimate_receipt_frames_still_deduplicate(self):
        target = task_frame(NEXT, "Task addressed to the receipt sender").replace(
            f"TO: {READER}".encode(), f"TO: {SOURCE}".encode(),
        )
        receipt = self.legacy_ack_frame(NEXT)
        (self.legacy / HOUR).write_bytes(target + receipt + receipt)
        imported = json.loads(self.result(self.import_store()))
        self.assertEqual((imported["events_imported"], imported["disputed"]), (2, 1))
        [dispute] = [json.loads(row) for row in (self.private / "disputes.jsonl").read_text().splitlines()]
        self.assertEqual((dispute["category"], dispute["id"]), ("duplicate-id", ORIGINAL))
        uri = (self.store / DB_NAME).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute("SELECT message_id, parent, status FROM events WHERE parent IS NOT NULL").fetchall()
        self.assertEqual(rows, [(ORIGINAL, NEXT, "ACK")])
        self.assertIn(NEXT.encode(), self.result(self.bus("read", "--to", SOURCE, "--recover-open")))
        self.check_fresh_reconciliation(self.store, 1, before=1)

    def legacy_ack_frame(self, target, body=None):
        body = body if body is not None else f"{SOURCE} ACK on {target}"
        return (
            f"### {ORIGINAL}\nFROM: {SOURCE}\nTO: @ALL\nTHREAD: -\nTYPE: STATUS\n"
            f"PRIORITY: normal\nSTATUS: ACK\nRE: {target}\n---\n{body}\n===\n"
        ).encode()

    def test_saved_id_cursor_stops_at_the_retained_frame(self):
        cursor_dir = self.legacy / ".cursor"
        cursor_dir.mkdir()
        original = task_frame(body="First original already read")
        unread = task_frame(NEXT, "Second original still unread")
        wrong_sender_done = original.replace(f"FROM: {SOURCE}".encode(), f"FROM: {OTHER}".encode()).replace(
            b"STATUS: OPEN", b"STATUS: DONE",
        )
        rejected_ack = self.legacy_ack_frame(MISSING)
        for label, first, suffix, include_id, offset, expected_read, still_open, categories in (
            ("wrong sender DONE", original, wrong_sender_done, True, len(original),
             (NEXT,), (ORIGINAL, NEXT), {"bad-id-shape-or-sender"}),
            ("identical duplicate", original, original, True, len(original),
             (NEXT,), (ORIGINAL, NEXT), {"duplicate-id"}),
            ("later rejected ACK", original, rejected_ack, True, len(original),
             (NEXT,), (ORIGINAL, NEXT), {"duplicate-id", "stub-target-missing"}),
            ("wholly rejected ID uses the byte offset", rejected_ack, b"", True, len(rejected_ack),
             (NEXT,), (NEXT,), {"stub-target-missing"}),
            ("byte offset without ID", original, original, False, len(original),
             (NEXT,), (ORIGINAL, NEXT), {"duplicate-id"}),
            ("zero byte offset", original, b"", False, 0,
             (ORIGINAL, NEXT), (ORIGINAL, NEXT), set()),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory(dir=self.root) as scratch:
                store = Path(scratch) / "store"
                (self.legacy / HOUR).write_bytes(first + unread + suffix)
                saved_id = f" {ORIGINAL}" if include_id else ""
                (cursor_dir / READER).write_text(f"2026-01-03-11 {offset}{saved_id}\n", encoding="ascii")
                legacy_before = self.legacy_digest()
                self.result(self.import_store(store=store))
                with self.subTest(observation="disputes"):
                    report = [json.loads(row) for row in (self.private / "disputes.jsonl").read_text().splitlines()]
                    if categories:
                        self.assertEqual(len(report), 1)
                        self.assertEqual(report[0]["id"], ORIGINAL)
                        self.assertIn(report[0]["category"], categories)
                    else:
                        self.assertEqual(report, [])
                with self.subTest(observation="reconcile before reading"):
                    self.check_fresh_reconciliation(store, len(still_open), before=len(still_open))
                with self.subTest(observation="wakecheck sees unread tasks"):
                    self.assertEqual(self.result(self.bus("wakecheck", "--to", READER, store=store)),
                                     f"{len(expected_read)}\n".encode())
                with self.subTest(observation="ordinary read then idle"):
                    page = self.result(self.bus("read", "--to", READER, store=store))
                    self.assertEqual(tuple(re.findall(rb"(?m)^### (MSG-[^\r\n]+)$", page)),
                                     tuple(mid.encode() for mid in expected_read))
                    self.assertIn(b"Second original still unread", page)
                    self.result(self.bus("wakecheck", "--to", READER, store=store), 1)
                    self.assertNotIn(NEXT.encode(), self.result(self.bus("read", "--to", READER, store=store)))
                with self.subTest(observation="open recovery"):
                    recovered = self.result(self.bus("read", "--to", READER, "--recover-open", store=store))
                    self.assertEqual(tuple(re.findall(rb"(?m)^### (MSG-[^\r\n]+)$", recovered)),
                                     tuple(mid.encode() for mid in still_open))
                self.assertEqual(self.legacy_digest(), legacy_before)

    def test_repeated_id_cursor_respects_the_actual_occurrence(self):
        for label, (history, cursor, unread, categories) in self.occurrence_cases().items():
            with self.subTest(case=label), tempfile.TemporaryDirectory(dir=self.root) as scratch:
                store = Path(scratch) / "store"
                self.write_occurrence_legacy(history, cursor)
                legacy_before = self.legacy_digest()
                imported = json.loads(self.result(self.import_store(store=store)))
                self.assertEqual(imported["events_imported"], 2)
                self.assertEqual(imported["disputed"], int(bool(categories)))
                disputes = [json.loads(row) for row in (self.private / "disputes.jsonl").read_text().splitlines()]
                if categories:
                    [disputed] = disputes
                    self.assertEqual(disputed["id"], ORIGINAL)
                    self.assertIn(disputed["category"], categories)
                else:
                    self.assertEqual(disputes, [])
                self.check_fresh_reconciliation(store, 2, before=2)

                with self.subTest(observation="recovered canonical work"):
                    recovery = self.result(self.bus("read", "--to", READER, "--recover-open", store=store))
                    self.assert_occurrence_page(recovery, (ORIGINAL, NEXT))
                with self.subTest(observation="unread wake"):
                    wake = self.bus("wakecheck", "--to", READER, store=store)
                    self.result(wake, 0 if unread else 1)
                    if unread:
                        self.assertEqual(wake.stdout, f"{len(unread)}\n".encode())
                with self.subTest(observation="ordinary read then idle"):
                    self.assert_occurrence_page(self.result(self.bus("read", "--to", READER, store=store)), unread)
                    self.result(self.bus("wakecheck", "--to", READER, store=store), 1)
                    self.assert_occurrence_page(self.result(self.bus("read", "--to", READER, store=store)), ())
                self.assertEqual(self.legacy_digest(), legacy_before)

    def occurrence_cases(self):
        original = task_frame(body="Canonical migration task")
        unread = task_frame(NEXT, "Independent unread migration task")
        receipt = self.legacy_ack_frame(MISSING)
        wrong = task_frame(body="Rejected sender frame").replace(
            f"FROM: {SOURCE}".encode(), f"FROM: {OTHER}".encode(),
        )
        invalid = {"bad-id-shape-or-sender"}
        missing = {"stub-target-missing"}
        duplicate = {"duplicate-id"}
        after_receipt = receipt + unread + original
        after_wrong = wrong + unread + original
        after_original = original + unread
        both = (ORIGINAL, NEXT)
        return {
            "receipt first, boundary after receipt": (after_receipt, f"{len(receipt)} {ORIGINAL}", both, missing),
            "receipt first, boundary after unread": (after_receipt, f"{len(receipt + unread)} {ORIGINAL}",
                                                     (ORIGINAL,), missing),
            "receipt first, zero": (after_receipt, f"0 {ORIGINAL}", both, missing),
            "receipt first, byte offset only": (after_receipt, str(len(receipt)), both, missing),
            "wrong sender first": (after_wrong, f"{len(wrong)} {ORIGINAL}", both, invalid),
            "wrong sender first, byte offset only": (after_wrong, str(len(wrong)), both, invalid),
            "receipt last, EOF": (after_original + receipt, f"{len(after_original + receipt)} {ORIGINAL}",
                                  (), missing | duplicate),
            "wrong sender last, EOF": (after_original + wrong, f"{len(after_original + wrong)} {ORIGINAL}",
                                       (), invalid),
            "identical last, EOF": (after_original + original, f"{len(after_original + original)} {ORIGINAL}",
                                    (), duplicate),
            "identical last, zero": (after_original + original, f"0 {ORIGINAL}", both, duplicate),
            "identical last, after first copy": (after_original + original, f"{len(original)} {ORIGINAL}",
                                                 (NEXT,), duplicate),
            "unique ID, exact boundary": (after_original, f"{len(original)} {ORIGINAL}", (NEXT,), set()),
            "unique ID, stale numeric offset": (after_original, f"{len(after_original) + 10} {ORIGINAL}",
                                                (NEXT,), set()),
            "unique ID, unavailable offset": (after_original, f"unknown {ORIGINAL}", (NEXT,), set()),
            "missing offset and ID": (after_original, "", both, set()),
        }

    def write_occurrence_legacy(self, history, cursor):
        (self.legacy / HOUR).write_bytes(history)
        cursor_dir = self.legacy / ".cursor"
        cursor_dir.mkdir(exist_ok=True)
        (cursor_dir / READER).write_text(f"2026-01-03-11 {cursor}\n", encoding="ascii")

    def assert_occurrence_page(self, page, expected):
        self.assertCountEqual(
            re.findall(rb"(?m)^### (MSG-[^\r\n]+)$", page),
            [mid.encode() for mid in expected],
        )
        for mid, body in ((ORIGINAL, b"Canonical migration task"), (NEXT, b"Independent unread migration task")):
            if mid in expected:
                self.assertIn(body, page)
        self.assertNotIn(b"Rejected sender frame", page)

    def test_invalid_byte_cursor_never_confirms_skipped_work(self):
        for label, (archived, current, hour, cursor, valid, unread) in self.byte_cursor_cases().items():
            if valid:
                continue
            with self.subTest(case=label), tempfile.TemporaryDirectory(dir=self.root) as scratch:
                store = Path(scratch) / "store"
                self.write_byte_cursor_legacy(archived, current, hour, cursor)
                legacy_before = self.legacy_digest()
                imported = self.import_store(store=store)
                if imported.returncode:
                    self.assert_cursor_diagnostic(imported.stderr + imported.stdout)
                    self.assertFalse(store.exists(), "failed import published a target")
                else:
                    summary = json.loads(imported.stdout)
                    self.assertEqual(summary["events_imported"], 2)
                    target_before = snapshot(store), snapshot(self.private)
                    reconciled = self.import_store("reconcile", store=store)
                    with self.subTest(observation="reconciliation and cursor diagnostic"):
                        if reconciled.returncode:
                            self.assert_cursor_diagnostic(reconciled.stderr + reconciled.stdout)
                        else:
                            comparison = json.loads(reconciled.stdout)
                            self.assertTrue(comparison["provenance_matches"])
                            self.assertEqual(comparison["initial_position_mismatches"], 0)
                            self.assert_cursor_diagnostic(imported.stderr + imported.stdout)
                        self.assertEqual((snapshot(store), snapshot(self.private)), target_before)
                    self.check_byte_cursor_inbox(store, unread)
                self.assertEqual(self.legacy_digest(), legacy_before)

    def test_valid_byte_cursor_counts_whole_frames_across_archive_and_current(self):
        for label, (archived, current, hour, cursor, valid, unread) in self.byte_cursor_cases().items():
            if not valid:
                continue
            with self.subTest(case=label), tempfile.TemporaryDirectory(dir=self.root) as scratch:
                store = Path(scratch) / "store"
                self.write_byte_cursor_legacy(archived, current, hour, cursor)
                legacy_before = self.legacy_digest()
                imported = json.loads(self.result(self.import_store(store=store)))
                self.assertEqual(imported["events_imported"], 2)
                self.check_fresh_reconciliation(store, 2, before=2)
                self.check_byte_cursor_inbox(store, unread)
                self.assertEqual(self.legacy_digest(), legacy_before)

    def byte_cursor_cases(self):
        original = task_frame(body="Canonical migration task")
        unread = task_frame(NEXT, "Independent unread migration task (café)")
        combined = original + unread
        middle_of_character = combined.index("é".encode()) + 1
        both = (ORIGINAL, NEXT)
        hour = "2026-01-03-11"
        return {
            "past EOF, no ID": (b"", combined, hour, str(len(combined) + 1), False, both),
            "past EOF, unresolved ID": (b"", combined, hour, f"{len(combined) + 1} {MISSING}", False, both),
            "inside first frame, no ID": (b"", combined, hour, "1", False, both),
            "inside second frame, unresolved ID": (b"", combined, hour, f"{len(original) + 1} {MISSING}",
                                                   False, both),
            "inside UTF-8 character, combined history": (original, unread, hour, str(middle_of_character),
                                                          False, both),
            "past combined EOF, unresolved ID": (original, unread, hour, f"{len(combined) + 1} {MISSING}",
                                                  False, both),
            "nonexistent later hour, no ID": (b"", combined, "2026-01-03-12", "1", False, both),
            "start of hour, unresolved ID": (b"", combined, hour, f"0 {MISSING}", True, both),
            "after first frame, no ID": (b"", combined, hour, str(len(original)), True, (NEXT,)),
            "at EOF, unresolved ID": (b"", combined, hour, f"{len(combined)} {MISSING}", True, ()),
            "archive boundary, unresolved ID": (original, unread, hour, f"{len(original)} {MISSING}", True, (NEXT,)),
            "combined EOF, no ID": (original, unread, hour, str(len(combined)), True, ()),
        }

    def write_byte_cursor_legacy(self, archived, current, hour, cursor):
        archive = self.legacy / "archive"
        archive.mkdir(exist_ok=True)
        if archived:
            (archive / HOUR).write_bytes(archived)
        else:
            (archive / HOUR).unlink(missing_ok=True)
        (self.legacy / HOUR).write_bytes(current)
        cursor_dir = self.legacy / ".cursor"
        cursor_dir.mkdir(exist_ok=True)
        (cursor_dir / READER).write_text(f"{hour} {cursor}\n", encoding="ascii")

    def test_repeated_id_past_eof_is_refused_without_publishing(self):
        archive = task_frame()
        current = task_frame(NEXT, "Other open task") + archive
        self.write_byte_cursor_legacy(archive, current, "2026-01-03-11",
                                      f"{len(archive + current) + 1} {ORIGINAL}")
        legacy_before = self.legacy_digest()
        result = self.import_store()
        self.assertEqual(self.result(result, 1), b"")
        self.assertIn(b"ambiguous repeated legacy cursor ID", result.stderr)
        self.assertFalse(self.store.exists())
        self.assertEqual(list(self.root.glob("store.partial-*")), [])
        self.assertEqual(self.legacy_digest(), legacy_before)

    def assert_cursor_diagnostic(self, output):
        self.assertIn(b"cursor", output.lower(), output)
        self.assertRegex(output.lower(), rb"invalid|ambiguous|unresolv|unusable|unparseable|conflict|boundar|out.of.range")

    def check_byte_cursor_inbox(self, store, unread):
        with self.subTest(observation="recovered canonical work"):
            recovery = self.result(self.bus("read", "--to", READER, "--recover-open", store=store))
            self.assert_occurrence_page(recovery, (ORIGINAL, NEXT))
        with self.subTest(observation="unread wake"):
            expected = 0 if unread else 1
            wake = self.result(self.bus("wakecheck", "--to", READER, store=store), expected)
            if unread:
                self.assertEqual(wake, f"{len(unread)}\n".encode())
        with self.subTest(observation="ordinary read then idle"):
            self.assert_occurrence_page(self.result(self.bus("read", "--to", READER, store=store)), unread)
            self.result(self.bus("wakecheck", "--to", READER, store=store), 1)
            self.assert_occurrence_page(self.result(self.bus("read", "--to", READER, store=store)), ())

    def test_reconcile_rejects_a_changed_initial_position_without_writing(self):
        original = task_frame(body="Task already read")
        (self.legacy / HOUR).write_bytes(original + task_frame(NEXT, "Still unread before migration"))
        cursor = self.legacy / ".cursor"
        cursor.mkdir()
        (cursor / READER).write_text(f"2026-01-03-11 {len(original)} {ORIGINAL}\n", encoding="ascii")
        self.result(self.import_store())
        self.check_fresh_reconciliation(self.store, 2, before=2)

        advanced = self.root / "advanced-store"
        shutil.copytree(self.store, advanced)
        [position] = (self.store / ".positions").glob("*.pos")
        original_token = position.read_bytes()
        page = self.result(self.bus("read", "--to", READER, store=advanced))
        self.assertIn(b"### " + NEXT.encode(), page)
        self.assertNotIn(b"### " + ORIGINAL.encode(), page)
        later_token = (advanced / position.relative_to(self.store)).read_bytes()
        self.assertNotEqual(later_token, original_token)

        position.write_bytes(later_token)
        before = snapshot(self.store), snapshot(self.private), self.legacy_digest()
        rejected = self.import_store("reconcile")
        self.assertEqual((snapshot(self.store), snapshot(self.private), self.legacy_digest()), before)
        with self.subTest(case="changed position"):
            self.assertNotEqual(rejected.returncode, 0, rejected.stdout)

        position.write_bytes(original_token)
        self.check_fresh_reconciliation(self.store, 2, before=2)

    def check_fresh_reconciliation(self, store, after, *, before):
        target_before = snapshot(store), snapshot(self.private)
        result = json.loads(self.result(self.import_store("reconcile", store=store)))
        self.assertEqual((result["open_assignments_before"], result["open_assignments_after"]), (before, after))
        self.assertEqual(result["unexplained_differences"], 0)
        self.assertIs(result["provenance_matches"], True)
        self.assertEqual((snapshot(store), snapshot(self.private)), target_before)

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

    def test_normal_read_preserves_a_task_posted_at_utc_rollover(self):
        previous = "MSG-2026-01-03T10:15:00+00:00-QA_SOURCE-111"
        (self.legacy / HOUR).unlink()
        (self.legacy / "BUS-2026-01-03-10.md").write_bytes(task_frame(previous, "Still inside the initial window"))
        old_hour = self.legacy / "BUS-2026-01-03-09.md"
        for case, crossing, saved, page in (
            ("before first page", True, False, 1),
            ("before later page", True, False, 2),
            ("within one hour", False, False, 1),
            ("saved position", True, True, 1),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory(dir=self.root) as scratch:
                root = Path(scratch)
                store, private = root / "store", root / "private"
                private.mkdir(mode=0o700)
                # The core's first page fits 50 events. Old events fill it without displaying.
                old_hour.write_bytes(b"".join(
                    task_frame(f"MSG-2026-01-03T09:30:00+00:00-QA_SOURCE-{i:03}", "Before the initial window")
                    for i in range(49 if page == 2 else 1)
                ))
                self.result(self.import_store(store=store, private=private))
                self.check_rollover_read(store, previous.encode(), crossing=crossing, saved=saved, page=page)

    def check_rollover_read(self, store, previous, *, crossing, saved, page):
        instant = datetime(2026, 1, 3, 11, 59, 59, tzinfo=timezone.utc)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return instant.astimezone(tz) if tz else instant.astimezone().replace(tzinfo=None)

        def capture(command, args, expected=0):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(command(args), expected, output.getvalue())
            return output.getvalue().encode()

        def ids(output):
            return re.findall(rb"(?m)^### (MSG-[^\r\n]+)$", output)

        with patch.dict(os.environ, {"BUS_DIR": str(store), "CF_CORE": str(CORE), "CF_WAKE_CHECK": str(WAKE)}):
            module = runpy.run_path(str(RUNTIME / "cf_bus.py"))
        read, wake = module["cmd_read"], module["cmd_wakecheck"]
        namespace = read.__globals__
        pinned_core, wake_check = namespace["core"], namespace["wake_check"]
        loader = namespace["CORE_LOADER"]
        self.assertIn("ns['main']()", loader)
        namespace.update(
            datetime=Clock,
            CORE_LOADER=loader.replace("ns['main']()", "ns['main'](now=ns['datetime'].fromisoformat(sys.argv.pop(1)))"),
            core=lambda args: pinned_core([instant.isoformat(), *args]),
        )
        args = ["--to", READER]
        if saved:
            self.assertEqual(ids(capture(read, args)), [previous])
        else:
            self.assertEqual(list((store / ".positions").glob("*.pos")), [])

        new = None
        retrievals = 0

        def interleave(to, mode, value=None, *, raw=False):
            nonlocal instant, new, retrievals
            if mode == "position":
                retrievals += 1
                if retrievals == page:
                    if crossing:
                        instant = datetime(2026, 1, 3, 12, 0, tzinfo=timezone.utc)
                    posted = capture(module["cmd_post"], [
                        "--from", SOURCE, "--to", READER, "--wake", READER, "--type", "TASK",
                        "--body", "Posted during read", "--request-id", "rollover-once",
                    ])
                    new = self.message_id(posted).encode()
            return wake_check(to, mode, value, raw=raw)

        with patch.dict(namespace, {"wake_check": interleave}):
            first = ids(capture(read, args))
        self.assertIsNotNone(new, "the reader never reached the injected page boundary")
        with closing(sqlite3.connect(store / DB_NAME)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM post_requests").fetchone(), (1,))
        expected = [] if saved else [previous]
        if not crossing or saved:
            self.assertEqual(first, [*expected, new])
        elif new in first:
            self.assertEqual(first, [*expected, new])
        else:
            self.assertEqual(first, expected)
            self.assertEqual(capture(wake, args), b"1\n", "unshown rollover task must remain pending")
            self.assertEqual(ids(capture(read, args)), [new])
        capture(wake, args, expected=1)
        self.assertEqual(ids(capture(read, args)), [])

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
        report = json.loads(self.result(self.import_store("reconcile")))
        self.assertEqual(report["open_assignments_after"], 1)
        self.assertEqual(report["unexplained_differences"], 0)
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
        reconciled = json.loads(self.result(self.import_store("reconcile")))
        self.assertEqual(reconciled["open_assignments_after"], 3)
        self.assertEqual(reconciled["unexplained_differences"], 0)
        page = self.result(self.bus("read", "--to", READER))
        self.assertNotIn(b"### " + ORIGINAL.encode(), page)
        self.assertIn(b"### " + NEXT.encode(), page)
        self.assertIn(b"### " + QUEUED.encode(), page)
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
        report = json.loads(self.result(self.import_store("reconcile")))
        self.assertEqual((report["open_assignments_before"], report["open_assignments_after"]), (3, 3))
        self.assertEqual(report["unexplained_differences"], 0)
        page = self.result(self.bus("read", "--to", READER))
        self.assertNotIn(b"### " + ORIGINAL.encode(), page)
        self.assertIn(b"### " + NEXT.encode(), page)
        self.assertIn(b"### " + QUEUED.encode(), page)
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
