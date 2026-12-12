"""Offline CLI checks for the CurrierForge one-shot wake helper."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

DRAFT = Path(__file__).resolve().parent
CORE = DRAFT.parents[1] / "currierforge.py"
CANDIDATE = DRAFT / "wake_check.py"
RECIPIENT = "QA_DRAFT"
UNRELATED = "QA_DRAFT_OTHER"
SENDER = "QA_DRAFT_SOURCE"
DB_NAME = "currierforge.sqlite3"
BODY = "inert synthetic café\r\n===\n### MSG-literal\n".encode()
CLOCK = (
    "from datetime import datetime; import runpy,sys; "
    "main=runpy.run_path(sys.argv[1])['main']; "
    "raise SystemExit(main(sys.argv[3:], now=datetime.fromisoformat(sys.argv[2])))"
)


def file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(root):
    return {
        p.relative_to(root).as_posix(): (
            p.stat().st_ino, p.stat().st_size, p.stat().st_mtime_ns, file_digest(p)
        )
        for p in sorted(root.rglob("*")) if p.is_file()
    }


class WakeCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core_sha = file_digest(CORE)

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="currierforge-wake-test-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.ambient_store = self.root / "ambient-decoy"
        self.ambient_store.mkdir()
        self.body_file = self.root / "inert-body.txt"
        self.body_file.write_bytes(BODY)

    def launch(self, argv, *, store=None):
        store = self.store if store is None else store
        self.assertTrue(store.resolve().is_relative_to(self.root.resolve()))
        env = dict(os.environ, BUS_DIR=str(store))
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        return subprocess.run(
            [str(part) for part in argv], env=env, capture_output=True,
            creationflags=flags, timeout=20, check=False,
        )

    def core(self, *args, at="2026-12-10T09:00:00+00:00"):
        return self.launch([sys.executable, "-B", "-X", "utf8", "-c",
                            CLOCK, CORE, at, *args])

    def successful(self, result):
        self.assertEqual((result.returncode, result.stderr), (0, b""), result)
        return result.stdout

    def post(self, thread, recipient=RECIPIENT):
        output = self.successful(self.core(
            "post", "--from", SENDER, "--to", recipient, "--thread", thread,
            "--type", "TASK", "--request-id", f"post-{thread}",
            "--body-file", self.body_file,
        ))
        message_id = output.decode().strip()
        self.assertRegex(message_id, r"^MSG-[^\s]+$")
        return message_id

    def page(self, *, recipient=RECIPIENT, after=None):
        args = ["inbox", "--to", recipient]
        if after is not None:
            args += ["--after", after]
        raw = self.successful(self.core(*args))
        return json.loads(raw) if raw else {"events": [], "position": after}

    def ledger_ids(self):
        return [event["id"] for event in self.page()["events"]]

    def unchanged(self, before):
        after = snapshot(self.root)
        self.assertEqual(after, before)


    def wake(self, *args, recipient=RECIPIENT, store=None):
        store = self.store if store is None else store
        return self.launch([sys.executable, "-B", "-X", "utf8", CANDIDATE,
                            "--source", CORE, "--source-sha256", self.core_sha, "--store", store, "--to", recipient,
                            *args], store=self.ambient_store)

    def test_missed_and_duplicate_wake_preserve_store_and_checkpoint(self):
        self.post("seed")
        anchor = self.page()["position"]
        checkpoint = self.root / "checkpoint.pos"
        checkpoint.write_text(anchor + "\n", encoding="ascii")
        missed = self.post("missed")
        current = self.post("current")
        foreign = self.post("unrelated", UNRELATED)
        before = snapshot(self.root)
        for _ in range(2):
            raw = self.successful(self.wake("--position-file", checkpoint))
            result = json.loads(raw)
            self.assertEqual(set(result), {"status", "events", "suggested_position"})
            self.assertEqual(result["status"], "work")
            self.assertEqual([event["id"] for event in result["events"]], [missed, current])
            self.assertEqual(result["suggested_position"], self.page()["position"])
            self.assertNotIn(foreign.encode(), raw)
            self.assertNotIn(b"inert synthetic", raw)
        self.unchanged(before)

    def test_closed_multi_write_store_remains_readable(self):
        first = self.post("identity-seed")
        checkpoint = self.root / "multi-write.pos"
        checkpoint.write_text(self.page()["position"] + "\n", encoding="ascii")
        second = self.post("identity-later")
        self.successful(self.core("ack", first, "--from", RECIPIENT))
        newest = self.post("identity-newest")

        database = self.store / DB_NAME
        path_stat = database.lstat()
        with database.open("rb") as handle:
            handle_stat = os.fstat(handle.fileno())
        comparable = ("st_dev", "st_ino", "st_size", "st_mtime_ns")
        self.assertEqual(
            tuple(getattr(path_stat, name) for name in comparable),
            tuple(getattr(handle_stat, name) for name in comparable),
        )
        before = snapshot(self.root)
        actual = json.loads(self.successful(self.wake("--position-file", checkpoint)))
        events = actual["events"]
        self.assertEqual(actual["status"], "work")
        self.assertEqual([event["op"] for event in events], ["post", "ack", "post"])
        self.assertEqual([events[0]["id"], events[2]["id"]], [second, newest])
        self.assertEqual(events[1]["parent"], first)
        self.unchanged(before)


    def test_pending_older_work_can_be_recovered_after_restart(self):
        hold = self.post("hold")
        foreign = self.post("foreign-hold", UNRELATED)
        finished = self.post("finished")
        self.successful(self.core("done", finished, "--from", RECIPIENT))
        earlier_position = self.page()["position"]
        later = self.post("later")
        self.successful(self.core("done", later, "--from", RECIPIENT))
        anchor = self.page()["position"]
        checkpoint = self.root / "restart.pos"
        checkpoint.write_text(anchor + "\n", encoding="ascii")
        before = snapshot(self.root)
        self.assertEqual(json.loads(self.successful(
            self.wake("--position-file", checkpoint))), {"status": "idle"})
        pending = self.successful(self.wake("--recover-open"))
        self.assertIn(hold.encode(), pending)
        self.assertNotIn(foreign.encode(), pending)
        self.assertNotIn(finished.encode(), pending)
        self.assertNotIn(later.encode(), pending)
        self.assertNotEqual(anchor, earlier_position)
        self.assertIn(b"\n---\n" + BODY + b"\n===\n", pending)
        self.assertEqual(self.ledger_ids().count(hold), 1)
        self.unchanged(before)

    def test_exact_raw_fetch_and_unrelated_recipient_denial(self):
        target = self.post("selected")
        sibling = self.post("unselected")
        before = snapshot(self.root)
        expected = self.successful(self.core("fetch", target, "--to", RECIPIENT, "--raw"))
        self.assertIn(b"\n---\n" + BODY + b"\n===\n", expected)
        self.assertNotIn(sibling.encode(), expected)
        self.assertEqual(self.successful(self.wake("--fetch", target)), expected)
        denied = self.wake("--fetch", target, recipient=UNRELATED)
        self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(denied.stdout, b"")
        self.assertIn(b"unavailable", denied.stderr.lower())
        self.unchanged(before)

    def test_seen_fetch_keeps_audit_only_receipt(self):
        target = self.post("audit-target")
        self.successful(self.core("seen", target, "--from", RECIPIENT))
        receipt, = [event for event in self.page()["events"] if event["op"] == "seen"]
        self.assertEqual(receipt["parent"], target)
        before = snapshot(self.root)
        expected = self.successful(self.core(
            "fetch", receipt["id"], "--to", RECIPIENT, "--raw"))
        self.assertEqual(len(expected.splitlines()), 1)
        self.assertTrue(expected.startswith(f"READ {target} BY {RECIPIENT} @ ".encode()))
        self.assertEqual(self.successful(self.wake("--fetch", receipt["id"])), expected)
        self.unchanged(before)

    def test_empty_and_invalid_positions_have_distinct_status(self):
        message = self.post("seed")
        self.post("other", UNRELATED)
        anchor = self.page()["position"]
        wrong_recipient = self.page(recipient=UNRELATED)["position"]
        absent_anchor = base64.urlsafe_b64encode(
            json.dumps([1, RECIPIENT, message + "-absent"], separators=(",", ":")).encode()
        ).decode().rstrip("=")
        files = []
        for index, position in enumerate((anchor, "not-a-position!", wrong_recipient, absent_anchor)):
            path = self.root / f"position-{index}"
            path.write_text(position + "\n", encoding="ascii")
            files.append(path)
        before = snapshot(self.root)
        self.assertEqual(json.loads(self.successful(
            self.wake("--position-file", files[0]))), {"status": "idle"})
        for path in files[1:]:
            with self.subTest(file=path.name):
                refused = self.wake("--position-file", path)
                self.assertNotEqual(refused.returncode, 0)
                self.assertEqual(refused.stdout, b"")
                self.assertIn(b"position", refused.stderr.lower())
        self.unchanged(before)

    def test_missing_truncated_and_invalid_store_fail_without_creating_data(self):
        self.post("valid-template")
        database = self.store / DB_NAME
        valid = database.read_bytes()
        before = snapshot(self.root)
        missing_dir = self.wake(store=self.root / "no-directory")
        self.assertNotEqual(missing_dir.returncode, 0)
        self.assertEqual(missing_dir.stdout, b"")
        self.assertTrue(missing_dir.stderr)
        self.assertEqual(snapshot(self.root), before)
        for name, bad in [
            ("missing", None), ("empty", b""), ("truncated", valid[:60]),
            ("invalid", b"not a database" * 20),
        ]:
            with self.subTest(store=name):
                root = self.root / name
                root.mkdir()
                if bad is not None:
                    (root / DB_NAME).write_bytes(bad)
                before = snapshot(self.root)
                result = self.wake(store=root)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")
                self.assertTrue(result.stderr)
                self.assertEqual(snapshot(self.root), before)
        self.unchanged(before)


if __name__ == "__main__":
    unittest.main()
