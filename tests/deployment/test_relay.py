"""Independent C1/C2 regressions for the local SQLite relay and v1 wire contract."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, closing
from copy import deepcopy
import importlib
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest

from tests.deployment import contract


FIXTURE = Path(__file__).with_name("fixtures") / "v1.json"
LEAD = ("A", "left", "LEAD")
BUILDER = ("A", "right", "BUILDER")
PEER = ("A", "third", "PEER")
RELAY_ID = "test-relay"
PAGE_BYTES = 4_194_304
ENVELOPE_BYTES = 1_048_576
WINDOW = 2_592_000


def wire(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def cursor(scope, position):
    fields = [scope[key] for key in ("relay_id", "project", "device", "generation")]
    return base64.urlsafe_b64encode(wire([*fields, position])).rstrip(b"=").decode("ascii")


def page_wire(scope, after, entries):
    end = entries[-1]["position"] if entries else after
    return wire(dict(v=1, scope=scope, after=after, entries=entries, cursor=cursor(scope, end)))


def sized_envelope(template, size):
    # Base64 grows in quanta of four. Adjust a legal header by up to three bytes.
    for width in range(1, 5):
        payload = dict(template, thread="t" * width, body_b64="")
        count = size - len(wire(payload))
        if count >= 4 and count % 4 == 0:
            payload["body_b64"] = base64.b64encode(b"x" * (3 * (count // 4))).decode("ascii")
            return payload
    raise AssertionError(f"unable to construct envelope of {size} bytes")


class RelayFixtureTests(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads(FIXTURE.read_bytes())

    def test_fixture_canonical_pages_and_confirmation_vectors(self):
        for name, vector in self.fixture["pages"].items():
            with self.subTest(page=name):
                self.assertEqual(page_wire(vector["scope"], vector["after"], vector["entries"]), wire(vector))
                self.assertEqual(contract.decode_page(wire(vector), scope=vector["scope"],
                                                      after=vector["after"]), vector)
        for index, vector in enumerate(self.fixture["confirmations"]):
            with self.subTest(confirmation=index):
                record = vector["record"]
                if "wire" in vector:
                    self.assertEqual(wire(record), vector["wire"].encode("utf-8"))
                if vector["expected"] == "invalid":
                    with self.assertRaises(ValueError):
                        contract.decode_confirmation(wire(record))
                else:
                    self.assertEqual(contract.confirm_result(
                        contract.decode_confirmation(wire(record)),
                        scope=self.fixture["pages"]["full"]["scope"],
                        confirmed=vector["confirmed"], applied=vector["applied"],
                        active=vector["active"],
                    ), vector["expected"])

    def test_fixture_exact_page_budget_includes_cursor_and_wrapper(self):
        seed = self.fixture["pages"]["full"]
        scope = seed["scope"]
        entries = [
            dict(seed["entries"][0], position=position, delivery_id=f"d{position}",
                 event_id=f"e{position}", payload=sized_envelope(
                     dict(self.fixture["task"], request_id=f"fixture-{position}"), ENVELOPE_BYTES,
                 ))
            for position in range(1, 5)
        ]
        for size, accepted in self.fixture["boundaries"]["page"]:
            with self.subTest(size=size):
                fourth = entries[-1]
                rest = entries[:-1]
                overhead = len(page_wire(scope, 0, [*rest, dict(fourth, payload={})])) - 2
                template = dict(self.fixture["task"], request_id="fixture-4")
                tuned = [*rest, dict(fourth, payload=sized_envelope(template, size - overhead))]
                raw = page_wire(scope, 0, tuned)
                self.assertEqual(len(raw), size)
                self.assertEqual(len(contract.page_prefix(tuned, scope=scope)), accepted)
                if accepted == len(tuned):
                    self.assertEqual(contract.decode_page(raw, scope=scope, after=0)["entries"], tuned)
                else:
                    with self.assertRaises(ValueError):
                        contract.decode_page(raw, scope=scope, after=0)


class RelayTests(unittest.TestCase):
    def setUp(self):
        try:
            api = importlib.import_module("relay")
        except ModuleNotFoundError as error:
            if error.name != "relay":
                raise
            milestone = self._testMethodName.split("_")[1].upper()
            self.fail(f"{milestone} requires the new persistent relay API")
        self.Relay, self.RelayError = api.Relay, api.RelayError
        self.fixture = json.loads(FIXTURE.read_bytes())
        self.routes = self.fixture["routing"]
        area = self.enterContext(tempfile.TemporaryDirectory(prefix="currierforge relay "))
        self.path = Path(area) / "private.sqlite"
        self.relay = self.Relay(self.path, relay_id=RELAY_ID, routes=deepcopy(self.routes))
        self.addCleanup(self.close_relay)

    def close_relay(self):
        if self.relay is not None:
            relay, self.relay = self.relay, None
            relay.close()

    def reopen(self, routes=None):
        self.close_relay()
        self.relay = self.Relay(self.path, relay_id=RELAY_ID,
                                routes=deepcopy(self.routes if routes is None else routes))

    def saved(self):
        with closing(sqlite3.connect(self.path)) as db:
            return tuple(db.iterdump())

    def original_rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            return (
                db.execute("SELECT * FROM relay_meta ORDER BY singleton").fetchall(),
                db.execute("SELECT * FROM events ORDER BY event_id").fetchall(),
                db.execute("SELECT * FROM streams ORDER BY project, device").fetchall(),
                db.execute("SELECT * FROM deliveries ORDER BY project, device, position").fetchall(),
            )

    def sql(self, statement, params=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(statement, params).rowcount

    def reject(self, codes, action):
        before = self.saved()
        try:
            with self.assertRaises(self.RelayError) as raised:
                action()
            if isinstance(codes, str):
                codes = (codes,)
            self.assertIn(raised.exception.code, codes)
        finally:
            self.assertEqual(self.saved(), before, "a refused operation wrote to the relay")

    def submit(self, payload, principal=LEAD, now=10):
        event = self.relay.submit(principal, wire(payload), now=now)
        self.assertIsInstance(event, str)
        self.assertTrue(event)
        return event

    def pull(self, principal, *, after=0, limit=None, start=None):
        args = {} if limit is None else {"limit": limit}
        if start is not None:
            args["cursor"] = start
        raw = self.relay.pull(principal, **args)
        self.assertIsInstance(raw, bytes)
        page = json.loads(raw)
        scope = page["scope"]
        self.assertEqual({key: scope[key] for key in ("relay_id", "project", "device")},
                         dict(relay_id=RELAY_ID, project=principal[0], device=principal[1]))
        self.assertEqual(raw, page_wire(scope, after, page["entries"]))
        self.assertEqual(contract.decode_page(raw, scope=scope, after=after,
                                              limit=50 if limit is None else limit), page)
        return page

    def confirmation(self, page, through):
        return wire(dict(v=1, scope=page["scope"], through=through))

    def apply(self, principal, page, entry):
        self.relay.record_applied(principal, entry, scope=page["scope"])

    def apply_confirm(self, principal, page, now=20):
        for entry in page["entries"]:
            self.apply(principal, page, entry)
        self.assertEqual(self.relay.confirm(
            principal, self.confirmation(page, page["entries"][-1]["position"]), now=now,
        ), "confirmed")

    def original(self):
        payload = self.fixture["task"]
        event = self.submit(payload)
        assigned = self.pull(BUILDER)
        self.assertEqual([entry["event_id"] for entry in assigned["entries"]], [event])
        self.apply_confirm(BUILDER, assigned)
        return event

    def test_c1_refuses_non_file_sqlite_targets_before_admission(self):
        targets = ("", ":memory:", "file::memory:", "file:queue?mode=memory")
        for target in targets:
            with self.subTest(target=target), chdir(self.path.parent):
                def open_target():
                    return self.Relay(target, relay_id=RELAY_ID, routes=deepcopy(self.routes))

                try:
                    candidate = open_target()
                except self.RelayError as error:
                    self.assertEqual(error.code, "invalid")
                    continue
                with closing(candidate):
                    event = candidate.submit(LEAD, wire(self.fixture["multi_task"]), now=10)
                    before = [len(json.loads(candidate.pull(actor))["entries"])
                              for actor in (BUILDER, PEER)]
                with closing(open_target()) as reopened:
                    after = [len(json.loads(reopened.pull(actor))["entries"])
                             for actor in (BUILDER, PEER)]
                self.fail(f"constructor accepted {target!r} and admitted {event!r}; "
                          f"recipient counts before close {before}, after reopen {after}")

    def test_c1_normal_sqlite_path_keeps_event_and_fanout_after_reopen(self):
        payload = self.fixture["multi_task"]
        event = self.submit(payload)
        self.reopen()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT event_id FROM events").fetchall(), [(event,)])
            self.assertEqual(db.execute("SELECT event_id FROM deliveries").fetchall(),
                             [(event,), (event,)])
        before = self.saved()
        self.assertEqual(self.submit(payload, now=11), event)
        self.assertEqual(self.saved(), before)

    def test_c2_fanout_confirmation_clock_cannot_precede_other_recipient(self):
        for now in (49, 50):
            with self.subTest(now=now):
                self.path = self.path.with_name(f"fanout-{now}.sqlite")
                self.reopen()
                payload = self.fixture["multi_task"]
                self.submit(payload, now=10)
                builder, peer = self.pull(BUILDER), self.pull(PEER)
                self.apply(BUILDER, builder, builder["entries"][0])
                self.apply(PEER, peer, peer["entries"][0])
                self.assertEqual(self.relay.confirm(
                    BUILDER, self.confirmation(builder, 1), now=50,
                ), "confirmed")
                self.reopen()
                confirmation = self.confirmation(peer, 1)
                if now == 49:
                    self.reject("reconcile", lambda: self.relay.confirm(PEER, confirmation, now=now))
                else:
                    self.assertEqual(self.relay.confirm(PEER, confirmation, now=now), "confirmed")
                    before = self.saved()
                    self.assertEqual(self.relay.confirm(PEER, confirmation, now=50 + WINDOW),
                                     "replay")
                    self.assertEqual(self.saved(), before)
                    original = self.original_rows()
                    with self.assertRaises(self.RelayError) as expired:
                        self.relay.submit(LEAD, wire(payload), now=51 + WINDOW)
                    self.assertEqual(expired.exception.code, "stale")
                    self.assertEqual(self.original_rows(), original)
                    self.reject("stale", lambda: self.relay.submit(
                        LEAD, wire(payload), now=51 + WINDOW,
                    ))

    def test_c2_successor_confirmation_clock_covers_other_recipient_on_earlier_event(self):
        for replay in (False, True):
            for now in (49, 50):
                with self.subTest(replay=replay, now=now):
                    self.path = self.path.with_name(f"prefix-{replay}-{now}.sqlite")
                    self.reopen()
                    first = self.submit(self.fixture["multi_task"], now=10)
                    second = self.submit(self.fixture["next_task"], now=11)
                    builder, peer = self.pull(BUILDER), self.pull(PEER)
                    self.assertEqual([entry["event_id"] for entry in builder["entries"]],
                                     [first, second])
                    self.assertEqual([entry["event_id"] for entry in peer["entries"]], [first])
                    for entry in builder["entries"]:
                        self.apply(BUILDER, builder, entry)
                    earlier = self.confirmation(builder, 1)
                    successor = self.confirmation(builder, 2)
                    self.assertEqual(self.relay.confirm(BUILDER, earlier, now=20), "confirmed")
                    if replay:
                        self.assertEqual(self.relay.confirm(
                            BUILDER, successor, now=30,
                        ), "confirmed")
                    self.apply_confirm(PEER, peer, now=50)
                    self.reopen()
                    before = self.saved()
                    self.assertEqual(self.relay.confirm(BUILDER, earlier, now=50), "replay")
                    self.assertEqual(self.saved(), before)
                    if now == 49:
                        self.reject("reconcile", lambda: self.relay.confirm(
                            BUILDER, successor, now=now,
                        ))
                    else:
                        self.assertEqual(self.relay.confirm(BUILDER, successor, now=now),
                                         "replay" if replay else "confirmed")
                        if replay:
                            self.assertEqual(self.saved(), before)



    def test_c1_fanout_is_atomic_at_a_late_sqlite_failure(self):
        self.sql("""
            CREATE TRIGGER reject_late_delivery BEFORE INSERT ON deliveries
            WHEN NEW.project = 'A' AND NEW.device = 'third'
                 AND EXISTS (SELECT 1 FROM deliveries WHERE event_id = NEW.event_id AND device = 'right')
            BEGIN
                SELECT RAISE(ABORT, 'synthetic failure after first assignment');
            END
        """)
        payload = self.fixture["multi_task"]
        self.reject("reconcile", lambda: self.relay.submit(LEAD, wire(payload), now=10))
        self.sql("DROP TRIGGER reject_late_delivery")
        self.reopen()
        event = self.submit(payload)
        self.assertEqual(self.submit(payload, now=11), event)
        first, second = self.pull(BUILDER), self.pull(PEER)
        for page in (first, second):
            self.assertEqual([(entry["event_id"], entry["position"], entry["payload"])
                              for entry in page["entries"]], [(event, 1, payload)])
        self.assertNotEqual(first["entries"][0]["delivery_id"], second["entries"][0]["delivery_id"])

    def test_c1_exact_pending_retry_and_changed_content_after_reopen(self):
        task = self.fixture["multi_task"]
        event = self.submit(task)
        next_payload = self.fixture["next_task"]
        next_event = self.submit(next_payload, now=11)
        self.close_relay()
        self.reopen()
        before = self.saved()
        self.assertEqual(self.submit(task, now=WINDOW + 11), event)
        self.assertEqual(self.saved(), before)
        for change in (
            dict(task, to=list(reversed(task["to"]))),
            dict(task, body_b64=base64.b64encode("cafe\u0301\r\n===\n".encode()).decode()),
        ):
            self.reject("conflict", lambda: self.relay.submit(LEAD, wire(change), now=WINDOW + 11))
        self.reject("invalid", lambda: self.relay.submit(LEAD, wire(task) + b"\n", now=WINDOW + 11))
        self.reject("forbidden", lambda: self.relay.submit(BUILDER, wire(task), now=WINDOW + 11))
        page = self.pull(BUILDER)
        self.assertEqual([(item["event_id"], wire(item["payload"])) for item in page["entries"]],
                         [(event, wire(task)), (next_event, wire(next_payload))])

    def test_c1_concurrent_writers_commit_only_one_request_identity(self):
        original = self.fixture["task"]
        cases = ((original, original), (
            dict(original, request_id="raced-content"),
            dict(original, request_id="raced-content", priority="high"),
        ))
        for first, second in cases:
            with self.subTest(same_content=first == second):
                barrier = Barrier(2)

                def admit(payload):
                    with closing(self.Relay(self.path, relay_id=RELAY_ID, routes=deepcopy(self.routes))) as relay:
                        barrier.wait(timeout=10)
                        try:
                            return ("accepted", relay.submit(LEAD, wire(payload), now=10))
                        except self.RelayError as error:
                            return ("rejected", error.code)

                with ThreadPoolExecutor(max_workers=2) as workers:
                    left, right = workers.submit(admit, first), workers.submit(admit, second)
                    outcomes = [left.result(timeout=30), right.result(timeout=30)]
                if first == second:
                    self.assertEqual(outcomes, [outcomes[0]] * 2)
                    self.assertEqual(outcomes[0][0], "accepted")
                else:
                    self.assertCountEqual([status for status, _ in outcomes], ["accepted", "rejected"])
                    self.assertIn(("rejected", "conflict"), outcomes)
                winner = next(i for i, (status, _) in enumerate(outcomes) if status == "accepted")
                payload = (first, second)[winner]
                self.reopen()
                rows = [entry for entry in self.pull(BUILDER)["entries"]
                        if entry["payload"]["request_id"] == payload["request_id"]]
                self.assertEqual([(row["event_id"], row["payload"]) for row in rows],
                                 [(outcomes[winner][1], payload)])

    def test_c1_retention_starts_at_last_fanout_confirmation_and_never_extends(self):
        payload = self.fixture["multi_task"]
        event = self.submit(payload)
        self.apply_confirm(BUILDER, self.pull(BUILDER), now=20)
        final_time = WINDOW + 100
        self.assertEqual(self.submit(payload, now=final_time - 1), event)
        peer = self.pull(PEER)
        self.apply_confirm(PEER, peer, now=final_time)
        self.reopen()
        for invalid_clock in (final_time - 1, None):
            with self.subTest(now=invalid_clock):
                self.reject("reconcile", lambda: self.relay.submit(LEAD, wire(payload), now=invalid_clock))
        for offset in (WINDOW - 1, WINDOW):
            with self.subTest(offset=offset):
                before = self.saved()
                self.assertEqual(self.submit(payload, now=final_time + offset), event)
                self.assertEqual(self.relay.confirm(PEER, self.confirmation(peer, 1), now=final_time + offset),
                                 "replay")
                self.assertEqual(self.saved(), before)
        for index, retry in enumerate((payload, dict(payload, priority="high"), payload), start=1):
            self.reopen()
            with self.assertRaises(self.RelayError) as raised:
                self.relay.submit(LEAD, wire(retry), now=final_time + WINDOW + index)
            self.assertEqual(raised.exception.code, "stale")
        self.assertFalse(self.pull(BUILDER, after=1)["entries"])
        self.assertFalse(self.pull(PEER, after=1)["entries"])

    def test_c1_observed_expiry_stays_retired_after_clock_rollback(self):
        payload = self.fixture["multi_task"]
        event = self.submit(payload, now=10)
        self.apply_confirm(BUILDER, self.pull(BUILDER), now=20)
        self.apply_confirm(PEER, self.pull(PEER), now=40)
        unrelated = self.fixture["next_task"]
        unrelated_id = self.submit(unrelated, now=41)
        cutoff = WINDOW + 40
        raw = wire(payload)
        changed = wire(dict(payload, priority="high"))

        before = self.saved()
        self.assertEqual(self.submit(payload, now=cutoff), event)
        self.assertEqual(self.saved(), before)
        original = self.original_rows()
        with closing(self.Relay(self.path, relay_id=RELAY_ID, routes=deepcopy(self.routes))) as peer:
            with self.assertRaises(self.RelayError) as expired:
                self.relay.submit(LEAD, raw, now=cutoff + 1)
            self.assertEqual(expired.exception.code, "stale")
            self.assertEqual(self.original_rows(), original)
            retired = self.saved()
            for connection in ("independent", "reopened", "reopened again"):
                if connection == "independent":
                    target = peer
                else:
                    self.reopen()
                    target = self.relay
                for request, name in ((raw, "exact"), (changed, "changed")):
                    with self.subTest(connection=connection, request=name):
                        try:
                            result = target.submit(LEAD, request, now=cutoff)
                        except self.RelayError as error:
                            result = error.code
                        self.assertEqual(self.saved(), retired)
                        self.assertIn(result, ("stale", "reconcile"))
        self.reject("stale", lambda: self.relay.submit(LEAD, raw, now=cutoff + 2))
        for now in (None, 39):
            with self.subTest(now=now):
                self.reject("reconcile", lambda: self.relay.submit(LEAD, raw, now=now))
        self.assertEqual(self.submit(unrelated, now=cutoff + 2), unrelated_id)
        self.assertEqual(self.saved(), retired)

    def test_c2_pull_holds_a_damaged_confirmed_prefix_without_issuing_successors(self):
        layouts = (
            ("default", 2, 1, None, [2]),
            ("continuation", 3, 1, 2, [3]),
            ("empty tail", 1, 1, None, []),
            ("older replay", 4, 4, 3, [4]),
        )
        for mode, count, confirmed, after, positions in layouts:
            for fault in ("none", "missing delivery", "missing proof"):
                with self.subTest(mode=mode, fault=fault):
                    self.path = self.path.with_name(f"{mode}-{fault}.sqlite")
                    self.reopen()
                    for index in range(count):
                        self.submit(dict(self.fixture["task"], request_id=f"prefix-{index}"), now=10)
                    first = self.pull(BUILDER, limit=confirmed)
                    scope = first["scope"]
                    self.apply_confirm(BUILDER, first, now=20)
                    if mode == "continuation":
                        issued = self.pull(BUILDER, after=1, limit=1)
                        self.assertEqual([entry["position"] for entry in issued["entries"]], [2])
                    if fault != "none":
                        position = 2 if mode == "older replay" else 1
                        change = ("DELETE FROM deliveries" if fault == "missing delivery"
                                  else "UPDATE deliveries SET confirmed_digest = NULL")
                        self.assertEqual(self.sql(
                            change + " WHERE project = ? AND device = ? AND position = ?",
                            ("A", "right", position),
                        ), 1)
                    self.reopen()
                    if mode == "older replay":
                        with self.subTest(control="intact earlier page"):
                            before = self.saved()
                            older = self.pull(BUILDER, limit=1, start=cursor(scope, 0))
                            self.assertEqual([entry["position"] for entry in older["entries"]], [1])
                            self.assertEqual(self.saved(), before)
                        with self.subTest(control="cursor errors"):
                            for candidate, code in (
                                (cursor(dict(scope, generation=scope["generation"] + 1), 3), "stale"),
                                (cursor(dict(scope, device="left"), 3), "stale"),
                                (cursor(scope, count + 1), "gap"),
                            ):
                                self.reject(code, lambda: self.relay.pull(BUILDER, cursor=candidate))

                    before = self.saved()
                    request = {} if after is None else {"cursor": cursor(scope, after)}
                    try:
                        page = json.loads(self.relay.pull(BUILDER, **request))
                    except self.RelayError as error:
                        result = error.code
                    else:
                        result = (page["after"], [entry["position"] for entry in page["entries"]])
                    changed_state = self.saved() != before
                    peer_id = self.submit(dict(self.fixture["task"], to=["PEER"],
                                               request_id="unrelated-peer"), now=21)
                    peer_page = self.pull(PEER)
                    self.assertEqual([entry["event_id"] for entry in peer_page["entries"]], [peer_id])
                    self.apply_confirm(PEER, peer_page, now=22)

                    if fault == "none":
                        self.assertEqual((result, changed_state),
                                         ((confirmed if after is None else after, positions),
                                          mode in ("default", "continuation")))
                    else:
                        self.assertEqual((result, changed_state), ("reconcile", False))

    def test_c2_partial_overlap_and_lost_confirmation_on_mixed_page(self):
        original = self.original()
        answer = dict(self.fixture["answer"], parent=original)
        receipt = dict(self.fixture["receipts"]["ack"], event=original)
        successor = self.fixture["question"]
        answer_id, receipt_id, successor_id = [
            self.submit(payload, BUILDER, now=21) for payload in (answer, receipt, successor)
        ]
        first = self.pull(LEAD, limit=2)
        self.assertEqual([(row["kind"], row["event_id"], wire(row["payload"])) for row in first["entries"]],
                         [("message", answer_id, wire(answer)), ("receipt", receipt_id, wire(receipt))])
        self.assertEqual(self.pull(LEAD, limit=2), first)
        continuation = self.pull(LEAD, after=2, start=first["cursor"])
        self.assertEqual([row["event_id"] for row in continuation["entries"]], [successor_id])
        self.reject("gap", lambda: self.relay.confirm(LEAD, self.confirmation(first, 2), now=22))
        self.apply(LEAD, first, first["entries"][0])
        self.reject("gap", lambda: self.relay.confirm(LEAD, self.confirmation(first, 2), now=22))
        self.assertEqual(self.relay.confirm(LEAD, self.confirmation(first, 1), now=22), "confirmed")
        self.reopen()
        before = self.saved()
        self.assertEqual(self.relay.confirm(LEAD, self.confirmation(first, 1), now=23), "replay")
        self.assertEqual(self.saved(), before)
        remaining = self.pull(LEAD, after=1)
        self.assertEqual(remaining["entries"], [first["entries"][1], continuation["entries"][0]])
        self.apply(LEAD, remaining, remaining["entries"][0])
        self.reopen()
        self.assertEqual(self.relay.confirm(LEAD, self.confirmation(first, 2), now=23), "confirmed")
        self.assertEqual(self.pull(LEAD, after=2)["entries"], continuation["entries"])
        self.reopen()
        before = self.saved()
        self.assertEqual(self.relay.confirm(LEAD, self.confirmation(first, 2), now=24), "replay")
        self.assertEqual(self.saved(), before)
        self.assertEqual(self.submit(receipt, BUILDER, now=24), receipt_id)

    def test_c2_page_byte_limit_measures_the_complete_frame_and_stops_before_successor(self):
        original = self.original()
        questions = [
            sized_envelope(dict(self.fixture["question"], request_id=f"large-{index}"), ENVELOPE_BYTES)
            for index in range(4)
        ]
        self.assertEqual(sum(len(wire(payload)) for payload in questions), PAGE_BYTES)
        receipt = dict(self.fixture["receipts"]["ack"], event=original)
        ids = [self.submit(payload, BUILDER, now=21) for payload in (*questions, receipt)]
        first = self.pull(LEAD, limit=200)
        self.assertEqual([row["event_id"] for row in first["entries"]], ids[:3])
        second = self.pull(LEAD, after=3, start=first["cursor"], limit=200)
        self.assertEqual([row["event_id"] for row in second["entries"]], ids[3:])
        self.assertEqual([row["kind"] for row in second["entries"]], ["message", "receipt"])
        self.assertGreater(len(page_wire(first["scope"], 0, [*first["entries"], second["entries"][0]])),
                           PAGE_BYTES)
        self.assertLessEqual(len(page_wire(second["scope"], 3, second["entries"])), PAGE_BYTES)

    def test_c2_count_limits_and_issued_continuation_do_not_confirm(self):
        ids = [self.submit(dict(self.fixture["task"], request_id=f"count-{index}"))
               for index in range(201)]
        first = self.pull(BUILDER)
        largest = self.pull(BUILDER, limit=200)
        self.assertEqual([row["event_id"] for row in first["entries"]], ids[:50])
        self.assertEqual([row["event_id"] for row in largest["entries"]], ids[:200])
        last = self.pull(BUILDER, after=200, start=largest["cursor"], limit=1)
        self.assertEqual([row["event_id"] for row in last["entries"]], ids[200:])
        self.assertEqual(self.pull(BUILDER), first)
        for limit, expected in self.fixture["boundaries"]["counts"]:
            if expected is None:
                with self.subTest(limit=limit):
                    self.reject("invalid", lambda: self.relay.pull(BUILDER, limit=limit))

    def test_c2_unissued_altered_or_stale_evidence_cannot_advance(self):
        self.submit(self.fixture["task"])
        self.submit(self.fixture["next_task"])
        lead_scope = dict(relay_id=RELAY_ID, project="A", device="left", generation=1)
        page = self.pull(BUILDER, limit=1)
        token = cursor(page["scope"], 2)
        self.reject("gap", lambda: self.relay.pull(BUILDER, cursor=token))
        self.reject("stale", lambda: self.relay.pull(BUILDER, cursor=cursor(lead_scope, 1)))
        foreign = wire(dict(v=1, scope=lead_scope, through=1))
        self.reject("stale", lambda: self.relay.confirm(BUILDER, foreign, now=20))
        self.reject("gap", lambda: self.relay.confirm(BUILDER, self.confirmation(page, 1), now=20))
        entry = page["entries"][0]
        changed = dict(entry, payload=dict(entry["payload"], priority="high"))
        self.reject(("invalid", "reconcile"), lambda: self.apply(BUILDER, page, changed))
        self.apply(BUILDER, page, entry)
        before = self.saved()
        self.apply(BUILDER, page, entry)
        self.assertEqual(self.saved(), before)
        old_scope = dict(page["scope"], generation=page["scope"]["generation"] + 1)
        old_confirmation = wire(dict(v=1, scope=old_scope, through=1))
        self.reject("stale", lambda: self.relay.pull(BUILDER, cursor=cursor(old_scope, 1)))
        self.reject("stale", lambda: self.relay.confirm(BUILDER, old_confirmation, now=20))
        self.reject("stale", lambda: self.relay.record_applied(BUILDER, entry, scope=old_scope))
        self.assertEqual(self.relay.confirm(BUILDER, self.confirmation(page, 1), now=20), "confirmed")

    def test_c2_corrupted_generation_requires_reconciliation_and_leaves_other_streams_healthy(self):
        self.submit(self.fixture["task"])
        peer_id = self.submit(dict(self.fixture["next_task"], to=["PEER"]))
        page = self.pull(BUILDER)
        entry = page["entries"][0]
        self.apply(BUILDER, page, entry)
        self.assertEqual(self.sql("UPDATE streams SET generation = generation + 1 WHERE device = ?",
                                  (BUILDER[1],)), 1)
        self.reopen()
        self.reject("reconcile", lambda: self.relay.pull(BUILDER, cursor=page["cursor"]))
        self.reject("reconcile", lambda: self.relay.confirm(BUILDER, self.confirmation(page, 1), now=20))
        self.reject("reconcile", lambda: self.apply(BUILDER, page, entry))
        peer = self.pull(PEER)
        self.assertEqual([row["event_id"] for row in peer["entries"]], [peer_id])
        self.apply_confirm(PEER, peer)

    def test_c2_route_revision_change_alone_denies_all_five_operations(self):
        task = self.fixture["task"]
        original = self.submit(task)
        page = self.pull(BUILDER)
        entry = page["entries"][0]
        self.apply(BUILDER, page, entry)
        changed = deepcopy(self.routes)
        changed["revision"] += 1
        self.reopen(changed)
        reply = dict(self.fixture["answer"], parent=original)
        actions = (
            ("pull", lambda: self.relay.pull(BUILDER)),
            ("apply", lambda: self.apply(BUILDER, page, entry)),
            ("confirm", lambda: self.relay.confirm(BUILDER, self.confirmation(page, 1), now=20)),
            ("answer", lambda: self.relay.submit(BUILDER, wire(reply), now=20)),
            ("retry", lambda: self.relay.submit(LEAD, wire(task), now=20)),
        )
        for operation, action in actions:
            with self.subTest(operation=operation):
                self.reject("forbidden", action)
        self.reopen()
        self.assertEqual(actions[0][1](), page_wire(page["scope"], page["after"], page["entries"]))
        before = self.saved()
        actions[1][1]()
        self.assertEqual(self.saved(), before)
        self.assertEqual(actions[2][1](), "confirmed")
        answer = actions[3][1]()
        self.assertNotEqual(answer, original)
        self.assertEqual([item["event_id"] for item in self.pull(LEAD)["entries"]], [answer])
        self.assertEqual(actions[4][1](), original)

    def test_c2_missing_durable_evidence_holds_affected_prefix(self):
        scenarios = (
            ("issued_digest", False),
            ("applied_digest", False),
            ("confirmed_at", True),
        )
        for missing, confirmed in scenarios:
            with self.subTest(missing=missing):
                self.close_relay()
                self.path = self.path.with_name(f"missing-{missing}.sqlite")
                self.reopen()
                original, next_event = [self.submit(self.fixture[key]) for key in ("task", "next_task")]
                page = self.pull(BUILDER)
                self.assertEqual([row["event_id"] for row in page["entries"]], [original, next_event])
                for entry in page["entries"]:
                    self.apply(BUILDER, page, entry)
                if confirmed:
                    self.assertEqual(self.relay.confirm(BUILDER, self.confirmation(page, 2), now=20),
                                     "confirmed")
                self.assertEqual(self.sql(f"UPDATE deliveries SET {missing} = NULL WHERE event_id = ?",
                                          (next_event,)), 1)
                self.reopen()
                self.reject("reconcile", lambda: self.relay.confirm(
                    BUILDER, self.confirmation(page, 2), now=21,
                ))
                self.assertEqual(self.relay.confirm(BUILDER, self.confirmation(page, 1), now=21),
                                 "replay" if confirmed else "confirmed")

    def test_c2_revocation_and_device_reassignment_hold_pending_returns(self):
        for mode in ("revoked", "builder moved", "lead moved"):
            with self.subTest(mode=mode):
                # Each route change needs its own sealed original and pending return.
                self.close_relay()
                self.path = self.path.with_name(f"{mode}.sqlite")
                self.reopen()
                original = self.original()
                receipt = dict(self.fixture["receipts"]["ack"], event=original)
                self.submit(receipt, BUILDER, now=21)
                page = self.pull(LEAD)
                entry = page["entries"][0]
                self.apply(LEAD, page, entry)
                routes = deepcopy(self.routes)
                if mode == "revoked":
                    routes["edges"]["A"].remove(["LEAD", "BUILDER", "TASK"])
                elif mode == "builder moved":
                    routes["devices"]["A"]["BUILDER"] = ["new-right"]
                else:
                    routes["devices"]["A"]["LEAD"] = ["new-left"]
                self.reopen(routes)
                self.reject("forbidden", lambda: self.relay.pull(LEAD))
                self.reject("forbidden", lambda: self.apply(LEAD, page, entry))
                self.reject("forbidden", lambda: self.relay.confirm(LEAD, self.confirmation(page, 1), now=22))
                actor = ("A", "new-right", "BUILDER") if mode == "builder moved" else BUILDER
                new_receipt = dict(receipt, action="DONE")
                self.reject("forbidden", lambda: self.relay.submit(actor, wire(new_receipt), now=22))
                healthy = dict(self.fixture["next_task"], to=["PEER"])
                source = ("A", "new-left", "LEAD") if mode == "lead moved" else LEAD
                if source != LEAD:
                    self.assertFalse(self.pull(source)["entries"])
                peer = self.submit(healthy, source, now=23)
                peer_page = self.pull(PEER)
                self.assertEqual([item["event_id"] for item in peer_page["entries"]], [peer])
                self.apply_confirm(PEER, peer_page, now=24)

    def test_c2_missing_original_holds_issued_returns_and_unrelated_stream_continues(self):
        original = self.original()
        answer = dict(self.fixture["answer"], parent=original)
        receipt = dict(self.fixture["receipts"]["ack"], event=original)
        answer_id, receipt_id = [self.submit(value, BUILDER, now=21) for value in (answer, receipt)]
        page = self.pull(LEAD)
        self.assertEqual([entry["event_id"] for entry in page["entries"]], [answer_id, receipt_id])
        self.apply(LEAD, page, page["entries"][0])
        self.apply(LEAD, page, page["entries"][1])
        self.assertEqual(self.sql("DELETE FROM events WHERE event_id = ?", (original,)), 1)
        self.reopen()
        self.reject("reconcile", lambda: self.relay.pull(LEAD))
        for entry in page["entries"]:
            with self.subTest(kind=entry["kind"]):
                self.reject("reconcile", lambda: self.apply(LEAD, page, entry))
                self.reject("reconcile", lambda: self.relay.confirm(
                    LEAD, self.confirmation(page, entry["position"]), now=22,
                ))
        healthy = dict(self.fixture["next_task"], to=["PEER"])
        peer = self.submit(healthy, now=23)
        peer_page = self.pull(PEER)
        self.assertEqual([entry["event_id"] for entry in peer_page["entries"]], [peer])
        self.apply_confirm(PEER, peer_page, now=24)


if __name__ == "__main__":
    unittest.main()
