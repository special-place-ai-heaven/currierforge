"""Independent checks for the offline A0/A1 deployment fixtures."""

import base64
from contextlib import redirect_stdout
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).with_name("fixtures") / "v1.json"
ENVELOPE_MAX = 1_048_576
PAGE_MAX = 4_194_304
RETENTION_SECONDS = 2_592_000
MAX_POSITION = 9_007_199_254_740_991
RIGHT_SCOPE = {"relay_id": "r1", "project": "A", "device": "right", "generation": 1}


def wire(value):
    """Build expected bytes without using the serializer under test."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def delivery(payload, position, *, kind="message"):
    return {"position": position, "delivery_id": f"d{position}",
            "event_id": f"event-{position}", "kind": kind, "payload": payload}


def frame(entries, *, after=0, scope=RIGHT_SCOPE):
    last = entries[-1]["position"] if entries else after
    fields = [scope["relay_id"], scope["project"], scope["device"], scope["generation"], last]
    cursor = base64.urlsafe_b64encode(wire(fields)).rstrip(b"=").decode("ascii")
    return {"v": 1, "scope": scope, "after": after, "entries": entries, "cursor": cursor}


def child_env(scratch, store):
    env = {"BUS_DIR": str(store), "TMPDIR": str(scratch), "TMP": str(scratch),
           "TEMP": str(scratch)}
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    return env


class ScenarioTests(unittest.TestCase):
    def scenario(self, case, *, optimized=False):
        with tempfile.TemporaryDirectory() as scratch:
            # Any inherited-store access would be a test failure on disposable data.
            private = Path(scratch) / "private root"
            private.mkdir()
            store = private / "inherited store"
            store.mkdir()
            marker = store / "sentinel"
            marker.write_bytes(b"untouched")
            opts = ["-O"] if optimized else []
            proc = subprocess.run(
                [sys.executable, "-B", *opts, "-m", "tests.deployment.scenario", case],
                cwd=ROOT, env=child_env(private, store),
                check=False, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self.assertEqual(list(store.iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b"untouched")
            self.assertNotIn(str(store).encode(), proc.stdout + proc.stderr)
        return proc

    def result(self, proc, code):
        self.assertEqual(proc.returncode, code, proc.stderr or proc.stdout[:300])
        if code == 0:
            self.assertEqual(proc.stderr, b"")
        self.assertNotRegex(
            proc.stdout + proc.stderr,
            rb'MSG-\d{4}-|Traceback|[A-Za-z]:\\\\|"/(?:tmp|home|var|mnt)/',
        )
        result = json.loads(proc.stdout)
        self.assertIsInstance(result, dict)
        self.assertIsInstance(result["real"], dict)
        self.assertIsInstance(result["simulated"], dict)
        return result

    def test_a0_reports_local_observations_in_optimized_python(self):
        normal = self.scenario("A0")
        expected = self.result(normal, 0)
        self.assertEqual((expected["case"], expected["status"]), ("A0", "pass"))
        self.assertTrue(expected["real"])
        self.assertEqual(expected["simulated"], {})
        self.assertEqual(self.scenario("A0", optimized=True).stdout, normal.stdout)

    def test_a1_includes_a0_and_reports_simulation_separately(self):
        a1 = self.result(self.scenario("A1"), 0)
        a0 = self.result(self.scenario("A0"), 0)
        self.assertEqual((a1["case"], a1["status"]), ("A1", "pass"))
        self.assertEqual({key: a1["real"][key] for key in a0["real"]}, a0["real"])
        self.assertIs(a1["real"]["portable_headers_exact"], True)
        self.assertIs(a1["real"]["debian_labels_match"], True)
        self.assertIs(a1["real"]["max_envelope_exact"], True)
        task = json.loads(FIXTURE.read_bytes())["task"]
        empty_body = dict(task, request_id="max-envelope", body_b64="")
        body_size = (ENVELOPE_MAX - len(wire(empty_body))) // 4 * 3
        start = b"\xef\xbb\xbf" + base64.b64decode(task["body_b64"]).removesuffix(b"\n")
        observed_body = start.ljust(body_size - 1, b"x") + b"\n"
        self.assertEqual(a1["real"]["max_envelope_body_sha256"],
                         hashlib.sha256(observed_body).hexdigest())
        sim = a1["simulated"]
        self.assertEqual(sim["retired_key_after_restore"], "stale")
        self.assertEqual(
            sim["authority_and_provenance"],
            {"atomic_fanout": "forbidden", "revoked": ["forbidden"] * 4,
             "reassigned": ["forbidden"] * 4,
             "cross_project": ["forbidden"] * 4, "wrong_actor": ["forbidden"] * 4,
             "revoked_predecessor": ["forbidden"] * 3, "denied_page_tail": ["forbidden"] * 2,
             "missing_parent": ["missing_parent", "gap", 0],
             "forbidden_parent": ["forbidden", "gap", 0],
             "receipt_intent": ["local", "suppressed", "receipt_applied", "suppressed"]},
        )
        intact = {"history": "intact", "original_key": True, "mapping": True, "rolled_back": False}
        for age, evidence, verdict in (
            (RETENTION_SECONDS, intact, "resume"),
            (RETENTION_SECONDS - 1, dict(intact, history="incomplete"), "reconcile"),
            (RETENTION_SECONDS - 1, dict(intact, history="revoked"), "reconcile"),
            (RETENTION_SECONDS - 1, dict(intact, original_key=False), "reconcile"),
            (RETENTION_SECONDS - 1, dict(intact, mapping=False), "reconcile"),
            (RETENTION_SECONDS - 1, dict(intact, rolled_back=True), "replay_pending"),
            (RETENTION_SECONDS + 1, dict(intact, rolled_back=True), "reconcile"),
        ):
            self.assertIn([age, evidence, verdict], sim["restore_boundaries"])
        self.assertEqual(sim["state"]["pending_after_all_done"], [])
        encoded_body = json.loads(FIXTURE.read_bytes())["task"]["body_b64"]
        body = base64.b64decode(encoded_body)
        self.assertNotIn(wire(body.decode("utf-8")), wire(a1))
        self.assertNotIn(encoded_body.encode("ascii"), wire(a1))

    def test_invalid_case_has_structured_failure(self):
        result = self.result(self.scenario("A2"), 2)
        self.assertEqual(result["status"], "invalid")


class ContractTests(unittest.TestCase):
    def setUp(self):
        from tests.deployment import contract

        self.contract = contract
        self.fixture = json.loads(FIXTURE.read_bytes())
        self.task = self.fixture["task"]

    def sized_task(self, size, request_id, **metadata):
        # A whole group contributes four base64 bytes. Pad up to three bytes in
        # the thread, keeping all metadata well below its individual limit.
        task = dict(self.task, request_id=request_id, body_b64="", thread="démo")
        task.update(metadata)
        groups, padding = divmod(size - len(wire(task)), 4)
        start = "\ufeffcafé / cafe\u0301 / 🧪\r\n===\r\n".encode("utf-8")
        body = start.ljust(groups * 3 - 1, b"x") + b"\n"
        task["body_b64"] = base64.b64encode(body).decode("ascii")
        task["thread"] += "x" * padding
        self.assertEqual(len(wire(task)), size)
        return task

    def test_task_fixture_uses_canonical_utf8_and_preserves_exact_body(self):
        self.assertEqual(
            {key: value for key, value in self.task.items() if key != "body_b64"},
            {"v": 1, "project": "A", "sender": "LEAD", "to": ["BUILDER"],
             "type": "TASK", "thread": "demo", "priority": "normal",
             "status": "OPEN", "parent": None, "request_id": "task-1"},
        )
        raw = wire(self.task)
        self.assertEqual(self.contract.canonical(self.task), raw)
        self.assertEqual(self.contract.decode_envelope(raw), self.task)
        body = base64.b64decode(self.task["body_b64"], validate=True)
        self.assertEqual(body, "Check café ☕\r\n===\r\nKeep the final LF\n".encode("utf-8"))
        self.assertEqual(base64.b64encode(body).decode("ascii"), self.task["body_b64"])
        value = {"z": "démo", "a": 1}
        self.assertEqual(self.contract.canonical(value), b'{"a":1,"z":"d\xc3\xa9mo"}')
        unicode_thread = dict(self.task, thread="démo")
        self.assertEqual(self.contract.decode_envelope(wire(unicode_thread)), unicode_thread)

    def test_decoder_rejects_invalid_wire_and_shape(self):
        raw = wire(self.task)
        cases = {
            "whitespace": raw + b"\n",
            "unsorted": b'{"v":1,' + raw[1:].removesuffix(b',"v":1}') + b'}',
            "duplicate field": raw.replace(b'{"body_b64":', b'{"v":1,"body_b64":', 1),
            "wrong encoding": raw.replace(b'"demo"', b'"\xff"'),
            "escaped unicode": raw.replace(b'"demo"', b'"d\\u00e9mo"'),
            "unknown field": wire(dict(self.task, extra="unknown")),
            "missing field": wire({k: v for k, v in self.task.items() if k != "parent"}),
            "unsupported version": wire(dict(self.task, v=2)),
            "boolean version": wire(dict(self.task, v=True)),
            "scalar audience": wire(dict(self.task, to="BUILDER")),
            "numeric parent": wire(dict(self.task, parent=1)),
            "empty body": wire(dict(self.task, body_b64="")),
            "malformed base64": wire(dict(self.task, body_b64="Zg?=")),
            "unpadded base64": wire(dict(self.task, body_b64="Zg")),
            "nonzero padding bits": wire(dict(self.task, body_b64="Zh==")),
            "invalid UTF-8 body bytes": wire(dict(self.task, body_b64="/w==")),
        }
        for label, payload in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    self.contract.decode_envelope(payload)

    def test_envelope_limit_counts_canonical_utf8_bytes(self):
        for size in (ENVELOPE_MAX - 1, ENVELOPE_MAX, ENVELOPE_MAX + 1):
            with self.subTest(size=size):
                task = self.sized_task(size, "envelope-size")
                raw = wire(task)
                if size <= ENVELOPE_MAX:
                    self.assertEqual(self.contract.decode_envelope(raw), task)
                else:
                    with self.assertRaises(ValueError):
                        self.contract.decode_envelope(raw)

    def core(self, root, *args, expected=0):
        argv = [sys.executable, "-IB", str(ROOT / "currierforge.py"), *args]
        self.contract.check_argv(argv)
        result = subprocess.run(
            argv, cwd=root, env=dict(child_env(root, root / "test store"),
                                     HOME=str(root), USERPROFILE=str(root)),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        return result

    def test_core_inline_and_file_share_exact_request_identity(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            path = root / "original body.txt"
            for index, suffix in enumerate(("", "\n", "\n\n")):
                body = "café / cafe\u0301 / 🧪\r\nsecond" + suffix
                path.write_bytes(body.encode("utf-8"))
                for first_file in (False, True):
                    with self.subTest(final_lfs=index, first_file=first_file):
                        post = ("post", "--from=LEAD", "--to=BUILDER", "--type=TASK",
                                "--thread=bytes", f"--request-id=bytes-{index}-{int(first_file)}")
                        inline = ("--body", body)
                        file = ("--body-file", str(path))
                        first, retry = (file, inline) if first_file else (inline, file)
                        mid = self.core(root, *post, *first).stdout
                        self.assertRegex(mid, rb"^MSG-[^\s]+\n$")
                        self.assertEqual(self.core(root, *post, *retry).stdout, mid)
                        conflict = self.core(root, *post, "--body", body + "\n", expected=1)
                        self.assertIn(b"request ID conflicts", conflict.stderr)
                        raw = self.core(root, "fetch", mid.strip().decode("ascii"),
                                        "--to=BUILDER", "--raw").stdout
                        self.assertEqual(raw.partition(b"\n---\n")[2], body.encode("utf-8") + b"\n===\n")

    def test_exact_maximum_envelope_roundtrips_via_core_in_paths_with_spaces(self):
        task = self.sized_task(ENVELOPE_MAX, "max-envelope-independent")
        raw = wire(task)
        self.assertEqual(self.contract.decode_envelope(raw), task)
        body = base64.b64decode(task["body_b64"])
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / "independent task"
            root.mkdir()
            body_file = root / "exact body.txt"
            body_file.write_bytes(body)

            post = ("post", "--from=LEAD", "--to=BUILDER", "--type=TASK",
                    f'--thread={task["thread"]}', f'--request-id={task["request_id"]}',
                    "--body-file", str(body_file))
            first = self.core(root, *post).stdout
            self.assertRegex(first, rb"^MSG-[^\s]+\n$")
            self.assertEqual(self.core(root, *post).stdout, first)
            fetched = self.core(root, "fetch", first.strip().decode("ascii"), "--to=BUILDER", "--raw").stdout
            self.assertIn(f'THREAD: {task["thread"]}\n'.encode("utf-8"), fetched)
            self.assertEqual(fetched.partition(b"\n---\n")[2], body + b"\n===\n")

    def test_wire_rejects_nonportable_labels_headers_and_reply_shapes(self):
        labels = ("con", "CON", "LPT1", "LEAD. ", "LEAD/OTHER", "LEAD,PEER",
                  "@ALL", " LEAD", "LEAD\u200b", "lead")
        for label in labels:
            for change in ({"project": label}, {"sender": label}, {"to": [label]}):
                with self.subTest(change=change):
                    with self.assertRaises(ValueError):
                        self.contract.decode_envelope(wire(dict(self.task, **change)))
        for change in (
            {"thread": "demo "}, {"thread": "demo\u2028next"}, {"request_id": "task\t1"},
            {"request_id": "task\u200d1"}, {"type": "ANSWER", "parent": " task"},
            {"type": "ANSWER"}, {"type": "QUESTION", "to": ["BUILDER", "PEER"]},
        ):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    self.contract.decode_envelope(wire(dict(self.task, **change)))

    def test_numeric_wire_bounds_and_unicode_bytes_without_normalization(self):
        project = "P" * 64
        sender = "S" * 64
        audience = [f"R{i:02}" + "X" * 61 for i in range(16)]
        thread = "🧪" * 128
        identifier = "é" * 64
        event = dict(self.task, project=project, sender=sender, to=audience,
                     thread=thread, request_id=identifier, parent=identifier, type="ANSWER")
        self.assertEqual(self.contract.decode_envelope(wire(event)), event)
        for change in (
            {"project": project + "X"}, {"sender": sender + "X"},
            {"to": [audience[0] + "X"]}, {"to": [*audience, "EXTRA"]},
            {"thread": thread + "x"}, {"request_id": identifier + "x"},
            {"parent": identifier + "x"},
        ):
            with self.subTest(field=next(iter(change))):
                with self.assertRaises(ValueError):
                    self.contract.decode_envelope(wire(dict(event, **change)))

        nfc = dict(self.task, thread="café 🧪")
        nfd = dict(self.task, thread="cafe\u0301 🧪")
        self.assertNotEqual(wire(nfc), wire(nfd))
        for value in (nfc, nfd):
            self.assertEqual(self.contract.decode_envelope(wire(value)), value)
            with self.assertRaises(ValueError):
                self.contract.decode_envelope(b"\xef\xbb\xbf" + wire(value))
        self.assertEqual(
            self.contract.retry_result(nfc, nfd, confirmed_at=None, now=0), "conflict",
        )

    def test_complete_windows_argv_limit_counts_quoting_surrogates_and_nul(self):
        command = [r"C:\Program Files\Python\python.exe", "-IB",
                   r"C:\private root\currierforge.py", "post", "--from=LEAD",
                   "--to=BUILDER", '--thread=🧪 "quoted" ', "--body-file",
                   r"C:\private root\message.txt"]

        def units(argv):
            return len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 + 1

        baseline = [*command, "--request-id="]
        padding = "x" * (8192 - units(baseline))
        exact = [*command, "--request-id=" + padding]
        self.assertEqual(units(exact), 8192)
        self.assertIsNone(self.contract.check_argv(exact))
        self.assertIsNone(self.contract.check_argv([*command, exact[-1][:-1]]))
        for over in (exact[-1] + "x", exact[-1][:-1] + "🧪"):
            self.assertEqual(units([*command, over]), 8193)
            with self.assertRaises(ValueError):
                self.contract.check_argv([*command, over])

    def test_page_limits_count_and_keep_original_order(self):
        events = [delivery(dict(self.task, request_id=f"task-{i}"), i) for i in range(1, 202)]
        self.assertEqual(self.contract.page_limit(), 50)
        self.assertEqual(self.contract.page_prefix(events), events[:50])
        self.assertEqual(self.contract.page_prefix([]), [])
        for limit in (1, 200):
            with self.subTest(limit=limit):
                self.assertEqual(self.contract.page_limit(limit), limit)
                self.assertEqual(self.contract.page_prefix(events, limit=limit), events[:limit])
        raw = wire(frame(events[:1]))
        for bad in (0, 201, True, 1.0, "50", None, ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.contract.page_limit(bad)
                with self.assertRaises(ValueError):
                    self.contract.page_prefix(events, limit=bad)
                with self.assertRaises(ValueError):
                    self.contract.decode_page(raw, scope=RIGHT_SCOPE, after=0, limit=bad)

    def test_page_limit_includes_framing_and_stops_before_first_excluded_event(self):
        # The last entry crosses a digit boundary for both its position and cursor.
        after = 96
        prefix = [delivery(self.sized_task(ENVELOPE_MAX, f"page-{n}"), n)
                  for n in range(97, 100)]
        large = delivery(self.sized_task(ENVELOPE_MAX, "page-100"), 100)
        excess = len(wire(frame([*prefix, large], after=after))) - PAGE_MAX
        self.assertGreater(excess, 0)
        last = delivery(self.sized_task(ENVELOPE_MAX - excess, "page-100"), 100)
        exact = [*prefix, last]
        expected_wire = wire(frame(exact, after=after))
        self.assertEqual(len(expected_wire), PAGE_MAX)
        self.assertEqual(self.contract.page_bytes(exact, after=after), expected_wire)
        self.assertEqual(self.contract.page_prefix(exact, after=after), exact)

        over = dict(last, payload=dict(last["payload"], thread=last["payload"]["thread"] + "x"))
        small = delivery(self.task, 101)
        events = [*prefix, over, small]
        self.assertEqual(len(wire(frame(events[:4], after=after))), PAGE_MAX + 1)
        self.assertLess(len(wire(frame([*prefix, small], after=after))), PAGE_MAX)
        first = self.contract.page_prefix(events, after=after)
        self.assertEqual(first, prefix)
        following = self.contract.page_prefix(events[len(first):], after=first[-1]["position"])
        self.assertEqual(first + following, events)
        self.assertEqual(
            self.contract.decode_page(expected_wire, scope=RIGHT_SCOPE, after=after),
            frame(exact, after=after),
        )
        with self.assertRaises(ValueError):
            self.contract.decode_page(wire(frame(events[:4], after=after)),
                                      scope=RIGHT_SCOPE, after=after)

    def test_full_empty_and_left_receipt_pages_match_independent_frame(self):
        for name, vector in self.fixture["pages"].items():
            with self.subTest(vector=name):
                entries, after, scope = (vector[key] for key in ("entries", "after", "scope"))
                self.assertEqual(vector, frame(entries, after=after, scope=scope))
                self.assertEqual(self.contract.page_bytes(entries, after=after, scope=scope),
                                 wire(vector))
                self.assertEqual(self.contract.page_prefix(entries, after=after, scope=scope),
                                 entries)
        empty = self.fixture["pages"]["empty"]
        self.assertEqual((empty["after"], empty["entries"]), (99, []))
        receipt = self.fixture["pages"]["receipt"]
        self.assertEqual(receipt["scope"]["device"], "left")
        self.assertEqual(receipt["entries"][0]["kind"], "receipt")
        self.assertEqual(receipt["entries"][0]["payload"], self.fixture["receipts"]["seen"])

    def test_mixed_page_and_maximum_scope_entry_have_exact_canonical_bytes(self):
        left = dict(RIGHT_SCOPE, device="left")
        mixed = [delivery(self.fixture["answer"], 7),
                 delivery(self.fixture["receipts"]["done"], 8, kind="receipt")]
        self.assertEqual(self.contract.page_prefix(mixed, after=6, scope=left), mixed)
        self.assertEqual(self.contract.page_bytes(mixed, after=6, scope=left),
                         wire(frame(mixed, after=6, scope=left)))
        scope = {"relay_id": "🧪" * 32, "project": "P" * 64,
                 "device": "é" * 64, "generation": MAX_POSITION}
        task = self.sized_task(ENVELOPE_MAX, "R" * 128, project=scope["project"])
        self.assertEqual(len(wire(task)), ENVELOPE_MAX)
        entry = dict(delivery(task, MAX_POSITION), delivery_id="D" * 128, event_id="E" * 128)
        after = MAX_POSITION - 1
        expected = frame([entry], after=after, scope=scope)
        response = wire(expected)
        self.assertLessEqual(len(response), PAGE_MAX)
        self.assertLessEqual(len(expected["cursor"]), 1024)
        self.assertEqual(self.contract.page_prefix([entry], after=after, scope=scope), [entry])
        self.assertEqual(self.contract.page_bytes([entry], after=after, scope=scope), response)
        self.assertEqual(self.contract.cursor_position(expected["cursor"], scope=scope),
                         MAX_POSITION)
        self.assertEqual(self.contract.page_prefix([], after=MAX_POSITION, scope=scope), [])
        for invalid_after, invalid_scope, invalid_entry in (
            (MAX_POSITION, scope, dict(entry, position=MAX_POSITION + 1)),
            (MAX_POSITION + 1, scope, entry),
            (-1, scope, entry), (False, scope, entry), (float(after), scope, entry),
            (after, dict(scope, generation=0), entry),
            (after, dict(scope, generation=MAX_POSITION + 1), entry),
            (after, dict(scope, device=scope["device"] + "x"), entry),
            (after, dict(scope, relay_id=scope["relay_id"] + "x"), entry),
            (after, scope, dict(entry, event_id=entry["event_id"] + "x")),
            (after, scope, dict(entry, delivery_id=entry["delivery_id"] + "x")),
        ):
            with self.assertRaises(ValueError):
                self.contract.page_prefix([invalid_entry], after=invalid_after, scope=invalid_scope)
        with self.assertRaises(ValueError):
            self.contract.cursor_position("A" * 1025)

    def test_invalid_page_entries_reject_a_gap_duplicate_or_wrong_payload(self):
        first = delivery(self.task, 1)
        next_entry = delivery(self.task, 2)
        receipt = self.fixture["receipts"]["seen"]
        for label, entries in {
            "wrong payload type": [dict(first, payload=dict(self.task, v=True)), next_entry],
            "oversize first": [delivery(self.sized_task(ENVELOPE_MAX + 1, "oversize"), 1)],
            "foreign project": [dict(first, payload=dict(self.task, project="B"))],
            "wrong first position": [next_entry],
            "boolean position": [dict(first, position=True)],
            "missing second position": [first, delivery(self.task, 3)],
            "duplicate delivery": [first, dict(next_entry, delivery_id=first["delivery_id"])],
            "duplicate event": [first, dict(next_entry, event_id=first["event_id"])],
            "bad receipt": [delivery(dict(receipt, action="OPEN"), 1, kind="receipt")],
            "message tagged receipt": [delivery(self.task, 1, kind="receipt")],
        }.items():
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    self.contract.page_prefix(entries)
        for scope in (dict(RIGHT_SCOPE, generation=True), dict(RIGHT_SCOPE, extra="field")):
            with self.subTest(scope=scope):
                with self.assertRaises(ValueError):
                    self.contract.page_prefix([first], scope=scope)

    def test_cursor_binds_scope_and_reset_keeps_unconfirmed_delivery_identity(self):
        run = self.new_run()
        for event in ("task", "next_task"):
            self.assertEqual(run.queue("LEAD", event), "queued")
        self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
        self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
        self.assertEqual(run.confirm("BUILDER", "next_task", 11), "gap")
        scope, after, entries = run.page("BUILDER")
        self.assertEqual((after, [event["event_id"] for event in entries]), (1, ["next_task"]))
        cursor = frame(entries, after=after, scope=scope)["cursor"]
        self.assertEqual(self.contract.cursor_position(cursor, scope=scope), 2)
        for change in ({"relay_id": "r2"}, {"project": "B"}, {"device": "left"},
                       {"generation": 2}):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    self.contract.cursor_position(cursor, scope=dict(scope, **change))
        self.assertEqual(run.save_cursor("BUILDER"), "saved")
        self.assertEqual(run.restart(), "restored")
        self.assertEqual(run.reset_generation("BUILDER"), "reset")
        self.assertEqual(run.check_saved_cursor("BUILDER"), "stale_cursor")
        reset_scope, safe_after, resumed = run.page("BUILDER")
        self.assertEqual(reset_scope["generation"], scope["generation"] + 1)
        self.assertEqual((safe_after, resumed), (after, entries))
        self.assertEqual(run.deliver("BUILDER", "next_task"), "inserted")
        self.assertEqual(run.confirm("BUILDER", "next_task", 12), "confirmed")
        self.assertEqual(run.page("BUILDER")[1:], (2, []))

    def new_run(self):
        from tests.deployment.scenario import FixtureRun

        fixture = deepcopy(self.fixture)
        messages = {name: fixture[name] for name in
                    ("task", "next_task", "multi_task", "answer")}
        return FixtureRun(messages, fixture["receipts"], fixture["routing"])

    def test_page_denies_inactive_assignment_or_different_principal_without_leaking(self):
        run = self.new_run()
        for event in ("task", "next_task"):
            self.assertEqual(run.queue("LEAD", event), "queued")
        self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
        self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
        normal_page = run.page("BUILDER")
        self.assertEqual(normal_page[1], 1)
        self.assertEqual([entry["payload"] for entry in normal_page[2]],
                         [self.fixture["next_task"]])

        registrations = run.state["registrations"]
        devices = run.routes["devices"]
        devices["A"]["PEER"] = ["right"]
        devices["B"]["BUILDER"] = ["right"]
        for label, registration in (
            ("revoked", None),
            ("reassigned", ["A", "replacement", "BUILDER"]),
            ("different actor on original device", ["A", "right", "PEER"]),
            ("different project on original device", ["B", "right", "BUILDER"]),
        ):
            with self.subTest(case=label):
                devices["A"]["BUILDER"] = ["replacement" if label == "reassigned" else "right"]
                if registration is None:
                    registrations.pop("BUILDER")
                else:
                    registrations["BUILDER"] = registration
                    self.assertEqual(self.contract.registered_principal(registration, run.routes),
                                     (registration[0], registration[2]))
                before = wire(run.state)
                try:
                    with self.assertRaises(PermissionError) as denial:
                        run.page("BUILDER")
                    self.assertIn(str(denial.exception), ("", "forbidden"))
                finally:
                    self.assertEqual(run.state["confirmed"]["BUILDER"], 1)
                    self.assertEqual(wire(run.state), before)
                    registrations["BUILDER"] = ["A", "right", "BUILDER"]

        self.assertEqual(run.page("BUILDER"), normal_page)

    def test_queue_and_receipts_use_the_registered_principal(self):
        run = self.new_run()
        # B has identical labels and a valid edge, but the submitting device is from A.
        run.messages["foreign"] = dict(self.task, project="B", request_id="foreign")
        self.assertEqual(run.queue("LEAD", "foreign"), "forbidden")
        registrations = run.state["registrations"]
        registrations["LEAD"] = ["A", "right", "LEAD"]
        self.assertEqual(run.queue("LEAD", "multi_task"), "forbidden")
        self.assertEqual(run.page("BUILDER")[1:], (0, []))
        registrations["LEAD"] = ["A", "left", "LEAD"]
        self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
        self.assertEqual(run.deliver("BUILDER", "multi_task"), "inserted")
        registrations["BUILDER"] = ["A", "left", "BUILDER"]
        self.assertEqual(run.receipt("BUILDER", "done"), "forbidden")
        self.assertEqual(run.page("LEAD")[1:], (0, []))
        registrations["BUILDER"] = ["A", "right", "BUILDER"]
        self.assertEqual(run.receipt("BUILDER", "done"), "recorded")
        self.assertEqual(run.receipt("BUILDER", "done"), "replay")
        _, _, entries = run.page("LEAD")
        self.assertEqual([(entry["kind"], entry["payload"]) for entry in entries],
                         [("receipt", self.fixture["receipts"]["done"])])

    def test_only_final_confirmation_starts_retention_and_replay_cannot_extend_it(self):
        run = self.new_run()
        event = "multi_task"
        self.assertEqual(run.queue("LEAD", event), "queued")
        self.assertEqual(run.deliver("BUILDER", event), "inserted")
        self.assertEqual(run.confirm("BUILDER", event, 10), "confirmed")
        final = 10 + RETENTION_SECONDS + 1
        self.assertEqual(run.retention(event, final), "replay")
        self.assertEqual(run.deliver("PEER", event), "inserted")
        self.assertEqual(run.confirm("PEER", event, final), "confirmed")
        self.assertEqual(run.restart(), "restored")
        self.assertEqual(run.confirm("PEER", event, final + RETENTION_SECONDS), "replay")
        self.assertEqual(run.retention(event, final + RETENTION_SECONDS), "replay")
        self.assertEqual(run.retention(event, final + RETENTION_SECONDS + 1), "stale")

    def test_confirmation_is_scoped_cumulative_and_denial_precedes_scope(self):
        record = {"v": 1, "scope": RIGHT_SCOPE, "through": 5}
        self.assertEqual(self.contract.canonical(record), wire(record))
        stale = dict(record, scope=dict(RIGHT_SCOPE, generation=2))
        for value, confirmed, applied, active, expected in (
            (record, 3, 5, True, "confirmed"),
            (record, 5, 6, True, "replay"),
            (record, 6, 6, True, "replay"),
            (record, 3, 4, True, "gap"),
            (stale, 5, 6, True, "stale"),
            (stale, 5, 6, False, "forbidden"),
            (record, 3, 5, False, "forbidden"),
            (dict(record, through=MAX_POSITION), 0, MAX_POSITION, True, "confirmed"),
        ):
            with self.subTest(value=value, confirmed=confirmed, active=active):
                self.assertEqual(
                    self.contract.confirm_result(value, scope=RIGHT_SCOPE, confirmed=confirmed,
                                                 applied=applied, active=active), expected,
                )
        for changes in ({"v": True}, {"through": True}, {"through": 0}, {"through": 5.0},
                        {"through": MAX_POSITION + 1}, {"cursor": "fake-authority"}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    self.contract.confirm_result(dict(record, **changes), scope=RIGHT_SCOPE,
                                                 confirmed=3, applied=5)

    def test_public_errors_cannot_include_payload_or_details(self):
        for error in ("forbidden", "stale", "gap", "conflict", "invalid", "reconcile"):
            record = {"v": 1, "error": error}
            self.assertEqual(self.contract.decode_error(wire(record)), record)
        for extra in ({"details": "private"}, {"payload": self.task}, {"error": "private"}):
            with self.assertRaises(ValueError):
                self.contract.decode_error(wire({"v": 1, "error": "forbidden", **extra}))

    def test_partial_fanout_denial_and_missing_parent_preserve_the_safe_position(self):
        run = self.new_run()
        run.messages["unroutable"] = dict(self.task, to=["BUILDER", "UNKNOWN"])
        self.assertEqual(run.queue("LEAD", "unroutable"), "unknown_route")
        self.assertEqual(run.page("BUILDER")[1:], (0, []))
        self.assertEqual(run.queue("BUILDER", "answer"), "forbidden")
        self.assertEqual(run.queue("LEAD", "task"), "queued")
        self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
        self.assertEqual(run.queue("BUILDER", "answer"), "queued")
        # A restored client lacking its original local mapping must hold the reply.
        del run.state["local"]["LEAD"]["task"]
        self.assertEqual(run.restart(), "restored")
        self.assertEqual(run.deliver("LEAD", "answer"), "missing_parent")
        self.assertEqual(run.confirm("LEAD", "answer", 10), "gap")
        _, after, waiting = run.page("LEAD")
        self.assertEqual(after, 0)
        self.assertEqual([entry["event_id"] for entry in waiting], ["answer"])

    def test_retry_uses_project_sender_and_request_key_before_expiry(self):
        changed = dict(self.task, thread="changed")
        confirmed_at = 1_700_000_000
        for key, value in (("project", "B"), ("sender", "OTHER"), ("request_id", "task-2")):
            with self.subTest(key=key):
                self.assertEqual(
                    self.contract.retry_result(self.task, dict(changed, **{key: value}),
                                               confirmed_at=confirmed_at, now=confirmed_at),
                    "new",
                )
        for confirmation, now in (
            (None, confirmed_at + 2 * RETENTION_SECONDS),
            (confirmed_at, confirmed_at + RETENTION_SECONDS - 1),
            (confirmed_at, confirmed_at + RETENTION_SECONDS),
            (confirmed_at, confirmed_at + RETENTION_SECONDS + 1),
        ):
            stale = confirmation is not None and now - confirmation > RETENTION_SECONDS
            with self.subTest(confirmed_at=confirmation, now=now):
                for candidate, expected in (
                    (self.task, "stale" if stale else "replay"),
                    (changed, "stale" if stale else "conflict"),
                ):
                    self.assertEqual(
                        self.contract.retry_result(self.task, candidate,
                                                   confirmed_at=confirmation, now=now),
                        expected,
                    )

    def test_queue_retries_use_original_identity_and_immutable_received_bytes(self):
        for label, alias, mutation, verdict in (
            ("same key and bytes", "alias", {}, "replay"),
            ("same key different bytes", "alias", {"body_b64": "eA=="}, "conflict"),
            ("changed same symbol", "task", {"body_b64": "eA=="}, "conflict"),
        ):
            with self.subTest(case=label):
                run = self.new_run()
                self.assertEqual(run.queue("LEAD", "task"), "queued")
                _, _, original_page = run.page("BUILDER")
                original_wire = wire(original_page)
                self.assertEqual(run.restart(), "restored")
                before = wire(run.state)
                run.messages[alias] = dict(self.task, **mutation)
                self.assertEqual(run.queue("LEAD", alias), verdict)
                self.assertEqual(wire(run.state), before)
                self.assertEqual(wire(run.page("BUILDER")[2]), original_wire)
                self.assertEqual(run.queue("LEAD", "next_task"), "queued")
                self.assertEqual([entry["event_id"] for entry in run.page("BUILDER")[2]],
                                 ["task", "next_task"])

    def test_queue_retry_cutoff_and_uncertain_clock_keep_final_confirmation(self):
        run = self.new_run()
        run.messages["alias"] = dict(self.task)
        run.messages["changed"] = dict(self.task, body_b64="eA==")
        self.assertEqual(run.queue("LEAD", "task"), "queued")
        pending = wire(run.state)
        self.assertEqual(run.queue("LEAD", "alias", now=2 * RETENTION_SECONDS), "replay")
        self.assertEqual(run.queue("LEAD", "alias", now=None), "reconcile")
        self.assertEqual(wire(run.state), pending)
        self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
        self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
        self.assertEqual(run.restart(), "restored")
        for now, alias, expected in (
            (9, "alias", "reconcile"), (None, "alias", "reconcile"),
            (10 + RETENTION_SECONDS - 1, "alias", "replay"),
            (10 + RETENTION_SECONDS, "alias", "replay"),
            (10 + RETENTION_SECONDS, "changed", "conflict"),
            (11 + RETENTION_SECONDS, "alias", "stale"),
            (11 + RETENTION_SECONDS, "changed", "stale"),
        ):
            with self.subTest(now=now, alias=alias):
                before = wire(run.state)
                self.assertEqual(run.queue("LEAD", alias, now=now), expected)
                self.assertEqual(wire(run.state), before)
                self.assertEqual(run.state["confirmed_at"]["task"], 10)

    def test_uncertain_or_backwards_retry_clock_requires_reconciliation(self):
        for confirmed_at, now in ((10, 9), (10, None), (None, None)):
            with self.subTest(confirmed_at=confirmed_at, now=now):
                changed = dict(self.task, body_b64="eA==")
                self.assertEqual(self.contract.retry_result(
                    self.task, self.task, confirmed_at=confirmed_at, now=now), "reconcile")
                self.assertEqual(self.contract.retry_result(
                    self.task, changed, confirmed_at=confirmed_at, now=now), "reconcile")
        self.assertEqual(self.contract.retry_result(
            self.task, self.task, confirmed_at=10, now=10), "replay")
        self.assertEqual(self.contract.retry_result(
            self.task, dict(self.task, request_id="other"), confirmed_at=10, now=None), "new")

    def test_withdrawn_edge_denies_page_apply_confirm_and_new_reply(self):
        for operation, preapplied in (("page", False), ("apply", False),
                                      ("confirm", True), ("reply", True)):
            with self.subTest(operation=operation):
                run = self.new_run()
                self.assertEqual(run.queue("LEAD", "task"), "queued")
                self.assertEqual([entry["event_id"] for entry in run.page("BUILDER")[2]],
                                 ["task"])
                if preapplied:
                    self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
                run.routes["edges"]["A"].remove(["LEAD", "BUILDER", "TASK"])
                before = wire(run.state)
                if operation == "page":
                    with self.assertRaisesRegex(PermissionError, "^forbidden$"):
                        run.page("BUILDER")
                elif operation == "apply":
                    self.assertEqual(run.deliver("BUILDER", "task"), "forbidden")
                elif operation == "confirm":
                    self.assertEqual(run.confirm("BUILDER", "task", 10), "forbidden")
                else:
                    self.assertEqual(run.queue("BUILDER", "answer"), "forbidden")
                self.assertEqual(wire(run.state), before)

    def test_original_sender_reassignment_denies_pending_and_new_returns(self):
        for operation in ("pending receipt", "pending answer", "new receipt", "new answer"):
            with self.subTest(operation=operation):
                run = self.new_run()
                is_answer = operation.endswith("answer")
                pending = operation.startswith("pending")
                target = "task" if is_answer else "multi_task"
                returned = "answer" if is_answer else "done"
                self.assertEqual(run.routes["registrations"]["LEAD"],
                                 self.fixture["routing"]["registrations"]["LEAD"])
                self.assertEqual(run.state["registrations"]["LEAD"],
                                 self.fixture["routing"]["registrations"]["LEAD"])
                self.assertEqual(run.queue("LEAD", target), "queued")
                self.assertEqual(run.deliver("BUILDER", target), "inserted")
                if pending:
                    if is_answer:
                        self.assertEqual(run.queue("BUILDER", returned), "queued")
                    else:
                        self.assertEqual(run.receipt("BUILDER", returned), "recorded")
                    self.assertEqual([entry["event_id"] for entry in run.page("LEAD")[2]],
                                     [returned])
                replacement = ["A", "replacement", "LEAD"]
                run.routes["devices"]["A"]["LEAD"] = ["replacement"]
                run.routes["registrations"]["LEAD"] = replacement
                run.state["registrations"]["LEAD"] = replacement
                self.assertEqual(run.principal("LEAD"), ("A", "LEAD"))
                before = wire(run.state)
                if pending:
                    with self.assertRaisesRegex(PermissionError, "^forbidden$"):
                        run.page("LEAD")
                    self.assertEqual(run.deliver("LEAD", returned), "forbidden")
                    self.assertEqual(run.confirm("LEAD", returned, 10), "forbidden")
                elif is_answer:
                    self.assertEqual(run.queue("BUILDER", "answer"), "forbidden")
                else:
                    self.assertEqual(run.receipt("BUILDER", "done"), "forbidden")
                self.assertEqual(wire(run.state), before)

    def queued_returns(self):
        run = self.new_run()
        self.assertEqual(run.queue("LEAD", "task"), "queued")
        self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
        self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
        self.assertEqual(run.queue("BUILDER", "answer"), "queued")
        self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
        self.assertEqual(run.deliver("BUILDER", "multi_task"), "inserted")
        self.assertEqual(run.receipt("BUILDER", "done"), "recorded")
        return run

    def test_return_requires_exact_restored_parent_and_holds_successor(self):
        for parent, event, success in (("task", "answer", "linked"),
                                       ("multi_task", "done", "receipt_applied")):
            for field in ("id", "origin", "digest", "missing", None):
                with self.subTest(event=event, field=field):
                    run = self.queued_returns()
                    if event == "done":
                        self.assertEqual(run.deliver("LEAD", "answer"), "linked")
                        self.assertEqual(run.confirm("LEAD", "answer", 12), "confirmed")
                        self.assertEqual(run.receipt("BUILDER", "peer_done"), "forbidden")
                        self.assertEqual(run.deliver("PEER", "multi_task"), "inserted")
                        self.assertEqual(run.receipt("PEER", "peer_done"), "recorded")
                    successor = "done" if event == "answer" else "peer_done"
                    local = run.state["local"]["LEAD"]
                    original_id = local[parent]["id"]
                    if field == "missing":
                        del local[parent]
                    elif field is not None:
                        local[parent][field] = "0" * 64 if field == "digest" else "different"
                    else:
                        self.assertEqual(local[parent]["digest"],
                                         hashlib.sha256(wire(run.messages[parent])).hexdigest())
                        self.assertTrue(local[parent]["origin"])
                    self.assertEqual(run.restart(), "restored")
                    before = wire(run.state)
                    outcome = run.deliver("LEAD", event)
                    if field is None:
                        self.assertEqual(outcome, success)
                        self.assertEqual(run.state["local"]["LEAD"][event]["parent"], original_id)
                        self.assertEqual(run.confirm("LEAD", event, 20), "confirmed")
                        self.assertIn(run.deliver("LEAD", successor), ("linked", "receipt_applied"))
                    else:
                        expected = "missing_parent" if field == "missing" else "mismatched_parent"
                        self.assertEqual(outcome, expected)
                        self.assertEqual(run.confirm("LEAD", event, 20), "gap")
                        self.assertEqual(run.deliver("LEAD", successor), "gap")
                        self.assertEqual(wire(run.state), before)

    def test_receive_page_validates_the_whole_canonical_mixed_frame(self):
        run = self.queued_returns()
        scope, after, entries = run.page("LEAD")
        self.assertEqual([entry["kind"] for entry in entries], ["message", "receipt"])
        expected = frame(entries, after=after, scope=scope)
        raw = wire(expected)
        decode = getattr(self.contract, "decode_page", None)
        self.assertTrue(callable(decode), "whole-response byte decoder is missing")
        self.assertEqual(decode(raw, scope=scope, after=after), expected)
        self.assertEqual(decode(wire(frame([], after=1, scope=scope)), scope=scope, after=1),
                         frame([], after=1, scope=scope))
        invalid = {
            "duplicate outer key": b'{"v":1,' + raw[1:],
            "duplicate inner key": raw.replace(b'"kind":"receipt"',
                                                b'"kind":"receipt","kind":"receipt"'),
            "invalid UTF-8": raw.replace(b'"receipt"', b'"\xff"'),
            "BOM": b"\xef\xbb\xbf" + raw,
            "trailing line ending": raw + b"\n",
            "wrong start": wire(frame([dict(entry, position=entry["position"] + 1)
                                       for entry in entries], after=after + 1, scope=scope)),
            "wrong scope": wire(frame(entries, after=after, scope=dict(scope, device="right"))),
            "wrong cursor": wire(dict(expected, cursor=frame([], scope=scope)["cursor"])),
            "unsafe position": wire(dict(expected, entries=[*entries[:1],
                                                            dict(entries[1], position=MAX_POSITION + 1)])),
            "bad receipt tail": wire(frame([entries[0], dict(entries[1], payload=dict(
                entries[1]["payload"], action="OPEN"))], after=after, scope=scope)),
            "duplicate delivery": wire(frame([entries[0], dict(entries[1],
                delivery_id=entries[0]["delivery_id"])], after=after, scope=scope)),
        }
        for label, payload in invalid.items():
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    decode(payload, scope=scope, after=after)
        with self.assertRaises(ValueError):
            decode(raw, scope=scope, after=after, limit=1)

    def test_corrupted_or_substituted_mixed_page_applies_nothing(self):
        run = self.queued_returns()
        scope, after, entries = run.page("LEAD")
        raw = wire(frame(entries, after=after, scope=scope))
        head, tail = entries
        for label, changed in (
            ("bad tail action", dict(tail, payload=dict(tail["payload"], action="OPEN"))),
            ("valid substituted tail action", dict(tail, payload=dict(tail["payload"], action="ACK"))),
            ("valid substituted tail identity", dict(tail, event_id="other-receipt")),
            ("valid substituted delivery ID", dict(tail, delivery_id="other-delivery")),
        ):
            with self.subTest(case=label):
                before = wire(run.state)
                response = wire(frame([head, changed], after=after, scope=scope))
                self.assertEqual(run.deliver("LEAD", "answer", raw=response), "invalid")
                self.assertEqual(wire(run.state), before)
        before = wire(run.state)
        substituted_head = dict(head, payload=dict(head["payload"], body_b64="eA=="))
        for response in (
            wire(frame([substituted_head, tail], after=after, scope=scope)),
            wire(frame(entries, after=after, scope=dict(scope, device="right"))),
        ):
            self.assertEqual(run.deliver("LEAD", "answer", raw=response), "invalid")
            self.assertEqual(wire(run.state), before)
        self.assertEqual(run.deliver("LEAD", "answer", raw=raw), "linked")
        self.assertNotIn("done", run.state["local"]["LEAD"])
        self.assertEqual(run.confirm("LEAD", "answer", 20), "confirmed")
        scope, after, tail_entries = run.page("LEAD")
        self.assertEqual(run.deliver("LEAD", "done",
                                     raw=wire(frame(tail_entries, after=after, scope=scope))),
                         "receipt_applied")

    def test_confirmation_bytes_validate_before_changing_contiguous_watermark(self):
        run = self.queued_returns()
        self.assertEqual(run.deliver("LEAD", "answer"), "linked")
        scope, _, _ = run.page("LEAD")
        record = {"v": 1, "scope": scope, "through": 1}
        raw = wire(record)
        decode = getattr(self.contract, "decode_confirmation", None)
        self.assertTrue(callable(decode), "confirmation byte decoder is missing")
        self.assertEqual(decode(raw), record)
        before = wire(run.state)
        for payload in (
            b'{"v":1,' + raw[1:], b"\xef\xbb\xbf" + raw, raw + b"\n",
            wire(dict(record, through=True)), wire(dict(record, through=MAX_POSITION + 1)),
            wire(dict(record, cursor="unexpected")),
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    decode(payload)
                self.assertEqual(run.confirm("LEAD", "answer", 20, raw=payload), "invalid")
                self.assertEqual(wire(run.state), before)
        stale = wire(dict(record, scope=dict(scope, generation=scope["generation"] + 1)))
        self.assertEqual(decode(stale)["through"], 1)
        self.assertEqual(run.confirm("LEAD", "answer", 20, raw=stale), "stale")
        self.assertEqual(run.confirm("LEAD", "done", 20, raw=wire(dict(record, through=2))),
                         "gap")
        self.assertEqual(wire(run.state), before)
        self.assertEqual(run.confirm("LEAD", "answer", 20, raw=raw), "confirmed")
        after = wire(run.state)
        self.assertEqual(run.confirm("LEAD", "answer", 30, raw=raw), "replay")
        self.assertEqual(wire(run.state), after)


    def recovery_head(self, event):
        if event == "task":
            run = self.new_run()
            self.assertEqual(run.queue("LEAD", "task"), "queued")
            self.assertEqual(run.queue("LEAD", "next_task"), "queued")
            return run, "BUILDER", "next_task", "inserted", None
        run = self.queued_returns()
        if event == "answer":
            return run, "LEAD", "done", "linked", "LEAD:task"
        self.assertEqual(run.deliver("LEAD", "answer"), "linked")
        self.assertEqual(run.confirm("LEAD", "answer", 6), "confirmed")
        self.assertEqual(run.deliver("PEER", "multi_task"), "inserted")
        self.assertEqual(run.receipt("PEER", "peer_done"), "recorded")
        return run, "LEAD", "peer_done", "receipt_applied", "LEAD:multi_task"

    def recovery_confirm(self, run, actor, event, now, *, raw):
        if not raw:
            return run.confirm(actor, event, now)
        scope, _, _ = run.page(actor)
        through = run.state["queues"][actor].index(event) + 1
        return run.confirm(actor, event, now,
                           raw=wire({"v": 1, "scope": scope, "through": through}))

    def test_restored_delivery_validates_all_own_fields_before_replay_or_confirm(self):
        for event in ("task", "answer", "done"):
            for field in ("id", "origin", "digest", "parent",
                          "missing_id", "missing_origin", "missing_digest",
                          "missing_parent", "missing_mapping"):
                for operation in ("deliver", "implicit", "raw"):
                    with self.subTest(event=event, field=field, operation=operation):
                        run, actor, successor, applied, parent = self.recovery_head(event)
                        _, position, _ = run.page(actor)
                        self.assertEqual(run.deliver(actor, event), applied)
                        if field == "missing_mapping":
                            self.assertEqual(run.confirm(actor, event, 10), "confirmed")
                            run.state["confirmed"][actor] = position
                        self.assertEqual(run.restart(), "restored")
                        self.assertEqual(run.reset_generation(actor), "reset")
                        local = run.state["local"][actor]
                        payload = (self.fixture["receipts"][event] if event == "done"
                                   else self.fixture[event])
                        expected = {
                            "id": f"{actor}:{event}",
                            "origin": self.fixture["routing"]["registrations"][actor],
                            "digest": hashlib.sha256(wire(payload)).hexdigest(),
                            "parent": parent,
                        }
                        self.assertEqual({key: local[event][key] for key in expected}, expected)
                        if field == "missing_mapping":
                            del local[event]
                        elif field.startswith("missing_"):
                            del local[event][field.removeprefix("missing_")]
                        else:
                            local[event][field] = {
                                "id": "different", "origin": ["A", "other", actor],
                                "digest": "0" * 64, "parent": "wrong" if parent is None else None,
                            }[field]
                        self.assertEqual(run.restart(), "restored")
                        before = wire(run.state)
                        outcome = (run.deliver(actor, event) if operation == "deliver" else
                                   self.recovery_confirm(run, actor, event, 20, raw=operation == "raw"))
                        self.assertEqual(
                            (outcome, wire(run.state) == before,
                             run.state["confirmed"].get(actor, 0), run.deliver(actor, successor)),
                            ("reconcile", True, position, "gap"),
                        )

    def test_intact_lost_response_and_never_applied_recovery_controls(self):
        for event in ("task", "answer", "done"):
            for raw in (False, True):
                with self.subTest(event=event, raw=raw):
                    run, actor, successor, applied, _ = self.recovery_head(event)
                    scope, position, entries = run.page(actor)
                    before = wire(run.state)
                    self.assertEqual(self.recovery_confirm(run, actor, event, 10, raw=raw), "gap")
                    self.assertEqual(wire(run.state), before)
                    response = wire(frame(entries, after=position, scope=scope)) if raw else None
                    self.assertEqual(run.deliver(actor, event, raw=response), applied)
                    self.assertEqual(run.restart(), "restored")
                    self.assertEqual(run.reset_generation(actor), "reset")
                    scope, position, entries = run.page(actor)
                    response = wire(frame(entries, after=position, scope=scope)) if raw else None
                    before = wire(run.state)
                    self.assertEqual(run.deliver(actor, event, raw=response), "replay")
                    self.assertEqual(wire(run.state), before)
                    self.assertEqual(self.recovery_confirm(run, actor, event, 10, raw=raw), "confirmed")
                    self.assertEqual(run.restart(), "restored")
                    self.assertEqual(run.reset_generation(actor), "reset")
                    before = wire(run.state)
                    self.assertEqual(self.recovery_confirm(run, actor, event, 11, raw=raw), "replay")
                    self.assertEqual(wire(run.state), before)
                    self.assertEqual(run.page(actor)[2][0]["event_id"], successor)

    def test_confirmation_replay_checks_already_confirmed_local_record(self):
        for event in ("task", "answer", "done"):
            for damage in ("changed", "absent"):
                for raw in (False, True):
                    with self.subTest(event=event, damage=damage, raw=raw):
                        run, actor, _, applied, _ = self.recovery_head(event)
                        self.assertEqual(run.deliver(actor, event), applied)
                        self.assertEqual(run.confirm(actor, event, 10), "confirmed")
                        self.assertEqual(run.restart(), "restored")
                        self.assertEqual(run.reset_generation(actor), "reset")
                        if damage == "changed":
                            run.state["local"][actor][event]["digest"] = "0" * 64
                        else:
                            del run.state["local"][actor][event]
                        before = wire(run.state)
                        self.assertEqual((self.recovery_confirm(run, actor, event, 11, raw=raw),
                                          wire(run.state) == before), ("reconcile", True))

    def test_immediate_successor_reconciles_over_damaged_confirmed_history(self):
        for event, field in (("task", "digest"), ("task", "mapping"), ("done", "marker")):
            for operation in ("deliver", "confirm"):
                for raw in (False, True):
                    with self.subTest(event=event, field=field, operation=operation, raw=raw):
                        run, actor, successor, applied, _ = self.recovery_head(event)
                        self.assertEqual(run.deliver(actor, event), applied)
                        self.assertEqual(run.confirm(actor, event, 10), "confirmed")
                        saved_position = 1 if event == "task" else 2
                        successor_position = saved_position + 1
                        if operation == "confirm":
                            self.assertEqual(run.deliver(actor, successor), applied)
                        else:
                            self.assertNotIn(successor, run.state["local"][actor])
                        self.assertEqual(run.restart(), "restored")
                        self.assertEqual(run.reset_generation(actor), "reset")
                        if field == "marker":
                            run.state["applied"]["multi_task"].remove("done")
                            self.assertIn("done", run.state["local"][actor])
                            self.assertIn("done", run.state["inbound_receipts"])
                        elif field == "mapping":
                            del run.state["local"][actor][event]
                        else:
                            run.state["local"][actor][event]["digest"] = "0" * 64
                        self.assertEqual(run.restart(), "restored")
                        scope, position, entries = run.page(actor)
                        self.assertEqual((position, entries[0]["event_id"], entries[0]["position"]),
                                         (saved_position, successor, successor_position))
                        before = wire(run.state)
                        if operation == "confirm":
                            result = self.recovery_confirm(run, actor, successor, 20, raw=raw)
                        else:
                            response = wire(frame(entries, after=position, scope=scope)) if raw else None
                            result = run.deliver(actor, successor, raw=response)
                        self.assertEqual((result, wire(run.state) == before,
                                          run.state["confirmed"][actor]),
                                         ("reconcile", True, saved_position))

    def test_out_of_order_delivery_still_reports_gap_with_damaged_history(self):
        for raw in (False, True):
            with self.subTest(raw=raw):
                run, actor, successor, applied, _ = self.recovery_head("task")
                run.messages["third_task"] = dict(run.messages[successor], request_id="task-3")
                self.assertEqual(run.queue("LEAD", "third_task"), "queued")
                self.assertEqual(run.deliver(actor, "task"), applied)
                self.assertEqual(run.confirm(actor, "task", 10), "confirmed")
                self.assertEqual(run.restart(), "restored")
                self.assertEqual(run.reset_generation(actor), "reset")
                run.state["local"][actor]["task"]["digest"] = "0" * 64
                scope, position, entries = run.page(actor)
                self.assertEqual((position, [entry["event_id"] for entry in entries]),
                                 (1, [successor, "third_task"]))
                response = wire(frame(entries, after=position, scope=scope)) if raw else None
                before = wire(run.state)
                self.assertEqual((run.deliver(actor, "third_task", raw=response),
                                  wire(run.state) == before), ("gap", True))

    def test_compromised_second_apply_blocks_cumulative_confirm_atomically(self):
        for raw in (False, True):
            with self.subTest(raw=raw):
                run, actor, successor, applied, _ = self.recovery_head("task")
                self.assertEqual(run.deliver(actor, "task"), applied)
                self.assertEqual(run.confirm(actor, "task", 10), "confirmed")
                self.assertEqual(run.deliver(actor, successor), applied)
                run.state["confirmed"][actor] = 0
                self.assertEqual(run.restart(), "restored")
                self.assertEqual(run.reset_generation(actor), "reset")
                run.state["local"][actor][successor]["digest"] = "0" * 64
                before = wire(run.state)
                with self.subTest(check="whole range"):
                    self.assertEqual((self.recovery_confirm(run, actor, successor, 20, raw=raw),
                                      wire(run.state) == before), ("reconcile", True))
                if wire(run.state) != before:
                    run.state = json.loads(before)
                self.assertEqual(self.recovery_confirm(run, actor, "task", 20, raw=raw), "confirmed")
                self.assertEqual((run.page(actor)[1], run.state["confirmed_at"]["task"]), (1, 10))

    def test_receipt_recovery_checks_exact_marker_and_provenance(self):
        for damage in ("no_marker", "duplicate_marker", "wrong_original", "no_intent",
                       "duplicate_intent", "no_mapping", "confirmed_no_evidence"):
            for operation in ("deliver", "implicit", "raw"):
                with self.subTest(damage=damage, operation=operation):
                    run, actor, successor, applied, _ = self.recovery_head("done")
                    self.assertEqual(run.deliver(actor, "done"), applied)
                    self.assertEqual(run.state["applied"]["multi_task"], ["done"])
                    self.assertEqual(run.state["inbound_receipts"], ["done"])
                    markers = run.state["applied"]["multi_task"]
                    intents = run.state["inbound_receipts"]
                    if damage == "confirmed_no_evidence":
                        self.assertEqual(run.confirm(actor, "done", 10), "confirmed")
                        run.state["confirmed"][actor] -= 1
                    if damage in ("no_mapping", "confirmed_no_evidence"):
                        del run.state["local"][actor]["done"]
                    if damage in ("no_marker", "wrong_original", "confirmed_no_evidence"):
                        markers.remove("done")
                    if damage == "wrong_original":
                        run.state["applied"]["task"] = ["done"]
                    if damage == "duplicate_marker":
                        markers.append("done")
                    if damage in ("no_intent", "confirmed_no_evidence"):
                        intents.remove("done")
                    if damage == "duplicate_intent":
                        intents.append("done")
                    self.assertEqual(run.restart(), "restored")
                    self.assertEqual(run.reset_generation(actor), "reset")
                    before = wire(run.state)
                    outcome = (run.deliver(actor, "done") if operation == "deliver" else
                               self.recovery_confirm(run, actor, "done", 20, raw=operation == "raw"))
                    self.assertEqual((outcome, wire(run.state) == before,
                                      run.deliver(actor, successor)), ("reconcile", True, "gap"))

    def test_receipt_intent_only_resumes_once_and_preserves_pending_recipients(self):
        for raw in (False, True):
            with self.subTest(raw=raw):
                run, actor, successor, applied, _ = self.recovery_head("done")
                run.state["inbound_receipts"].append("done")
                self.assertEqual(run.restart(), "restored")
                self.assertEqual(run.reset_generation(actor), "reset")
                scope, position, entries = run.page(actor)
                response = wire(frame(entries, after=position, scope=scope)) if raw else None
                self.assertEqual(run.pending("multi_task"), ["BUILDER", "PEER"])
                self.assertEqual(run.receipt_export("done"), "suppressed")
                self.assertEqual(run.deliver(actor, "done", raw=response), applied)
                self.assertEqual(run.pending("multi_task"), ["PEER"])
                self.assertEqual(run.state["applied"]["multi_task"], ["done"])
                self.assertEqual(run.state["inbound_receipts"], ["done"])
                self.assertEqual(run.state["local"][actor]["done"]["id"], "LEAD:done")
                before = wire(run.state)
                self.assertEqual(run.deliver(actor, "done", raw=response), "replay")
                self.assertEqual(wire(run.state), before)
                self.assertEqual(self.recovery_confirm(run, actor, "done", 10, raw=raw), "confirmed")
                self.assertEqual(run.deliver(actor, successor), applied)
                self.assertEqual(run.pending("multi_task"), [])
                self.assertEqual(run.state["applied"]["multi_task"], ["done", "peer_done"])
                self.assertEqual(run.state["inbound_receipts"], ["done", "peer_done"])

    def test_restore_keeps_final_confirmation_time_for_single_and_fanout(self):
        for event in ("task", "multi_task"):
            for raw in (False, True):
                with self.subTest(event=event, raw=raw):
                    run = self.new_run()
                    self.assertEqual(run.queue("LEAD", event), "queued")
                    self.assertEqual(run.queue("LEAD", "next_task"), "queued")
                    self.assertEqual(run.deliver("BUILDER", event), "inserted")
                    if event == "multi_task":
                        self.assertEqual(run.deliver("PEER", event), "inserted")
                        self.assertEqual(run.confirm("PEER", event, 8), "confirmed")
                        self.assertNotIn(event, run.state["confirmed_at"])
                    self.assertEqual(run.confirm("BUILDER", event, 10), "confirmed")
                    final_actor = "PEER" if event == "multi_task" else "BUILDER"
                    self.assertEqual(self.recovery_confirm(run, final_actor, event, 11, raw=raw), "replay")
                    self.assertEqual(run.state["confirmed_at"][event], 10)
                    run.state["confirmed"][final_actor] = 0
                    self.assertEqual(run.restart(), "restored")
                    self.assertEqual(run.reset_generation(final_actor), "reset")
                    for now in (None, 9):
                        with self.subTest(now=now):
                            before = wire(run.state)
                            verdict = self.recovery_confirm(run, final_actor, event, now, raw=raw)
                            self.assertEqual((verdict, wire(run.state) == before), ("reconcile", True))
                        if wire(run.state) != before:
                            run.state = json.loads(before)
                    self.assertEqual(self.recovery_confirm(run, final_actor, event, 20, raw=raw), "confirmed")
                    before = wire(run.state)
                    observed = [run.queue("LEAD", event, now=10 + offset)
                                for offset in (RETENTION_SECONDS - 1, RETENTION_SECONDS, RETENTION_SECONDS + 1)]
                    with self.subTest(check="original expiry"):
                        self.assertEqual((run.state["confirmed_at"][event], observed,
                                          wire(run.state) == before),
                                         (10, ["replay", "replay", "stale"], True))
                    self.assertEqual(run.deliver("BUILDER", "next_task"), "inserted")
                    before = wire(run.state)
                    self.assertEqual(run.deliver("BUILDER", "next_task"), "replay")
                    self.assertEqual(wire(run.state), before)
                    self.assertEqual(run.confirm("BUILDER", "next_task", 21), "confirmed")

    def test_bad_retained_time_reconciles_without_restoring_a_range(self):
        for retained in (None, False, "10", -1, 30):
            for raw in (False, True):
                with self.subTest(retained=retained, raw=raw):
                    run, actor, _, applied, _ = self.recovery_head("task")
                    self.assertEqual(run.deliver(actor, "task"), applied)
                    self.assertEqual(run.confirm(actor, "task", 10), "confirmed")
                    self.assertEqual(run.deliver(actor, "next_task"), applied)
                    run.state["confirmed"][actor] = 0
                    run.state["confirmed_at"]["task"] = retained
                    self.assertEqual(run.restart(), "restored")
                    self.assertEqual(run.reset_generation(actor), "reset")
                    before = wire(run.state)
                    self.assertEqual((self.recovery_confirm(run, actor, "next_task", 20, raw=raw),
                                      wire(run.state) == before), ("reconcile", True))

    def test_intact_cumulative_recovery_preserves_first_final_time(self):
        for raw in (False, True):
            with self.subTest(raw=raw):
                run, actor, successor, applied, _ = self.recovery_head("task")
                self.assertEqual(run.deliver(actor, "task"), applied)
                self.assertEqual(run.confirm(actor, "task", 10), "confirmed")
                self.assertEqual(run.deliver(actor, successor), applied)
                run.state["confirmed"][actor] = 0
                self.assertEqual(run.restart(), "restored")
                self.assertEqual(run.reset_generation(actor), "reset")
                local = wire(run.state["local"])
                self.assertEqual(self.recovery_confirm(run, actor, successor, 20, raw=raw), "confirmed")
                self.assertEqual((run.page(actor)[1], wire(run.state["local"]),
                                  run.state["confirmed_at"]), (2, local, {"task": 10, "next_task": 20}))


    def confirmation_stream(self, kind):
        if kind == "task":
            run, actor, successor, _, _ = self.recovery_head(kind)
            run.messages["third_task"] = dict(run.messages[successor], request_id="task-3")
            self.assertEqual(run.queue("LEAD", "third_task"), "queued")
            return run, actor, ("task", successor, "third_task"), ("inserted",) * 3
        run = self.queued_returns()
        self.assertEqual(run.deliver("PEER", "multi_task"), "inserted")
        self.assertEqual(run.receipt("PEER", "peer_done"), "recorded")
        return run, "LEAD", ("answer", "done", "peer_done"), ("linked", "receipt_applied", "receipt_applied")

    def cover_before_history_damage(self, kind, operation, position):
        run, actor, names, outcomes = self.confirmation_stream(kind)
        for index in range(position):
            self.assertEqual(run.deliver(actor, names[index]), outcomes[index])
            self.assertEqual(run.confirm(actor, names[index], 10 + index), "confirmed")
        successor = names[position]
        if operation != "apply":
            self.assertEqual(run.deliver(actor, successor), outcomes[position])
        if operation == "replay":
            self.assertEqual(run.confirm(actor, successor, 10 + position), "confirmed")
        self.assertEqual(run.restart(), "restored")
        self.assertEqual(run.reset_generation(actor), "reset")
        self.assertEqual(run.page(actor)[1], position + (operation == "replay"))
        return run, actor, names, successor

    def check_history_denial(self, run, actor, successor, operation, raw):
        self.assertEqual(run.restart(), "restored")
        scope, position, entries = run.page(actor)
        before = wire(run.state)
        if operation == "apply":
            self.assertEqual(entries[0]["event_id"], successor)
            response = wire(frame(entries, after=position, scope=scope)) if raw else None
            result = run.deliver(actor, successor, raw=response)
        else:
            result = self.recovery_confirm(run, actor, successor, 20, raw=raw)
        self.assertEqual((result, wire(run.state) == before), ("reconcile", True))

    def test_confirmed_message_history_damage_holds_apply_advance_and_replay(self):
        for kind, damaged, position in (
            ("task", 0, 1), ("task", 0, 2), ("task", 1, 2), ("return", 0, 1), ("return", 0, 2),
        ):
            for operation in ("apply", "advance", "replay"):
                for raw in (False, True):
                    for damage in ("recipient_missing", "final_missing", "both_missing", "final_wrong",
                                   "unexpected_recipient", "recipient_bool", "recipient_null",
                                   "final_bool", "final_null", "ledger_null"):
                        with self.subTest(kind=kind, damaged=damaged, position=position,
                                          operation=operation, raw=raw, damage=damage):
                            run, actor, names, successor = self.cover_before_history_damage(kind, operation, position)
                            event = names[damaged]
                            histories = run.state["delivery_confirmations"]
                            history = histories[event]
                            final = run.state["confirmed_at"]
                            self.assertEqual((history, final[event]), ({actor: 10 + damaged}, 10 + damaged))
                            if damage in ("recipient_missing", "both_missing"):
                                del history[actor]
                            if damage in ("final_missing", "both_missing"):
                                del final[event]
                            if damage == "final_wrong":
                                final[event] = 12 + damaged
                            if damage == "unexpected_recipient":
                                history["PEER"] = 10 + damaged
                            if damage == "recipient_bool":
                                history[actor] = True
                            if damage == "recipient_null":
                                history[actor] = None
                            if damage == "final_bool":
                                final[event] = True
                            if damage == "final_null":
                                final[event] = None
                            if damage == "ledger_null":
                                histories[event] = None
                            self.check_history_denial(run, actor, successor, operation, raw)

    def test_confirmed_receipt_history_requires_recipient_time_and_no_final_time(self):
        for operation in ("apply", "advance", "replay"):
            for raw in (False, True):
                for damage in ("missing_recipient", "impossible_final"):
                    with self.subTest(operation=operation, raw=raw, damage=damage):
                        run, actor, names, successor = self.cover_before_history_damage("return", operation, 2)
                        event = names[1]
                        self.assertEqual(event, "done")
                        self.assertEqual(run.state["delivery_confirmations"][event], {actor: 11})
                        self.assertNotIn(event, run.state["confirmed_at"])
                        if damage == "missing_recipient":
                            del run.state["delivery_confirmations"][event][actor]
                        else:
                            run.state["confirmed_at"][event] = 11
                        self.check_history_denial(run, actor, successor, operation, raw)

    def test_cumulative_confirmation_replay_checks_earlier_local_and_application_evidence(self):
        for kind, damaged, field in (
            ("task", 0, "mapping"), ("task", 1, "mapping"), ("return", 0, "mapping"),
            ("return", 0, "referenced_parent"), ("return", 1, "application"),
            ("return", 1, "receipt_provenance"), ("return", 1, "receipt_effect"),
        ):
            for raw in (False, True):
                with self.subTest(kind=kind, damaged=damaged, field=field, raw=raw):
                    run, actor, names, successor = self.cover_before_history_damage(kind, "replay", 2)
                    event = names[damaged]
                    if field == "mapping":
                        del run.state["local"][actor][event]
                    elif field == "referenced_parent":
                        del run.state["local"][actor]["task"]
                    elif field == "application":
                        run.state["applied_deliveries"][actor].remove(event)
                    elif field == "receipt_provenance":
                        run.state["inbound_receipts"].remove(event)
                    else:
                        run.state["applied"]["multi_task"].remove(event)
                    self.check_history_denial(run, actor, successor, "replay", raw)

    def test_successor_confirmation_clock_covers_every_recipient_and_earlier_event(self):
        for operation in ("advance", "replay"):
            for raw in (False, True):
                for now in (None, False, -1, 14, 15):
                    with self.subTest(operation=operation, raw=raw, now=now):
                        run = self.new_run()
                        self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
                        self.assertEqual(run.queue("LEAD", "next_task"), "queued")
                        self.assertEqual(run.deliver("BUILDER", "multi_task"), "inserted")
                        self.assertEqual(run.confirm("BUILDER", "multi_task", 8), "confirmed")
                        self.assertNotIn("multi_task", run.state["confirmed_at"])
                        self.assertEqual(run.deliver("BUILDER", "next_task"), "inserted")
                        if operation == "replay":
                            self.assertEqual(run.confirm("BUILDER", "next_task", 10), "confirmed")
                        self.assertEqual(run.deliver("PEER", "multi_task"), "inserted")
                        self.assertEqual(run.confirm("PEER", "multi_task", 15), "confirmed")
                        self.assertEqual(run.state["delivery_confirmations"]["multi_task"],
                                         {"BUILDER": 8, "PEER": 15})
                        self.assertEqual(run.state["confirmed_at"]["multi_task"], 15)
                        self.assertEqual(run.restart(), "restored")
                        self.assertEqual(run.reset_generation("BUILDER"), "reset")
                        before = wire(run.state)
                        result = self.recovery_confirm(run, "BUILDER", "next_task", now, raw=raw)
                        if now != 15:
                            self.assertEqual((result, wire(run.state) == before), ("reconcile", True))
                        elif operation == "replay":
                            self.assertEqual((result, wire(run.state) == before), ("replay", True))
                        else:
                            self.assertEqual((result, run.state["confirmed_at"]),
                                             ("confirmed", {"multi_task": 15, "next_task": 15}))

    def test_successor_apply_without_a_clock_accepts_partial_and_complete_history(self):
        for final in (False, True):
            for raw in (False, True):
                with self.subTest(final=final, raw=raw):
                    run = self.new_run()
                    self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
                    self.assertEqual(run.queue("LEAD", "next_task"), "queued")
                    self.assertEqual(run.deliver("BUILDER", "multi_task"), "inserted")
                    self.assertEqual(run.confirm("BUILDER", "multi_task", 10), "confirmed")
                    if final:
                        self.assertEqual(run.deliver("PEER", "multi_task"), "inserted")
                        self.assertEqual(run.confirm("PEER", "multi_task", 1_000_000_000), "confirmed")
                    self.assertEqual(run.restart(), "restored")
                    self.assertEqual(run.reset_generation("BUILDER"), "reset")
                    scope, position, entries = run.page("BUILDER")
                    response = wire(frame(entries, after=position, scope=scope)) if raw else None
                    history = wire(run.state["delivery_confirmations"])
                    final_times = wire(run.state["confirmed_at"])
                    self.assertEqual(run.deliver("BUILDER", "next_task", raw=response), "inserted")
                    self.assertEqual((wire(run.state["delivery_confirmations"]),
                                      wire(run.state["confirmed_at"])), (history, final_times))


    def fanout_queue_recovery(self, *, final=False, successor_applied=False, replay=False):
        run = self.new_run()
        self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
        self.assertEqual(run.queue("LEAD", "next_task"), "queued")
        self.assertEqual(run.deliver("BUILDER", "multi_task"), "inserted")
        self.assertEqual(run.confirm("BUILDER", "multi_task", 10), "confirmed")
        if final:
            self.assertEqual(run.deliver("PEER", "multi_task"), "inserted")
            self.assertEqual(run.confirm("PEER", "multi_task", 11), "confirmed")
        if successor_applied:
            self.assertEqual(run.deliver("BUILDER", "next_task"), "inserted")
        if replay:
            self.assertEqual(run.confirm("BUILDER", "next_task", 12), "confirmed")
        self.assertEqual(run.reset_generation("BUILDER"), "reset")
        return run

    def corrupt_recipient_queue(self, run, actor, event, damage, value):
        queues = run.state["queues"]
        if damage == "missing":
            del queues[actor]
        elif damage == "duplicate":
            queues[actor].append(event)
        elif damage == "position":
            run.state["confirmed"][actor] = value
        else:
            queues[actor] = value
        self.assertEqual(run.restart(), "restored")

    def test_sibling_queue_damage_holds_successor_and_rechecks_prior_delivery(self):
        for final in (False, True):
            for operation in ("apply", "advance", "replay", "confirm_first", "retry"):
                for damage, value in (
                    ("missing", None), ("wrong_type", None), ("wrong_type", "multi_task"),
                    ("empty", []), ("substituted", ["next_task"]), ("duplicate", None),
                    ("position", None), ("position", False), ("position", True),
                    ("position", "0"), ("position", 0.5), ("position", -1), ("position", 2),
                ):
                    with self.subTest(final=final, operation=operation, damage=damage, value=value):
                        run = self.fanout_queue_recovery(
                            final=final, successor_applied=operation in ("advance", "replay"),
                            replay=operation == "replay",
                        )
                        self.corrupt_recipient_queue(run, "PEER", "multi_task", damage, value)
                        before = wire(run.state)
                        if operation == "apply":
                            result = run.deliver("BUILDER", "next_task")
                        elif operation == "retry":
                            result = run.queue("LEAD", "multi_task", now=20)
                        else:
                            target = "multi_task" if operation == "confirm_first" else "next_task"
                            result = self.recovery_confirm(run, "BUILDER", target, 20, raw=True)
                        self.assertEqual((result, wire(run.state) == before), ("reconcile", True))

    def test_own_queue_damage_holds_apply_and_confirmation(self):
        for operation in ("apply", "advance", "replay"):
            for damage, value in (
                ("missing", None), ("wrong_type", None), ("wrong_type", {"task": 1}),
                ("empty", []), ("substituted", ["next_task"]), ("duplicate", None),
                ("position", None), ("position", False), ("position", True),
                ("position", "0"), ("position", 0.5), ("position", -1), ("position", 3),
            ):
                with self.subTest(operation=operation, damage=damage, value=value):
                    run, actor, _, applied, _ = self.recovery_head("task")
                    if operation != "apply":
                        self.assertEqual(run.deliver(actor, "task"), applied)
                    if operation == "replay":
                        self.assertEqual(run.confirm(actor, "task", 10), "confirmed")
                    self.assertEqual(run.reset_generation(actor), "reset")
                    scope, _, _ = run.page(actor)
                    confirmation = wire({"v": 1, "scope": scope, "through": 1})
                    self.corrupt_recipient_queue(run, actor, "task", damage, value)
                    before = wire(run.state)
                    result = (run.deliver(actor, "task") if operation == "apply" else
                              run.confirm(actor, "task", 20, raw=confirmation))
                    self.assertEqual((result, wire(run.state) == before), ("reconcile", True))

    def test_damaged_recorded_receipt_queue_holds_export_without_echo(self):
        for damage, value in (
            ("missing", None), ("wrong_type", None), ("wrong_type", {"done": 1}),
            ("empty", []), ("substituted", ["answer"]), ("duplicate", None),
            ("position", None), ("position", False), ("position", "1"),
            ("position", 1.5), ("position", -1), ("position", 3),
        ):
            with self.subTest(damage=damage, value=value):
                run = self.queued_returns()
                self.assertIn("done", run.state["accepted"])
                self.assertNotIn("done", run.state["inbound_receipts"])
                self.assertEqual(run.receipt_export("done"), "local")
                self.corrupt_recipient_queue(run, "LEAD", "done", damage, value)
                before = wire(run.state)
                self.assertEqual((run.receipt_export("done"), wire(run.state) == before),
                                 ("suppressed", True))

    def test_intact_queue_controls_allow_pending_delivery_and_retained_rollback(self):
        empty = self.new_run()
        before = wire(empty.state)
        self.assertEqual(empty.page("PEER")[1:], (0, []))
        self.assertEqual(wire(empty.state), before)
        for final in (False, True):
            with self.subTest(final=final):
                run = self.fanout_queue_recovery(final=final)
                self.assertEqual(run.page("PEER")[1], int(final))
                self.assertEqual(run.state["confirmed_at"].get("multi_task"), 11 if final else None)
                before = wire(run.state)
                self.assertEqual(run.queue("LEAD", "multi_task", now=20), "replay")
                self.assertEqual(wire(run.state), before)
                run.state["confirmed"]["BUILDER"] = 0
                self.assertEqual(run.restart(), "restored")
                self.assertEqual(run.deliver("BUILDER", "multi_task"), "replay")
                self.assertEqual(self.recovery_confirm(run, "BUILDER", "multi_task", 20, raw=True),
                                 "confirmed")
                self.assertEqual(run.state["delivery_confirmations"]["multi_task"]["BUILDER"], 10)
                self.assertEqual(run.state["confirmed_at"].get("multi_task"), 11 if final else None)
                self.assertEqual(run.deliver("BUILDER", "next_task"), "inserted")

    def test_unrelated_later_queue_damage_preserves_earlier_safe_confirmation(self):
        run = self.new_run()
        self.assertEqual(run.queue("LEAD", "task"), "queued")
        self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
        self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
        self.assertEqual(run.reset_generation("BUILDER"), "reset")
        self.corrupt_recipient_queue(run, "PEER", "multi_task", "missing", None)
        self.assertEqual(self.recovery_confirm(run, "BUILDER", "task", 10, raw=True), "confirmed")
        self.assertEqual(run.page("BUILDER")[1], 1)
        self.assertEqual(run.state["confirmed_at"], {"task": 10})
        before = wire(run.state)
        self.assertEqual((run.deliver("BUILDER", "multi_task"), wire(run.state) == before),
                         ("reconcile", True))


    def retained_queue_predecessor(self, kind, *, successor_applied):
        if kind == "task":
            run = self.fanout_queue_recovery(successor_applied=successor_applied)
            actor, first, successor, applied = "BUILDER", "multi_task", "next_task", "inserted"
        else:
            run = self.new_run()
            actor, first, successor, applied = "LEAD", "done", "peer_done", "receipt_applied"
            self.assertEqual(run.queue(actor, "multi_task"), "queued")
            for recipient, receipt in (("BUILDER", first), ("PEER", successor)):
                self.assertEqual(run.deliver(recipient, "multi_task"), "inserted")
                self.assertEqual(run.receipt(recipient, receipt), "recorded")
            self.assertEqual(run.deliver(actor, first), applied)
            self.assertEqual(run.confirm(actor, first, 10), "confirmed")
            if successor_applied:
                self.assertEqual(run.deliver(actor, successor), applied)
            self.assertEqual(run.reset_generation(actor), "reset")
        run.state["confirmed"][actor] = 0
        self.assertEqual(run.restart(), "restored")
        self.assertIn(first, run.state["assignments"][actor])
        self.assertIn(first, run.state["applied_deliveries"][actor])
        self.assertEqual(run.state["delivery_confirmations"][first], {actor: 10})
        return run, actor, first, successor, applied

    def test_shortened_queue_cannot_hide_a_retained_predecessor_during_rollback(self):
        for kind in ("task", "receipt"):
            for operation in ("apply", "confirm", "raw_confirm"):
                with self.subTest(kind=kind, operation=operation):
                    run, actor, first, successor, _ = self.retained_queue_predecessor(
                        kind, successor_applied=operation != "apply",
                    )
                    scope, _, _ = run.page(actor)
                    raw = (wire({"v": 1, "scope": scope, "through": 1})
                           if operation == "raw_confirm" else None)
                    run.state["queues"][actor].remove(first)
                    self.assertEqual(run.restart(), "restored")
                    self.assertEqual(run.state["queues"][actor], [successor])
                    before = wire(run.state)
                    result = (run.deliver(actor, successor) if operation == "apply" else
                              run.confirm(actor, successor, 20, raw=raw))
                    self.assertEqual((result, wire(run.state) == before), ("reconcile", True))

    def test_rollback_with_retained_predecessor_and_full_queue_recovers(self):
        for kind in ("task", "receipt"):
            with self.subTest(kind=kind):
                run, actor, first, successor, applied = self.retained_queue_predecessor(
                    kind, successor_applied=False,
                )
                before = wire(run.state)
                self.assertEqual((run.deliver(actor, successor), wire(run.state) == before),
                                 ("gap", True))
                self.assertEqual(run.deliver(actor, first), "replay")
                self.assertEqual(wire(run.state), before)
                self.assertEqual(self.recovery_confirm(run, actor, first, 20, raw=True), "confirmed")
                self.assertEqual(run.state["delivery_confirmations"][first], {actor: 10})
                self.assertEqual(run.deliver(actor, successor), applied)


    def admission_after_restore(self, kind, history):
        run = self.new_run()
        if kind == "task":
            first, successor, sender, destinations = "task", "next_task", "LEAD", ("BUILDER",)
        elif kind == "fanout":
            first, successor, sender, destinations = (
                "multi_task", "next_task", "LEAD", ("BUILDER", "PEER"),
            )
            run.messages[successor]["to"] = list(destinations)
        else:
            first, sender, destinations = "done", "PEER", ("LEAD",)
            successor = "peer_done"
            self.assertEqual(run.queue("LEAD", "task"), "queued")
            self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
            self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
            self.assertEqual(run.confirm("BUILDER", "task", 5), "confirmed")
            self.assertEqual(run.deliver("BUILDER", "multi_task"), "inserted")
            self.assertEqual(run.deliver("PEER", "multi_task"), "inserted")
            if kind == "reply":
                sender, successor = "BUILDER", "answer"
        if kind in ("task", "fanout"):
            self.assertEqual(run.queue(sender, first), "queued")
            applied = "inserted"
        else:
            self.assertEqual(run.receipt("BUILDER", first), "recorded")
            applied = "receipt_applied"
        for recipient in destinations:
            if history != "pending":
                self.assertEqual(run.deliver(recipient, first), applied)
                self.assertEqual(run.confirm(recipient, first, 10), "confirmed")
            if history == "rolled_back":
                run.state["confirmed"][recipient] = 0
            self.assertEqual(run.reset_generation(recipient), "reset")
        self.assertEqual(run.restart(), "restored")
        return run, first, successor, sender, destinations

    def admit_successor(self, run, kind, sender, successor):
        if kind == "receipt":
            return run.receipt(sender, successor)
        return run.queue(sender, successor, now=20)

    def test_new_admission_cannot_take_a_missing_confirmed_predecessors_slot(self):
        for kind in ("task", "reply", "receipt", "fanout"):
            for damage, value in (("missing", None), ("empty", [])):
                with self.subTest(kind=kind, damage=damage):
                    run, first, successor, sender, destinations = self.admission_after_restore(
                        kind, "rolled_back",
                    )
                    recipient = destinations[-1]
                    self.corrupt_recipient_queue(run, recipient, first, damage, value)
                    self.assertEqual(run.state["assignments"][recipient][first]["position"], 1)
                    self.assertEqual(run.state["delivery_confirmations"][first][recipient], 10)
                    self.assertIn(first, run.state["applied_deliveries"][recipient])
                    self.assertNotIn(successor, run.state["accepted"])
                    before = wire(run.state)
                    result = self.admit_successor(run, kind, sender, successor)
                    self.assertEqual((result, wire(run.state) == before), ("reconcile", True))

    def test_admission_checks_entire_destination_stream_before_any_write(self):
        for kind in ("task", "reply", "receipt", "fanout"):
            for damage, value in (
                ("wrong_queue", None), ("wrong_queue", "task"), ("duplicate", None),
                ("extra_queue", "ghost"), ("extra_assignment", "ghost"), ("unknown_event", "ghost"),
                ("missing_assignments", None), ("wrong_assignments", None), ("wrong_assignments", []),
                ("missing_binding", None), ("wrong_binding", []), ("wrong_event", "ghost"),
                ("wrong_destination", ["A", "other", "OTHER"]),
                ("slot", None), ("slot", True), ("slot", 0), ("slot", 2),
                ("position", None), ("position", False), ("position", "0"),
                ("position", 0.5), ("position", -1), ("position", 2),
            ):
                with self.subTest(kind=kind, damage=damage, value=value):
                    run, first, successor, sender, destinations = self.admission_after_restore(
                        kind, "rolled_back",
                    )
                    recipient = destinations[-1]
                    assignments = run.state["assignments"]
                    binding = assignments[recipient][first]
                    if damage == "missing_assignments":
                        del assignments[recipient]
                    elif damage == "wrong_assignments":
                        assignments[recipient] = value
                    elif damage == "missing_binding":
                        del assignments[recipient][first]
                    elif damage == "wrong_binding":
                        assignments[recipient][first] = value
                    elif damage in ("wrong_event", "wrong_destination", "slot"):
                        field = {"wrong_event": "event", "wrong_destination": "destination",
                                 "slot": "position"}[damage]
                        binding[field] = value
                    elif damage in ("extra_assignment", "unknown_event"):
                        assignments[recipient][value] = dict(binding, event=value, position=2)
                        if damage == "unknown_event":
                            run.state["queues"][recipient].append(value)
                    elif damage == "extra_queue":
                        run.state["queues"][recipient].append(value)
                    else:
                        self.corrupt_recipient_queue(run, recipient, first, damage, value)
                    self.assertEqual(run.restart(), "restored")
                    before = wire(run.state)
                    result = self.admit_successor(run, kind, sender, successor)
                    self.assertEqual((result, wire(run.state) == before), ("reconcile", True))

    def test_admission_rejects_reordered_members_at_existing_slots(self):
        for kind in ("task", "reply", "receipt", "fanout"):
            with self.subTest(kind=kind):
                run, first, second, sender, destinations = self.admission_after_restore(
                    kind, "rolled_back",
                )
                expected = "recorded" if kind == "receipt" else "queued"
                self.assertEqual(self.admit_successor(run, kind, sender, second), expected)
                if kind == "receipt":
                    third = "seen"
                    sender = "BUILDER"
                else:
                    third = "third"
                    run.messages[third] = dict(run.messages[second], request_id="third-admission")
                recipient = destinations[-1]
                self.assertEqual(run.state["queues"][recipient], [first, second])
                run.state["queues"][recipient].reverse()
                self.assertEqual(run.restart(), "restored")
                before = wire(run.state)
                result = self.admit_successor(run, kind, sender, third)
                self.assertEqual((result, wire(run.state) == before), ("reconcile", True))

    def test_admission_keeps_exact_slots_for_intact_pending_completed_and_rolled_back_streams(self):
        for kind in ("task", "reply", "receipt", "fanout"):
            for history in ("pending", "completed", "rolled_back"):
                with self.subTest(kind=kind, history=history):
                    run, first, successor, sender, destinations = self.admission_after_restore(
                        kind, history,
                    )
                    prior_confirmed = wire(run.state["confirmed"])
                    prior_history = wire(run.state["delivery_confirmations"])
                    expected = "recorded" if kind == "receipt" else "queued"
                    self.assertEqual(self.admit_successor(run, kind, sender, successor), expected)
                    self.assertEqual(wire(run.state["confirmed"]), prior_confirmed)
                    self.assertEqual(wire(run.state["delivery_confirmations"]), prior_history)
                    for recipient in destinations:
                        self.assertEqual(run.state["queues"][recipient], [first, successor])
                        bindings = run.state["assignments"][recipient]
                        self.assertEqual([bindings[name]["position"] for name in (first, successor)],
                                         [1, 2])

    def test_new_admission_checks_only_its_destination_and_preserves_receipt_replay(self):
        run, first, _, _, _ = self.admission_after_restore("fanout", "rolled_back")
        run.messages["next_task"]["to"] = ["BUILDER"]
        self.corrupt_recipient_queue(run, "PEER", first, "missing", None)
        before = wire(run.state["assignments"]["PEER"])
        self.assertEqual(run.queue("LEAD", "next_task"), "queued")
        self.assertEqual(wire(run.state["assignments"]["PEER"]), before)
        self.assertNotIn("PEER", run.state["queues"])

        run, first, _, _, _ = self.admission_after_restore("receipt", "rolled_back")
        before = wire(run.state)
        self.assertEqual((run.receipt("BUILDER", first), wire(run.state) == before), ("replay", True))
        self.corrupt_recipient_queue(run, "LEAD", first, "missing", None)
        before = wire(run.state)
        self.assertEqual((run.receipt("BUILDER", first), wire(run.state) == before), ("reconcile", True))
        run.receipts[first] = dict(run.receipts[first], action="ACK")
        self.assertEqual((run.receipt("BUILDER", first), wire(run.state) == before), ("conflict", True))


    def check_recovery_without_writes(self, run, action, expected=("reconcile",)):
        before = wire(run.state)
        try:
            result = action()
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
            after = wire(run.state)
            error.add_note(f"state_changed={after != before}\nbefore={before!r}\nafter={after!r}")
            raise
        after = wire(run.state)
        self.assertTrue(result in expected and after == before,
                        f"expected {expected!r} with unchanged state, got {result!r} "
                        f"state_changed={after != before}\nbefore={before!r}\nafter={after!r}")

    def test_missing_request_binding_never_creates_a_second_event(self):
        for confirmed in (False, True):
            for restored in (False, True):
                for candidate, change, allowed in (
                    ("task", {}, ("reconcile", "replay")),
                    ("alias", {}, ("reconcile", "replay")),
                    ("alias", {"body_b64": "eA=="}, ("reconcile", "conflict")),
                ):
                    with self.subTest(confirmed=confirmed, restored=restored, candidate=candidate,
                                      changed=bool(change)):
                        run = self.new_run()
                        self.assertEqual(run.queue("LEAD", "task"), "queued")
                        if confirmed:
                            self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
                            self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
                        key = wire([self.task[name] for name in ("project", "sender", "request_id")]).decode()
                        self.assertEqual(run.state["requests"].pop(key), "task")
                        if restored:
                            self.assertEqual(run.restart(), "restored")
                        run.messages[candidate] = dict(self.task, **change)
                        self.check_recovery_without_writes(
                            run, lambda: run.queue("LEAD", candidate, now=20), allowed,
                        )

    def test_retry_reconciles_invalid_retained_request_references(self):
        for damage in ("dangling", "wrong_event", "null_event", "missing_audience", "null_audience"):
            with self.subTest(damage=damage):
                run = self.new_run()
                self.assertEqual(run.queue("LEAD", "task"), "queued")
                self.assertEqual(run.queue("LEAD", "next_task"), "queued")
                key = wire([self.task[name] for name in ("project", "sender", "request_id")]).decode()
                if damage == "wrong_event":
                    run.state["requests"][key] = "next_task"
                elif damage == "dangling":
                    del run.state["accepted"]["task"]
                elif damage == "null_event":
                    run.state["accepted"]["task"] = None
                elif damage == "missing_audience":
                    del run.state["accepted"]["task"]["to"]
                else:
                    run.state["accepted"]["task"]["to"] = None
                self.assertEqual(run.restart(), "restored")
                self.check_recovery_without_writes(run, lambda: run.queue("LEAD", "task", now=20))

    def test_recovery_reconciles_malformed_local_and_application_records(self):
        for operation in ("apply", "confirm", "confirmation_replay"):
            for field in ("local", "applied_deliveries"):
                with self.subTest(operation=operation, field=field):
                    run = self.new_run()
                    self.assertEqual(run.queue("LEAD", "task"), "queued")
                    self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
                    if operation == "confirmation_replay":
                        self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
                    self.assertEqual(run.reset_generation("BUILDER"), "reset")
                    run.state[field]["BUILDER"] = None
                    self.assertEqual(run.restart(), "restored")
                    action = (lambda: run.deliver("BUILDER", "task")) if operation == "apply" else (
                        lambda: self.recovery_confirm(run, "BUILDER", "task", 20, raw=True)
                    )
                    self.check_recovery_without_writes(run, action)

    def test_receipt_recovery_reconciles_missing_or_malformed_retained_source(self):
        for operation in ("apply", "confirm", "confirmation_replay"):
            for missing in (False, True):
                with self.subTest(operation=operation, missing=missing):
                    run, actor, _, applied, _ = self.recovery_head("done")
                    self.assertEqual(run.deliver(actor, "done"), applied)
                    if operation == "confirmation_replay":
                        self.assertEqual(run.confirm(actor, "done", 10), "confirmed")
                    self.assertEqual(run.reset_generation(actor), "reset")
                    scope, _, _ = run.page(actor)
                    through = run.state["assignments"][actor]["done"]["position"]
                    raw = wire({"v": 1, "scope": scope, "through": through})
                    if missing:
                        del run.state["sources"]["multi_task"]
                    else:
                        run.state["sources"]["multi_task"] = None
                    self.assertEqual(run.restart(), "restored")
                    action = (lambda: run.deliver(actor, "done")) if operation == "apply" else (
                        lambda: run.confirm(actor, "done", 20, raw=raw)
                    )
                    self.check_recovery_without_writes(run, action)

    def test_queue_reconciles_invalid_write_containers_without_partial_state(self):
        for field in ("accepted", "assignments", "confirmed", "events", "local", "queues",
                      "requests", "sender_local", "sources"):
            with self.subTest(field=field):
                run = self.new_run()
                if field == "sender_local":
                    run.state["local"]["LEAD"] = None
                else:
                    run.state[field] = None
                self.assertEqual(run.restart(), "restored")
                self.check_recovery_without_writes(run, lambda: run.queue("LEAD", "multi_task"))

    def test_distinct_send_after_request_binding_loss_keeps_original_delivery(self):
        run = self.new_run()
        self.assertEqual(run.queue("LEAD", "task"), "queued")
        self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
        self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
        key = wire([self.task[name] for name in ("project", "sender", "request_id")]).decode()
        self.assertEqual(run.state["requests"].pop(key), "task")
        self.assertEqual(run.restart(), "restored")
        original = wire(run.state["accepted"]["task"])
        self.assertEqual(run.queue("LEAD", "next_task", now=20), "queued")
        self.assertEqual(wire(run.state["accepted"]["task"]), original)
        self.assertEqual(run.state["confirmed_at"], {"task": 10})
        self.assertEqual(run.state["queues"]["BUILDER"], ["task", "next_task"])
        assigned = run.state["assignments"]["BUILDER"]
        self.assertEqual([assigned[name]["position"] for name in ("task", "next_task")], [1, 2])


    def test_missing_request_binding_with_two_retained_matches_requires_reconciliation(self):
        run = self.new_run()
        self.assertEqual(run.queue("LEAD", "task"), "queued")
        self.assertEqual(run.queue("LEAD", "next_task"), "queued")
        original = run.state["accepted"]["task"]
        run.state["accepted"]["next_task"] = deepcopy(original)
        run.state["local"]["LEAD"]["next_task"]["digest"] = hashlib.sha256(wire(original)).hexdigest()
        run.state["requests"].clear()
        run.messages["alias"] = deepcopy(original)
        self.assertEqual(run.restart(), "restored")
        self.check_recovery_without_writes(run, lambda: run.queue("LEAD", "alias", now=20))


    def test_inconsistent_retained_request_does_not_admit_same_request_again(self):
        for confirmed in (False, True):
            for candidate in ("task", "alias"):
                with self.subTest(confirmed=confirmed, candidate=candidate):
                    run = self.new_run()
                    original = deepcopy(run.messages["task"])
                    self.assertEqual(run.queue("LEAD", "task"), "queued")
                    if confirmed:
                        self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
                        self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
                    key = wire([original[name] for name in ("project", "sender", "request_id")]).decode()
                    self.assertEqual(run.state["requests"].pop(key), "task")
                    retained = run.state["accepted"]["task"]
                    retained["request_id"] = "damaged-retained-key"
                    self.assertEqual(run.restart(), "restored")
                    digest = run.state["local"]["LEAD"]["task"]["digest"]
                    self.assertEqual(digest, hashlib.sha256(wire(original)).hexdigest())
                    self.assertNotEqual(digest, hashlib.sha256(wire(run.state["accepted"]["task"])).hexdigest())
                    run.messages[candidate] = original
                    self.check_recovery_without_writes(run, lambda: run.queue("LEAD", candidate, now=20))

    def test_inconsistent_retained_request_leaves_other_destination_available(self):
        run = self.new_run()
        self.assertEqual(run.queue("LEAD", "task"), "queued")
        key = wire([self.task[name] for name in ("project", "sender", "request_id")]).decode()
        self.assertEqual(run.state["requests"].pop(key), "task")
        run.state["accepted"]["task"]["request_id"] = "damaged-retained-key"
        self.assertEqual(run.restart(), "restored")
        original = wire(run.state["accepted"]["task"])
        builder = wire(run.state["assignments"]["BUILDER"])
        run.messages["other_destination"] = dict(run.messages["next_task"], to=["PEER"])

        self.assertEqual(run.queue("LEAD", "other_destination", now=20), "queued")
        self.assertEqual(run.state["queues"], {"BUILDER": ["task"], "PEER": ["other_destination"]})
        self.assertEqual(run.state["assignments"]["PEER"]["other_destination"]["position"], 1)
        self.assertEqual(wire(run.state["assignments"]["BUILDER"]), builder)
        self.assertEqual(wire(run.state["accepted"]["task"]), original)

    def test_recorded_done_retry_requires_intact_accepted_receipt(self):
        for phase in ("recorded", "applied", "confirmed"):
            for evidence in ("intact", "missing", "contradictory"):
                with self.subTest(phase=phase, evidence=evidence):
                    run, actor, _, applied, _ = self.recovery_head("done")
                    if phase in ("applied", "confirmed"):
                        self.assertEqual(run.deliver(actor, "done"), applied)
                    if phase == "confirmed":
                        self.assertEqual(run.confirm(actor, "done", 10), "confirmed")
                    if evidence == "missing":
                        del run.state["accepted"]["done"]
                    elif evidence == "contradictory":
                        run.state["accepted"]["done"]["action"] = "ACK"
                    self.assertEqual(run.restart(), "restored")
                    if evidence == "missing":
                        self.check_recovery_without_writes(
                            run, lambda: run.receipt_export("done"), ("suppressed",),
                        )
                    expected = ("replay",) if evidence == "intact" else ("reconcile",)
                    self.check_recovery_without_writes(run, lambda: run.receipt("BUILDER", "done"), expected)


    def test_used_request_key_cannot_be_redirected_after_restore(self):
        for confirmed in (False, True):
            for name in ("task", "alias"):
                with self.subTest(confirmed=confirmed, name=name):
                    run = self.new_run()
                    original = deepcopy(run.messages["task"])
                    self.assertEqual(run.queue("LEAD", "task"), "queued")
                    if confirmed:
                        self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
                        self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
                    key = wire([original[field] for field in ("project", "sender", "request_id")]).decode()
                    self.assertEqual(run.state["requests"].pop(key), "task")
                    run.state["accepted"]["task"]["request_id"] = "different-retained-key"
                    self.assertEqual(run.restart(), "restored")
                    digest = run.state["local"]["LEAD"]["task"]["digest"]
                    self.assertEqual(digest, hashlib.sha256(wire(original)).hexdigest())

                    run.messages[name] = dict(original, to=["PEER"])
                    self.check_recovery_without_writes(run, lambda: run.queue("LEAD", name, now=20))

    def test_recipient_evidence_holds_request_when_sender_copy_is_missing(self):
        for confirmed in (False, True):
            for name in ("task", "alias"):
                with self.subTest(confirmed=confirmed, name=name):
                    run = self.new_run()
                    original = deepcopy(run.messages["task"])
                    self.assertEqual(run.queue("LEAD", "task"), "queued")
                    self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
                    if confirmed:
                        self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
                    key = wire([original[field] for field in ("project", "sender", "request_id")]).decode()
                    self.assertEqual(run.state["requests"].pop(key), "task")
                    run.state["accepted"]["task"]["request_id"] = "different-retained-key"
                    del run.state["local"]["LEAD"]["task"]
                    self.assertEqual(run.restart(), "restored")
                    replica = run.state["local"]["BUILDER"]["task"]
                    self.assertEqual(replica["digest"], hashlib.sha256(wire(original)).hexdigest())

                    run.messages[name] = original
                    self.check_recovery_without_writes(run, lambda: run.queue("LEAD", name, now=20))

    def test_intact_request_key_still_replays_conflicts_and_expires_after_restore(self):
        run = self.new_run()
        self.assertEqual(run.queue("LEAD", "task"), "queued")
        self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
        self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
        original = deepcopy(run.messages["task"])
        key = wire([original[field] for field in ("project", "sender", "request_id")]).decode()
        self.assertEqual(run.state["requests"].pop(key), "task")
        self.assertEqual(run.restart(), "restored")
        for changed, now, result in (
            (True, 20, "conflict"),
            (False, 10 + RETENTION_SECONDS, "replay"),
            (False, 11 + RETENTION_SECONDS, "stale"),
        ):
            with self.subTest(changed=changed, now=now):
                run.messages["alias"] = dict(original, to=["PEER"]) if changed else original
                self.check_recovery_without_writes(
                    run, lambda: run.queue("LEAD", "alias", now=now), (result,),
                )

    def recorded_done_at_phase(self, phase):
        run, actor, _, applied, _ = self.recovery_head("done")
        if phase in ("applied", "confirmed"):
            self.assertEqual(run.deliver(actor, "done"), applied)
        if phase == "confirmed":
            self.assertEqual(run.confirm(actor, "done", 10), "confirmed")
        run.receipts["alias"] = deepcopy(run.receipts["done"])
        return run, actor

    def test_recorded_done_retry_holds_when_marker_or_accepted_event_id_is_lost(self):
        for phase in ("recorded", "applied", "confirmed"):
            for damage in ("intact", "missing_marker", "moved_accepted"):
                run, _ = self.recorded_done_at_phase(phase)
                if damage == "missing_marker":
                    receipt = run.receipts["done"]
                    marker = [receipt[field] for field in ("project", "event", "recipient", "action")]
                    run.state["receipt_ids"].remove(marker)
                elif damage == "moved_accepted":
                    run.state["accepted"]["unassigned"] = run.state["accepted"].pop("done")
                self.assertEqual(run.restart(), "restored")
                expected = ("replay",) if damage == "intact" else ("reconcile",)
                with self.subTest(phase=phase, damage=damage, operation="export"):
                    export = "local" if phase == "recorded" and damage == "intact" else "suppressed"
                    self.check_recovery_without_writes(run, lambda: run.receipt_export("done"), (export,))
                for name in ("done", "alias"):
                    with self.subTest(phase=phase, damage=damage, operation=name):
                        restored = wire(run.state)
                        try:
                            self.check_recovery_without_writes(run, lambda: run.receipt("BUILDER", name), expected)
                        finally:
                            run.state = json.loads(restored)

    def test_recorded_done_retry_holds_on_inconsistent_delivery_evidence(self):
        for phase, damage in (
            ("recorded", "missing_assignment"),
            ("recorded", "contradictory_assignment"),
            ("recorded", "missing_queue_entry"),
            ("recorded", "duplicate_queue_entry"),
            ("applied", "missing_applied_entry"),
            ("applied", "duplicate_applied_entry"),
            ("confirmed", "contradictory_local_digest"),
        ):
            run, actor = self.recorded_done_at_phase(phase)
            if damage == "missing_assignment":
                del run.state["assignments"][actor]["done"]
            elif damage == "contradictory_assignment":
                run.state["assignments"][actor]["done"]["position"] += 1
            elif damage == "missing_queue_entry":
                run.state["queues"][actor].remove("done")
            elif damage == "duplicate_queue_entry":
                run.state["queues"][actor].append("done")
            elif damage == "missing_applied_entry":
                run.state["applied_deliveries"][actor].remove("done")
            elif damage == "duplicate_applied_entry":
                run.state["applied_deliveries"][actor].append("done")
            elif damage == "contradictory_local_digest":
                run.state["local"][actor]["done"]["digest"] = "0" * 64
            self.assertEqual(run.restart(), "restored")
            with self.subTest(damage=damage, operation="export"):
                self.check_recovery_without_writes(run, lambda: run.receipt_export("done"), ("suppressed",))
            with self.subTest(damage=damage, operation="alias"):
                self.check_recovery_without_writes(run, lambda: run.receipt("BUILDER", "alias"))


    def check_recovery_read_reconciles(self, run, action):
        before = wire(run.state)
        try:
            with self.assertRaisesRegex(ValueError, "^reconcile$"):
                action()
        finally:
            self.assertEqual(wire(run.state), before)

    def test_altered_message_cannot_be_paged_applied_or_confirmed(self):
        for phase, operation in (
            ("queued", "page"), ("applied", "page"),
            ("queued", "deliver"), ("applied", "deliver"), ("confirmed", "deliver"),
            ("applied", "confirm"), ("confirmed", "confirm"),
            ("altered_delivery", "deliver"), ("altered_delivery", "confirm"),
        ):
            with self.subTest(phase=phase, operation=operation):
                run = self.new_run()
                self.assertEqual(run.queue("LEAD", "task"), "queued")
                if phase != "queued":
                    self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
                if phase == "confirmed":
                    self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
                run.state["accepted"]["task"]["body_b64"] = "eA=="
                self.assertNotEqual(run.state["origins"]["task"]["digest"],
                                    hashlib.sha256(wire(run.state["accepted"]["task"])).hexdigest())
                if phase == "altered_delivery":
                    # Simulate recipient evidence already written from the altered payload.
                    run.state["local"]["BUILDER"]["task"]["digest"] = hashlib.sha256(
                        wire(run.state["accepted"]["task"])
                    ).hexdigest()
                self.assertEqual(run.restart(), "restored")

                if operation == "page":
                    self.check_recovery_read_reconciles(run, lambda: run.page("BUILDER"))
                elif operation == "deliver":
                    self.check_recovery_without_writes(run, lambda: run.deliver("BUILDER", "task"))
                else:
                    self.check_recovery_without_writes(run, lambda: run.confirm("BUILDER", "task", 20))

    def test_missing_origin_cannot_replay_message_confirmation(self):
        run = self.new_run()
        self.assertEqual(run.queue("LEAD", "task"), "queued")
        self.assertEqual(run.deliver("BUILDER", "task"), "inserted")
        self.assertEqual(run.confirm("BUILDER", "task", 10), "confirmed")
        scope, _, _ = run.page("BUILDER")
        confirmation = wire({"v": 1, "scope": scope, "through": 1})
        self.assertEqual(run.restart(), "restored")
        for raw in (None, confirmation):
            with self.subTest(origin="intact", raw=raw is not None):
                self.check_recovery_without_writes(
                    run, lambda: run.confirm("BUILDER", "task", 20, raw=raw), ("replay",),
                )
        del run.state["origins"]["task"]
        self.assertEqual(run.restart(), "restored")
        for raw in (None, confirmation):
            with self.subTest(origin="missing", raw=raw is not None):
                self.check_recovery_without_writes(
                    run, lambda: run.confirm("BUILDER", "task", 20, raw=raw),
                )

    def test_altered_receipt_cannot_be_paged_applied_or_confirmed(self):
        for phase, operation in (
            ("recorded", "page"), ("applied", "page"),
            ("recorded", "deliver"), ("applied", "deliver"), ("confirmed", "deliver"),
            ("applied", "confirm"), ("confirmed", "confirm"),
        ):
            with self.subTest(phase=phase, operation=operation):
                run, actor = self.recorded_done_at_phase(phase)
                run.state["accepted"]["done"]["action"] = "ACK"
                self.assertEqual(run.restart(), "restored")
                if operation == "page":
                    self.check_recovery_read_reconciles(run, lambda: run.page(actor))
                elif operation == "deliver":
                    self.check_recovery_without_writes(run, lambda: run.deliver(actor, "done"))
                else:
                    self.check_recovery_without_writes(run, lambda: run.confirm(actor, "done", 20))

    def test_altered_ack_cannot_report_fanout_completion(self):
        for confirm_ack in (False, True):
            with self.subTest(confirm_ack=confirm_ack):
                run = self.new_run()
                self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
                for actor in ("BUILDER", "PEER"):
                    self.assertEqual(run.deliver(actor, "multi_task"), "inserted")
                self.assertEqual(run.receipt("PEER", "peer_done"), "recorded")
                self.assertEqual(run.deliver("LEAD", "peer_done"), "receipt_applied")
                self.assertEqual(run.confirm("LEAD", "peer_done", 10), "confirmed")
                self.assertEqual(run.receipt("BUILDER", "ack"), "recorded")
                self.assertEqual(run.deliver("LEAD", "ack"), "receipt_applied")
                if confirm_ack:
                    self.assertEqual(run.confirm("LEAD", "ack", 11), "confirmed")
                before = wire(run.state)
                self.assertEqual(run.pending("multi_task"), ["BUILDER"])
                self.assertEqual(wire(run.state), before)
                run.state["accepted"]["ack"]["action"] = "DONE"
                self.assertEqual(run.restart(), "restored")

                self.check_recovery_read_reconciles(run, lambda: run.pending("multi_task"))

    def test_unrelated_damage_keeps_valid_fanout_completion_and_replays(self):
        run = self.new_run()
        run.messages["unrelated"] = dict(run.messages["task"], to=["PEER"])
        self.assertEqual(run.queue("LEAD", "unrelated"), "queued")
        self.assertEqual(run.deliver("PEER", "unrelated"), "inserted")
        self.assertEqual(run.confirm("PEER", "unrelated", 5), "confirmed")
        self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
        for actor in ("BUILDER", "PEER"):
            self.assertEqual(run.deliver(actor, "multi_task"), "inserted")
        run.state["accepted"]["unrelated"]["body_b64"] = "eA=="
        self.assertEqual(run.restart(), "restored")
        before = wire(run.state)
        self.assertEqual(run.pending("multi_task"), ["BUILDER", "PEER"])
        self.assertEqual(wire(run.state), before)
        for actor, name, pending in (("BUILDER", "done", ["PEER"]), ("PEER", "peer_done", [])):
            with self.subTest(actor=actor):
                self.assertEqual(run.receipt(actor, name), "recorded")
                self.assertEqual(run.deliver("LEAD", name), "receipt_applied")
                self.assertEqual(run.confirm("LEAD", name, 10), "confirmed")
                self.check_recovery_without_writes(run, lambda: run.receipt(actor, name), ("replay",))
                self.check_recovery_without_writes(run, lambda: run.confirm("LEAD", name, 20), ("replay",))
                before = wire(run.state)
                self.assertEqual(run.pending("multi_task"), pending)
                self.assertEqual(wire(run.state), before)


    def damage_restored_receipt_assignment(self, run, name, fault, *, local):
        if fault == "parent assignment":
            del run.state["assignments"]["BUILDER"]["multi_task"]
        else:
            run.state["local"].setdefault("PEER", {})[name] = dict(local)
        self.assertEqual(run.restart(), "restored")

    def test_receipt_delivery_requires_original_assignment_and_unique_local_copy(self):
        for name in ("done", "ack"):
            for fault in ("parent assignment", "foreign local copy"):
                for phase in ("before apply", "after apply", "after confirm"):
                    for raw in (False, True):
                        with self.subTest(name=name, fault=fault, phase=phase, raw=raw):
                            run = self.new_run()
                            self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
                            self.assertEqual(run.deliver("BUILDER", "multi_task"), "inserted")
                            self.assertEqual(run.receipt("BUILDER", name), "recorded")
                            scope, after, entries = run.page("LEAD")
                            self.assertEqual([entry["event_id"] for entry in entries], [name])
                            response = wire(frame(entries, after=after, scope=scope)) if raw else None
                            confirmation = wire({"v": 1, "scope": scope, "through": 1}) if raw else None
                            if phase != "before apply":
                                self.assertEqual(run.deliver("LEAD", name), "receipt_applied")
                            if phase == "after confirm":
                                self.assertEqual(run.confirm("LEAD", name, 10), "confirmed")
                            self.damage_restored_receipt_assignment(
                                run, name, fault, local=run._local_record("LEAD", name),
                            )
                            if phase == "before apply":
                                action = lambda: run.deliver("LEAD", name, raw=response)
                            else:
                                action = lambda: run.confirm("LEAD", name, 20, raw=confirmation)
                            self.check_recovery_without_writes(run, action)

    def test_damaged_receipt_assignment_holds_dependent_reads_and_replay(self):
        for fault in ("parent assignment", "foreign local copy"):
            for name in ("done", "ack"):
                for operation in ("page", "pending", "export", "receipt replay"):
                    with self.subTest(fault=fault, name=name, operation=operation):
                        run = self.new_run()
                        self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
                        self.assertEqual(run.deliver("BUILDER", "multi_task"), "inserted")
                        self.assertEqual(run.receipt("BUILDER", name), "recorded")
                        self.damage_restored_receipt_assignment(
                            run, name, fault, local=run._local_record("LEAD", name),
                        )
                        if operation == "page":
                            self.check_recovery_read_reconciles(run, lambda: run.page("LEAD"))
                        elif operation == "pending":
                            self.check_recovery_read_reconciles(run, lambda: run.pending("multi_task"))
                        elif operation == "export":
                            self.check_recovery_without_writes(run, lambda: run.receipt_export(name),
                                                               ("suppressed",))
                        else:
                            self.check_recovery_without_writes(run, lambda: run.receipt("BUILDER", name))

    def test_cumulative_confirmation_holds_damaged_receipt_but_accepts_intact_prefix(self):
        for fault in ("parent assignment", "foreign local copy"):
            for operation in ("intact prefix", "advance", "replay", "apply successor"):
                for raw in (False, True):
                    with self.subTest(fault=fault, operation=operation, raw=raw):
                        run, actor, successor, applied, _ = self.recovery_head("done")
                        scope, after, entries = run.page(actor)
                        response = wire(frame(entries, after=after, scope=scope))
                        self.assertEqual(run.deliver(actor, "done"), applied)
                        if operation in ("replay", "apply successor"):
                            self.assertEqual(run.confirm(actor, "done", 10), "confirmed")
                            scope, after, entries = run.page(actor)
                            response = wire(frame(entries, after=after, scope=scope))
                        if operation == "replay":
                            self.assertEqual(run.deliver(actor, successor), applied)
                            self.assertEqual(run.confirm(actor, successor, 11), "confirmed")
                        elif operation == "advance":
                            # Leave the first receipt applied but roll its position back,
                            # so the attempt covers both it and the newly applied successor.
                            self.assertEqual(run.confirm(actor, "done", 10), "confirmed")
                            self.assertEqual(run.deliver(actor, successor), applied)
                            run.state["confirmed"][actor] = 1
                        if operation == "intact prefix":
                            run.state["confirmed"][actor] = 0
                        self.damage_restored_receipt_assignment(
                            run, "done", fault, local=run.state["local"][actor]["done"],
                        )
                        if operation == "apply successor":
                            action = lambda: run.deliver(actor, successor, raw=response if raw else None)
                        else:
                            event, through = ("answer", 1) if operation == "intact prefix" else (successor, 3)
                            record = wire({"v": 1, "scope": scope, "through": through}) if raw else None
                            action = lambda: run.confirm(actor, event, 20, raw=record)
                        if operation == "intact prefix":
                            expected = deepcopy(run.state)
                            expected["confirmed"][actor] = 1
                            self.assertEqual(action(), "confirmed")
                            self.assertEqual(wire(run.state), wire(expected))
                        else:
                            self.check_recovery_without_writes(run, action)

    def test_intact_receipt_assignment_recovers_intent_and_preserves_fanout(self):
        for raw in (False, True):
            with self.subTest(raw=raw):
                run = self.new_run()
                self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
                for actor in ("BUILDER", "PEER"):
                    self.assertEqual(run.deliver(actor, "multi_task"), "inserted")
                    self.assertEqual(run.confirm(actor, "multi_task", 5), "confirmed")
                self.assertEqual(run.receipt("BUILDER", "ack"), "recorded")
                self.assertEqual(run.receipt("BUILDER", "done"), "recorded")
                self.assertEqual(run.receipt("PEER", "peer_done"), "recorded")
                run.state["inbound_receipts"].append("ack")
                self.assertEqual(run.restart(), "restored")
                for index, (sender, name, pending) in enumerate((
                    ("BUILDER", "ack", ["BUILDER", "PEER"]),
                    ("BUILDER", "done", ["PEER"]),
                    ("PEER", "peer_done", []),
                ), start=1):
                    scope, after, entries = run.page("LEAD")
                    response = wire(frame(entries, after=after, scope=scope)) if raw else None
                    record = wire({"v": 1, "scope": scope, "through": index}) if raw else None
                    self.assertEqual(run.deliver("LEAD", name, raw=response), "receipt_applied")
                    self.check_recovery_without_writes(
                        run, lambda: run.deliver("LEAD", name, raw=response), ("replay",),
                    )
                    self.assertEqual(run.confirm("LEAD", name, 10 + index, raw=record), "confirmed")
                    self.check_recovery_without_writes(run, lambda: run.pending("multi_task"), (pending,))
                    self.check_recovery_without_writes(run, lambda: run.receipt(sender, name), ("replay",))
                    self.check_recovery_without_writes(
                        run, lambda: run.confirm("LEAD", name, 20, raw=record), ("replay",),
                    )
                self.assertEqual(run.state["inbound_receipts"], ["ack", "done", "peer_done"])
                self.assertEqual(run.state["applied"]["multi_task"], ["ack", "done", "peer_done"])
                run.state["confirmed"]["LEAD"] = 2
                self.assertEqual(run.restart(), "restored")
                self.assertEqual(run.confirm("LEAD", "peer_done", 25, raw=record), "confirmed")
                self.assertEqual(run.state["delivery_confirmations"]["peer_done"], {"LEAD": 13})
                self.check_recovery_without_writes(run, lambda: run.pending("multi_task"), ([],))

    def test_receipt_confirmation_requires_complete_applied_evidence(self):
        for fault in ("original local mapping", "receipt identity", "delivery proof", "effect"):
            with self.subTest(fault=fault):
                run, actor, _, applied, _ = self.recovery_head("done")
                self.assertEqual(run.deliver(actor, "done"), applied)
                scope, _, _ = run.page(actor)
                confirmation = wire({"v": 1, "scope": scope, "through": 2})
                if fault == "original local mapping":
                    self.assertEqual(run.confirm(actor, "done", 10), "confirmed")
                    del run.state["local"][actor]["multi_task"]
                elif fault == "receipt identity":
                    run.state["receipt_ids"].clear()
                elif fault == "delivery proof":
                    run.state["applied_deliveries"][actor].remove("done")
                else:
                    run.state["applied"]["multi_task"].remove("done")
                self.assertEqual(run.restart(), "restored")
                self.check_recovery_without_writes(
                    run, lambda: run.confirm(actor, "done", 20, raw=confirmation),
                )

    def test_receipt_assignment_fault_does_not_hold_unrelated_traffic(self):
        for fault in ("parent assignment", "foreign local copy"):
            with self.subTest(fault=fault):
                run = self.new_run()
                run.messages["multi_task"] = dict(run.messages["multi_task"], to=["BUILDER"])
                self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
                self.assertEqual(run.deliver("BUILDER", "multi_task"), "inserted")
                self.assertEqual(run.receipt("BUILDER", "done"), "recorded")
                self.damage_restored_receipt_assignment(
                    run, "done", fault, local=run._local_record("LEAD", "done"),
                )
                run.messages["unrelated"] = dict(run.messages["next_task"], to=["PEER"])
                self.assertEqual(run.queue("LEAD", "unrelated"), "queued")
                self.assertEqual(run.deliver("PEER", "unrelated"), "inserted")
                self.assertEqual(run.confirm("PEER", "unrelated", 20), "confirmed")


    def test_receipt_denial_is_uniform_across_restored_receipt_history(self):
        for name in ("ack", "done"):
            for history in ("none", "intact", "marker-lost"):
                for revoked in (False, True):
                    with self.subTest(name=name, history=history, revoked=revoked):
                        run = self.new_run()
                        self.assertEqual(run.queue("LEAD", "multi_task"), "queued")
                        self.assertEqual(run.deliver("BUILDER", "multi_task"), "inserted")
                        receipt = run.receipts[name]
                        identity = [receipt[field] for field in ("project", "event", "recipient", "action")]
                        if history != "none":
                            self.assertEqual(run.receipt("BUILDER", name), "recorded")
                        if history == "marker-lost":
                            run.state["receipt_ids"].remove(identity)
                        if revoked:
                            run.routes["edges"]["A"].remove(["LEAD", "BUILDER", "TASK"])
                        self.assertEqual(run.restart(), "restored")
                        self.assertIsNotNone(run.principal("BUILDER"))
                        self.assertIs(run.active_assignment("BUILDER", "multi_task"), not revoked)

                        before = wire(run.state)
                        expected = deepcopy(run.state)
                        if revoked:
                            result = "forbidden"
                        elif history == "intact":
                            result = "replay"
                        elif history == "marker-lost":
                            result = "reconcile"
                        else:
                            result = "recorded"
                            parent = expected["assignments"]["BUILDER"]["multi_task"]
                            queue = expected["queues"].setdefault("LEAD", [])
                            queue.append(name)
                            expected["assignments"].setdefault("LEAD", {})[name] = {
                                "event": name,
                                "position": len(queue),
                                "source": parent["destination"],
                                "destination": parent["source"],
                                "revision": parent["revision"],
                                "edge": parent["edge"],
                            }
                            expected["accepted"][name] = receipt
                            expected["receipt_ids"].append(identity)
                            expected["origins"][name] = {
                                "identity": ["receipt", *identity],
                                "digest": hashlib.sha256(wire(receipt)).hexdigest(),
                            }
                        actual = run.receipt("BUILDER", name)
                        after = wire(run.state)
                        self.assertEqual(after, wire(expected))
                        self.assertEqual(actual, result,
                                         f"got {actual!r}, expected {result!r}, state_changed={after != before}")


if __name__ == "__main__":
    unittest.main()


V2_FIXTURE = Path(__file__).with_name("fixtures") / "v2.json"
V1_DIGEST = "80fa939f5654fa0c22b9c83d57755b798ff9dc702b18c9a110a4306cedf9f9bb"
V2_DIGEST = "6ffa0fd6c06d976fa87eafc3c439815d5bd0100e1d459b4a03f45c611d27a954"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def stored_fixture(path):
    """Bytes the pin compares.

    A checkout hashes the blob at HEAD when the working file is unmodified.
    An archive, or a file the enclosing repository does not track, hashes
    the file on disk.
    """
    resolved = path.resolve()
    repo = next((parent for parent in (resolved.parent, *resolved.parents)
                 if (parent / ".git").exists()), None)
    if repo is None:
        return path.read_bytes()
    relative = resolved.relative_to(repo).as_posix()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "core.autocrlf=false", *args],
            capture_output=True,
            creationflags=_NO_WINDOW,
        )

    if git("ls-files", "--error-unmatch", "--", relative).returncode != 0:
        return path.read_bytes()
    if git("diff", "--quiet", "HEAD", "--", relative).returncode != 0:
        raise RuntimeError("fixture differs from HEAD: " + relative)
    shown = git("show", f"HEAD:{relative}")
    if shown.returncode != 0:
        detail = shown.stderr.decode("utf-8", "replace")[-200:]
        raise RuntimeError("git show failed for " + relative + ": " + detail)
    return shown.stdout


class VersionTwoTests(unittest.TestCase):
    """Pins the version 2 checker. A missing function is missing behaviour."""

    def setUp(self):
        from tests.deployment import contract

        self.contract = contract
        self.v2 = json.loads(V2_FIXTURE.read_bytes())
        self.registration = self.v2["registration"]

    def need(self, *names):
        missing = [name for name in names if not callable(getattr(self.contract, name, None))]
        if missing:
            self.fail(
                ", ".join(missing)
                + " is missing: version 2 is not implemented, not a defect in shipped code"
            )
        found = [getattr(self.contract, name) for name in names]
        return found[0] if len(found) == 1 else found

    def test_v1_fixture_matches_the_published_digest(self):
        raw = stored_fixture(FIXTURE)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), V1_DIGEST)

    def test_v2_fixture_matches_the_published_digest(self):
        raw = stored_fixture(V2_FIXTURE)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), V2_DIGEST)

    def test_a_checkout_hashes_the_stored_blob_and_an_archive_hashes_the_file(self):
        payload = b'{"v":1}\n'
        crlf = payload.replace(b"\n", b"\r\n")
        changed = b'{"v":2}\n'
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            repo = root / "repo"
            repo.mkdir()
            def git(*args):
                proc = subprocess.run(
                    ["git", "-C", str(repo), "-c", "core.autocrlf=false",
                     "-c", "commit.gpgsign=false",
                     "-c", "user.email=digest@example.com",
                     "-c", "user.name=digest", *args],
                    capture_output=True,
                    creationflags=_NO_WINDOW,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace")[-300:])
            git("init")
            (repo / ".gitattributes").write_bytes(b"* text=auto eol=lf\n")
            target = repo / "fixture.json"
            target.write_bytes(payload)
            git("add", ".gitattributes", "fixture.json")
            git("commit", "-m", "pin")
            target.write_bytes(crlf)
            self.assertNotEqual(hashlib.sha256(target.read_bytes()).hexdigest(),
                                hashlib.sha256(payload).hexdigest())
            self.assertEqual(stored_fixture(target), payload)
            target.write_bytes(changed)
            with self.assertRaises(RuntimeError):
                stored_fixture(target)
            git("add", "fixture.json")
            with self.assertRaises(RuntimeError):
                stored_fixture(target)
            git("checkout", "HEAD", "--", "fixture.json")
            loose = root / "archive" / "fixture.json"
            loose.parent.mkdir()
            loose.write_bytes(crlf)
            self.assertEqual(stored_fixture(loose), crlf)
            nested = repo / "extracted" / "fixture.json"
            nested.parent.mkdir()
            nested.write_bytes(crlf)
            self.assertEqual(stored_fixture(nested), crlf)
            target.write_bytes(crlf)
            original = subprocess.run
            def show_fails(argv, *args, **kwargs):
                if isinstance(argv, list) and "show" in argv:
                    return subprocess.CompletedProcess(argv, 1, b"", b"fatal: missing")
                return original(argv, *args, **kwargs)
            subprocess.run = show_fails
            try:
                with self.assertRaises(RuntimeError):
                    stored_fixture(target)
            finally:
                subprocess.run = original

    def test_version_2_envelopes_stay_on_version_1_without_a_seat_or_session(self):
        self.assertEqual(self.v2["readings"]["missing_commit"], "reconcile")
        self.assertIn("seen does not bind", self.v2["readings"]["unfinished"])
        for name, event in self.v2["events"].items():
            with self.subTest(event=name):
                self.assertEqual(event["v"], 1)
                self.assertNotIn("seat", event)
                self.assertNotIn("session", event)
                self.assertEqual(self.contract.decode_envelope(wire(event)), event)

    def test_each_seat_routes_and_receives_only_its_own_labels(self):
        route, inbox = self.need("seat_route", "seat_inbox")
        seats = self.registration
        catalog = dict(self.v2["events"])
        catalog.update(self.v2.get("route_only", {}))
        for name, principal, event_name, expected in self.v2["routes"]:
            with self.subTest(route=name):
                before = deepcopy(seats)
                event = catalog[event_name]
                self.assertEqual(route(event, tuple(principal), seats), expected)
                self.assertEqual(seats, before)
                self.assertNotIn("seat", event)
                self.assertNotIn("session", event)
        entries = self.v2["deliveries"]
        for principal, ids in self.v2["inbox"]:
            with self.subTest(inbox=principal[1]):
                before = deepcopy(entries)
                visible = inbox(entries, tuple(principal), seats)
                self.assertEqual([item["id"] for item in visible], ids)
                self.assertEqual(entries, before)

    def _seat_frame(self, entries, *, after, scope):
        last = entries[-1]["position"] if entries else after
        fields = [scope["relay_id"], scope["project"], scope["seat"], scope["generation"], last]
        cursor = base64.urlsafe_b64encode(wire(fields)).rstrip(b"=").decode("ascii")
        return {"v": 2, "scope": scope, "after": after, "entries": entries, "cursor": cursor}

    def test_a_cursor_or_confirmation_from_another_seat_moves_nothing(self):
        decode, confirm = self.need("decode_seat_page", "seat_confirm")
        builder = {"relay_id": "r1", "project": "A", "seat": "seat-builder", "generation": 1}
        lead = dict(builder, seat="seat-lead")
        entry = {
            "position": 1, "delivery_id": "d-builder", "event_id": "task-1",
            "kind": "message", "payload": self.v2["events"]["lead-task"],
        }
        page = self._seat_frame([entry], after=0, scope=builder)
        self.assertEqual(decode(wire(page), scope=builder, after=0), page)
        state = {"confirmed": 0}

        def apply(record, *, applied=1, active=True):
            before = state["confirmed"]
            result = confirm(
                record, scope=builder, confirmed=before, applied=applied, active=active,
            )
            if result == "confirmed":
                state["confirmed"] = record["through"]
            self.assertEqual(
                state["confirmed"], record["through"] if result == "confirmed" else before,
            )
            return result

        record = {"v": 2, "scope": builder, "through": 1}
        self.assertEqual(apply(record), "confirmed")
        self.assertEqual(apply(record), "replay")
        self.assertEqual(apply(dict(record, through=2)), "gap")
        self.assertEqual(apply({"v": 2, "scope": lead, "through": 1}), "forbidden")
        with self.assertRaises(ValueError):
            decode(wire(self._seat_frame([entry], after=0, scope=lead)), scope=builder, after=0)
        self.assertEqual(state["confirmed"], 1)
        stale = {"v": 2, "scope": dict(builder, generation=2), "through": 1}
        self.assertEqual(apply(stale), "stale")
        self.assertEqual(apply({"v": 2, "scope": lead, "through": 1}, active=False), "forbidden")
        with self.assertRaises(ValueError):
            decode(b"x" * (PAGE_MAX + 1), scope=builder, after=0)
        self.assertEqual(state["confirmed"], 1)

    def test_sessions_bind_ack_and_do_not_reuse_an_id(self):
        issue, decide = self.need("issue_session", "session_result")
        sessions = self.v2["sessions"]
        original = deepcopy(sessions)
        first = issue("seat-builder", sessions)
        self.assertEqual(sessions, original)
        self.assertIsInstance(first, str)
        self.assertNotIn(first, sessions)
        extended = dict(sessions)
        extended[first] = {"seat": "seat-builder", "actor": "BUILDER", "state": "live"}
        second = issue("seat-builder", extended)
        self.assertEqual(sessions, original)
        self.assertIsInstance(second, str)
        self.assertNotEqual(first, second)
        self.assertNotIn(second, extended)
        for name, kind, context, binding, expected in self.v2["session_cases"]:
            with self.subTest(session=name):
                ctx = deepcopy(context)
                held = deepcopy(binding)
                table = deepcopy(sessions)
                before = (deepcopy(ctx), deepcopy(held), deepcopy(table))
                registration = deepcopy(self.registration)
                if kind == "new" and "session" not in ctx and expected.get("result") == "accepted":
                    issued = issue(ctx["seat"], table)
                    self.assertNotIn(issued, before[2])
                    self.assertEqual(expected, {"result": "accepted", "session": issued})
                elif kind == "new":
                    self.assertEqual(expected, {"result": "forbidden"})
                self.assertEqual(
                    decide(kind, ctx, table, held, registration), expected,
                )
                self.assertEqual((ctx, held, table), before)
                self.assertEqual(registration, self.registration)
                if "event" in ctx:
                    self.assertNotIn("session", ctx["event"])

    def test_handover_body_round_trips_and_a_missing_commit_changes_nothing(self):
        decode, decide = self.need("decode_handover", "handover_result")
        forms = self.v2["handover"]
        valid = wire(forms["valid"])
        self.assertEqual(self.contract.canonical(decode(valid)), valid)
        self.assertEqual(set(decode(valid)), set(forms["valid"]))
        for name, change in forms["invalid"]:
            with self.subTest(handover=name):
                bad = dict(forms["valid"])
                if "drop" in change:
                    bad.pop(change["drop"])
                else:
                    bad.update(change)
                raw = wire(bad)
                with self.assertRaises(ValueError):
                    decode(raw)
                self.assertEqual(
                    decide(raw, on_branch=True),
                    {"error": "invalid", "changed": False},
                )
        for name, body_name, on_branch, expected in forms["results"]:
            with self.subTest(handover=name):
                raw = wire(forms[body_name])
                result = decide(raw, on_branch=on_branch)
                want = dict(expected)
                if "error" not in want:
                    want["body"] = raw
                self.assertEqual(result, want)
                if forms[body_name]["uncommitted"]:
                    self.assertEqual(result["notice"][0], "uncommitted")
                    self.assertNotIn("changes", decode(raw))
                    self.assertNotIn("patch", decode(raw))
        for name in ("multiline", "long"):
            with self.subTest(handover=name):
                body = forms[name]
                raw = wire(body)
                self.assertEqual(decode(raw)["summary"], body["summary"])
        self.assertIn("\n", forms["multiline"]["summary"])
        self.assertGreater(len(forms["long"]["summary"].encode("utf-8")), 128)
        surrogate = forms["surrogate_wire"].encode("ascii")
        with self.assertRaises(ValueError):
            decode(surrogate)

    def test_a_handover_rides_inside_a_version_1_task(self):
        body = self.contract.canonical(self.v2["handover"]["valid"])
        event = dict(self.v2["events"]["lead-task"])
        event["body_b64"] = base64.b64encode(body).decode("ascii")
        decoded = self.contract.decode_envelope(wire(event))
        carried = base64.b64decode(decoded["body_b64"])
        self.assertEqual(self.contract.decode_handover(carried), self.v2["handover"]["valid"])

    def test_each_version_refuses_the_other_versions_scope(self):
        seat_scope = {"relay_id": "r1", "project": "A", "seat": "seat-builder", "generation": 1}
        device_scope = {"relay_id": "r1", "project": "A", "device": "desk", "generation": 1}
        with self.assertRaises(ValueError):
            self.contract.decode_seat_page(
                wire({"v": 2, "scope": device_scope, "after": 0, "entries": [], "cursor": "x"}),
                scope=seat_scope, after=0,
            )
        with self.assertRaises(ValueError):
            self.contract.decode_page(
                wire({"v": 1, "scope": seat_scope, "after": 0, "entries": [], "cursor": "x"}),
                scope=device_scope, after=0,
            )
        with self.assertRaises(ValueError):
            self.contract.decode_confirmation(wire({"v": 2, "scope": seat_scope, "through": 1}))
        with self.assertRaises(ValueError):
            self.contract.seat_confirm(
                {"v": 1, "scope": device_scope, "through": 1},
                scope=seat_scope, confirmed=0, applied=1,
            )

    def test_a_stand_in_that_accepts_a_bad_handover_fails_the_check(self):
        bad = dict(self.v2["handover"]["valid"])
        bad["summary"] = ""

        def check(decode):
            with self.assertRaises(ValueError):
                decode(wire(bad))

        def accept(raw):
            return json.loads(raw)

        with self.assertRaises(AssertionError):
            check(accept)
        check(self.contract.decode_handover)

    def test_handover_branch_names_follow_git_ref_format(self):
        # ponytail: "@" is invalid on purpose. git 2.53 check-ref-format --branch accepts it and prints @, because that switch treats @ as shorthand for HEAD. A handover must name a real branch, so this fixture refuses it. That is the one name stricter than the command.
        decode, decide = self.need("decode_handover", "handover_result")
        forms = self.v2["handover"]
        for name, branch in forms["branches"]["invalid"].items():
            bad = dict(forms["valid"])
            bad["branch"] = branch
            raw = wire(bad)
            for on_branch in (True, False):
                with self.subTest(branch=name, on_branch=on_branch):
                    got = decide(raw, on_branch=on_branch)
                    self.assertEqual(got, {"error": "invalid", "changed": False})
                    with self.assertRaises(ValueError):
                        decode(raw)
        for name, branch in forms["branches"]["valid"].items():
            body = dict(forms["valid"])
            body["branch"] = branch
            raw = wire(body)
            with self.subTest(branch=name):
                self.assertEqual(decode(raw)["branch"], branch)
                self.assertEqual(decide(raw, on_branch=True), {"changed": False, "body": raw})
                self.assertEqual(
                    decide(raw, on_branch=False),
                    {"error": "reconcile", "changed": False},
                )

    def test_a_branch_containing_at_brace_is_invalid(self):
        decode, decide = self.need("decode_handover", "handover_result")
        for branch in ("@{-1}", "main@{1}", "@{u}"):
            bad = dict(self.v2["handover"]["valid"])
            bad["branch"] = branch
            raw = wire(bad)
            for on_branch in (True, False):
                with self.subTest(branch=branch, on_branch=on_branch):
                    self.assertEqual(decide(raw, on_branch=on_branch),
                                     {"error": "invalid", "changed": False})
                    with self.assertRaises(ValueError):
                        decode(raw)

    def test_an_accept_everything_branch_check_fails_the_vector(self):
        bad = dict(self.v2["handover"]["valid"])
        bad["branch"] = self.v2["handover"]["branches"]["invalid"]["doubled_slash"]
        raw = wire(bad)

        def check(branch_ok):
            original = self.contract._branch_name
            self.contract._branch_name = branch_ok
            try:
                with self.assertRaises(ValueError):
                    self.contract.decode_handover(raw)
            finally:
                self.contract._branch_name = original

        with self.assertRaises(AssertionError):
            check(lambda value: True)
        check(self.contract._branch_name)

    def _routing(self):
        return json.loads(FIXTURE.read_bytes())["routing"]

    def _task(self, project, sender, recipient):
        return {
            "project": project,
            "sender": sender,
            "to": [recipient],
            "type": "TASK",
            "parent": None,
        }

    def test_a_project_with_devices_and_no_edges_is_forbidden(self):
        routing = self._routing()
        event = self._task("A", "LEAD", "BUILDER")
        principal = ("A", "LEAD")
        present = {"devices": routing["devices"], "edges": routing["edges"]}
        with self.subTest(case="known_edge"):
            self.assertEqual(self.contract.route_result(event, principal, present), "accepted")
        with self.subTest(case="unknown_project"):
            other = self._task("Z", "LEAD", "BUILDER")
            self.assertEqual(
                self.contract.route_result(other, ("Z", "LEAD"), present),
                "forbidden",
            )
        missing = {"devices": routing["devices"], "edges": dict(routing["edges"])}
        del missing["edges"]["A"]
        with self.subTest(case="project_absent_from_edges"):
            before = deepcopy({"routes": missing, "event": event})
            result = self.contract.route_result(event, principal, missing)
            self.assertEqual(result, "forbidden")
            self.assertEqual({"routes": missing, "event": event}, before)
        no_edges = {"devices": routing["devices"]}
        with self.subTest(case="edges_key_absent"):
            self.assertEqual(self.contract.route_result(event, principal, no_edges), "forbidden")
        no_devices = {"edges": routing["edges"]}
        with self.subTest(case="devices_key_absent"):
            self.assertEqual(
                self.contract.route_result(event, principal, no_devices),
                "forbidden",
            )
        with self.subTest(case="principal_missing_project"):
            self.assertIsNone(
                self.contract.registered_principal(
                    ("Z", "left", "LEAD"),
                    {"devices": routing["devices"]},
                )
            )
        with self.subTest(case="principal_devices_key_absent"):
            self.assertIsNone(self.contract.registered_principal(("A", "left", "LEAD"), {}))

    def test_a_raising_route_check_fails_the_vector(self):
        routing = self._routing()
        routes = {"devices": routing["devices"], "edges": dict(routing["edges"])}
        del routes["edges"]["A"]
        event = self._task("A", "LEAD", "BUILDER")

        def check(route):
            self.assertEqual(route(event, ("A", "LEAD"), routes), "forbidden")

        def raise_key(*args, **kwargs):
            raise KeyError("edges")

        with self.assertRaises(KeyError):
            check(raise_key)

    def _scenario_v2(self):
        from tests.deployment import scenario

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = scenario.main(["V2"])
        return code, json.loads(buf.getvalue())

    def test_an_accept_everything_stand_in_fails_scenario_v2(self):
        from tests.deployment import scenario

        stand_ins = {
            "seat_route": lambda *args, **kwargs: "accepted",
            "seat_confirm": lambda *args, **kwargs: "confirmed",
            "session_result": lambda *args, **kwargs: {"result": "accepted", "session": "s-live"},
        }
        for name, stand_in in stand_ins.items():
            with self.subTest(checker=name):
                original = getattr(scenario, name)
                setattr(scenario, name, stand_in)
                try:
                    code, result = self._scenario_v2()
                finally:
                    setattr(scenario, name, original)
                self.assertEqual(
                    (code, result.get("case"), result.get("status")),
                    (1, "V2", "fail"),
                    result.get("status"),
                )

    def test_scenario_v2_reports_the_seat_session_and_handover_checks(self):
        with tempfile.TemporaryDirectory() as scratch:
            private = Path(scratch) / "private"
            private.mkdir()
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "tests.deployment.scenario", "V2"],
                cwd=ROOT, env=child_env(private, private / "store"),
                check=False, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        self.assertEqual(
            proc.returncode, 0,
            "scenario V2 is missing: version 2 is not implemented, not a defect in shipped code",
        )
        result = json.loads(proc.stdout)
        self.assertEqual((result["case"], result["status"]), ("V2", "pass"))
        missing = sorted(set(self.v2["scenario"]) - set(result["simulated"]))
        self.assertEqual(missing, [], "scenario V2 did not record the new checks")
        self.assertEqual(result["simulated"], self.v2["scenario"])
