"""Independent C1/C2 regressions for the local SQLite relay and v1 wire contract."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, chdir, closing
import csv
from copy import deepcopy
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import time
import unittest
from unittest import mock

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
        self.assertTrue(callable(getattr(self.Relay, "authenticate", None)), "pre-C3 authenticated Relay.authenticate interface is missing")
        self.fixture = json.loads(FIXTURE.read_bytes())
        self.routes = self.fixture["routing"]
        self.tokens = {}
        self.area = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="currierforge relay ")))
        self.path = self.area / "default" / "relay.sqlite"

        class ClockedRelay(self.Relay):
            test_now = 10

            def _utc_seconds(self):
                return self.test_now

        self.ClockedRelay = ClockedRelay
        self.relay = self.open_relay(self.path)

        self.addCleanup(self.close_relay)

    def close_relay(self):
        if self.relay is not None:
            relay, self.relay = self.relay, None
            relay.close()

    def reopen(self, routes=None):
        self.close_relay()
        self.relay = self.open_relay(self.path, routes)

    def open_relay(self, path, routes=None, *, clocked=True):
        roster = self.routes if routes is None else routes
        credentials = {}
        for project, actors in roster["devices"].items():
            for devices in actors.values():
                if len(devices) != 1:
                    continue
                key = (project, devices[0])
                if key not in self.tokens:
                    self.tokens[key] = secrets.token_bytes(32)
                credentials[key] = hashlib.sha256(self.tokens[key]).digest()
        relay_type = self.ClockedRelay if clocked else self.Relay
        try:
            return relay_type(path, relay_id=RELAY_ID, routes=deepcopy(roster), credentials=credentials)
        except self.RelayError as error:
            # The relay answers "reconcile" for any storage error. A failed test must show which one it was.
            if error.__context__ is not None:
                error.add_note(f"hidden cause: {error.__context__!r}")
            raise

    def session(self, principal, relay=None):
        host = self.relay if relay is None else relay
        project, device, _ = principal
        return host.authenticate(project=project, device=device,
                                 credential=self.tokens.get((project, device), b""))

    def submit_raw(self, principal, raw, *, now, relay=None):
        host = self.relay if relay is None else relay
        host.test_now = now
        return self.session(principal, host).submit(raw)

    def confirm_raw(self, principal, raw, *, now):
        self.relay.test_now = now
        return self.session(principal).confirm(raw)

    def pull_raw(self, principal, **options):
        return self.session(principal).pull(**options)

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
        event = self.submit_raw(principal, wire(payload), now=now)
        self.assertIsInstance(event, str)
        self.assertTrue(event)
        return event

    def pull(self, principal, *, after=0, limit=None, start=None):
        args = {} if limit is None else {"limit": limit}
        if start is not None:
            args["cursor"] = start
        raw = self.pull_raw(principal, **args)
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
        return self.session(principal).apply(scope=page["scope"], position=entry["position"])

    def apply_confirm(self, principal, page, now=20):
        for entry in page["entries"]:
            self.apply(principal, page, entry)
        self.assertEqual(self.confirm_raw(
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
                    return self.open_relay(target)

                try:
                    candidate = open_target()
                except self.RelayError as error:
                    self.assertEqual(error.code, "invalid")
                    continue
                with closing(candidate):
                    event = self.submit_raw(LEAD, wire(self.fixture["multi_task"]), now=10, relay=candidate)
                    before = [len(json.loads(self.session(actor, candidate).pull())["entries"])
                              for actor in (BUILDER, PEER)]
                with closing(open_target()) as reopened:
                    after = [len(json.loads(self.session(actor, reopened).pull())["entries"])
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
                self.path = self.area / f"fanout-{now}.sqlite" / "relay.sqlite"
                self.reopen()
                payload = self.fixture["multi_task"]
                self.submit(payload, now=10)
                builder, peer = self.pull(BUILDER), self.pull(PEER)
                self.apply(BUILDER, builder, builder["entries"][0])
                self.apply(PEER, peer, peer["entries"][0])
                self.assertEqual(self.confirm_raw(
                    BUILDER, self.confirmation(builder, 1), now=50,
                ), "confirmed")
                self.reopen()
                confirmation = self.confirmation(peer, 1)
                if now == 49:
                    self.reject("reconcile", lambda: self.confirm_raw(PEER, confirmation, now=now))
                else:
                    self.assertEqual(self.confirm_raw(PEER, confirmation, now=now), "confirmed")
                    before = self.saved()
                    self.assertEqual(self.confirm_raw(PEER, confirmation, now=50 + WINDOW),
                                     "replay")
                    self.assertEqual(self.saved(), before)
                    original = self.original_rows()
                    with self.assertRaises(self.RelayError) as expired:
                        self.submit_raw(LEAD, wire(payload), now=51 + WINDOW)
                    self.assertEqual(expired.exception.code, "stale")
                    self.assertEqual(self.original_rows(), original)
                    self.reject("stale", lambda: self.submit_raw(
                        LEAD, wire(payload), now=51 + WINDOW,
                    ))

    def test_c2_successor_confirmation_clock_covers_other_recipient_on_earlier_event(self):
        for replay in (False, True):
            for now in (49, 50):
                with self.subTest(replay=replay, now=now):
                    self.path = self.area / f"prefix-{replay}-{now}.sqlite" / "relay.sqlite"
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
                    self.assertEqual(self.confirm_raw(BUILDER, earlier, now=20), "confirmed")
                    if replay:
                        self.assertEqual(self.confirm_raw(
                            BUILDER, successor, now=30,
                        ), "confirmed")
                    self.apply_confirm(PEER, peer, now=50)
                    self.reopen()
                    before = self.saved()
                    self.assertEqual(self.confirm_raw(BUILDER, earlier, now=50), "replay")
                    self.assertEqual(self.saved(), before)
                    if now == 49:
                        self.reject("reconcile", lambda: self.confirm_raw(
                            BUILDER, successor, now=now,
                        ))
                    else:
                        self.assertEqual(self.confirm_raw(BUILDER, successor, now=now),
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
        self.reject("reconcile", lambda: self.submit_raw(LEAD, wire(payload), now=10))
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
            self.reject("conflict", lambda: self.submit_raw(LEAD, wire(change), now=WINDOW + 11))
        self.reject("invalid", lambda: self.submit_raw(LEAD, wire(task) + b"\n", now=WINDOW + 11))
        self.reject("forbidden", lambda: self.submit_raw(BUILDER, wire(task), now=WINDOW + 11))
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
                    with closing(self.open_relay(self.path)) as relay:
                        barrier.wait(timeout=10)
                        try:
                            return ("accepted", self.submit_raw(LEAD, wire(payload), now=10, relay=relay))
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
                self.reject("reconcile", lambda: self.submit_raw(LEAD, wire(payload), now=invalid_clock))
        for offset in (WINDOW - 1, WINDOW):
            with self.subTest(offset=offset):
                before = self.saved()
                self.assertEqual(self.submit(payload, now=final_time + offset), event)
                self.assertEqual(self.confirm_raw(PEER, self.confirmation(peer, 1), now=final_time + offset),
                                 "replay")
                self.assertEqual(self.saved(), before)
        for index, retry in enumerate((payload, dict(payload, priority="high"), payload), start=1):
            self.reopen()
            with self.assertRaises(self.RelayError) as raised:
                self.submit_raw(LEAD, wire(retry), now=final_time + WINDOW + index)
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
        with closing(self.open_relay(self.path)) as peer:
            with self.assertRaises(self.RelayError) as expired:
                self.submit_raw(LEAD, raw, now=cutoff + 1)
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
                            result = self.submit_raw(LEAD, request, now=cutoff, relay=target)
                        except self.RelayError as error:
                            result = error.code
                        self.assertEqual(self.saved(), retired)
                        self.assertIn(result, ("stale", "reconcile"))
        self.reject("stale", lambda: self.submit_raw(LEAD, raw, now=cutoff + 2))
        for now in (None, 39):
            with self.subTest(now=now):
                self.reject("reconcile", lambda: self.submit_raw(LEAD, raw, now=now))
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
                    self.path = self.area / f"{mode}-{fault}.sqlite" / "relay.sqlite"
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
                                self.reject(code, lambda: self.pull_raw(BUILDER, cursor=candidate))

                    before = self.saved()
                    request = {} if after is None else {"cursor": cursor(scope, after)}
                    try:
                        page = json.loads(self.pull_raw(BUILDER, **request))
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

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    def test_c1_database_and_wal_sidecars_are_private_under_permissive_umask(self):
        path = self.area / "private-mode" / "relay.sqlite"
        original_umask = os.umask(0)
        try:
            def open_store():
                return self.open_relay(path)

            with open_store(), self.subTest(phase="database creation"):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with open_store(), self.subTest(phase="database reopen"):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with closing(sqlite3.connect(path, isolation_level=None)) as sqlite:
                self.assertEqual(sqlite.execute("PRAGMA journal_mode").fetchone(), ("wal",))
                with open_store() as relay:
                    self.submit_raw(LEAD, wire(self.fixture["task"]), now=10, relay=relay)
                    for suffix in ("-wal", "-shm"):
                        with self.subTest(sidecar=suffix):
                            sidecar = path.with_name(path.name + suffix)
                            self.assertEqual(sidecar.stat().st_mode & 0o777, 0o600)
            with open_store() as relay:
                self.submit_raw(LEAD, wire(dict(self.fixture["task"], request_id="mode-reopen")),
                                now=11, relay=relay)
                for suffix in ("", "-wal", "-shm"):
                    with self.subTest(recreated=suffix):
                        self.assertEqual(path.with_name(path.name + suffix).stat().st_mode & 0o777, 0o600)
        finally:
            os.umask(original_umask)

    def test_c2_linked_returns_require_the_addressed_recipient_applied_parent(self):
        for phase in ("before pull", "pull only", "peer applied", "damaged proof"):
            for name in ("answer", "seen", "ack", "done"):
                with self.subTest(phase=phase, request=name):
                    self.path = self.area / f"parent-{phase}-{name}.sqlite" / "relay.sqlite"
                    self.reopen()
                    parent = self.submit(self.fixture["multi_task"])
                    if phase != "before pull":
                        page = self.pull(BUILDER)
                        self.assertEqual([entry["event_id"] for entry in page["entries"]], [parent])
                    if phase == "peer applied":
                        peer = self.pull(PEER)
                        self.apply(PEER, peer, peer["entries"][0])
                    elif phase == "damaged proof":
                        self.apply(BUILDER, page, page["entries"][0])
                        self.assertEqual(self.sql(
                            "UPDATE deliveries SET applied_digest = NULL WHERE device = ? AND event_id = ?",
                            (BUILDER[1], parent),
                        ), 1)
                    self.reopen()
                    if name == "answer":
                        child = dict(self.fixture["answer"], parent=parent)
                    else:
                        child = dict(self.fixture["receipts"][name], event=parent)
                    before = self.saved()
                    try:
                        result = self.submit_raw(BUILDER, wire(child), now=20)
                    except self.RelayError as error:
                        result = error.code
                    expected = "reconcile" if phase == "damaged proof" else "gap"
                    self.assertEqual((result, self.saved() == before), (expected, True))

    def test_answer_reaches_only_the_original_sender_in_the_same_thread(self):
        parent = self.submit(self.fixture["multi_task"])
        for principal in (BUILDER, PEER):
            page = self.pull(principal)
            self.apply(principal, page, page["entries"][0])
        answer = dict(self.fixture["answer"], parent=parent)
        for wrong in ({"thread": "other"}, {"to": ["PEER"]}, {"to": ["LEAD", "PEER"]}):
            with self.subTest(**wrong):
                self.reject("forbidden", lambda: self.submit_raw(BUILDER, wire(dict(answer, **wrong)), now=20))
        event = self.submit(answer, BUILDER, now=20)
        self.assertEqual([entry["event_id"] for entry in self.pull(LEAD)["entries"]], [event])
        self.assertEqual([entry["event_id"] for entry in self.pull(PEER)["entries"]], [parent])

    def test_c2_linked_returns_work_after_application_before_parent_confirmation(self):
        parent = self.submit(self.fixture["multi_task"])
        builder = self.pull(BUILDER)
        self.apply(BUILDER, builder, builder["entries"][0])
        self.reopen()
        children = [dict(self.fixture["answer"], parent=parent)]
        children.extend(dict(self.fixture["receipts"][name], event=parent)
                        for name in ("seen", "ack", "done"))
        revised = dict(self.routes, revision=self.routes["revision"] + 1)
        self.reopen(revised)
        for child in children:
            self.reject("forbidden", lambda: self.submit_raw(BUILDER, wire(child), now=20))
        self.reopen()
        ids = [self.submit(child, BUILDER, now=20) for child in children]
        self.assertEqual(len(set(ids)), len(children))
        returned = self.pull(LEAD)
        self.assertEqual([entry["event_id"] for entry in returned["entries"]], ids)
        self.assertEqual([wire(entry["payload"]) for entry in returned["entries"]],
                         [wire(child) for child in children])
        self.reopen()
        before = self.saved()
        self.assertEqual([self.submit(child, BUILDER, now=21) for child in children], ids)
        self.assertEqual(self.saved(), before)
        self.assertEqual([entry["event_id"] for entry in self.pull(BUILDER)["entries"]], [parent])
        self.assertEqual([entry["event_id"] for entry in self.pull(PEER)["entries"]], [parent])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute(
                "SELECT device, confirmed_at FROM deliveries WHERE event_id = ? ORDER BY device", (parent,),
            ).fetchall(), [(BUILDER[1], None), (PEER[1], None)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM retirements").fetchone(), (0,))

    def test_authenticated_sessions_bind_project_and_device_and_end_on_close(self):
        routes = deepcopy(self.routes)
        routes["devices"]["B"] = deepcopy(routes["devices"]["A"])
        self.reopen(routes)
        for name in ("submit", "pull", "record_applied", "confirm"):
            self.assertFalse(callable(getattr(self.relay, name, None)), name)
        local = self.session(LEAD)
        remote = self.session(("B", LEAD[1], LEAD[2]))
        wrong = secrets.token_bytes(32)
        before = self.saved()
        for project, device, supplied in (
            ("A", "left", wrong), ("A", "left", b""),
            ("A", "left", self.tokens["B", "left"]),
            ("B", "left", self.tokens["A", "left"]),
            ("A", "right", self.tokens["A", "left"]),
            ("A", "absent", self.tokens["A", "left"]),
            ("A", "fourth", self.tokens["A", "left"]),
        ):
            with self.subTest(project=project, device=device):
                self.reject("forbidden", lambda: self.relay.authenticate(
                    project=project, device=device, credential=supplied,
                ))
        self.assertEqual(self.saved(), before)
        duplicate = hashlib.sha256(wrong).digest()
        with self.assertRaises(self.RelayError) as refused:
            with self.Relay(self.area / "duplicate-credentials" / "relay.sqlite", relay_id=RELAY_ID,
                            routes=routes, credentials={("A", "left"): duplicate, ("B", "left"): duplicate}):
                pass
        self.assertEqual(refused.exception.code, "invalid")
        self.reject("forbidden", lambda: remote.submit(wire(self.fixture["task"])))
        remote_id = remote.submit(wire(dict(self.fixture["task"], project="B")))
        local_id = local.submit(wire(self.fixture["task"]))
        self.assertNotEqual(local_id, remote_id)
        self.assertEqual([entry["event_id"] for entry in self.pull(BUILDER)["entries"]], [local_id])
        remote_page = self.pull(("B", BUILDER[1], BUILDER[2]))
        self.assertEqual([entry["event_id"] for entry in remote_page["entries"]], [remote_id])
        with closing(sqlite3.connect(self.path)) as db:
            dump = "\n".join(db.iterdump()).lower()
            self.assertFalse(any(value.hex() in dump for value in self.tokens.values()))
            self.assertFalse(any(hashlib.sha256(value).hexdigest() in dump
                                 for value in self.tokens.values()))
        self.reopen(routes)
        self.reject("forbidden", lambda: local.submit(wire(self.fixture["task"])))
        self.reject("forbidden", lambda: remote.pull())
        self.assertEqual(self.submit(self.fixture["task"]), local_id)

    def test_d1_lookup_returns_only_the_callers_exact_admission_and_changes_nothing(self):
        task = self.fixture["multi_task"]
        raw = wire(task)
        lead = self.session(LEAD)
        self.assertTrue(callable(getattr(lead, "lookup", None)), "D1 requires the read-only admission lookup")
        before = self.saved()
        self.assertIsNone(lead.lookup(raw))
        self.assertEqual(self.saved(), before)
        event = self.submit(task)
        before = self.saved()
        self.assertEqual(lead.lookup(raw), event)
        for principal in (BUILDER, PEER):
            with self.subTest(caller=principal):
                self.reject("forbidden", lambda: self.session(principal).lookup(raw))
        for changed in (
            wire(dict(task, to=list(reversed(task["to"])))),
            wire(dict(task, body_b64=base64.b64encode(b"other\n").decode())),
            raw + b"\n", raw[:-1], b"", wire([task["request_id"]]), wire(dict(project="A", sender="LEAD")),
        ):
            with self.subTest(changed=changed):
                self.reject(("conflict", "invalid"), lambda: lead.lookup(changed))
        for request_id in ("multi-", "multi-%", "*", "%"):
            with self.subTest(request_id=request_id):
                try:
                    found = lead.lookup(wire(dict(task, request_id=request_id)))
                except self.RelayError as error:
                    found = None
                    self.assertEqual(error.code, "invalid")
                self.assertIsNone(found)
        self.assertEqual(self.saved(), before)
        self.assertEqual(self.submit(task), event)
        self.assertEqual(self.saved(), before)
        page = self.pull(BUILDER)
        self.assertEqual([(item["event_id"], wire(item["payload"])) for item in page["entries"]], [(event, raw)])
        self.reopen()
        self.reject("forbidden", lambda: lead.lookup(raw))

    RIVAL = (
        "import sqlite3, sys\n"
        "db = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)\n"
        "try:\n"
        "    db.execute('BEGIN IMMEDIATE')\n"
        "    db.execute('CREATE TABLE IF NOT EXISTS rival_rows(id INTEGER PRIMARY KEY)')\n"
        "    db.executemany('INSERT INTO rival_rows VALUES (?)', [(None,)] * 3)\n"
        "    db.commit()\n"
        "    print('wrote 3 rows')\n"
        "except sqlite3.OperationalError:\n"
        "    print('locked out')\n"
    )

    def rival_process(self):
        """Another process tries once, without waiting, to take the write lock and commit three rows."""
        done = subprocess.run(
            [sys.executable, "-I", "-B", "-c", self.RIVAL, str(self.path)], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return (done.stdout + done.stderr).strip()

    def open_briefly(self):
        """Open and close a second Relay on the busy store. Its connection waits 0.2 s instead of 10 s for
        the lock; whether this open succeeds is not what the lock tests judge."""
        connect = sqlite3.connect
        with mock.patch.object(sqlite3, "connect", lambda *args, **kw: connect(*args, **dict(kw, timeout=0.2))):
            self.open_relay(self.path).close()

    LOCK_TRIALS = 5
    LOCK_TOUCHES = ("nothing", "second relay", "second relay in another thread", "prepare_store")

    def lock_trial(self, operation, point, kind, trial):
        """Run one submit, pull or confirm. At `point` of its write transaction, touch the store again in
        this process.

        `clock` (submit only) is inside BEGIN IMMEDIATE before any row change. `begin` is the first statement
        after BEGIN IMMEDIATE. `commit` is just before COMMIT, with the operation's rows written and not yet
        committed. Return what the rival and the store show.
        """
        self.path = self.area / f"lock {operation} {point} {kind} {trial}" / "relay.sqlite"
        handles = ExitStack()
        self.addCleanup(handles.close)
        seen = {}

        def touch():
            if seen:
                return
            seen["touch"] = "done"
            try:
                if kind == "second relay":
                    self.open_briefly()
                elif kind == "second relay in another thread":
                    with ThreadPoolExecutor(1) as pool:
                        pool.submit(self.open_briefly).result()
                elif kind == "prepare_store":
                    importlib.import_module("_relay_store").prepare_store(
                        os.fsdecode(self.path), importlib.import_module("relay")._SCHEMA_VERSION, handles)
            except Exception as error:  # the outcome of the second touch is not what these tests judge
                seen["touch"] = repr(error)
            seen["rival during"] = self.rival_process()

        plain = self.ClockedRelay

        class Touched(plain):
            def _utc_seconds(self):
                if point == "clock":
                    touch()
                return super()._utc_seconds()

        self.ClockedRelay = Touched if operation == "submit" else plain
        try:
            self.reopen()
        finally:
            self.ClockedRelay = plain
        if operation != "submit":
            self.submit(self.fixture["task"])
        if operation == "confirm":
            page = self.pull(BUILDER)
            for entry in page["entries"]:
                self.apply(BUILDER, page, entry)
            raw = self.confirmation(page, page["entries"][-1]["position"])
        session = self.session(LEAD if operation == "submit" else BUILDER)
        began = []

        def traced(statement):
            statement = statement.strip().upper()
            if (point == "commit" and statement.startswith("COMMIT")
                    or point == "begin" and began and not statement.startswith("BEGIN")):
                touch()
            if statement.startswith("BEGIN"):
                began.append(statement)

        self.relay._db.set_trace_callback(traced)
        self.relay.test_now = 10 if operation == "submit" else 20
        try:
            if operation == "submit":
                seen["operation"] = "admitted" if session.submit(wire(self.fixture["task"])) else "empty"
            elif operation == "pull":
                seen["operation"] = f"pulled {len(json.loads(session.pull())['entries'])}"
            else:
                seen["operation"] = session.confirm(raw)
        except self.RelayError as error:
            seen["operation"] = f"refused {error.code}"
        self.relay._db.set_trace_callback(None)
        seen["rival after"] = self.rival_process()
        self.close_relay()
        with closing(sqlite3.connect(self.path)) as db:
            seen["events"] = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            seen["rival rows"] = db.execute("SELECT COUNT(*) FROM rival_rows").fetchone()[0]
            seen["integrity"] = db.execute("PRAGMA integrity_check").fetchone()[0]
        return seen

    LOCK_KEPT = {"rival during": "locked out", "rival after": "wrote 3 rows",
                 "events": 1, "rival rows": 3, "integrity": "ok"}
    LOCK_RESULT = {"submit": "admitted", "pull": "pulled 1", "confirm": "confirmed"}

    def assert_lock_kept(self, operation, point):
        """The touch "nothing" is the control: the same trial with no second use of the store."""
        expected = dict(self.LOCK_KEPT, operation=self.LOCK_RESULT[operation])
        for kind in self.LOCK_TOUCHES:
            for trial in range(self.LOCK_TRIALS):
                with self.subTest(point=point, touch=kind, trial=trial):
                    seen = self.lock_trial(operation, point, kind, trial)
                    self.assertEqual({key: seen.get(key) for key in expected}, expected, seen)

    def test_r1_second_open_or_store_check_keeps_another_process_locked_out(self):
        self.assert_lock_kept("submit", "clock")

    def test_r1_uncommitted_admission_is_never_mixed_with_another_writer(self):
        self.assert_lock_kept("submit", "commit")

    def test_r1_pull_keeps_another_process_locked_out(self):
        for point in ("begin", "commit"):
            self.assert_lock_kept("pull", point)

    def test_r1_confirm_keeps_another_process_locked_out(self):
        for point in ("begin", "commit"):
            self.assert_lock_kept("confirm", point)

    def test_r1_store_replaced_or_renamed_while_open_takes_no_submit(self):
        for change in ("replaced", "renamed away"):
            with self.subTest(change=change):
                self.path = self.area / f"swap {change}" / "relay.sqlite"
                self.reopen()
                self.submit(self.fixture["task"])
                moved = self.path.with_name("moved away.sqlite")
                later = wire(dict(self.fixture["task"], request_id=f"after {change}"))
                try:
                    if change == "replaced":
                        other = self.area / f"swap {change} other" / "relay.sqlite"
                        self.open_relay(other).close()
                        if os.name != "nt":
                            os.link(self.path, moved)
                        os.replace(other, self.path)
                    else:
                        os.rename(self.path, moved)
                except PermissionError:
                    # Windows does not let anyone replace or rename a store file that the relay holds open.
                    self.assertEqual(os.name, "nt")
                    self.assertTrue(self.submit_raw(LEAD, later, now=11))
                    continue
                watched = [path for path in (self.path, Path(f"{self.path}-wal"), moved) if path.exists()]
                before = {path: path.read_bytes() for path in watched}
                writes = []
                self.relay._db.set_trace_callback(lambda statement: writes.append(statement) if statement.lstrip()
                                                  .upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")) else None)
                try:
                    with self.assertRaises(self.RelayError) as refused:
                        self.submit_raw(LEAD, later, now=11)
                finally:
                    self.relay._db.set_trace_callback(None)
                self.assertEqual(refused.exception.code, "reconcile")
                self.assertEqual(writes, [], "the relay wrote after its store file was swapped")
                self.assertEqual({path: path.read_bytes() for path in watched}, before)

    @unittest.skipUnless(os.name == "posix", "Windows does not let anyone replace an open store")
    def test_r1_store_replaced_during_a_submit_is_never_reported_as_accepted(self):
        for point, stored in (("after BEGIN", 1), ("at COMMIT", 2)):
            with self.subTest(point=point):
                self.path = self.area / f"swap {point}" / "relay.sqlite"
                self.reopen()
                self.submit(self.fixture["task"])
                old = self.path.with_name("old.sqlite")
                other = self.area / f"swap {point} other" / "relay.sqlite"
                self.open_relay(other).close()
                replacement = other.read_bytes()
                seen = []

                def swap(statement):
                    seen.append(statement.strip().upper())
                    ready = seen[-1].startswith("COMMIT") if point == "at COMMIT" else len(seen) == 2
                    if ready and not old.exists():
                        os.link(self.path, old)
                        os.replace(other, self.path)

                session = self.session(LEAD)
                self.relay._db.set_trace_callback(swap)
                with self.assertRaises(self.RelayError) as refused:
                    session.submit(wire(self.fixture["next_task"]))
                self.relay._db.set_trace_callback(None)
                self.assertEqual(refused.exception.code, "reconcile")
                self.assertTrue(seen[0].startswith("BEGIN"))
                count = self.relay._db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                self.assertEqual(count, stored, "only a commit that had already started may reach the old file")
                self.assertEqual(self.path.read_bytes(), replacement)

    def test_local_application_is_atomic_exact_and_idempotent(self):
        event = self.submit(self.fixture["task"])
        page = self.pull(BUILDER)
        entry = page["entries"][0]
        session = self.session(BUILDER)
        scope = page["scope"]
        self.assertEqual(entry["event_id"], event)
        self.reject("gap", lambda: session.apply(scope=scope, position=2))
        self.reject("invalid", lambda: session.apply(scope=scope, position=0))
        self.reject("invalid", lambda: session.apply(scope={"device": scope["device"]}, position=1))
        self.reject("stale", lambda: session.apply(scope=dict(scope, generation=2), position=1))
        before = self.saved()
        for kwargs in ({"entry": entry}, {"payload": entry["payload"]}, {"principal": BUILDER}):
            with self.assertRaises(TypeError):
                session.apply(scope=scope, position=1, **kwargs)
        self.assertEqual(self.saved(), before)

        self.sql("CREATE TABLE failure_parent (id INTEGER PRIMARY KEY)")
        self.sql("""CREATE TABLE deferred_failure (id INTEGER REFERENCES failure_parent(id)
                                                     DEFERRABLE INITIALLY DEFERRED)""")
        self.sql("""CREATE TRIGGER fail_apply_commit AFTER UPDATE OF applied_through ON streams
                    WHEN NEW.device = 'right' AND NEW.applied_through > OLD.applied_through
                    BEGIN INSERT INTO deferred_failure VALUES (1); END""")
        self.reject("reconcile", lambda: session.apply(scope=scope, position=1))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM local_applications").fetchone(), (0,))
            self.assertEqual(db.execute(
                "SELECT applied_through FROM streams WHERE project = ? AND device = ?", ("A", "right"),
            ).fetchone(), (0,))
        self.sql("DROP TRIGGER fail_apply_commit")
        self.assertEqual(session.apply(scope=scope, position=1), "applied")
        with closing(sqlite3.connect(self.path)) as db:
            (row,) = db.execute(
                """SELECT position, delivery_id, event_id, kind, payload
                   FROM local_applications WHERE project = ? AND device = ? AND event_id = ?""",
                ("A", "right", event),
            ).fetchall()
            position, delivery_id, event_id, kind, payload = row
            self.assertEqual(payload, wire(entry["payload"]))
            self.assertEqual(wire(dict(position=position, delivery_id=delivery_id, event_id=event_id,
                                       kind=kind, payload=json.loads(payload))), wire(entry))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM local_applications").fetchone(), (1,))
        self.reopen()
        session = self.session(BUILDER)
        before = self.saved()
        self.assertEqual(session.apply(scope=scope, position=1), "replay")
        self.assertEqual(self.saved(), before)
        altered_payload = dict(entry["payload"], priority="high")
        self.assertNotEqual(altered_payload, entry["payload"])
        self.assertEqual(self.sql("UPDATE local_applications SET payload = ? WHERE event_id = ?",
                                  (wire(altered_payload), event)), 1)
        self.reject("reconcile", lambda: session.apply(scope=scope, position=1))
        self.assertEqual(self.sql("DELETE FROM local_applications WHERE event_id = ?", (event,)), 1)
        self.reject("reconcile", lambda: session.apply(scope=scope, position=1))
        self.reject("reconcile", lambda: self.confirm_raw(
            BUILDER, self.confirmation(page, 1), now=20,
        ))
        peer_id = self.submit(dict(self.fixture["next_task"], to=["PEER"]), now=21)
        healthy = self.pull(PEER)
        self.assertEqual([item["event_id"] for item in healthy["entries"]], [peer_id])
        self.apply_confirm(PEER, healthy, now=22)

    def test_retained_returns_hold_when_addressed_parent_inbox_row_is_missing(self):
        parent = self.submit(self.fixture["multi_task"])
        page = self.pull(BUILDER)
        self.apply(BUILDER, page, page["entries"][0])
        children = [dict(self.fixture["answer"], parent=parent)]
        children.extend(dict(self.fixture["receipts"][name], event=parent)
                        for name in ("seen", "ack", "done"))
        ids = [self.submit(child, BUILDER, now=20) for child in children]
        offers = self.pull(LEAD)
        self.assertEqual([item["event_id"] for item in offers["entries"]], ids)
        before = self.saved()
        self.assertEqual([self.submit(child, BUILDER, now=21) for child in children], ids)
        self.assertEqual(self.saved(), before)
        self.reject("conflict", lambda: self.submit(dict(children[0], priority="high"), BUILDER, now=21))
        self.assertEqual(self.sql(
            "DELETE FROM local_applications WHERE project = ? AND device = ? AND event_id = ?",
            ("A", "right", parent),
        ), 1)
        self.reopen()
        for child in children:
            with self.subTest(kind=child.get("type", child.get("action"))):
                self.reject("reconcile", lambda: self.submit(child, BUILDER, now=21))
                self.reject("reconcile", lambda: self.submit(child, BUILDER, now=WINDOW + 50))
        self.reject("reconcile", lambda: self.pull(LEAD))
        self.reject("reconcile", lambda: self.apply(LEAD, offers, offers["entries"][0]))

    def test_ordinary_operations_use_wall_time_and_reject_caller_clock(self):
        self.close_relay()
        self.relay = self.open_relay(self.path, clocked=False)
        sender = self.session(LEAD)
        recipient = self.session(BUILDER)
        raw = wire(self.fixture["task"])
        before = self.saved()
        with self.assertRaises(TypeError):
            sender.submit(raw, now=9_000_000_000)
        with self.assertRaises(TypeError):
            sender.submit(raw, principal=LEAD)
        self.assertEqual(self.saved(), before)
        started = time.time_ns() // 1_000_000_000
        event = sender.submit(raw)
        page = self.pull(BUILDER)
        self.assertEqual(page["entries"][0]["event_id"], event)
        self.assertEqual(recipient.apply(scope=page["scope"], position=1), "applied")
        receipt = self.confirmation(page, 1)
        before = self.saved()
        with self.assertRaises(TypeError):
            recipient.confirm(receipt, now=9_000_000_000)
        self.assertEqual(self.saved(), before)
        self.assertEqual(recipient.confirm(receipt), "confirmed")
        ended = time.time_ns() // 1_000_000_000
        with closing(sqlite3.connect(self.path)) as db:
            (accepted, confirmed), = db.execute(
                "SELECT accepted_at, confirmed_at FROM events JOIN deliveries USING (event_id) "
                "WHERE events.event_id = ?", (event,),
            ).fetchall()
        self.assertTrue(started <= accepted <= confirmed <= ended)
        before = self.saved()
        self.assertEqual(recipient.confirm(receipt), "replay")
        self.assertEqual(self.saved(), before)

    def windows_dacl(self, path):
        with tempfile.TemporaryDirectory(prefix="currierforge ACL ") as tmp:
            acl = Path(tmp) / "acl.txt"
            subprocess.run(
                ["icacls.exe", str(path), "/save", str(acl)],
                capture_output=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return acl.read_bytes().decode("utf-16-le").lstrip("\ufeff").splitlines()[1]

    def assert_windows_private(self, path, *, directory=False):
        result = subprocess.run(
            ["whoami.exe", "/user", "/fo", "csv", "/nh"],
            capture_output=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        user_sid = next(csv.reader(result.stdout.decode("oem").splitlines()))[1]
        dacl = self.windows_dacl(path)
        self.assertTrue(dacl.startswith("D:"))
        entries = re.findall(r"\(([^()]*)\)", dacl)
        self.assertEqual(len(entries), 1)
        kind, flags, rights, _, _, trustee = entries[0].split(";")
        self.assertTrue(kind == "A" and trustee == user_sid and rights in ("FA", "0x1f01ff"))
        if directory:
            self.assertTrue("P" in dacl.split("(", 1)[0] and "OI" in flags and "CI" in flags)

    @unittest.skipUnless(os.name == "nt", "Windows access rules")
    def test_windows_store_and_live_sidecars_inherit_an_owner_only_directory(self):
        self.assert_windows_private(self.path.parent, directory=True)
        for turn in (1, 2):
            with self.subTest(turn=turn):
                self.submit(dict(self.fixture["task"], request_id=f"acl-{turn}"))
                for suffix in ("", "-wal", "-shm"):
                    self.assert_windows_private(self.path.with_name(self.path.name + suffix))
                self.close_relay()
                for suffix in ("-wal", "-shm"):
                    self.assertFalse(self.path.with_name(self.path.name + suffix).exists())
                self.reopen()

    def test_unsafe_and_old_store_files_are_refused_without_changes(self):
        for fault in ("directory", "main", "wal", "shm", "old schema", "empty file"):
            with self.subTest(fault=fault):
                self.close_relay()
                path = self.area / ("unsafe-" + fault) / "relay.sqlite"
                with self.open_relay(path):
                    pass
                if fault == "empty file":
                    path.write_bytes(b"")
                if fault == "old schema":
                    with closing(sqlite3.connect(path, isolation_level=None)) as db:
                        db.execute("PRAGMA user_version = 2")
                        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                if fault in ("directory", "main", "wal", "shm"):
                    target = path.parent if fault == "directory" else path
                    if fault in ("wal", "shm"):
                        target = path.with_name(path.name + "-" + fault)
                        target.write_bytes(b"synthetic unsafe sidecar")
                    if os.name == "posix":
                        target.chmod(0o755 if fault == "directory" else 0o644)
                    else:
                        rule = "*S-1-1-0:(OI)(CI)(RX)" if fault == "directory" else "*S-1-1-0:(R)"
                        subprocess.run(
                            ["icacls.exe", str(target), "/grant", rule],
                            capture_output=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW,
                        )

                def state():
                    directory = (path.parent.stat().st_mode if os.name == "posix"
                                 else self.windows_dacl(path.parent))
                    files = {
                        item.name: (item.read_bytes(), item.stat().st_mode, item.stat().st_mtime_ns,
                                    self.windows_dacl(item) if os.name == "nt" else None)
                        for item in path.parent.iterdir()
                    }
                    return directory, files

                before = state()
                with self.assertRaises(self.RelayError) as refused:
                    with self.open_relay(path):
                        pass
                self.assertEqual(refused.exception.code, "reconcile")
                self.assertEqual(state(), before)
                if os.name == "posix" and fault == "directory":
                    self.assertEqual(path.parent.stat().st_mode & 0o777, 0o755)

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
        self.reject("gap", lambda: self.confirm_raw(LEAD, self.confirmation(first, 2), now=22))
        self.apply(LEAD, first, first["entries"][0])
        self.reject("gap", lambda: self.confirm_raw(LEAD, self.confirmation(first, 2), now=22))
        self.assertEqual(self.confirm_raw(LEAD, self.confirmation(first, 1), now=22), "confirmed")
        self.reopen()
        before = self.saved()
        self.assertEqual(self.confirm_raw(LEAD, self.confirmation(first, 1), now=23), "replay")
        self.assertEqual(self.saved(), before)
        remaining = self.pull(LEAD, after=1)
        self.assertEqual(remaining["entries"], [first["entries"][1], continuation["entries"][0]])
        self.apply(LEAD, remaining, remaining["entries"][0])
        self.reopen()
        self.assertEqual(self.confirm_raw(LEAD, self.confirmation(first, 2), now=23), "confirmed")
        self.assertEqual(self.pull(LEAD, after=2)["entries"], continuation["entries"])
        self.reopen()
        before = self.saved()
        self.assertEqual(self.confirm_raw(LEAD, self.confirmation(first, 2), now=24), "replay")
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

    def test_c2_invalid_envelopes_and_explicit_empty_limits_leave_stream_unchanged(self):
        task = self.fixture["task"]
        event = self.submit(task)
        for label, payload in (
            ("version", dict(task, request_id="unsupported", v=2)),
            ("oversize", sized_envelope(dict(task, request_id="oversize"), ENVELOPE_BYTES + 1)),
        ):
            with self.subTest(case=label):
                self.reject("invalid", lambda: self.submit_raw(LEAD, wire(payload), now=10))
        # pull() treats None as omission. Pass explicit values before any cursor is issued.
        for limit in (None, ""):
            with self.subTest(limit=limit):
                self.reject("invalid", lambda: self.pull_raw(BUILDER, limit=limit))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM local_applications").fetchone(), (0,))
            self.assertEqual(db.execute(
                "SELECT issued_through, applied_through, confirmed_through FROM streams "
                "WHERE project = ? AND device = ?", BUILDER[:2],
            ).fetchone(), (0, 0, 0))
        page = self.pull(BUILDER)
        self.assertEqual([entry["event_id"] for entry in page["entries"]], [event])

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
                    self.reject("invalid", lambda: self.pull_raw(BUILDER, limit=limit))

    def test_c2_unissued_altered_or_stale_evidence_cannot_advance(self):
        self.submit(self.fixture["task"])
        self.submit(self.fixture["next_task"])
        lead_scope = dict(relay_id=RELAY_ID, project="A", device="left", generation=1)
        page = self.pull(BUILDER, limit=1)
        token = cursor(page["scope"], 2)
        self.reject("gap", lambda: self.pull_raw(BUILDER, cursor=token))
        self.reject("stale", lambda: self.pull_raw(BUILDER, cursor=cursor(lead_scope, 1)))
        foreign = wire(dict(v=1, scope=lead_scope, through=1))
        self.reject("stale", lambda: self.confirm_raw(BUILDER, foreign, now=20))
        self.reject("gap", lambda: self.confirm_raw(BUILDER, self.confirmation(page, 1), now=20))
        entry = page["entries"][0]
        changed = dict(entry, payload=dict(entry["payload"], priority="high"))
        before = self.saved()
        session = self.session(BUILDER)
        with self.assertRaises(TypeError):
            session.apply(scope=page["scope"], position=entry["position"], entry=changed)
        self.assertEqual(self.saved(), before)
        self.apply(BUILDER, page, entry)
        before = self.saved()
        self.apply(BUILDER, page, entry)
        self.assertEqual(self.saved(), before)
        old_scope = dict(page["scope"], generation=page["scope"]["generation"] + 1)
        old_confirmation = wire(dict(v=1, scope=old_scope, through=1))
        self.reject("stale", lambda: self.pull_raw(BUILDER, cursor=cursor(old_scope, 1)))
        self.reject("stale", lambda: self.confirm_raw(BUILDER, old_confirmation, now=20))
        self.reject("stale", lambda: self.session(BUILDER).apply(
            scope=old_scope, position=entry["position"],
        ))
        self.assertEqual(self.confirm_raw(BUILDER, self.confirmation(page, 1), now=20), "confirmed")

    def test_c2_corrupted_generation_requires_reconciliation_and_leaves_other_streams_healthy(self):
        self.submit(self.fixture["task"])
        peer_id = self.submit(dict(self.fixture["next_task"], to=["PEER"]))
        page = self.pull(BUILDER)
        entry = page["entries"][0]
        self.apply(BUILDER, page, entry)
        self.assertEqual(self.sql("UPDATE streams SET generation = generation + 1 WHERE device = ?",
                                  (BUILDER[1],)), 1)
        self.reopen()
        self.reject("reconcile", lambda: self.pull_raw(BUILDER, cursor=page["cursor"]))
        self.reject("reconcile", lambda: self.confirm_raw(BUILDER, self.confirmation(page, 1), now=20))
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
            ("pull", lambda: self.pull_raw(BUILDER)),
            ("apply", lambda: self.apply(BUILDER, page, entry)),
            ("confirm", lambda: self.confirm_raw(BUILDER, self.confirmation(page, 1), now=20)),
            ("answer", lambda: self.submit_raw(BUILDER, wire(reply), now=20)),
            ("retry", lambda: self.submit_raw(LEAD, wire(task), now=20)),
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
                self.path = self.area / f"missing-{missing}.sqlite" / "relay.sqlite"
                self.reopen()
                original, next_event = [self.submit(self.fixture[key]) for key in ("task", "next_task")]
                page = self.pull(BUILDER)
                self.assertEqual([row["event_id"] for row in page["entries"]], [original, next_event])
                for entry in page["entries"]:
                    self.apply(BUILDER, page, entry)
                if confirmed:
                    self.assertEqual(self.confirm_raw(BUILDER, self.confirmation(page, 2), now=20),
                                     "confirmed")
                self.assertEqual(self.sql(f"UPDATE deliveries SET {missing} = NULL WHERE event_id = ?",
                                          (next_event,)), 1)
                self.reopen()
                self.reject("reconcile", lambda: self.confirm_raw(
                    BUILDER, self.confirmation(page, 2), now=21,
                ))
                self.assertEqual(self.confirm_raw(BUILDER, self.confirmation(page, 1), now=21),
                                 "replay" if confirmed else "confirmed")

    def test_c2_revocation_and_device_reassignment_hold_pending_returns(self):
        for mode in ("revoked", "builder moved", "lead moved"):
            with self.subTest(mode=mode):
                # Each route change needs its own sealed original and pending return.
                self.close_relay()
                self.path = self.area / f"{mode}.sqlite" / "relay.sqlite"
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
                self.reject("forbidden", lambda: self.pull_raw(LEAD))
                self.reject("forbidden", lambda: self.apply(LEAD, page, entry))
                self.reject("forbidden", lambda: self.confirm_raw(LEAD, self.confirmation(page, 1), now=22))
                actor = ("A", "new-right", "BUILDER") if mode == "builder moved" else BUILDER
                new_receipt = dict(receipt, action="DONE")
                self.reject("forbidden", lambda: self.submit_raw(actor, wire(new_receipt), now=22))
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
        self.reject("reconcile", lambda: self.pull_raw(LEAD))
        for entry in page["entries"]:
            with self.subTest(kind=entry["kind"]):
                self.reject("reconcile", lambda: self.apply(LEAD, page, entry))
                self.reject("reconcile", lambda: self.confirm_raw(
                    LEAD, self.confirmation(page, entry["position"]), now=22,
                ))
        healthy = dict(self.fixture["next_task"], to=["PEER"])
        peer = self.submit(healthy, now=23)
        peer_page = self.pull(PEER)
        self.assertEqual([entry["event_id"] for entry in peer_page["entries"]], [peer])
        self.apply_confirm(PEER, peer_page, now=24)


if __name__ == "__main__":
    unittest.main()
