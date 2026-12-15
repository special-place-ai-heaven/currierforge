"""Offline checks for CI activity alongside the hand-maintained ledger."""

import hashlib
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sync import LedgerError, sync


REPO = "special-place-ai-heaven/currierforge"
URL = f"https://github.com/{REPO}"
MANUAL = "# Ledger\r\n\r\n| D1 | café | awaiting review |\r\n".encode()
EDIT = b"\r\nOwner added a note.  \r\n"
START = b"<!-- ledger-sync:start -->"
END = b"<!-- ledger-sync:end -->"
INITIAL = MANUAL + START + b"\n" + END + b"\n"
FIRST = "0123456789abcdef" * 2 + "01234567"
SECOND = "fedcba9876543210" * 2 + "76543210"


def event(action="completed", *, conclusion="success", attempt=1, run_id=101,
          sha=FIRST, branch="feature/one"):
    repo = {"id": 42, "full_name": REPO, "html_url": URL}
    actor = {"login": "contributor", "type": "User"}
    run = {
        "id": run_id, "run_number": run_id, "run_attempt": attempt,
        "name": "CI", "path": ".github/workflows/ci.yml", "event": "push",
        "head_branch": branch, "head_sha": sha, "head_repository": repo.copy(),
        "repository": repo.copy(), "html_url": f"{URL}/actions/runs/{run_id}",
        "actor": actor.copy(), "triggering_actor": actor.copy(),
        "status": "queued" if action == "requested" else action,
        "conclusion": conclusion if action == "completed" else None,
        "created_at": "2026-12-15T08:00:00Z", "run_started_at": "2026-12-15T08:00:01Z",
        "updated_at": "2026-12-15T08:02:03Z" if action == "completed" else "2026-12-15T08:00:01Z",
    }
    return {"action": action, "repository": repo, "sender": actor, "workflow_run": run,
            "workflow": {"name": "CI", "path": ".github/workflows/ci.yml"}}


