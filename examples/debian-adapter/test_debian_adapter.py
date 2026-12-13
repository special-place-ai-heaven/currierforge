"""Offline tests for the Debian adapter and importer."""

import hashlib
import json
import os
from pathlib import Path
import re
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
        (self.legacy / "BUS-2026-01-03-11.md").write_text(
            f"### {ORIGINAL}\nFROM: {SOURCE}\nTO: {READER}\n"
            "THREAD: synthetic\nTYPE: TASK\nPRIORITY: normal\n"
            "STATUS: OPEN\n---\nFixture: café\n===\n",
            encoding="utf-8",
        )

    def launch(self, argv, *, wake=None, core=None):
        env = {
            "PATH": os.defpath,
            "HOME": str(self.root),
            "LANG": "C.UTF-8",
            "TZ": "UTC",
            "BUS_DIR": str(self.store),
        }
        if core is not None or RUNTIME != ADAPTER:
            env["CF_CORE"] = str(core or CORE)
        if wake is not None or RUNTIME != ADAPTER:
            env["CF_WAKE_CHECK"] = str(wake or WAKE)
        return subprocess.run(
            [str(part) for part in argv], cwd=self.root, env=env,
            capture_output=True, timeout=30, check=False,
        )

    def import_store(self, operation="import", *, core=CORE, wake=WAKE):
        return self.launch([
            sys.executable, "-I", "-B", RUNTIME / "cf_import_debian.py", operation,
            "--legacy", self.legacy, "--store", self.store, "--private-dir", self.private,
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
