"""Offline D1 checks against disposable stores and the real CurrierForge core."""

import base64
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from currierforge import BusError, store_path
from outbox import Outbox, OutboxError, _legacy_store
from relay import Relay


class Interrupted(BaseException):
    pass


APPLY_STEPS = ("attempting", "core_committed", "checked", "mapped")

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "currierforge.py"
FIXTURE = Path(__file__).with_name("fixtures") / "v1.json"
MAX_BYTES = 1_048_576
BODY = "\ufeffcafé / cafe\u0301 / 🧪\r\n---\n===\r\nlast\rline\n\n".encode("utf-8")


def wire(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def message(template, body=BODY, **fields):
    return wire(dict(template, body_b64=base64.b64encode(body).decode("ascii"), **fields))


def sized_message(template, size):
    groups, extra = divmod(size - len(message(template, b"")), 4)
    body = BODY.ljust(groups * 3 - 1, b"x") + b"\n"
    return message(template, body, thread=template["thread"] + "x" * extra), body


def relay_state(path):
    with closing(sqlite3.connect(path)) as db:
        return tuple(db.iterdump())


def applied(box, event_id):
    """Apply with authority granted. The authority tests call apply() themselves."""
    return box.apply(event_id, lambda event, raw: True)


def blocked_owner(path, store, actor, operation, marker):
    """Run only in the disposable worker. Observe the actual writer, never archive."""
    database = Path(store) / "currierforge.sqlite3"
    launch = subprocess.Popen
    connect = sqlite3.connect

    def observe_launch(argv, **kwargs):
        writing = str(CORE) in argv and argv[argv.index(str(CORE)) + 1] == operation
        if writing:
            # Keep the pipe open until the real child exits, even if its owner dies.
            kwargs["stdout"] = sys.stdout
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        child = launch(argv, **kwargs)
        if writing:
            Path(marker).write_text("child")
        return child

    def observe_connect(database_path, *args, **kwargs):
        db = connect(database_path, *args, **kwargs)
        location = str(database_path).split("?", 1)[0]
        if location in (str(database), database.as_uri()) and "mode=ro" not in str(database_path):
            def trace(statement):
                if statement.strip().upper().startswith("BEGIN IMMEDIATE"):
                    Path(marker).write_text("in-process")

            db.set_trace_callback(trace)
        return db

    device = "left" if actor == "LEAD" else "right"
    with Outbox(Path(path), relay_id="r1", project="A", actor=actor, device=device, store=Path(store)) as box:
        with patch.object(subprocess, "Popen", observe_launch), patch.object(sqlite3, "connect", observe_connect):
            applied(box, "current")


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads(FIXTURE.read_bytes())
        self.task = message(self.fixture["task"])
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="D1 offline "))).resolve()
        self.fresh()
        env = {key: str(self.root) for key in (
            "HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_STATE_HOME", "TMP", "TEMP", "TMPDIR",
        )}
        env["BUS_DIR"] = str(self.root / "unused store")
        if os.name == "nt":
            env["SystemRoot"] = os.environ["SystemRoot"]
        self.enterContext(patch.dict(os.environ, env, clear=True))

    def tearDown(self):
        self.assertFalse((self.root / "unused store").exists())

    def core(self, *args):
        process = subprocess.run(
            [sys.executable, "-IB", str(CORE), *args], cwd=self.root,
            env=dict(os.environ, BUS_DIR=str(self.store)), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        return process.stdout

    def rows(self, sql, args=()):
        path = self.store / "currierforge.sqlite3"
        if not path.exists():
            return []
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql, args).fetchall()

    def history(self):
        return (
            self.rows("SELECT * FROM events ORDER BY sequence"),
            self.rows("SELECT * FROM post_requests ORDER BY sender, request_id"),
        )

    def assert_task_frame(self, local_id, body=BODY, thread="demo"):
        raw = self.core("fetch", local_id, "--to", "BUILDER", "--raw")
        header = (
            f"### {local_id}\nFROM: LEAD\nTO: BUILDER\nTHREAD: {thread}\nTYPE: TASK\n"
            f"PRIORITY: normal\nSTATUS: OPEN\nRE: -\nBODY-LINES: {body.count(bytes([10])) + 1}\n---\n"
        ).encode("utf-8")
        self.assertEqual(raw, header + body + b"\n===\n")

    def fresh(self):
        base = Path(tempfile.mkdtemp(dir=self.root))
        # Let the store create its private directory, including its Windows ACL.
        self.path = base / "private" / "outbox.sqlite3"
        self.store = base / "core store"
        self.store.mkdir(mode=0o700)

    def box(self, actor="BUILDER", **changes):
        profile = dict(relay_id="r1", project="A", actor=actor, store=self.store,
                       device="right" if actor == "BUILDER" else "left")
        return Outbox(self.path, **(profile | changes))

    @contextmanager
    def interrupt(self, step):
        def stop(box, name):
            if name == step:
                raise Interrupted(name)

        with patch.object(Outbox, "_boundary", stop), self.assertRaisesRegex(Interrupted, f"^{step}$"):
            yield

    def receipt(self, name):
        return wire(dict(self.fixture["receipts"][name], event="event-1"))

    def manual_ack(self, parent):
        return self.core("post", "--from", "BUILDER", "--to", "@ALL", "--type", "STATUS",
                         "--status", "ACK", "--re", parent,
                         "--body", f"BUILDER ACK on {parent}").decode().strip()

    def sent(self, box):
        position = box.enqueue(message(self.fixture["multi_task"]))
        box.accept(position, "event-1")
        return box.materialize(position)

    def relay(self, *actors):
        """Open a disposable real relay. Return its path and one authenticated session for each actor."""
        devices = {"LEAD": "left", "BUILDER": "right"}
        tokens = {actor: os.urandom(32) for actor in actors}
        path = Path(tempfile.mkdtemp(dir=self.root)) / "relay" / "relay.sqlite"
        relay = self.enterContext(Relay(path, relay_id="r1", routes=self.fixture["routing"], credentials={
            ("A", devices[actor]): hashlib.sha256(token).digest() for actor, token in tokens.items()}))
        return path, [relay.authenticate(project="A", device=devices[actor], credential=tokens[actor])
                      for actor in actors]

    def test_lost_acceptance_retries_the_original_bytes_and_position(self):
        with self.box("LEAD") as box, self.interrupt("enqueued"):
            box.enqueue(self.task)
        with self.box("LEAD") as box:
            [(position, original)] = box.pending()
            self.assertEqual(original, self.task)
            self.assertEqual(box.enqueue(self.task), position)
            with self.assertRaises(OutboxError):
                box.materialize(position)
            self.assertEqual(self.history(), ([], []))
            self.assertEqual(box.pending(), [(position, self.task)])
            with self.interrupt("accepted"):
                box.accept(position, "event-1")
        with self.box("LEAD") as box:
            self.assertEqual(box.pending(), [])
            self.assertEqual(box.unfinished()["outgoing"], [position])
            self.assertEqual(box.accept(position, "event-1"), "replay")
            self.assertEqual(self.history(), ([], []))
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.accept(position, "event-2")
            self.assertIsNone(box.local_id("event-2"))

    def test_pending_key_cannot_replace_bytes(self):
        with self.box("LEAD") as box:
            pos = box.enqueue(self.task)
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.enqueue(message(self.fixture["task"], BODY.rstrip()))
            self.assertEqual(box.pending(), [(pos, self.task)])
            self.assertEqual(self.history(), ([], []))

    def test_held_parent_blocks_queued_ack_and_every_later_position(self):
        with self.box() as box:
            box.receive("event-1", self.task)
            parent = applied(box, "event-1")
            self.core("ack", parent, "--from", "BUILDER")
            [(ack,)] = self.rows("SELECT message_id FROM events WHERE operation='ack'")
            [first] = box.capture()["captured"]
            question = message(self.fixture["question"])
            later = box.enqueue(question)
            self.assertEqual(box.pending(), [(first, self.receipt("ack")), (later, question)])
            before = self.history()
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.receive("event-1", message(self.fixture["task"], BODY[:-1]))
        with self.box() as box:
            with self.subTest(operation="poll"):
                self.assertEqual(box.pending(), [])
            with self.subTest(operation="accept"):
                with self.assertRaisesRegex(OutboxError, "^conflict$"):
                    box.accept(first, "event-2")
        with self.box() as box:
            self.assertIsNone(box.event_id(ack))
            self.assertIsNone(box.local_id("event-2"))
            self.assertEqual(box.unfinished()["outgoing"], [])
            self.assertEqual(box.pending(), [])
            self.assertEqual(self.history(), before)

    def test_direct_accept_cannot_jump_over_a_held_position(self):
        with self.box("LEAD") as box:
            first = box.enqueue(self.task)
            second_raw = message(self.fixture["next_task"])
            second = box.enqueue(second_raw)
            box.accept(first, "event-1")
            self.assertEqual(box.pending(), [(second, second_raw)])
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.accept(first, "event-2")
            before = box.unfinished()
        with self.box("LEAD") as box:
            self.assertEqual(box.pending(), [])
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.accept(second, "event-3")
        with self.box("LEAD") as box:
            self.assertEqual(box.unfinished(), before)
            self.assertIsNone(box.local_id("event-3"))
            with self.assertRaises(OutboxError):
                box.materialize(second)
            self.assertEqual(self.history(), ([], []))

    def test_second_event_for_one_incoming_request_holds_the_first_after_restart(self):
        with self.box() as box:
            self.assertEqual(box.receive("event-1", self.task), "recorded")
            self.assertEqual(box.receive("event-1", self.task), "replay")
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.receive("event-2", self.task)
        with self.box() as box:
            self.assertEqual(box.unfinished()["incoming"], ["event-1"])
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.receive("event-1", self.task)
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                applied(box, "event-1")
            self.assertIsNone(box.local_id("event-1"))
            self.assertIsNone(box.local_id("event-2"))
            self.assertEqual(self.history(), ([], []))

    def test_identical_posts_with_distinct_intents_recover_in_either_order(self):
        for order in (("first", "second"), ("second", "first")):
            with self.subTest(order=order):
                self.fresh()
                with self.box() as box:
                    box.receive("first", self.task)
                    with self.interrupt("attempting"):
                        applied(box, "first")
                    box.receive("second", message(self.fixture["next_task"]))
                    with self.interrupt("core_committed"):
                        applied(box, "second")
                [(original,)] = self.rows("SELECT message_id FROM events")
                with self.box() as box:
                    ids = {event: applied(box, event) for event in order}
                    self.assertEqual(ids["second"], original)
                    self.assertNotEqual(ids["first"], original)
                    self.assertEqual(box.unfinished()["incoming"], [])
                    box.check()
                before = self.history()
                with self.box() as box:
                    for event, local in ids.items():
                        self.assertEqual(applied(box, event), local)
                        self.assertEqual(box.event_id(local), event)
                        self.assert_task_frame(local)
                self.assertEqual(self.history(), before)
                self.assertEqual(len(before[0]), 2)
                self.assertCountEqual(
                    self.rows("SELECT request_id, message_id FROM post_requests"),
                    [("cf1-" + hashlib.sha256(wire(["r1", "A", event])).hexdigest(), local)
                     for event, local in ids.items()],
                )

    def test_unrelated_core_key_cannot_prove_an_identical_post_belongs_to_another_intent(self):
        with self.box() as box:
            box.receive("first", self.task)
            with self.interrupt("attempting"):
                applied(box, "first")
        body = self.root / "identical.txt"
        body.write_bytes(BODY)
        other_key = "cf1-" + hashlib.sha256(wire(["r1", "A", "other"])).hexdigest()
        self.core("post", "--from", "LEAD", "--to", "BUILDER", "--thread", "demo",
                  "--type", "TASK", "--body-file", str(body), "--request-id", other_key)
        before = self.history()
        with self.assertRaisesRegex(OutboxError, "^reconcile$"):
            with self.box() as box:
                applied(box, "first")
        self.assertEqual(self.history(), before)

    def test_rival_hold_at_attempting_prevents_any_core_effect(self):
        for target in ("post", "receipt", "receipt parent"):
            with self.subTest(target=target):
                self.fresh()
                actor = "BUILDER" if target == "post" else "LEAD"
                with self.box(actor) as box, self.box(actor) as rival:
                    if target == "post":
                        box.receive("current", self.task)
                    else:
                        pos = box.enqueue(self.task)
                        box.accept(pos, "event-1")
                        box.materialize(pos)
                        box.receive("current", self.receipt("ack"))
                    before = self.history()
                    holds = []

                    def intervene(step):
                        if step != "attempting":
                            return
                        with self.assertRaisesRegex(OutboxError, "^conflict$"):
                            if target == "receipt parent":
                                rival.accept(pos, "contradictory")
                            elif target == "receipt":
                                rival.receive("current", self.receipt("done"))
                            else:
                                rival.receive("current", message(self.fixture["task"], b"changed"))
                        holds.append(step)

                    with patch.object(box, "_boundary", intervene):
                        with self.assertRaisesRegex(OutboxError, "^conflict$"):
                            applied(box, "current")
                    self.assertEqual(holds, ["attempting"])
                    self.assertEqual(self.history(), before)
                with self.box(actor) as box:
                    self.assertIsNone(box.local_id("current"))
                    with self.assertRaisesRegex(OutboxError, "^conflict$"):
                        applied(box, "current")
                    self.assertEqual(self.history(), before)

    def test_old_schema_version_is_not_silently_adopted(self):
        with self.box("LEAD") as box:
            box.enqueue(self.task)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA user_version = 1")
            before = db.execute("SELECT * FROM outgoing").fetchall()
        with self.assertRaises(OutboxError):
            with self.box("LEAD") as box:
                box.pending()
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT * FROM outgoing").fetchall(), before)
        self.assertEqual(self.history(), ([], []))

    def test_lost_pending_positions_require_reconciliation_before_movement_or_reuse(self):
        for table, actor in (("outgoing", "LEAD"), ("incoming", "BUILDER")):
            for missing in ((2,), (3,), (1, 2, 3)):
                with self.subTest(table=table, missing=missing):
                    self.fresh()
                    with self.box(actor) as box:
                        for index in (1, 2, 3):
                            raw = message(self.fixture["task"], request_id=f"task-{index}")
                            if table == "outgoing":
                                self.assertEqual(box.enqueue(raw), index)
                            else:
                                box.receive(f"event-{index}", raw)
                    with closing(sqlite3.connect(self.path)) as db, db:
                        sql = f"SELECT * FROM {table} ORDER BY position"
                        self.assertEqual(len(db.execute(sql).fetchall()), 3)
                        for index in missing:
                            self.assertEqual(db.execute(f"DELETE FROM {table} WHERE position=?",
                                                        (index,)).rowcount, 1)
                        remaining = db.execute(sql).fetchall()
                    extra = message(self.fixture["task"], request_id="task-4")
                    for operation in ("check", "poll", "move", "append"):
                        with self.subTest(operation=operation), self.assertRaisesRegex(OutboxError, "^reconcile$"):
                            with self.box(actor) as box:
                                if operation == "check":
                                    box.check()
                                elif operation == "poll":
                                    if table == "outgoing":
                                        box.pending()
                                    else:
                                        box.unfinished()
                                elif operation == "move":
                                    index = 3 if missing == (2,) else 1
                                    if table == "outgoing":
                                        box.accept(index, f"event-{index}")
                                    else:
                                        applied(box, f"event-{index}")
                                elif table == "outgoing":
                                    box.enqueue(extra)
                                else:
                                    box.receive("event-4", extra)
                    with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                        self.assertEqual(db.execute(sql).fetchall(), remaining)
                    self.assertEqual(self.history(), ([], []))

    def test_owner_exit_while_core_locked_cannot_leave_a_writer_after_hold(self):
        for operation, actor in (("post", "BUILDER"), ("done", "LEAD")):
            with self.subTest(operation=operation):
                self.fresh()
                marker = self.path.parent.parent / "writer-started"
                with self.box(actor) as rival:
                    if operation == "done":
                        self.sent(rival)
                        rival.receive("current", self.receipt("done"))
                        changed = self.receipt("ack")
                    else:
                        rival.receive("current", self.task)
                        changed = message(self.fixture["task"], b"changed")
                    before = self.history()
                    command = [
                        sys.executable, "-IB", "-c",
                        "import sys; sys.path.insert(0, sys.argv[1]); "
                        "from tests.deployment.test_outbox import blocked_owner; blocked_owner(*sys.argv[2:])",
                        str(ROOT), str(self.path), str(self.store), actor, operation, str(marker),
                    ]
                    with closing(sqlite3.connect(self.store / "currierforge.sqlite3")) as lock:
                        lock.execute("BEGIN IMMEDIATE")
                        owner = subprocess.Popen(
                            command, cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                        try:
                            deadline = time.monotonic() + 10
                            while not marker.exists() and owner.poll() is None and time.monotonic() < deadline:
                                time.sleep(0.01)
                            self.assertTrue(marker.exists(), f"{operation} writer did not reach core")
                            time.sleep(0.1)
                            self.assertIsNone(owner.poll(), "owner exited before the injected interruption")
                            owner.kill()
                            owner.wait(timeout=5)
                            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                                rival.receive("current", changed)
                            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                                rival.receive("current", self.task if operation == "post" else self.receipt("done"))
                            self.assertEqual(self.history(), before)
                        finally:
                            lock.rollback()
                            if owner.poll() is None:
                                owner.kill()
                            # EOF also waits for any old-style child to finish its blocked write.
                            owner.communicate(timeout=10)
                    self.assertEqual(self.history(), before)
                    self.assertIsNone(rival.local_id("current"))
                with self.box(actor) as reopened:
                    with self.assertRaisesRegex(OutboxError, "^conflict$"):
                        applied(reopened, "current")
                    self.assertIsNone(reopened.local_id("current"))
                    self.assertEqual(self.history(), before)

    def test_live_outbox_rename_stops_writes(self):
        with self.box("LEAD") as box:
            first = box.enqueue(self.task)
            moved = self.path.with_name("moved.sqlite3")
            try:
                self.path.rename(moved)
            except PermissionError:
                if os.name != "nt":
                    raise
                self.skipTest("Windows prevents renaming the open database")
            try:
                with self.assertRaisesRegex(OutboxError, "^reconcile$"):
                    box.enqueue(message(self.fixture["next_task"]))
                with self.assertRaisesRegex(OutboxError, "^reconcile$"):
                    box.accept(first, "event-1")
                self.assertFalse(self.path.exists())
            finally:
                if not self.path.exists():
                    moved.rename(self.path)
        with self.box("LEAD") as box:
            self.assertEqual(box.pending(), [(first, self.task)])
        self.assertEqual(self.history(), ([], []))

    def test_core_swap_after_final_read_never_writes_to_replacement(self):
        for kind in ("post", "done"):
            with self.subTest(kind=kind):
                self.fresh()
                with self.box("LEAD" if kind == "done" else "BUILDER") as box:
                    if kind == "done":
                        self.sent(box)
                        box.receive("current", self.receipt("done"))
                    else:
                        box.receive("current", self.task)
                    path = self.store / "currierforge.sqlite3"
                    replacement = self.store / "replacement.sqlite3"
                    replacement.write_bytes(path.read_bytes())
                    before = self.history()
                    snapshot = box._core
                    attempts = []

                    def boundary(name):
                        if name == "attempting":
                            attempts.append(name)

                    @contextmanager
                    def swap_after_read():
                        with snapshot() as core:
                            yield core
                        if attempts and replacement.exists():
                            replacement.replace(path)

                    with patch.object(box, "_boundary", boundary), patch.object(box, "_core", swap_after_read):
                        with self.assertRaisesRegex(OutboxError, "^reconcile$"):
                            applied(box, "current")
                    self.assertFalse(replacement.exists())
                    self.assertEqual(self.history(), before)

    def test_multicast_retry_requires_the_original_key_seen_before_interruption(self):
        for lose_key in (False, True):
            with self.subTest(lose_key=lose_key):
                self.fresh()
                raw = message(self.fixture["multi_task"])
                with self.box() as builder:
                    builder.receive("event-1", raw)
                    original = applied(builder, "event-1")
                self.path = self.path.parent.parent / "peer" / "outbox.sqlite3"
                with self.box("PEER", device="third") as peer:
                    peer.receive("event-1", raw)
                    with self.interrupt("attempting"):
                        applied(peer, "event-1")
                if lose_key:
                    with closing(sqlite3.connect(self.store / "currierforge.sqlite3")) as db, db:
                        self.assertEqual(db.execute("DELETE FROM post_requests WHERE message_id=?",
                                                    (original,)).rowcount, 1)
                before = self.history()
                if lose_key:
                    with self.assertRaisesRegex(OutboxError, "^reconcile$"):
                        with self.box("PEER", device="third") as peer:
                            applied(peer, "event-1")
                else:
                    with self.box("PEER", device="third") as peer:
                        self.assertEqual(applied(peer, "event-1"), original)
                        self.assertEqual(peer.event_id(original), "event-1")
                self.assertEqual(self.history(), before)
                self.assertEqual(self.rows("SELECT message_id FROM events"), [(original,)])

    def test_core_swap_after_last_identity_check_reconciles_without_mapping(self):
        for kind in ("post", "done"):
            for point in ("commit", "core_committed"):
                with self.subTest(kind=kind, point=point):
                    self.fresh()
                    actor = "LEAD" if kind == "done" else "BUILDER"
                    path = self.store / "currierforge.sqlite3"
                    aside = self.store / "original.sqlite3"
                    replacement = self.store / "replacement.sqlite3"
                    connect = sqlite3.connect
                    swaps = []

                    def swap():
                        if swaps:
                            return
                        swaps.append(None)
                        try:
                            path.rename(aside)
                        except PermissionError as error:
                            swaps[0] = error
                        else:
                            replacement.rename(path)

                    def boundary(name):
                        if name == point:
                            swap()

                    def observe_connect(database, *args, **kwargs):
                        db = connect(database, *args, **kwargs)
                        if point == "commit" and "mode=rw" in str(database):
                            # The trace runs before COMMIT and after the guard of the last statement.
                            db.set_trace_callback(
                                lambda statement: statement.strip().upper().startswith("COMMIT") and swap())
                        return db

                    refusal = None
                    with self.box(actor) as box:
                        if kind == "done":
                            self.sent(box)
                            box.receive("current", self.receipt("done"))
                        else:
                            box.receive("current", self.task)
                        replacement.write_bytes(path.read_bytes())
                        before = self.history()
                        with patch.object(box, "_boundary", boundary), patch.object(sqlite3, "connect", observe_connect):
                            try:
                                applied(box, "current")
                            except OutboxError as error:
                                refusal = error
                    if swaps and swaps[0] is not None:
                        if os.name != "nt":
                            raise swaps[0]
                        self.skipTest("Windows prevents renaming the open database")
                    self.assertEqual(swaps, [None])
                    self.assertFalse(replacement.exists())
                    self.assertRegex(str(refusal), "^reconcile$")
                    self.assertEqual(self.history(), before)
                    with closing(sqlite3.connect(self.path)) as db:
                        self.assertEqual(db.execute("SELECT applied, held FROM incoming WHERE event_id = 'current'")
                                         .fetchall(), [(0, None)])
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM mappings WHERE event_id = 'current'")
                                         .fetchone()[0], 0)
                    path.rename(replacement)
                    aside.rename(path)
                    with self.box(actor) as box:
                        local = applied(box, "current")
                        self.assertEqual(box.event_id(local), "current")
                    self.assertEqual(len(self.history()[0]), len(before[0]) + 1)

    def test_observed_multicast_id_survives_interrupted_and_refused_retries(self):
        for step in ("attempting", "core_committed", "checked"):
            for lose_key in (False, True):
                with self.subTest(step=step, lose_key=lose_key):
                    self.fresh()
                    raw = message(self.fixture["multi_task"])
                    with self.box() as builder:
                        builder.receive("event-1", raw)
                        original = applied(builder, "event-1")
                    self.path = self.path.parent.parent / "peer" / "outbox.sqlite3"
                    for interrupted in ("attempting", step):
                        with self.box("PEER", device="third") as peer:
                            peer.receive("event-1", raw)
                            with self.interrupt(interrupted):
                                applied(peer, "event-1")
                    self.assertEqual(self.rows("SELECT message_id FROM events"), [(original,)])
                    if lose_key:
                        with closing(sqlite3.connect(self.store / "currierforge.sqlite3")) as db, db:
                            self.assertEqual(db.execute("DELETE FROM post_requests WHERE message_id=?",
                                                        (original,)).rowcount, 1)
                    before = self.history()
                    if lose_key:
                        # A refused retry must not forget the observed ID, or the next one posts a second copy.
                        for _ in range(2):
                            with self.assertRaisesRegex(OutboxError, "^reconcile$"):
                                with self.box("PEER", device="third") as peer:
                                    applied(peer, "event-1")
                    else:
                        with self.box("PEER", device="third") as peer:
                            self.assertEqual(applied(peer, "event-1"), original)
                            self.assertEqual(peer.event_id(original), "event-1")
                    self.assertEqual(self.history(), before)
                    self.assertEqual(self.rows("SELECT message_id FROM events"), [(original,)])

    def test_admission_interrupted_before_its_id_is_saved_is_recovered_by_lookup(self):
        task = wire(self.fixture["task"])
        for held in (False, True):
            with self.subTest(held_parent=held):
                self.fresh()
                relay, (lead, builder) = self.relay("LEAD", "BUILDER")
                parent_id = lead.submit(task)
                page = json.loads(builder.pull())
                self.assertEqual([entry["event_id"] for entry in page["entries"]], [parent_id])
                raw = wire(dict(self.fixture["receipts"]["ack"], event=parent_id))
                admitted = []

                def send(payload):
                    admitted.append(builder.submit(payload))
                    raise Interrupted("admitted")

                with self.box() as box:
                    box.receive(parent_id, task)
                    parent = applied(box, parent_id)
                    builder.apply(scope=page["scope"], position=page["entries"][0]["position"])
                    self.core("ack", parent, "--from", "BUILDER")
                    [position] = box.capture()["captured"]
                    self.assertEqual(box.pending(), [(position, raw)])
                    with self.assertRaisesRegex(Interrupted, "^admitted$"):
                        box.submit(position, send)
                    if held:
                        with self.assertRaisesRegex(OutboxError, "^conflict$"):
                            box.receive(parent_id, message(self.fixture["task"], BODY[:-1]))
                [event_id] = admitted
                before = relay_state(relay)
                with self.box() as box:
                    self.assertEqual(box.uncertain(), [(position, raw)])
                    self.assertEqual(box.recover(position, builder.lookup), event_id)
                    self.assertEqual(box.uncertain(), [])
                    self.assertEqual(box.recover(position, builder.lookup), event_id)
                self.assertEqual(relay_state(relay), before)
                self.assertEqual([entry["event_id"] for entry in json.loads(lead.pull())["entries"]], [event_id])

    def test_unavailable_lookup_reports_and_never_resubmits_past_a_hold(self):
        relay, (lead,) = self.relay("LEAD")
        first_raw, second_raw = wire(self.fixture["task"]), wire(self.fixture["next_task"])
        sent = []

        def send(payload):
            sent.append(payload)
            return lead.submit(payload)

        def interrupted_send(payload):
            raise Interrupted(send(payload))

        def unavailable(payload):
            raise OSError("relay unreachable")

        with self.box("LEAD") as box:
            first, second = box.enqueue(first_raw), box.enqueue(second_raw)
            first_id = box.submit(first, send)
            with self.assertRaises(Interrupted) as admitted:
                box.submit(second, interrupted_send)
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.accept(first, "event-other")
        self.assertEqual(sent, [first_raw, second_raw])
        before = relay_state(relay)
        with self.box("LEAD") as box:
            self.assertEqual(box.uncertain(), [(second, second_raw)])
            with self.assertRaises((OutboxError, OSError)) as reported:
                box.recover(second, unavailable)
            if isinstance(reported.exception, OutboxError):
                self.assertRegex(str(reported.exception), "^unavailable$")
        with self.box("LEAD") as box:
            self.assertEqual(box.uncertain(), [(second, second_raw)])
            self.assertEqual(box.pending(), [])
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.submit(second, send)
            self.assertEqual(sent, [first_raw, second_raw])
            self.assertEqual(relay_state(relay), before)
            self.assertEqual(box.recover(second, lead.lookup), str(admitted.exception))
            self.assertEqual(box.uncertain(), [])
        self.assertNotEqual(str(admitted.exception), first_id)
        self.assertEqual(sent, [first_raw, second_raw])
        self.assertEqual(relay_state(relay), before)
        self.assertEqual(self.history(), ([], []))

    def test_admission_after_a_poll_stays_recoverable_behind_a_later_hold(self):
        relay, (lead,) = self.relay("LEAD")
        first_raw, second_raw = wire(self.fixture["task"]), wire(self.fixture["next_task"])
        with self.box("LEAD") as box, self.box("LEAD") as rival:
            first, second = box.enqueue(first_raw), box.enqueue(second_raw)
            self.assertEqual(box.pending(), [(first, first_raw), (second, second_raw)])
            box.accept(first, lead.submit(first_raw))
            box.materialize(first)
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                rival.accept(first, "event-other")
            event_id = lead.submit(second_raw)
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.accept(second, event_id)
        relay_before, core_before, resent = relay_state(relay), self.history(), []
        with self.box("LEAD") as box:
            self.assertEqual(box.uncertain(), [(second, second_raw)])
            self.assertEqual(box.pending(), [])
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.submit(second, resent.append)
            self.assertEqual(box.recover(second, lead.lookup), event_id)
            self.assertEqual(box.uncertain(), [])
            self.assertEqual(box.pending(), [])
        self.assertEqual(resent, [])
        self.assertEqual(relay_state(relay), relay_before)
        self.assertEqual(self.history(), core_before)

    def test_second_open_in_one_process_keeps_another_process_locked_out_during_send(self):
        rival_source = (
            "import sqlite3, sys\n"
            "db = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)\n"
            "try:\n"
            "    db.execute('BEGIN IMMEDIATE')\n"
            "    db.execute(\"UPDATE outgoing SET held = 'conflict'\")\n"
            "    db.commit()\n"
            "    print('took the write lock')\n"
            "except sqlite3.OperationalError:\n"
            "    print('locked out')\n"
        )

        def rival():
            done = subprocess.run(
                [sys.executable, "-I", "-B", "-c", rival_source, str(self.path)], stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return (done.stdout + done.stderr).strip()

        for second_open in (False, True):
            with self.subTest(second_open=second_open):
                self.fresh()
                _, (lead,) = self.relay("LEAD")
                raw = wire(self.fixture["task"])
                seen = {}

                def open_again():
                    try:
                        self.box("LEAD").close()
                    except Exception as error:  # the outcome of the second open is not what this test judges
                        seen["second open"] = repr(error)

                def send(payload):
                    if second_open:
                        worker = threading.Thread(target=open_again, daemon=True)
                        worker.start()
                        worker.join(30)
                        seen["second open ended"] = not worker.is_alive()
                    seen["rival"] = rival()
                    return lead.submit(payload)

                with self.box("LEAD") as box:
                    position = box.enqueue(raw)
                    try:
                        event_id = box.submit(position, send)
                    except OutboxError as error:
                        event_id = error
                    self.assertEqual(seen.get("rival"), "locked out", seen)
                    self.assertEqual(seen.get("second open ended", True), True, seen)
                    self.assertIsInstance(event_id, str, seen)
                    self.assertEqual((box.pending(), box.uncertain()), ([], []))
                with closing(sqlite3.connect(self.path)) as db:
                    self.assertEqual(db.execute("SELECT held, event_id FROM outgoing").fetchall(), [(None, event_id)])

    def test_recover_behind_a_held_parent_releases_the_next_position(self):
        relay, (lead, builder) = self.relay("LEAD", "BUILDER")
        tasks = [wire(self.fixture["task"]), wire(self.fixture["next_task"])]
        ids = [lead.submit(raw) for raw in tasks]
        page = json.loads(builder.pull())
        self.assertEqual([entry["event_id"] for entry in page["entries"]], ids)
        receipts = [wire(dict(self.fixture["receipts"]["ack"], event=event_id)) for event_id in ids]
        admitted = []

        def send(payload):
            admitted.append(builder.submit(payload))
            raise Interrupted("admitted")

        with self.box() as box:
            for event_id, raw, entry in zip(ids, tasks, page["entries"]):
                box.receive(event_id, raw)
                local = applied(box, event_id)
                builder.apply(scope=page["scope"], position=entry["position"])
                self.core("ack", local, "--from", "BUILDER")
            first, second = box.capture()["captured"]
            self.assertEqual(box.pending(), [(first, receipts[0]), (second, receipts[1])])
            with self.assertRaisesRegex(Interrupted, "^admitted$"):
                box.submit(first, send)
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.receive(ids[0], message(self.fixture["task"], BODY[:-1]))
            self.assertEqual(box.pending(), [])
            relay_before = relay_state(relay)
            self.assertEqual(box.recover(first, builder.lookup), admitted[0])
            self.assertEqual(relay_state(relay), relay_before)
            self.assertEqual(box.pending(), [(second, receipts[1])])
        with self.box() as box:
            self.assertEqual(box.pending(), [(second, receipts[1])])
            self.assertEqual(box.submit(second, builder.submit), builder.lookup(receipts[1]))
            self.assertEqual((box.pending(), box.uncertain()), ([], []))
        self.assertEqual(len(admitted), 1)

    def test_outbox_and_core_agree_on_what_a_legacy_store_is(self):
        legacy = {
            "lock file": (".lock",),
            "lock directory": (".lock/",),
            "queue and archive folders": ("queue/", "archive/"),
            "hour file": ("BUS-2026121513.md",),
            "archived hour file": ("archive/BUS-1.md",),
        }
        ordinary = {
            "empty": (),
            "queue folder only": ("queue/",),
            "archive folder only": ("archive/",),
            "queue file beside archive folder": ("queue", "archive/"),
            "archive file beside queue folder": ("queue/", "archive"),
            "hour file without a digit": ("BUS-x.md",),
            "hour file with another suffix": ("BUS-1.txt",),
            "hour file inside queue": ("queue/BUS-1.md",),
            "hour file two levels down": ("archive/old/BUS-1.md",),
            "name that only starts like the lock": (".lock.old",),
            "current store file": ("currierforge.sqlite3",),
        }
        for name, entries in (legacy | ordinary).items():
            with self.subTest(layout=name):
                root = Path(tempfile.mkdtemp(dir=self.root))
                for entry in entries:
                    target = root / entry
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if entry.endswith("/"):
                        target.mkdir(exist_ok=True)
                    else:
                        target.write_bytes(b"")
                with patch.dict(os.environ, BUS_DIR=str(root)):
                    try:
                        store_path()
                        core = False
                    except BusError as error:
                        core = "legacy Bash store" in str(error)
                self.assertEqual((bool(_legacy_store(root)), core), (name in legacy, name in legacy))

    def incoming(self, box, kind):
        """Record one incoming event that is ready to apply. Return its exact bytes."""
        if kind == "receipt":
            self.sent(box)
            raw = self.receipt("done")
        else:
            raw = self.task
        box.receive("current", raw)
        return raw

    def test_apply_asks_authority_once_with_the_saved_bytes_before_any_core_write(self):
        for kind in ("message", "receipt"):
            actor = "LEAD" if kind == "receipt" else "BUILDER"
            with self.subTest(kind=kind):
                self.fresh()
                calls = []
                with self.box(actor) as box:
                    raw = self.incoming(box, kind)
                    before = self.history()

                    def authorize(event_id, given):
                        calls.append((event_id, given, self.history() == before))
                        return True

                    local = box.apply("current", authorize)
                    self.assertEqual(calls, [("current", raw, True)])
                    self.assertEqual(len(self.history()[0]), len(before[0]) + 1)
                    written = self.history()
                    self.assertEqual(box.apply("current", authorize), local)
                with self.box(actor) as box:
                    self.assertEqual(box.apply("current", authorize), local)
                self.assertEqual(len(calls), 1, "a replay has no effect and must not ask again")
                self.assertEqual(self.history(), written)

    def test_apply_without_authority_writes_nothing_and_applies_once_it_is_back(self):
        errors = [ConnectionError("relay session is gone"), OutboxError("conflict")]

        def raising(error):
            def authorize(event_id, given):
                raise error
            return authorize

        refusals = (
            ("withdrawn", lambda event_id, given: False, "forbidden"),
            ("no answer", lambda event_id, given: None, "forbidden"),
            ("number answer", lambda event_id, given: 1, "forbidden"),
            ("text answer", lambda event_id, given: "True", "forbidden"),
            ("not callable", True, "invalid"),
            ("nothing given", None, "invalid"),
            ("check raises", raising(errors[0]), errors[0]),
            ("check raises an outbox error", raising(errors[1]), errors[1]),
        )
        for kind in ("message", "receipt"):
            actor = "LEAD" if kind == "receipt" else "BUILDER"
            with self.subTest(kind=kind):
                self.fresh()
                with self.box(actor) as box:
                    self.incoming(box, kind)
                before = self.history()
                for name, authorize, expected in refusals:
                    with self.subTest(kind=kind, authority=name), self.box(actor) as box:
                        with self.assertRaises(Exception) as refused:
                            box.apply("current", authorize)
                        if isinstance(expected, str):
                            self.assertIs(type(refused.exception), OutboxError)
                            self.assertEqual(str(refused.exception), expected)
                        else:
                            self.assertIs(refused.exception, expected)
                        self.assertEqual(self.history(), before)
                        self.assertIsNone(box.local_id("current"))
                        self.assertEqual(box.unfinished()["incoming"], ["current"])
                        box.check()
                with self.box(actor) as box:
                    self.assertEqual(box.unfinished()["incoming"], ["current"])
                    local = applied(box, "current")
                    self.assertEqual(box.event_id(local), "current")
                    self.assertEqual(box.unfinished()["incoming"], [])
                self.assertEqual(len(self.history()[0]), len(before[0]) + 1)

    def test_copy_committed_before_a_crash_is_mapped_without_asking_authority_again(self):
        for kind in ("message", "receipt"):
            actor = "LEAD" if kind == "receipt" else "BUILDER"
            for step in ("attempting", "core_committed", "checked"):
                with self.subTest(kind=kind, step=step):
                    self.fresh()
                    calls = []

                    def refuse(event_id, given):
                        calls.append(event_id)
                        return False

                    with self.box(actor) as box:
                        self.incoming(box, kind)
                        with self.interrupt(step):
                            applied(box, "current")
                    before = self.history()
                    with self.box(actor) as box:
                        if step == "attempting":
                            with self.assertRaisesRegex(OutboxError, "^forbidden$"):
                                box.apply("current", refuse)
                            self.assertEqual(calls, ["current"])
                            self.assertIsNone(box.local_id("current"))
                            self.assertEqual(box.unfinished()["incoming"], ["current"])
                        else:
                            local = box.apply("current", refuse)
                            self.assertEqual(calls, [])
                            self.assertEqual(box.event_id(local), "current")
                            self.assertEqual(box.unfinished()["incoming"], [])
                    self.assertEqual(self.history(), before)

    def test_apply_needs_an_authority_check_and_skips_it_when_a_local_check_refuses(self):
        calls = []

        def authorize(event_id, given):
            calls.append(event_id)
            return True

        with self.box("LEAD") as box:
            with self.assertRaises(TypeError):
                box.apply("never-received")
            with self.assertRaisesRegex(OutboxError, "^invalid$"):
                box.apply("never-received", None)
            with self.assertRaisesRegex(OutboxError, "^gap$"):
                box.apply("never-received", authorize)
            position = box.enqueue(message(self.fixture["multi_task"]))
            box.accept(position, "event-1")
            box.receive("receipt-before-parent", self.receipt("ack"))
            with self.assertRaisesRegex(OutboxError, "^gap$"):
                box.apply("receipt-before-parent", authorize)
        self.fresh()
        with self.box() as box:
            box.receive("held", self.task)
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.receive("held", message(self.fixture["task"], BODY[:-1]))
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.apply("held", authorize)
            self.assertEqual(self.history(), ([], []))
        self.assertEqual(calls, [])

    def test_verification_does_not_rescan_all_keys_for_each_identical_candidate(self):
        counts = []
        for size in (3, 6):
            self.fresh()
            with self.box() as box:
                for index in range(2 * size):
                    event = f"event-{index}"
                    box.receive(event, message(self.fixture["task"], request_id=f"request-{index}"))
                    with self.interrupt("attempting" if index < size else "core_committed"):
                        applied(box, event)
                with patch.object(box, "_request_key", wraps=box._request_key) as key:
                    box.check()
                    counts.append(key.call_count)
        # Doubling both groups should only double the number of derived keys.
        self.assertLessEqual(counts[1], 2 * counts[0] + 2, counts)

    def test_out_of_range_positions_are_invalid_before_any_write(self):
        with self.box("LEAD") as box:
            first = box.enqueue(self.task)
            for position in (2**63, 2**64):
                with self.subTest(position=position):
                    with self.assertRaisesRegex(OutboxError, "^invalid$"):
                        box.accept(position, "event-1")
                    with self.assertRaisesRegex(OutboxError, "^invalid$"):
                        box.materialize(position)
            self.assertEqual(box.pending(), [(first, self.task)])
            self.assertEqual(self.history(), ([], []))

    def test_body_staging_failure_is_retryable_without_duplicate_post(self):
        with self.box() as box:
            box.receive("event-1", self.task)
            with patch.object(tempfile, "mkstemp", side_effect=OSError("cannot stage body")) as stage:
                try:
                    local = applied(box, "event-1")
                except OutboxError as error:
                    self.assertTrue(stage.called)
                    self.assertEqual(str(error), "unavailable")
                    self.assertEqual(self.history(), ([], []))
                    self.assertIsNone(box.local_id("event-1"))
                else:
                    # A core writer that no longer stages a body can finish directly.
                    stage.assert_not_called()
                    self.assert_task_frame(local)
            local = applied(box, "event-1")
            self.assertEqual(self.rows("SELECT message_id FROM events"), [(local,)])
            self.assert_task_frame(local)

    def test_builder_refuses_mixed_audience_including_sender(self):
        with self.box() as box:
            for audience in (["BUILDER", "LEAD"], ["LEAD", "BUILDER"]):
                with self.subTest(audience=audience), self.assertRaisesRegex(OutboxError, "^forbidden$"):
                    box.receive("event-1", message(self.fixture["task"], to=audience))
            self.assertEqual(box.unfinished()["incoming"], [])
            self.assertEqual(self.history(), ([], []))
            self.assertEqual(box.receive("event-1", self.task), "recorded")

    def test_damaged_applied_proof_blocks_unrelated_activity(self):
        with self.box() as box:
            box.receive("event-1", self.task)
            local = applied(box, "event-1")
            box.enqueue(message(self.fixture["question"]))
            with closing(sqlite3.connect(self.store / "currierforge.sqlite3")) as db, db:
                self.assertEqual(db.execute("DELETE FROM post_requests WHERE message_id=?", (local,)).rowcount, 1)
            before = self.history()
            for operation in (box.check, box.pending, lambda: box.receive("event-2", message(self.fixture["next_task"]))):
                with self.subTest(operation=operation), self.assertRaisesRegex(OutboxError, "^reconcile$"):
                    operation()
            self.assertEqual(self.history(), before)

    def other_path(self, name):
        return self.path.parent.parent / name / "outbox.sqlite3"

    def other_box(self, name, actor, device="third"):
        """Another actor's outbox in its own file, on the same core store."""
        return Outbox(self.other_path(name), relay_id="r1", project="A", actor=actor, store=self.store, device=device)

    def holds(self, path):
        with closing(sqlite3.connect(path)) as db:
            return db.execute("SELECT 'in', position, held FROM incoming WHERE held IS NOT NULL UNION ALL "
                              "SELECT 'out', position, held FROM outgoing WHERE held IS NOT NULL").fetchall()

    def test_apply_asks_authority_when_another_outbox_already_wrote_the_copy(self):
        def refuse(event_id, given):
            calls.append((event_id, given))
            return False

        for kind in ("message", "receipt"):
            with self.subTest(kind=kind):
                self.fresh()
                calls = []
                if kind == "message":
                    raw, name = message(self.fixture["multi_task"]), "peer"
                    first, second = self.box("BUILDER"), self.other_box(name, "PEER")
                else:
                    raw, name = self.receipt("done"), "lead on another device"
                    first, second = self.box("LEAD"), self.other_box(name, "LEAD")
                with first, second:
                    for box in (first, second):
                        if kind == "receipt":
                            self.sent(box)
                        box.receive("current", raw)
                    local = applied(first, "current")
                    written = self.history()
                    with self.assertRaisesRegex(OutboxError, "^forbidden$"):
                        second.apply("current", refuse)
                    self.assertEqual(calls, [("current", raw)], "a core row written by another outbox is no authority")
                    self.assertIsNone(second.local_id("current"))
                    self.assertEqual(second.unfinished()["incoming"], ["current"])
                    self.assertEqual(self.holds(self.other_path(name)), [])
                    self.assertEqual(self.history(), written)
                    self.assertEqual(applied(second, "current"), local)
                    self.assertEqual(self.history(), written)

    def foreign_conflict(self, name, damaged):
        """Return a call that raises OutboxError conflict from another outbox, about that outbox's own event."""
        other = self.enterContext(self.other_box(name, "BUILDER", device="right"))
        other.receive("foreign", message(self.fixture["next_task"]))
        if damaged:
            with closing(sqlite3.connect(self.other_path(name))) as db, db:
                db.execute("UPDATE incoming SET digest = ?", ("0" * 64,))
            return other.check
        return lambda: other.receive("foreign", self.task)

    def test_conflict_raised_by_another_outbox_sets_no_hold_here(self):
        for damaged in (False, True):
            with self.subTest(inside="authorize", damaged=damaged):
                self.fresh()
                with self.box() as box:
                    box.receive("current", self.task)
                    raiser = self.foreign_conflict("other", damaged)
                    with self.assertRaisesRegex(OutboxError, "^conflict$"):
                        box.apply("current", lambda event_id, given: raiser())
                    self.assertEqual(self.holds(self.path), [])
                    self.assertEqual(self.history(), ([], []))
                    local = applied(box, "current")
                    self.assertEqual(box.event_id(local), "current")
            with self.subTest(inside="send", damaged=damaged):
                self.fresh()
                with self.box("LEAD") as box:
                    self.incoming(box, "receipt")
                    applied(box, "current")
                    position = box.enqueue(message(self.fixture["next_task"]))
                    raiser = self.foreign_conflict("other", damaged)
                    with self.assertRaisesRegex(OutboxError, "^conflict$"):
                        box.submit(position, lambda raw: raiser())
                    self.assertEqual(self.holds(self.path), [], "the finished incoming position 1 must not be held")
                    self.assertEqual(box.submit(position, lambda raw: "event-2"), "event-2")

    def test_restart_order_materializes_own_events_first_and_pulls_every_page(self):
        relay, (lead, builder) = self.relay("LEAD", "BUILDER")
        task = wire(self.fixture["task"])
        with self.box("LEAD") as box:
            position = box.enqueue(task)
            event_id = box.submit(position, lead.submit)
        questions = [builder.submit(wire(dict(self.fixture["question"], request_id=f"question-{number}")))
                     for number in range(60)]
        page = json.loads(builder.pull())
        with self.other_box("builder", "BUILDER", device="right") as other:
            other.receive(event_id, task)
            parent = applied(other, event_id)
            builder.apply(scope=page["scope"], position=page["entries"][0]["position"])
            self.core("ack", parent, "--from", "BUILDER")
            [receipt] = other.capture()["captured"]
            [(receipt, ack_raw)] = other.pending()
            ack_id = other.submit(receipt, builder.submit)
        with self.box("LEAD") as box:
            box.receive(ack_id, ack_raw)
            with self.assertRaisesRegex(OutboxError, "^gap$"):
                box.apply(ack_id, lambda event_id, given: True)
            for uncertain, _ in box.uncertain():
                box.recover(uncertain, lead.lookup)
            self.assertEqual(box.unfinished()["outgoing"], [position])
            for own in box.unfinished()["outgoing"]:
                box.materialize(own)
            seen, cursor, pages = [], None, 0
            while True:
                page = json.loads(lead.pull() if cursor is None else lead.pull(cursor=cursor))
                if not page["entries"]:
                    break
                pages += 1
                for entry in page["entries"]:
                    box.receive(entry["event_id"], wire(entry["payload"]))
                    applied(box, entry["event_id"])
                    lead.apply(scope=page["scope"], position=entry["position"])
                    seen.append(entry["event_id"])
                cursor = page["cursor"]
            self.assertEqual(seen, [*questions, ack_id])
            self.assertEqual(pages, 2)
            self.assertEqual(box.unfinished(), {"outgoing": [], "incoming": []})
            box.check()

    def test_submit_on_a_held_admitted_position_is_a_conflict(self):
        sent = []
        with self.box("LEAD") as box:
            position = box.enqueue(self.task)
            self.assertEqual(box.submit(position, lambda raw: "event-1"), "event-1")
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.accept(position, "another event")
            self.assertEqual([row[:2] for row in self.holds(self.path)], [("out", position)])
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.submit(position, lambda raw: sent.append(raw) or "never")
        self.assertEqual(sent, [])

    def test_a_refused_call_keeps_the_attempt_mark_another_call_relies_on(self):
        """Two clients apply one event. One is refused, the other approved, and either can start first."""
        def mark():
            with closing(sqlite3.connect(self.path)) as db:
                return db.execute("SELECT attempted_after FROM incoming WHERE event_id = 'current'").fetchone()[0]

        for refused_first in (True, False):
            with self.subTest(refused_first=refused_first):
                self.fresh()
                with self.box() as box:
                    box.receive("current", self.task)
                started, resume, seen = threading.Event(), threading.Event(), {}

                def early_client():
                    """Stop at the first saved attempt, if this call saves one, until the other client has passed it."""
                    try:
                        with self.box() as early:
                            boundary = early._boundary

                            def pause(name):
                                if name == "attempting":
                                    started.set()
                                    resume.wait(30)
                                if name == "core_committed":
                                    seen["mark at core commit"] = mark()
                                return boundary(name)

                            early._boundary = pause
                            seen["early"] = early.apply("current", lambda event_id, given: not refused_first)
                    except Exception as error:
                        seen["early"] = error
                    finally:
                        started.set()

                worker = threading.Thread(target=early_client)
                worker.start()
                try:
                    self.assertTrue(started.wait(30))
                    with self.box() as late:
                        boundary = late._boundary

                        def let_the_early_call_finish(name):
                            if name == "attempting":
                                resume.set()
                                worker.join(30)
                            if name == "core_committed":
                                seen["mark at core commit"] = mark()
                            return boundary(name)

                        late._boundary = let_the_early_call_finish
                        try:
                            seen["late"] = late.apply("current", lambda event_id, given: refused_first)
                        except Exception as error:
                            seen["late"] = error
                finally:
                    resume.set()
                    worker.join(30)
                self.assertFalse(worker.is_alive())
                refused, approved = ("early", "late") if refused_first else ("late", "early")
                self.assertIsInstance(seen[refused], OutboxError)
                self.assertEqual(str(seen[refused]), "forbidden")
                self.assertIsNotNone(seen["mark at core commit"], "the core write went ahead without a mark")
                self.assertEqual(self.rows("SELECT message_id FROM events"), [(seen[approved],)])
                with self.box() as box:
                    self.assertEqual(box.local_id("current"), seen[approved])

    def test_answer_goes_only_to_the_original_sender_in_the_same_thread(self):
        answer = dict(self.fixture["answer"], parent="task")
        for wrong in ({"thread": "other"}, {"to": ["LEAD", "PEER"]}):
            with self.subTest(side="sender", **wrong):
                self.fresh()
                with self.box("BUILDER") as box:
                    box.receive("task", self.task)
                    applied(box, "task")
                    with self.assertRaisesRegex(OutboxError, "^forbidden$"):
                        box.enqueue(wire(dict(answer, **wrong)))
                    self.assertEqual(box.pending(), [])
                    self.assertEqual(box.enqueue(wire(answer)), 1)
            with self.subTest(side="recipient", **wrong):
                self.fresh()
                with self.box("LEAD") as box:
                    position = box.enqueue(self.task)
                    box.submit(position, lambda raw: "task")
                    box.materialize(position)
                    before = self.history()
                    box.receive("answer", wire(dict(answer, **wrong)))
                    with self.assertRaisesRegex(OutboxError, "^forbidden$"):
                        applied(box, "answer")
                    self.assertEqual(self.history(), before)

    def test_post_restart_in_both_directions(self):
        for actor in ("BUILDER", "LEAD"):
            inbound = actor == "BUILDER"
            for step in (("recorded",) if inbound else ("accepted",)) + APPLY_STEPS:
                with self.subTest(actor=actor, step=step):
                    self.fresh()
                    with self.box(actor) as box:
                        if not inbound:
                            pos = box.enqueue(self.task)
                        with self.interrupt(step):
                            if inbound:
                                box.receive("event-1", self.task)
                                applied(box, "event-1")
                            else:
                                box.accept(pos, "event-1")
                                box.materialize(pos)
                    before = self.history()
                    committed = step in ("core_committed", "checked", "mapped")
                    self.assertEqual(len(before[0]), int(committed))
                    with self.box(actor) as box:
                        key = "incoming" if inbound else "outgoing"
                        self.assertEqual(box.unfinished()[key], [] if step == "mapped" else
                                         ["event-1" if inbound else pos])
                        self.assertEqual(box.capture()["captured"], [])
                        if inbound:
                            self.assertEqual(box.receive("event-1", self.task), "replay")
                            local = applied(box, "event-1")
                            self.assertEqual(applied(box, "event-1"), local)
                        else:
                            local = box.materialize(pos)
                            self.assertEqual(box.materialize(pos), local)
                        self.assertEqual(box.local_id("event-1"), local)
                        self.assertEqual(box.event_id(local), "event-1")
                        self.assertEqual(box.unfinished()[key], [])
                        self.assertEqual(box.capture(), {"captured": [], "waiting": None})
                        self.assertEqual(box.pending(), [])
                        box.check()
                    if committed:
                        self.assertEqual(self.history(), before)
                    self.assertEqual(self.rows("SELECT message_id FROM events"), [(local,)])
                    expected = "cf1-" + hashlib.sha256(wire(["r1", "A", "event-1"])).hexdigest()
                    self.assertEqual(self.rows("SELECT request_id, message_id FROM post_requests"),
                                     [(expected, local)])
                    self.assert_task_frame(local)

    def test_returned_receipt_restart_never_echoes(self):
        for step in ("recorded", *APPLY_STEPS):
            with self.subTest(step=step):
                self.fresh()
                with self.box("LEAD") as box:
                    parent = self.sent(box)
                    with self.interrupt(step):
                        box.receive("event-2", self.receipt("ack"))
                        applied(box, "event-2")
                before = self.history()
                with self.box("LEAD") as box:
                    self.assertEqual(box.capture()["captured"], [])
                    local = applied(box, "event-2")
                    self.assertEqual(applied(box, "event-2"), local)
                    self.assertEqual(box.event_id(local), "event-2")
                    self.assertEqual(box.local_id("event-2"), local)
                    self.assertEqual(box.capture(), {"captured": [], "waiting": None})
                    self.assertEqual(box.pending(), [])
                    box.check()
                if step not in ("attempting", "recorded"):
                    self.assertEqual(before, self.history())
                self.assertEqual(self.rows("SELECT message_id, operation, sender, parent FROM events "
                                           "WHERE message_id != ?", (parent,)),
                                 [(local, "ack", "BUILDER", parent)])

    def test_one_receipt_per_recipient_and_action(self):
        with self.box("LEAD") as box:
            parent = self.sent(box)
            for number, name in enumerate(("seen", "ack", "done", "peer_done"), 2):
                event = f"event-{number}"
                raw = self.receipt(name)
                self.assertEqual(box.receive(event, raw), "recorded")
                local = applied(box, event)
                self.assertEqual(box.receive(event, raw), "replay")
                self.assertEqual(applied(box, event), local)
            self.assertEqual(self.rows("SELECT sender, operation FROM events WHERE parent=? "
                                       "ORDER BY sequence", (parent,)),
                             [("BUILDER", "seen"), ("BUILDER", "ack"),
                              ("BUILDER", "done"), ("PEER", "done")])
            self.assertEqual(box.capture()["captured"], [])
            self.assertEqual(box.pending(), [])

    def test_receipt_recovery_ignores_parent_linked_status_post(self):
        with self.box("LEAD") as box:
            parent = self.sent(box)
            manual = self.manual_ack(parent)
            box.receive("event-2", self.receipt("ack"))
            with self.interrupt("core_committed"):
                applied(box, "event-2")
        before = self.history()
        [(real,)] = self.rows("SELECT message_id FROM events WHERE operation='ack' AND parent=?",
                              (parent,))
        self.assertNotEqual(real, manual)
        with self.box("LEAD") as box:
            self.assertEqual(applied(box, "event-2"), real)
            self.assertEqual(box.event_id(real), "event-2")
            self.assertIsNone(box.event_id(manual))
            self.assertEqual(box.capture()["captured"], [])
            self.assertEqual(box.pending(), [])
        self.assertEqual(self.history(), before)

    def test_capture_distinguishes_actors_on_one_device_and_ignores_manual_ack(self):
        with self.box() as box:
            box.receive("event-1", message(self.fixture["multi_task"]))
            parent = applied(box, "event-1")
            manual = self.manual_ack(parent)
            self.core("ack", parent, "--from", "PEER")
            self.assertEqual(box.capture(), {"captured": [], "waiting": None})
            self.assertEqual(box.pending(), [])
            self.core("ack", parent, "--from", "BUILDER")
            [(real,)] = self.rows("SELECT message_id FROM events WHERE operation='ack' "
                                  "AND sender='BUILDER' AND parent=?", (parent,))
            [pos] = box.capture()["captured"]
            self.assertEqual(box.pending(), [(pos, self.receipt("ack"))])
            box.accept(pos, "event-2")
            self.assertEqual(box.local_id("event-2"), real)
            self.assertIsNone(box.event_id(manual))
            self.assertEqual(box.capture()["captured"], [])

    def test_missing_receipt_evidence_blocks_poll_and_accept_independently(self):
        for operation in ("pending", "accept"):
            for loss in ("DELETE FROM events WHERE operation='post'", "DELETE FROM post_requests",
                         "DELETE FROM events WHERE operation='ack'"):
                with self.subTest(operation=operation, loss=loss):
                    self.fresh()
                    with self.box() as box:
                        box.receive("event-1", self.task)
                        parent = applied(box, "event-1")
                        self.core("ack", parent, "--from", "BUILDER")
                        [pos] = box.capture()["captured"]
                        self.assertEqual(box.pending(), [(pos, self.receipt("ack"))])
                        with closing(sqlite3.connect(self.store / "currierforge.sqlite3")) as db, db:
                            db.execute("PRAGMA foreign_keys=OFF")
                            self.assertEqual(db.execute(loss).rowcount, 1)
                        before = self.history()
                        with self.assertRaisesRegex(OutboxError, "^reconcile$"):
                            if operation == "pending":
                                box.pending()
                            else:
                                box.accept(pos, "event-2")
                        self.assertEqual(self.history(), before)
                    with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                        self.assertEqual(db.execute("SELECT event_id FROM outgoing WHERE position=?",
                                                    (pos,)).fetchall(), [(None,)])
                        self.assertIsNone(db.execute("SELECT 1 FROM mappings WHERE event_id='event-2'").fetchone())

    def test_local_receipts_wait_for_mapping_and_capture_once(self):
        with self.box() as box:
            box.receive("event-1", self.task)
            with self.interrupt("core_committed"):
                applied(box, "event-1")
        [(parent,)] = self.rows("SELECT message_id FROM events")
        self.core("seen", parent, "--from", "BUILDER")
        [(seen,)] = self.rows("SELECT message_id FROM events WHERE operation='seen'")
        with self.box() as box:
            self.assertEqual(box.capture(), {"captured": [], "waiting": seen})
            self.assertEqual(box.pending(), [])
            self.assertEqual(applied(box, "event-1"), parent)
            for action in ("ack", "done", "done"):
                self.core(action, parent, "--from", "BUILDER")
            before = self.history()
            with self.interrupt("captured"):
                box.capture()
        with self.box() as box:
            pending = box.pending()
            self.assertEqual([raw for _, raw in pending],
                             [self.receipt(name) for name in ("seen", "ack", "done")])
            self.assertEqual(box.capture(), {"captured": [], "waiting": None})
            self.assertEqual(box.pending(), pending)
            ids = self.rows("SELECT message_id FROM events WHERE parent=? ORDER BY sequence", (parent,))
            for index, ((pos, _), (local,)) in enumerate(zip(pending, ids, strict=True), 2):
                event = f"event-{index}"
                self.assertEqual(box.accept(pos, event), "accepted")
                self.assertEqual(box.local_id(event), local)
                self.assertEqual(box.event_id(local), event)
            self.assertEqual(box.pending(), [])
            self.assertEqual(self.history(), before)
            box.check()

    def test_local_receipt_acceptance_restart_keeps_the_existing_row(self):
        with self.box() as box:
            box.receive("event-1", self.task)
            parent = applied(box, "event-1")
            self.core("ack", parent, "--from", "BUILDER")
            [(local,)] = self.rows("SELECT message_id FROM events WHERE operation='ack'")
            before = self.history()
            [pos] = box.capture()["captured"]
            self.assertEqual(box.pending(), [(pos, self.receipt("ack"))])
            with self.interrupt("accepted"):
                box.accept(pos, "event-2")
        with self.box() as box:
            self.assertEqual(box.accept(pos, "event-2"), "replay")
            self.assertEqual(box.local_id("event-2"), local)
            self.assertEqual(box.event_id(local), "event-2")
            self.assertEqual(box.capture(), {"captured": [], "waiting": None})
            self.assertEqual(box.pending(), [])
            self.assertEqual(self.history(), before)

    def test_receipt_waits_for_accepted_parent_to_be_materialized(self):
        with self.box("LEAD") as box:
            pos = box.enqueue(self.task)
            box.accept(pos, "event-1")
            box.receive("event-2", self.receipt("ack"))
            with self.assertRaisesRegex(OutboxError, "^gap$"):
                applied(box, "event-2")
            self.assertIsNone(box.local_id("event-2"))
            self.assertEqual(self.history(), ([], []))
            parent = box.materialize(pos)
            receipt = applied(box, "event-2")
            self.assertEqual(self.rows("SELECT parent FROM events WHERE message_id=?", (receipt,)),
                             [(parent,)])
            with self.assertRaisesRegex(OutboxError, "^(forbidden|conflict)$"):
                box.receive("event-3", self.receipt("peer_done"))
                applied(box, "event-3")
            self.assertEqual(len(self.history()[0]), 2)

    def test_answer_uses_the_mapped_local_reference(self):
        raw = message(self.fixture["answer"], parent="event-1")
        with self.box("LEAD") as box:
            box.receive("event-2", raw)
            with self.assertRaisesRegex(OutboxError, "^gap$"):
                applied(box, "event-2")
            self.assertEqual(self.history(), ([], []))
            parent = self.sent(box)
            reply = applied(box, "event-2")
            self.assertEqual(self.rows("SELECT reference FROM events WHERE message_id=?", (reply,)),
                             [(parent,)])

    def test_profile_and_store_are_bound_before_apply(self):
        with self.box() as box:
            box.receive("event-1", self.task)
        other = self.root / "other"
        other.mkdir(mode=0o700)
        for change in (dict(actor="PEER", device="right"), dict(device="third"),
                       dict(project="B"), dict(relay_id="r2"), dict(store=other)):
            with self.subTest(change=change), self.assertRaises(OutboxError):
                with self.box(**change) as box:
                    applied(box, "event-1")
        self.assertEqual(self.history(), ([], []))
        with self.box() as box:
            self.assert_task_frame(applied(box, "event-1"))

    def test_wrong_direction_and_wrong_project_have_no_effect(self):
        with self.box() as box:
            with self.assertRaisesRegex(OutboxError, "^forbidden$"):
                box.enqueue(self.task)
            for raw in (message(self.fixture["question"]), message(self.fixture["task"], project="B")):
                with self.assertRaisesRegex(OutboxError, "^forbidden$"):
                    box.receive("event-1", raw)
            self.assertEqual(box.unfinished()["incoming"], [])
            self.assertEqual(box.pending(), [])
            self.assertEqual(self.history(), ([], []))

    def test_self_and_mixed_self_audiences_are_refused_whole(self):
        for audience in (["LEAD"], ["BUILDER", "LEAD"], ["LEAD", "BUILDER"]):
            with self.subTest(audience=audience):
                self.fresh()
                raw = message(self.fixture["task"], to=audience)
                with self.box("LEAD") as box:
                    with self.assertRaisesRegex(OutboxError, "^forbidden$"):
                        box.enqueue(raw)
                    with self.assertRaisesRegex(OutboxError, "^forbidden$"):
                        box.receive("event-1", raw)
                with self.box("LEAD") as box:
                    self.assertIsNone(box.local_id("event-1"))
                    self.assertEqual(box.unfinished(), {"incoming": [], "outgoing": []})
                    self.assertEqual(box.capture(), {"captured": [], "waiting": None})
                    self.assertEqual(box.pending(), [])
                    self.assertEqual(self.history(), ([], []))
                    self.assertEqual(box.receive("event-1", message(self.fixture["question"])), "recorded")

    def test_event_cannot_be_rebound_to_changed_bytes(self):
        with self.box() as box:
            box.receive("event-1", self.task)
            local = applied(box, "event-1")
            before = self.history()
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.receive("event-1", message(self.fixture["task"], BODY[:-1]))
            self.assertEqual(self.history(), before)
            self.assert_task_frame(local)
        with self.box() as box:
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                box.receive("event-1", self.task)
            with self.assertRaisesRegex(OutboxError, "^conflict$"):
                applied(box, "event-1")
            self.assertEqual(self.history(), before)

    def test_recovery_requires_intact_core_proof(self):
        for step in ("core_committed", "mapped"):
            for sql, code in (
                ("UPDATE events SET body = rtrim(body, char(10))", "conflict"),
                ("DELETE FROM events", "reconcile"),
                ("DELETE FROM post_requests", "reconcile"),
                ("UPDATE post_requests SET request_id='other'", "reconcile|conflict"),
            ):
                with self.subTest(step=step, sql=sql):
                    self.fresh()
                    with self.box() as box:
                        box.receive("event-1", self.task)
                        with self.interrupt(step):
                            applied(box, "event-1")
                    with closing(sqlite3.connect(self.store / "currierforge.sqlite3")) as db, db:
                        db.execute("PRAGMA foreign_keys=OFF")
                        self.assertEqual(db.execute(sql).rowcount, 1)
                    damaged = self.history()
                    with self.assertRaisesRegex(OutboxError, f"^({code})$"):
                        with self.box() as box:
                            applied(box, "event-1")
                    self.assertEqual(self.history(), damaged)

    def test_replaced_core_at_same_path_requires_reconciliation(self):
        with self.box() as box:
            box.receive("event-1", self.task)
            applied(box, "event-1")
        self.store.rename(self.root / "original")
        self.store.mkdir(mode=0o700)
        self.core("archive")
        with self.assertRaisesRegex(OutboxError, "^reconcile$"):
            with self.box() as box:
                box.check()
        self.assertEqual(self.history(), ([], []))

    def test_core_preserves_bytes_beyond_adapter_limit_up_to_wire_limit(self):
        template = self.fixture["task"]
        large = BODY.ljust(3000, b"x") + b"\n"
        maximum, body = sized_message(template, MAX_BYTES)
        over, _ = sized_message(template, MAX_BYTES + 1)
        self.assertEqual((len(maximum), len(over)), (MAX_BYTES, MAX_BYTES + 1))
        for actor in ("BUILDER", "LEAD"):
            for raw, expected in ((message(template, large), large), (maximum, body)):
                with self.subTest(actor=actor, size=len(raw)):
                    self.fresh()
                    with self.box(actor) as box:
                        with self.assertRaisesRegex(OutboxError, "^(invalid|incompatible)$"):
                            if actor == "LEAD":
                                box.enqueue(over)
                            else:
                                box.receive("event-1", over)
                        self.assertEqual(box.pending(), [])
                        self.assertEqual(box.unfinished()["incoming"], [])
                        self.assertEqual(self.history(), ([], []))
                        if actor == "LEAD":
                            pos = box.enqueue(raw)
                            self.assertEqual(box.pending(), [(pos, raw)])
                            box.accept(pos, "event-1")
                            local = box.materialize(pos)
                        else:
                            box.receive("event-1", raw)
                            local = applied(box, "event-1")
                        self.assert_task_frame(local, expected, json.loads(raw)["thread"])
