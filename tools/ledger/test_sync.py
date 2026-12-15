"""Offline checks for CI activity alongside the hand-maintained ledger."""

import hashlib
from itertools import permutations
from pathlib import Path
import re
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


def signal(run_id=201, **kwargs):
    payload = event(run_id=run_id, **kwargs)
    for key in ("workflow", "workflow_run"):
        payload[key].update(name="Ledger push", path=".github/workflows/ledger-push.yml")
    return payload


def dispatch(push_id="301"):
    return {"ref": "refs/heads/main", "repository": {"full_name": REPO},
            "inputs": {"push_id": push_id}}


def push(**fields):
    return {"id": "9001", "type": "PushEvent", "repo": {"name": REPO, "id": 42},
            "actor": {"login": "contributor"}, "created_at": "2026-12-15T08:00:00Z",
            "payload": {"push_id": 301, "ref": "refs/heads/feature/one", "head": FIRST,
                        "before": SECOND, **fields}}


def rows(ledger, sha=FIRST):
    return [line for line in ledger.data.decode().splitlines() if f"/commit/{sha}" in line]


class Ledger:
    def __init__(self, data=INITIAL, competing=None, evidence=()):
        self.data = data
        self.competing = competing
        self.evidence = evidence
        self.writes = []
        self.reads = 0

    def events(self):
        return list(self.evidence)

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

    def test_prose_that_names_the_marker_does_not_stop_the_write(self):
        before = MANUAL + ("The rows between the `ledger-sync:` lines are automatic.\r\n"
                           "Search for ledger-sync:start to find them. ledger-sync: is not a marker here.\r\n").encode()
        after = b"\r\nSee `ledger-sync:end` above. Text after ledger-sync: stays as written.  \r\n"
        ledger = Ledger(before + START + b"\n" + END + b"\n" + after)
        self.assertEqual(sync(event(), ledger), "updated")
        self.assertTrue(ledger.data.startswith(before + START + b"\n"))
        self.assertTrue(ledger.data.endswith(b"\n" + END + b"\n" + after))
        self.assertEqual(len(rows(ledger)), 1)
        self.assertEqual((ledger.data.count(START), ledger.data.count(END)), (1, 1))
        self.assert_no_write(ledger, event())
        self.assertEqual(sync(event(run_id=102, sha=SECOND), ledger), "updated")
        self.assertTrue(ledger.data.startswith(before + START + b"\n"))
        self.assertTrue(ledger.data.endswith(b"\n" + END + b"\n" + after))
        self.assertEqual((len(rows(ledger)), len(rows(ledger, SECOND))), (1, 1))

    def test_complete_marker_quoted_inside_a_prose_line_does_not_stop_the_write(self):
        before = MANUAL + (b"Keep `" + START + b"` and " + END + b" on their own lines.\r\n"
                           b"A line such as: " + START + b"\r\n")
        after = b"\r\nThe rows end at `" + END + b"`.\r\n"
        ledger = Ledger(before + START + b"\n" + END + b"\n" + after)
        self.assertEqual(sync(event(), ledger), "updated")
        self.assertTrue(ledger.data.startswith(before + START + b"\n"))
        self.assertTrue(ledger.data.endswith(b"\n" + END + b"\n" + after))
        self.assertEqual(len(rows(ledger)), 1)
        self.assertEqual((ledger.data.count(START), ledger.data.count(END)), (3, 3))
        self.assert_no_write(ledger, event())

    def test_malformed_or_extra_marker_comment_still_refuses_the_write(self):
        pair = START + b"\n" + END + b"\n"
        for name, data in (
            ("no space, with a valid pair", MANUAL + b"<!--ledger-sync:start-->\n" + pair),
            ("no space, as the only start", MANUAL + b"<!--ledger-sync:start-->\n" + END + b"\n"),
            ("indented copy of the start", MANUAL + b"  " + START + b"\n" + pair),
            ("indented copy of the end", MANUAL + pair + b"\t" + END + b"\r\n"),
            ("indented, as the only start", MANUAL + b"    " + START + b"\n" + END + b"\n"),
            ("space after the only start", MANUAL + START + b" \n" + END + b"\n"),
            ("marker in a fenced block", MANUAL + b"```html\n" + START + b"\n```\n" + pair),
            ("other name in a fenced block", MANUAL + pair + b"```\n<!-- ledger-sync:example -->\n```\n"),
            ("wrong name before", MANUAL + b"<!-- ledger-sync:begin -->\n" + pair),
            ("misspelled name after", MANUAL + pair + b"<!-- ledger-sync:strat -->\n"),
            ("no name", MANUAL + b"<!-- ledger-sync: -->\r\n" + pair),
            ("extra words", MANUAL + pair + b"<!-- ledger-sync:end of rows -->\n"),
            ("second start", MANUAL + START + b"\n" + pair),
            ("second end", MANUAL + pair + END + b"\n"),
            ("misspelled start only", MANUAL + b"<!-- ledger-sync:star -->\n" + END + b"\n"),
            ("misspelled end only", MANUAL + START + b"\n<!-- ledger-sync:ends -->\n"),
        ):
            with self.subTest(case=name):
                ledger = Ledger(data)
                with self.assertRaises(LedgerError):
                    sync(event(run_id=102, sha=SECOND), ledger)
                self.assertEqual(ledger.writes, [])
                self.assertEqual(ledger.data, data)

    def assert_records(self, ledger, expected, sha=FIRST):
        actual = rows(ledger, sha)
        self.assertEqual(len(actual), len(expected))
        found = {}
        for row in actual:
            self.assertIn("association unresolved", row.lower())
            [identity] = [key for key in expected if key in row]
            self.assertNotIn(identity, found)
            found[identity] = row
            ref, result = expected[identity]
            self.assertIn(f"<code>{ref}</code>", row)
            if not ref.startswith("refs/"):
                self.assertNotRegex(row, r"refs/(heads|tags)/")
            if result is None:
                self.assertIn("no ci observed", row.lower())
                self.assertNotRegex(row.lower(), r"/attempts/|\b(pending|success|failure|cancelled)\b")
            else:
                self.assertIn(f"CI {identity.split('/')[3]} ", row)
                self.assertIn(f"[{result}]({URL}{identity}", row)
                self.assertNotIn("no ci observed", row.lower())
        self.assertEqual(found.keys(), expected.keys())
        return found

    def test_signal_stays_separate_when_ci_starts_and_completes(self):
        ledger = Ledger()
        sync(signal(), ledger)
        key = "/actions/runs/201)"
        expected = {key: ("feature/one", None)}
        original = self.assert_records(ledger, expected)[key]
        self.assert_no_write(ledger, signal())
        for action, result in (("requested", "pending (queued)"), ("in_progress", "pending (running)"),
                               ("completed", "success")):
            sync(event(action), ledger)
            expected["/actions/runs/101/attempts/1)"] = ("feature/one", result)
            self.assertEqual(self.assert_records(ledger, expected)[key], original)
        self.assert_no_write(ledger, signal())

    def test_ci_first_preserves_latest_attempt_when_signal_arrives(self):
        ledger = Ledger()
        sync(event(attempt=2, conclusion="failure"), ledger)
        key = "/actions/runs/101/attempts/2)"
        expected = {key: ("feature/one", "failure")}
        original = self.assert_records(ledger, expected)[key]
        sync(signal(), ledger)
        self.assert_no_write(ledger, signal())
        self.assert_no_write(ledger, event())
        expected["/actions/runs/201)"] = ("feature/one", None)
        self.assertEqual(self.assert_records(ledger, expected)[key], original)

    def test_signals_and_ci_keep_their_own_branch_and_commit(self):
        ledger = Ledger()
        sync(signal(), ledger)
        sync(signal(202, branch="feature/two"), ledger)
        sync(signal(203, sha=SECOND), ledger)
        sync(event(), ledger)
        self.assert_records(ledger, {
            "/actions/runs/201)": ("feature/one", None),
            "/actions/runs/202)": ("feature/two", None),
            "/actions/runs/101/attempts/1)": ("feature/one", "success"),
        })
        self.assert_records(ledger, {"/actions/runs/203)": ("feature/one", None)}, SECOND)

    def assert_independent_in_any_order(self, observations):
        for order in permutations(observations):
            with self.subTest(order=order):
                ledger = Ledger(EDIT + INITIAL + EDIT, evidence=[push(push_id=999, head=SECOND), push()])
                expected = {}
                previous = {}
                for key in order:
                    payload, ref, result = observations[key]
                    sync(payload, ledger)
                    expected[key] = (ref, result)
                    current = self.assert_records(ledger, expected)
                    for existing, row in previous.items():
                        self.assertEqual(current[existing], row)
                    previous = current
                    self.assert_no_write(ledger, payload)
                self.assertTrue(ledger.data.startswith(EDIT + MANUAL + START))
                self.assertTrue(ledger.data.endswith(END + b"\n" + EDIT))

    def test_older_signal_cannot_move_a_result_in_any_arrival_order(self):
        later = signal(202)
        later["workflow_run"]["created_at"] = "2026-12-15T08:00:06Z"
        later["workflow_run"]["run_started_at"] = "2026-12-15T08:00:06Z"
        ci = event()
        ci["workflow_run"]["created_at"] = "2026-12-15T08:00:07Z"
        ci["workflow_run"]["run_started_at"] = "2026-12-15T08:00:07Z"
        self.assert_independent_in_any_order({
            "/actions/runs/201)": (signal(), "feature/one", None),
            "/actions/runs/202)": (later, "feature/one", None),
            "/actions/runs/101/attempts/1)": (ci, "feature/one", "success"),
        })

    def test_ten_and_eleven_seconds_do_not_establish_a_match(self):
        for seconds in (10, 11):
            with self.subTest(seconds=seconds):
                ci = event()
                ci["workflow_run"]["created_at"] = f"2026-12-15T08:00:{seconds}Z"
                ci["workflow_run"]["run_started_at"] = ci["workflow_run"]["created_at"]
                self.assert_independent_in_any_order({
                    "/actions/runs/201)": (signal(), "feature/one", None),
                    "/actions/runs/101/attempts/1)": (ci, "feature/one", "success"),
                })

    def test_distinct_signal_runs_for_same_commit_are_not_redeliveries(self):
        ledger = Ledger()
        sync(signal(), ledger)
        sync(signal(202), ledger)
        self.assertEqual(len(rows(ledger)), 2)
        self.assert_no_write(ledger, signal())
        self.assert_no_write(ledger, signal(202))

    def test_signal_filters_ledger_and_writer(self):
        self.assert_no_write(Ledger(), signal(branch="wiki-ledger"), "ignored")
        writer = signal()
        writer["workflow_run"].update(name="Ledger sync", path=".github/workflows/ledger-sync.yml")
        self.assert_no_write(Ledger(), writer, "ignored")

    def test_canonical_result_edit_rejected_on_first_read_and_on_conflict(self):
        good = Ledger()
        sync(event(), good)
        edited = good.data.replace(b"[success]", b"[failure]", 1)
        self.assertNotEqual(edited, good.data)
        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                ledger = Ledger(good.data, competing=edited) if conflict else Ledger(edited)
                with self.assertRaises(LedgerError):
                    sync(event(run_id=102, sha=SECOND), ledger)
                self.assertEqual(len(ledger.writes), int(conflict))
                self.assertEqual(ledger.data, edited)

    def test_populated_section_requires_well_formed_digest_even_on_duplicate(self):
        good = Ledger()
        sync(event(), good)
        [digest] = [line for line in good.data.splitlines(keepends=True)
                    if re.search(rb"[0-9a-f]{64}", line)]
        generated = good.data.split(START + b"\n", 1)[1].split(digest, 1)[0]
        self.assertIn(hashlib.sha256(generated).hexdigest().encode(), digest)
        for replacement in (b"", re.sub(rb"[0-9a-f]{64}", b"broken", digest)):
            with self.subTest(replacement=replacement):
                damaged = good.data.replace(digest, replacement, 1)
                ledger = Ledger(damaged)
                with self.assertRaises(LedgerError):
                    sync(event(), ledger)
                self.assertEqual(ledger.writes, [])
                self.assertEqual(ledger.data, damaged)

    def test_manual_signal_and_ci_at_identical_times_remain_independent(self):
        self.assert_independent_in_any_order({
            "push 301": (dispatch(), "refs/heads/feature/one", None),
            "/actions/runs/201)": (signal(), "feature/one", None),
            "/actions/runs/101/attempts/1)": (event(), "feature/one", "success"),
        })

    def test_manual_push_and_ci_can_share_a_number_without_a_signal(self):
        self.assert_independent_in_any_order({
            "push 301": (dispatch(), "refs/heads/feature/one", None),
            "/actions/runs/301/attempts/1)": (event(run_id=301), "feature/one", "success"),
        })

    def test_same_named_tag_and_branch_retain_exact_manual_refs(self):
        ledger = Ledger(evidence=[push(), dict(push(push_id=302, ref="refs/tags/feature/one"), id="9002")])
        sync(dispatch(), ledger)
        sync(dispatch("302"), ledger)
        sync(event(), ledger)
        records = self.assert_records(ledger, {
            "push 301": ("refs/heads/feature/one", None),
            "push 302": ("refs/tags/feature/one", None),
            "/actions/runs/101/attempts/1)": ("feature/one", "success"),
        })
        for key in ("push 301", "push 302"):
            self.assertIn("2026-12-15T08:00:00Z", records[key])
        self.assert_no_write(ledger, dispatch("302"))

    def test_manual_tag_push_is_recorded_without_inventing_ci(self):
        ledger = Ledger(evidence=[push(ref="refs/tags/v1.2.3")])
        sync(dispatch(), ledger)
        [row] = rows(ledger)
        self.assertIn("v1.2.3", row)
        self.assertIn("no ci observed", row.lower())

    def assert_refused(self, payload, evidence):
        ledger = Ledger(evidence=evidence)
        try:
            result = sync(payload, ledger)
        except LedgerError:
            pass
        else:
            self.assertEqual(result, "ignored")
        self.assertEqual(ledger.writes, [])
        self.assertEqual(ledger.data, INITIAL)

    def test_manual_dispatch_needs_main_fixed_repo_and_positive_decimal_id(self):
        for bad in ("", "0", "-301", "+301", " 301", "301.0", "301\n", 301, None):
            with self.subTest(push_id=bad):
                self.assert_refused(dispatch(bad), [push()])
        for change in ({"ref": "refs/heads/feature/one"}, {"ref": "refs/tags/main"},
                       {"repository": {"full_name": "other/currierforge"}}, {"inputs": {}}):
            with self.subTest(change=change):
                self.assert_refused(dispatch() | change, [push()])

    def test_manual_catchup_refuses_missing_ambiguous_or_wrong_evidence(self):
        cases = [
            [], [push(push_id=302)], [push(), dict(push(head=SECOND), id="9002")],
            [dict(push(), type="CreateEvent")], [dict(push(), repo={"name": "other/currierforge"})],
            [dict(push(), created_at="2026-02-31T08:00:00Z")], [dict(push(), created_at="")],
            [push(ref="refs/pull/42/head")], [push(ref="refs/heads/wiki-ledger")],
            [push(head="0" * 40)], [push(head=FIRST[:-1])], [push(head="g" * 40)],
            [dict(push(), actor={"login": "github-actions[bot]"})],
        ]
        for index, evidence in enumerate(cases):
            with self.subTest(case=index):
                self.assert_refused(dispatch(), evidence)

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