class Ledger:
    def __init__(self, data=INITIAL, competing=None):
        self.data = data
        self.competing = competing
        self.writes = []
        self.reads = 0

    def read(self):
        self.reads += 1
        return self.data, hashlib.sha1(self.data).hexdigest()

    def write(self, new_bytes, blob_sha):
        self.writes.append(blob_sha)
        if len(self.writes) > 20:
            raise AssertionError("unbounded conflict retry")
        if self.competing is not None:
            self.data, self.competing = self.competing, None
        if blob_sha != hashlib.sha1(self.data).hexdigest():
            return False
        self.data = new_bytes
        return True


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("sync.time.sleep"))

    def assert_no_write(self, ledger, payload, expected="unchanged"):
        before = ledger.data, list(ledger.writes)
        self.assertEqual(sync(payload, ledger), expected)
        self.assertEqual((ledger.data, ledger.writes), before)

    def test_push_records_exact_source_and_run_without_verifying_milestones(self):
        ledger = Ledger()
        self.assertEqual(sync(event("requested"), ledger), "updated")
        self.assertIn(MANUAL, ledger.data)
        self.assertIn(b"pending", ledger.data.lower())
        self.assertEqual(sync(event(), ledger), "updated")
        self.assertIn(MANUAL, ledger.data)
        text = ledger.data.decode()
        for value in ("feature/one", FIRST, f"{URL}/commit/{FIRST}", f"{URL}/actions/runs/101/attempts/1"):
            self.assertIn(value, text)
        self.assertRegex(text, r"2026-12-15[T ]08:02:03(?:Z| UTC|\+00:00)")
        self.assertIn("success", text.lower())
        self.assertNotRegex(text.lower(), r"d1\s*\|\s*verified")
        self.assert_no_write(ledger, event())
        duplicate = event()
        duplicate["workflow_run"]["updated_at"] = "2026-12-15T10:00:00Z"
        self.assert_no_write(ledger, duplicate)

    def test_late_pending_and_older_attempt_cannot_replace_newer_result(self):
        ledger = Ledger()
        sync(event(), ledger)
        self.assert_no_write(ledger, event("requested"))
        self.assert_no_write(ledger, event("in_progress"))
        sync(event("in_progress", attempt=2), ledger)
        self.assertIn(b"pending", ledger.data.lower())
        self.assert_no_write(ledger, event())
        sync(event(attempt=2, conclusion="failure"), ledger)
        self.assertIn(b"failure", ledger.data.lower())
        self.assertIn(b"/actions/runs/101/attempts/2", ledger.data)
        self.assert_no_write(ledger, event("in_progress", attempt=2))
        self.assert_no_write(ledger, event())

    def test_distinct_pushes_on_same_branch_survive_out_of_order_completion(self):
        ledger = Ledger()
        sync(event(run_id=102, sha=SECOND, conclusion="cancelled"), ledger)
        sync(event(), ledger)
        for value in (FIRST, SECOND, "actions/runs/101", "actions/runs/102", "cancelled", "success"):
            self.assertIn(value, ledger.data.decode().lower())
        self.assert_no_write(ledger, event(run_id=102, sha=SECOND, conclusion="cancelled"))

    def test_conflict_rereads_manual_and_automated_edits(self):
        other = Ledger()
        sync(event(run_id=102, sha=SECOND), other)
        ledger = Ledger(competing=other.data + EDIT)
        sync(event(), ledger)
        self.assertGreaterEqual(ledger.reads, 2)
        self.assertEqual(len(set(ledger.writes)), 2)
        for value in (MANUAL, EDIT, FIRST.encode(), SECOND.encode()):
            self.assertIn(value, ledger.data)
        self.assert_no_write(ledger, event(run_id=102, sha=SECOND))
        self.assert_no_write(ledger, event())

    def test_concurrent_completion_turns_retry_into_no_op(self):
        other = Ledger()
        sync(event(), other)
        ledger = Ledger(competing=other.data)
        sync(event("requested"), ledger)
        self.assertEqual(ledger.data, other.data)
        self.assertEqual(len(ledger.writes), 1)

    def test_ignores_ledger_bot_fork_and_pull_request(self):
        fork = {"id": 43, "full_name": "contributor/currierforge"}
        for field, value in (("head_branch", "wiki-ledger"), ("name", "Other"),
                             ("path", ".github/workflows/other.yml"),
                             ("actor", {"type": "Bot", "login": "github-actions[bot]"}),
                             ("actor", {"type": "Bot", "login": "dependabot[bot]"}),
                             ("head_repository", fork), ("event", "pull_request")):
            with self.subTest(field=field, value=value):
                payload = event()
                payload["workflow_run"][field] = value
                self.assert_no_write(Ledger(), payload, "ignored")
        payload = event()
        payload["repository"] = fork
        self.assert_no_write(Ledger(), payload, "ignored")

    def test_openbot_source_push_is_included(self):
        payload = event()
        payload["workflow_run"]["actor"] = {"type": "Bot", "login": "openbotgit[bot]"}
        ledger = Ledger()
        self.assertEqual(sync(payload, ledger), "updated")
        self.assertIn(FIRST.encode(), ledger.data)

    def test_branch_cannot_create_tags_or_columns(self):
        ledger = Ledger()
        branch = "fix/<img>|column"
        self.assertEqual(sync(event(branch=branch), ledger), "updated")
        self.assertIn(MANUAL, ledger.data)
        self.assertNotIn(b"<img>", ledger.data)
        self.assertNotIn(b"|column", ledger.data.replace(b"\\|", b""))
        self.assertIn(FIRST.encode(), ledger.data)
        self.assert_no_write(ledger, event(branch=branch))

    def test_broken_or_repeated_delimiters_never_overwrite_manual_text(self):
        for data in (MANUAL, INITIAL.replace(START, b""), INITIAL.replace(END, b""),
                     INITIAL + START + b"\n" + END + b"\n", MANUAL + END + b"\n" + START + b"\n",
                     MANUAL + b"inline " + START + b"\n" + END + b"\n"):
            with self.subTest(data=data[:60]):
                ledger = Ledger(data)
                with self.assertRaises(LedgerError):
                    sync(event(run_id=102, sha=SECOND), ledger)
                self.assertEqual(ledger.writes, [])
                self.assertEqual(ledger.data, data)

    def test_persistent_conflicts_stop_after_bounded_retries(self):
        class Busy(Ledger):
            def write(self, new_bytes, blob_sha):
                self.competing = self.data + EDIT
                return super().write(new_bytes, blob_sha)

        ledger = Busy()
        with self.assertRaises(LedgerError):
            sync(event(), ledger)
        self.assertEqual(len(ledger.writes), 8)
        self.assertEqual(ledger.data, INITIAL + EDIT * 8)


if __name__ == "__main__":
    unittest.main()
