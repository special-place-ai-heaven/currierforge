"""Durable offline outbox and local message mapping for canonical v1 events. No transport."""

import base64
from contextlib import ExitStack, closing, contextmanager, suppress
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile

from _relay_store import prepare_store
import currierforge
from currierforge import APP_ID, BUSY_TIMEOUT_SECONDS, STORE_NAME, BusError, add_event, cli, render_event
from relay import RelayError, _identity, _label, _payload, _position, _text, _wire


_SCHEMA_VERSION = 4
_CORE_SCHEMA = 3
_CORE = Path(currierforge.__file__).resolve()
_CORE_SECONDS = 60
_ARGV_UNITS = 8192
_CREATE_NO_WINDOW = 0x08000000
_CHILD_KEEPS = {"LD_LIBRARY_PATH", "PATH", "SYSTEMDRIVE", "SYSTEMROOT", "WINDIR"}
_ACTIONS = {"seen": "seen", "ack": "ACK", "done": "DONE"}
_MESSAGE_ID = re.compile(r"MSG-\S+")

_SCHEMA = (
    """CREATE TABLE outbox_meta (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        profile BLOB NOT NULL, store TEXT NOT NULL, store_file TEXT NOT NULL,
        outbox_file TEXT NOT NULL,
        cursor_sequence INTEGER NOT NULL, cursor_id TEXT,
        outgoing_last INTEGER NOT NULL DEFAULT 0, incoming_last INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE outgoing (
        position INTEGER PRIMARY KEY, kind TEXT NOT NULL, identity_key TEXT NOT NULL,
        payload BLOB NOT NULL, digest TEXT NOT NULL, source_id TEXT UNIQUE, event_id TEXT UNIQUE,
        submitted INTEGER NOT NULL DEFAULT 0,
        attempted_after INTEGER, observed_id TEXT, applied INTEGER NOT NULL DEFAULT 0, held TEXT,
        UNIQUE (kind, identity_key)
    )""",
    """CREATE TABLE incoming (
        position INTEGER PRIMARY KEY, kind TEXT NOT NULL, identity_key TEXT NOT NULL,
        payload BLOB NOT NULL, digest TEXT NOT NULL, event_id TEXT NOT NULL UNIQUE,
        attempted_after INTEGER, observed_id TEXT, applied INTEGER NOT NULL DEFAULT 0, held TEXT,
        UNIQUE (kind, identity_key)
    )""",
    """CREATE TABLE mappings (
        event_id TEXT PRIMARY KEY NOT NULL, direction TEXT NOT NULL, kind TEXT NOT NULL,
        digest TEXT NOT NULL, local_id TEXT NOT NULL UNIQUE,
        parent_event_id TEXT REFERENCES mappings(event_id), parent_local_id TEXT
    )""",
)


class OutboxError(Exception):
    """Fixed outbox error code suitable for returning to a caller."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


class _Contradiction(OutboxError):
    """Contradictory evidence about one event, which is then held."""

    def __init__(self, *target):
        self.target = target
        super().__init__("conflict")


class _CallerError(Exception):
    """Carries an error out of send, lookup or authorize, so that nothing here takes it for its own."""


def _ask(call, *arguments):
    try:
        return call(*arguments)
    except Exception as error:
        raise _CallerError(error) from None


def _sqlite_failure(error):
    if isinstance(error, sqlite3.IntegrityError):
        return OutboxError("conflict")
    if getattr(error, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return OutboxError("unavailable")
    return OutboxError("reconcile")


def _decode(raw):
    try:
        return _payload(raw)
    except RelayError:
        raise OutboxError("invalid") from None


def _key(kind, payload):
    return _wire(_identity(kind, payload)[1]).decode("utf-8")


def _local_row(kind, payload, parent):
    """Return the core columns that this event must have in the local store."""
    if kind == "receipt":
        sender, status = payload["recipient"], payload["action"].upper()
        return dict(operation=payload["action"].lower(), sender=sender, audience="@ALL", thread="-",
                    kind="STATUS", priority="normal", status=status, reference=parent, parent=parent,
                    body=f"{sender} {status} on {parent}")
    return dict(operation="post", sender=payload["sender"], audience=",".join(payload["to"]),
                thread=payload["thread"], kind=payload["type"], priority=payload["priority"],
                status="OPEN", reference=parent or "-", parent=None,
                body=base64.b64decode(payload["body_b64"]).decode("utf-8"))


def _matches(row, expected):
    return all(row[column] == value for column, value in expected.items())


def _content(expected):
    return sha256(_wire(expected)).hexdigest()


def _file_id(path):
    try:
        info = os.lstat(path)
    except OSError:
        raise OutboxError("reconcile") from None
    if not stat.S_ISREG(info.st_mode):
        raise OutboxError("reconcile")
    return info.st_dev, info.st_ino


class _CoreWriter(sqlite3.Connection):
    """Connection for the core's own writer. A guard runs after each statement inside its transaction."""

    guard = None

    def execute(self, sql, parameters=()):
        entering = not self.in_transaction
        cursor = super().execute(sql, parameters)
        if self.in_transaction:
            self.guard(entering)
        return cursor


def _legacy_store(root):
    return ((root / ".lock").exists() or (root / "queue").is_dir() and (root / "archive").is_dir()
            or any(root.glob("BUS-[0-9]*.md")) or any((root / "archive").glob("BUS-[0-9]*.md")))


def _receipts(core, expected):
    return core.execute(
        "SELECT * FROM events WHERE parent = ? AND operation = ? AND sender = ? ORDER BY sequence",
        (expected["parent"], expected["operation"], expected["sender"]),
    ).fetchall()


class Outbox:
    """One actor's private outbox, bound to one profile and one local core store."""

    def __init__(self, path, *, relay_id, project, device, actor, store):
        self._db = None
        try:
            path, store = os.fsdecode(path), os.fsdecode(store)
        except TypeError:
            raise OutboxError("invalid") from None
        if ("\0" in path + store or not os.path.isabs(path) or not _text(relay_id)
                or not _label(project) or not _text(device) or not _label(actor)):
            raise OutboxError("invalid")
        self._relay_id, self._project, self._actor = relay_id, project, actor
        self._profile = _wire(dict(relay_id=relay_id, project=project, device=device, actor=actor))
        self._store = self._store_directory(store)
        self._core_file = self._store / STORE_NAME
        self._path = path
        self._home = Path(path).parent
        self._handles = ExitStack()
        try:
            self._open(path)
        except sqlite3.Error as error:
            self.close()
            raise _sqlite_failure(error) from None
        except ValueError:
            self.close()
            raise OutboxError("invalid") from None
        except OSError:
            self.close()
            raise OutboxError("reconcile") from None
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _store_directory(store):
        try:
            info = os.stat(store)
        except OSError:
            raise OutboxError("invalid") from None
        if not os.path.isabs(store) or not stat.S_ISDIR(info.st_mode):
            raise OutboxError("invalid")
        if os.name != "nt" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700):
            raise OutboxError("invalid")
        return Path(os.path.realpath(store))

    def _open(self, path):
        first = not os.path.lexists(path)
        if first and not os.path.lexists(self._core_file):
            self._run(["archive"])
        self._core_id = _file_id(self._core_file)
        if first:
            with self._core():
                pass
        created = prepare_store(path, _SCHEMA_VERSION, self._handles)
        self._outbox_id = _file_id(path)
        self._db = sqlite3.connect(path, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA temp_store = MEMORY")
        self._db.execute("PRAGMA synchronous = FULL")
        mode = "PRAGMA journal_mode = WAL" if created else "PRAGMA journal_mode"
        if self._db.execute(mode).fetchone()[0] != "wal":
            raise OutboxError("reconcile")
        store = os.path.normcase(str(self._store))
        files = tuple(str(file_id[1]) for file_id in (self._core_id, self._outbox_id))
        with self._transaction():
            if created:
                for statement in _SCHEMA:
                    self._db.execute(statement)
                self._db.execute("""INSERT INTO outbox_meta (singleton, profile, store, store_file, outbox_file,
                                    cursor_sequence) VALUES (1, ?, ?, ?, ?, 0)""",
                                 (self._profile, store, *files))
                self._db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            else:
                meta = self._meta()
                if (meta["profile"], meta["store"]) != (self._profile, store):
                    raise OutboxError("conflict")
                if (meta["store_file"], meta["outbox_file"]) != files:
                    raise OutboxError("reconcile")
            with self._core():
                pass
        if created and self._db.execute("PRAGMA wal_checkpoint(FULL)").fetchone()[0] != 0:
            raise OutboxError("reconcile")

    def close(self):
        try:
            if self._db is not None:
                self._db.close()
                self._db = None
        finally:
            self._handles.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _boundary(self, name):
        """Mark an interruption point. No transaction is open here."""

    @contextmanager
    def _transaction(self):
        if self._db is None:
            raise OutboxError("invalid")
        try:
            self._db.execute("BEGIN IMMEDIATE")
            self._require_files()
            yield
            self._require_files()
            self._db.commit()
            self._require_files()
        except BaseException as error:
            if self._db.in_transaction:
                self._db.rollback()
            if isinstance(error, sqlite3.Error):
                raise _sqlite_failure(error) from None
            raise

    def _meta(self):
        meta = self._db.execute("SELECT * FROM outbox_meta WHERE singleton = 1").fetchone()
        if meta is None:
            raise OutboxError("reconcile")
        return meta

    def _require_files(self):
        """Refuse once either path no longer names the file that was opened."""
        if (_file_id(self._core_file), _file_id(self._path)) != (self._core_id, self._outbox_id):
            raise OutboxError("reconcile")

    @contextmanager
    def _core(self):
        """Open a read-only snapshot of the core store that this outbox is bound to."""
        if _file_id(self._core_file) != self._core_id:
            raise OutboxError("reconcile")
        if os.path.lexists(f"{self._core_file}-journal"):
            # A killed writer can leave a journal that only a writable connection may roll back.
            with self._writable() as core:
                core.execute("PRAGMA user_version").fetchone()
        uri = self._core_file.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=2)) as core:
            core.row_factory = sqlite3.Row
            core.execute("BEGIN")
            self._check_core(core)
            yield core

    def _check_core(self, core):
        if core.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
            raise OutboxError("reconcile")
        if core.execute("PRAGMA user_version").fetchone()[0] != _CORE_SCHEMA:
            raise OutboxError("incompatible")
        if _file_id(self._core_file) != self._core_id:
            raise OutboxError("reconcile")

    @contextmanager
    def _writable(self):
        """Open the existing core store with the same settings as the core."""
        if _legacy_store(self._store):
            raise OutboxError("unavailable")
        if _file_id(self._core_file) != self._core_id:
            raise OutboxError("reconcile")
        uri = self._core_file.as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=BUSY_TIMEOUT_SECONDS,
                                     factory=_CoreWriter)) as core:
            core.row_factory = sqlite3.Row
            if core.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise OutboxError("unavailable")
            core.execute("PRAGMA synchronous = FULL")
            core.execute("PRAGMA foreign_keys = ON")
            yield core

    def _write(self, arguments, evidence):
        """Run the core's own writer in this process, so that the write cannot outlive it."""
        self._argv(arguments)
        try:
            parsed = cli().parse_args(arguments)
        except SystemExit:
            raise OutboxError("unavailable") from None
        try:
            with self._writable() as core:
                def guard(entering):
                    self._require_files()
                    if entering:
                        self._check_core(core)
                        evidence(core)

                core.guard = guard
                result = add_event(core, parsed, None)
        except (BusError, OSError, UnicodeError, sqlite3.Error):
            self._require_files()
            raise OutboxError("unavailable") from None
        self._require_files()
        return result

    @staticmethod
    def _argv(arguments):
        argv = [sys.executable, "-I", "-B", "-X", "utf8", str(_CORE), *arguments]
        if len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 + 1 > _ARGV_UNITS:
            raise OutboxError("incompatible")
        return argv

    def _run(self, arguments):
        argv = self._argv(arguments)
        store = str(self._store)
        env = {key: value for key, value in os.environ.items() if key.upper() in _CHILD_KEEPS}
        env.update(dict.fromkeys(("BUS_DIR", "HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR"), store))
        try:
            result = subprocess.run(
                argv, cwd=store, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=_CORE_SECONDS, check=False,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise OutboxError("unavailable") from None
        if result.returncode != 0:
            raise OutboxError("unavailable")
        return result.stdout

    def _request_key(self, event_id):
        return "cf1-" + sha256(_wire([self._relay_id, self._project, event_id])).hexdigest()

    def _row(self, table, column, value):
        # Only internal constants select the table and column.
        return self._db.execute(f"SELECT * FROM {table} WHERE {column} = ?", (value,)).fetchone()

    @contextmanager
    def _holding(self, *target):
        """Persist a hold on each contradicted event after its transaction has rolled back."""
        try:
            yield
        except _CallerError as wrapped:
            [error] = wrapped.args
            raise error from error.__cause__
        except _Contradiction as error:
            target = error.target or target
            if target:
                table, column, *values = target
                with self._transaction():
                    self._db.executemany(f"UPDATE {table} SET held = 'conflict' WHERE {column} = ?",
                                         [(value,) for value in values])
            raise

    @contextmanager
    def _session(self, *target):
        """Open one transaction after confirming the binding and all retained history."""
        with self._holding(*target), self._transaction(), self._core() as core:
            self._verify(core)
            yield core

    @staticmethod
    def _intact(item):
        raw = item["payload"]
        if type(raw) is not bytes or sha256(raw).hexdigest() != item["digest"]:
            raise _Contradiction()
        kind, payload = _decode(raw)
        if (kind, _key(kind, payload)) != (item["kind"], item["identity_key"]):
            raise _Contradiction()
        return payload

    def _parent(self, kind, payload, direction):
        """Return the parent event and its local ID once this event may refer to it."""
        actor, _, parent_id = _identity(kind, payload)
        if parent_id is None:
            return None, None
        table, other = ("incoming", "outgoing") if direction == "out" else ("outgoing", "incoming")
        parent = self._row(table, "event_id", parent_id)
        if parent is None:
            raise OutboxError("forbidden" if self._row(other, "event_id", parent_id) else "gap")
        original = self._intact(parent)
        if parent["kind"] != "message" or actor not in original["to"]:
            raise OutboxError("forbidden")
        if kind == "message" and (
            original["type"] not in ("TASK", "QUESTION") or payload["thread"] != original["thread"]
            or payload["to"] != [original["sender"]]
        ):
            raise OutboxError("forbidden")
        if not parent["applied"]:
            raise OutboxError("gap")
        mapping = self._row("mappings", "event_id", parent_id)
        if mapping is None:
            raise OutboxError("reconcile")
        return parent_id, mapping["local_id"]

    def _parent_held(self, kind, payload, direction):
        table = "incoming" if direction == "out" else "outgoing"
        parent = self._row(table, "event_id", _identity(kind, payload)[2])
        return parent is not None and parent["held"] is not None

    def _on_hold(self, item, direction):
        """True for a held event, or an unfinished one that depends on a held parent."""
        return item["held"] is not None or (
            not item["applied"] and self._parent_held(item["kind"], self._intact(item), direction))

    def _require_open(self, table, direction, position):
        """Refuse to move an event that is on hold or behind one that is."""
        for item in self._db.execute(f"SELECT * FROM {table} WHERE position <= ? ORDER BY position", (position,)):
            if self._on_hold(item, direction):
                raise OutboxError("conflict")

    def _keyed(self, core, event_id, sender):
        row = core.execute("SELECT message_id FROM post_requests WHERE sender = ? AND request_id = ?",
                           (sender, self._request_key(event_id))).fetchone()
        return None if row is None else row["message_id"]

    def _check_local(self, core, event_id, local_id, expected):
        row = core.execute("SELECT * FROM events WHERE message_id = ?", (local_id,)).fetchone()
        if row is None:
            raise OutboxError("reconcile")
        if not _matches(row, expected):
            raise _Contradiction()
        if expected["operation"] != "post":
            if len(_receipts(core, expected)) != 1:
                raise _Contradiction()
            return
        keyed = self._keyed(core, event_id, expected["sender"])
        if keyed is None:
            raise OutboxError("reconcile")
        if keyed != local_id:
            raise _Contradiction()

    def _verify(self, core):
        meta = self._meta()
        if meta["cursor_sequence"] and core.execute(
                "SELECT 1 FROM events WHERE sequence = ? AND message_id = ?",
                (meta["cursor_sequence"], meta["cursor_id"])).fetchone() is None:
            raise OutboxError("reconcile")
        applied = 0
        intents = self._intents()
        for table, direction in (("outgoing", "out"), ("incoming", "in")):
            last = meta[f"{table}_last"]
            positions = self._db.execute(f"SELECT COUNT(*), MIN(position), MAX(position) FROM {table}").fetchone()
            if tuple(positions) != ((last, 1, last) if last else (0, None, None)):
                raise OutboxError("reconcile")
            for item in self._db.execute(f"SELECT * FROM {table} ORDER BY position"):
                applied += item["applied"]
                self._prove(core, table, direction, item, intents)
        if self._db.execute("SELECT COUNT(*) FROM mappings").fetchone()[0] != applied:
            raise OutboxError("reconcile")

    def _prove(self, core, table, direction, item, intents):
        """Verify one saved event and name it if its evidence contradicts itself."""
        try:
            self._verify_item(core, item, direction, intents)
        except OutboxError as error:
            if error.code in ("gap", "reconcile"):
                raise OutboxError("reconcile") from None
            raise _Contradiction(table, "position", item["position"]) from None

    def _intents(self):
        """Index the content of every saved, unmapped message by its request key."""
        intents = {}
        for table, direction in (("outgoing", "out"), ("incoming", "in")):
            for item in self._db.execute(
                    f"SELECT * FROM {table} WHERE kind = 'message' AND applied = 0 AND event_id IS NOT NULL"):
                # The main verification reports a damaged item. Here it only proves nothing.
                with suppress(OutboxError):
                    payload = self._intact(item)
                    parent = self._parent("message", payload, direction)[1]
                    intents[self._request_key(item["event_id"])] = _content(_local_row("message", payload, parent))
        return intents

    def _verify_item(self, core, item, direction, intents):
        payload = self._intact(item)
        mapping = self._row("mappings", "event_id", item["event_id"])
        if item["applied"]:
            if mapping is None:
                raise OutboxError("reconcile")
            self._verify_mapping(core, item, payload, mapping, direction)
            return
        if mapping is not None:
            raise _Contradiction()
        captured = direction == "out" and item["kind"] == "receipt"
        if captured or item["attempted_after"] is not None:
            expected = _local_row(item["kind"], payload, self._parent(item["kind"], payload, direction)[1])
            if captured:
                self._check_local(core, None, item["source_id"], expected)
            else:
                self._check_existing(core, item, expected, intents)

    def _verify_mapping(self, core, item, payload, mapping, direction):
        parent_id, parent = self._parent(item["kind"], payload, direction)
        local_id = mapping["local_id"]
        if tuple(mapping) != (item["event_id"], direction, item["kind"], item["digest"],
                              local_id, parent_id, parent):
            raise _Contradiction()
        if direction == "out" and item["source_id"] not in (None, local_id):
            raise _Contradiction()
        self._check_local(core, item["event_id"], local_id, _local_row(item["kind"], payload, parent))

    def _map(self, table, item, direction, local_id, parent_id, parent):
        self._db.execute("INSERT INTO mappings VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (item["event_id"], direction, item["kind"], item["digest"],
                          local_id, parent_id, parent))
        self._db.execute(f"UPDATE {table} SET applied = 1 WHERE event_id = ?", (item["event_id"],))

    def _append(self, table, kind, payload, raw, column, value):
        """Save one event at the next position and advance that direction's high-water mark."""
        position = self._meta()[f"{table}_last"] + 1
        self._db.execute(
            f"""INSERT INTO {table} (position, kind, identity_key, payload, digest, {column})
                VALUES (?, ?, ?, ?, ?, ?)""",
            (position, kind, _key(kind, payload), raw, sha256(raw).hexdigest(), value),
        )
        self._db.execute(f"UPDATE outbox_meta SET {table}_last = ?", (position,))
        return position

    def enqueue(self, raw):
        """Save one immutable message before anything else sees it. Return its position."""
        kind, payload = _decode(raw)
        if kind != "message":
            raise OutboxError("invalid")
        if ((payload["project"], payload["sender"]) != (self._project, self._actor)
                or self._actor in payload["to"]):
            raise OutboxError("forbidden")
        key = _key(kind, payload)
        with self._session():
            prior = self._row("outgoing", "identity_key", key)
            if prior is not None:
                if prior["payload"] != raw or prior["held"]:
                    raise OutboxError("conflict")
                return prior["position"]
            if self._parent_held(kind, payload, "out"):
                raise OutboxError("conflict")
            self._parent(kind, payload, "out")
            position = self._append("outgoing", kind, payload, raw, "source_id", None)
        self._boundary("enqueued")
        return position

    def pending(self):
        """Return positions and exact bytes to send, up to the first one on hold. Mark each as possibly sent."""
        with self._session():
            items = []
            for item in self._db.execute("SELECT * FROM outgoing ORDER BY position"):
                if self._on_hold(item, "out"):
                    break
                if item["event_id"] is None:
                    items.append((item["position"], item["payload"]))
            self._db.executemany("UPDATE outgoing SET submitted = 1 WHERE position = ?",
                                 [(position,) for position, _ in items])
        return items

    def _outgoing(self, position):
        item = self._row("outgoing", "position", position)
        if item is None:
            raise OutboxError("invalid")
        return item

    def _check_unused(self, item, event_id):
        if not _text(event_id):
            raise OutboxError("invalid")
        if (item["event_id"] is not None or self._row("outgoing", "event_id", event_id)
                or self._row("incoming", "event_id", event_id)):
            raise _Contradiction("outgoing", "position", item["position"])

    def _admit(self, position, event_id):
        """Save one assigned event ID. A captured receipt already has its local row, so it is mapped now."""
        self._db.execute("UPDATE outgoing SET event_id = ? WHERE position = ?", (event_id, position))
        item = self._outgoing(position)
        if item["kind"] == "receipt":
            parent_id, parent = self._parent("receipt", self._intact(item), "out")
            self._map("outgoing", item, "out", item["source_id"], parent_id, parent)

    def accept(self, position, event_id):
        """Record the event ID that the relay assigned to this position."""
        if not _position(position, 1) or not _text(event_id):
            raise OutboxError("invalid")
        with self._session("outgoing", "position", position):
            item = self._outgoing(position)
            if item["held"]:
                raise OutboxError("conflict")
            if item["event_id"] == event_id:
                return "replay"
            self._check_unused(item, event_id)
            self._require_open("outgoing", "out", position)
            self._admit(position, event_id)
        self._boundary("accepted")
        return "accepted"

    def submit(self, position, send):
        """Send one saved event through send(raw) while no hold can be added, and save its event ID."""
        if not _position(position, 1):
            raise OutboxError("invalid")
        with self._session():
            item = self._outgoing(position)
            if item["event_id"] is not None and not item["held"]:
                return item["event_id"]
            self._require_open("outgoing", "out", position)
            self._db.execute("UPDATE outgoing SET submitted = 1 WHERE position = ?", (position,))
        self._boundary("submitting")
        return self._exchange(position, send, sending=True)

    def recover(self, position, lookup):
        """Save the event ID of an earlier admission, found by lookup(raw), without sending anything."""
        if not _position(position, 1):
            raise OutboxError("invalid")
        return self._exchange(position, lookup, sending=False)

    def _exchange(self, position, call, *, sending):
        with self._holding(), self._transaction():
            with self._core() as core:
                self._verify(core)
            item = self._outgoing(position)
            if item["event_id"] is not None and not (sending and item["held"]):
                return item["event_id"]
            if sending:
                self._require_open("outgoing", "out", position)
            event_id = _ask(call, item["payload"])
            if event_id is None and not sending:
                return None
            if item["kind"] == "receipt":
                # Another program can change the captured receipt while call() runs.
                with self._core() as core:
                    self._prove(core, "outgoing", "out", item, {})
            self._check_unused(item, event_id)
            self._admit(position, event_id)
        self._boundary("accepted")
        return event_id

    def materialize(self, position):
        """Create or recover the sender's local copy of an accepted event."""
        if not _position(position, 1):
            raise OutboxError("invalid")
        return self._effect("outgoing", "out", "position", position)

    def receive(self, event_id, raw):
        """Record an inbound event before it can have any local effect."""
        kind, payload = _decode(raw)
        if not _text(event_id):
            raise OutboxError("invalid")
        actor = _identity(kind, payload)[0]
        if (payload["project"] != self._project or actor == self._actor
                or kind == "message" and (self._actor not in payload["to"] or actor in payload["to"])):
            raise OutboxError("forbidden")
        key = _key(kind, payload)
        with self._session():
            known = self._db.execute(
                "SELECT * FROM incoming WHERE event_id = ? OR (kind = ? AND identity_key = ?)",
                (event_id, kind, key)).fetchall()
            if any((item["event_id"], item["payload"]) != (event_id, raw) for item in known):
                raise _Contradiction("incoming", "position", *(item["position"] for item in known))
            if self._row("outgoing", "event_id", event_id):
                raise _Contradiction("outgoing", "event_id", event_id)
            if known:
                if known[0]["held"]:
                    raise OutboxError("conflict")
                return "replay"
            self._append("incoming", kind, payload, raw, "event_id", event_id)
        self._boundary("recorded")
        return "recorded"

    def apply(self, event_id, authorize):
        """Create a recorded inbound event's local copy if authorize(event_id, raw) is True, or recover it."""
        if not _text(event_id) or not callable(authorize):
            raise OutboxError("invalid")
        return self._effect("incoming", "in", "event_id", event_id, authorize)

    def _effect(self, table, direction, column, value, authorize=None):
        with self._holding(table, column, value):
            with self._transaction():
                with self._core() as core:
                    self._verify(core)
                    item = self._row(table, column, value)
                    if item is None:
                        raise OutboxError("invalid" if direction == "out" else "gap")
                    if item["held"]:
                        raise OutboxError("conflict")
                    event_id = item["event_id"]
                    if event_id is None:
                        raise OutboxError("gap")
                    if item["applied"]:
                        return self._row("mappings", "event_id", event_id)["local_id"]
                    self._require_open(table, direction, item["position"])
                    payload = self._intact(item)
                    parent_id, parent = self._parent(item["kind"], payload, direction)
                    expected = _local_row(item["kind"], payload, parent)
                    existing = self._check_existing(core, item, expected, self._intents())
                    last = self._last(core)
                # A saved mark means that authority was granted to this outbox. A core row alone can be another actor's.
                marked = item["attempted_after"] is not None
                recovering = marked and existing is not None
                if authorize is not None and not recovering and _ask(authorize, event_id, item["payload"]) is not True:
                    raise OutboxError("forbidden")
                observed = item["observed_id"] if marked else existing
                if not marked:
                    self._db.execute(f"UPDATE {table} SET attempted_after = ?, observed_id = ? WHERE event_id = ?",
                                     (last, observed, event_id))
            self._boundary("attempting")
            message = item["kind"] == "message"
            with self._transaction():
                # The outbox stays locked through the core write. The snapshot must close first or it blocks that write.
                with self._core() as core:
                    self._verify(core)
                    self._require_open(table, direction, item["position"])
                    if self._parent(item["kind"], payload, direction) != (parent_id, parent):
                        raise OutboxError("reconcile")
                    attempt = self._row(table, "event_id", event_id)
                    intents = self._intents()

                def evidence(core):
                    if parent_id is not None:
                        other = ("outgoing", "out") if direction == "in" else ("incoming", "in")
                        self._prove(core, *other, self._row(other[0], "event_id", parent_id), {})
                    if self._check_existing(core, attempt, expected, intents) is None and recovering:
                        raise OutboxError("reconcile")

                local_id = (self._post(event_id, payload, expected, evidence) if message
                            else self._acknowledge(expected, evidence))
            self._boundary("core_committed")
            if message:
                self._check_frame(local_id, payload, expected)
            else:
                local_id = self._receipt_id(expected)
            if observed not in (None, local_id):
                raise _Contradiction()
            with self._transaction(), self._core() as core:
                self._check_local(core, event_id, local_id, expected)
            self._boundary("checked")
            with self._session() as core:
                self._require_open(table, direction, item["position"])
                self._check_local(core, event_id, local_id, expected)
                if not self._row(table, "event_id", event_id)["applied"]:
                    self._map(table, item, direction, local_id, parent_id, parent)
                elif self._row("mappings", "event_id", event_id)["local_id"] != local_id:
                    raise _Contradiction()
        self._boundary("mapped")
        return local_id

    @staticmethod
    def _last(core):
        return core.execute("SELECT COALESCE(MAX(sequence), 0) FROM events").fetchone()[0]

    def _check_existing(self, core, item, expected, intents):
        """Refuse altered or lost evidence of an earlier attempt. Return the local ID that already exists."""
        attempted_after = item["attempted_after"]
        if attempted_after is not None and self._last(core) < attempted_after:
            raise OutboxError("reconcile")
        if item["observed_id"] is not None:
            self._check_local(core, item["event_id"], item["observed_id"], expected)
            return item["observed_id"]
        if expected["operation"] != "post":
            rows = _receipts(core, expected)
            if len(rows) > 1 or rows and not _matches(rows[0], expected):
                raise _Contradiction()
            return rows[0]["message_id"] if rows else None
        local_id = self._keyed(core, item["event_id"], expected["sender"])
        if local_id is not None:
            self._check_local(core, item["event_id"], local_id, expected)
        elif attempted_after is not None:
            # An unmapped copy without its request key means that the key was lost after an earlier attempt.
            for row in core.execute("SELECT * FROM events WHERE sequence > ? AND operation = 'post' AND sender = ?",
                                    (attempted_after, expected["sender"])):
                if (_matches(row, expected) and self._row("mappings", "local_id", row["message_id"]) is None
                        and not self._other_intent(core, row, expected, intents)):
                    raise OutboxError("reconcile")
        return local_id

    @staticmethod
    def _other_intent(core, row, expected, intents):
        """True when this unmapped row is keyed to another saved event with the same local content."""
        keys = core.execute("SELECT request_id FROM post_requests WHERE sender = ? AND message_id = ?",
                            (row["sender"], row["message_id"])).fetchall()
        return len(keys) == 1 and intents.get(keys[0]["request_id"]) == _content(expected)

    def _post(self, event_id, payload, expected, evidence):
        try:
            handle, name = tempfile.mkstemp(prefix="body-", dir=self._home)
        except OSError:
            raise OutboxError("unavailable") from None
        try:
            try:
                with open(handle, "wb") as stream:
                    stream.write(base64.b64decode(payload["body_b64"]))
            except OSError:
                raise OutboxError("unavailable") from None
            output = self._write([
                "post", f"--from={expected['sender']}", f"--to={expected['audience']}",
                f"--thread={expected['thread']}", f"--type={expected['kind']}",
                f"--prio={expected['priority']}", f"--status={expected['status']}",
                f"--re={expected['reference']}", f"--request-id={self._request_key(event_id)}",
                "--body-file", name,
            ], evidence)
        finally:
            with suppress(OSError):
                os.unlink(name)
        if _MESSAGE_ID.fullmatch(output) is None:
            raise OutboxError("unavailable")
        return output

    def _check_frame(self, local_id, payload, expected):
        self._require_files()
        try:
            frame = self._run(["fetch", local_id, "--to", payload["to"][0], "--raw"])
        finally:
            self._require_files()
        if frame != render_event(dict(expected, message_id=local_id), raw=True).encode("utf-8"):
            raise _Contradiction()

    def _acknowledge(self, expected, evidence):
        if self._write([expected["operation"], expected["parent"], "--from", expected["sender"]], evidence) != "ok":
            raise OutboxError("unavailable")

    def _receipt_id(self, expected):
        with self._transaction(), self._core() as core:
            rows = _receipts(core, expected)
        if not rows:
            raise OutboxError("reconcile")
        return rows[0]["message_id"]

    def capture(self):
        """Queue this actor's local receipts on imported messages and advance the cursor."""
        captured, waiting, limit = [], None, None
        with self._session() as core:
            unmapped = {
                self._keyed(core, item["event_id"], self._intact(item)["sender"])
                for item in self._db.execute("SELECT * FROM incoming WHERE kind = 'message' AND applied = 0")
            }
            for row in core.execute(
                    """SELECT * FROM events WHERE operation IN ('seen', 'ack', 'done') AND sender = ?
                       ORDER BY sequence""", (self._actor,)):
                parent = self._row("mappings", "local_id", row["parent"])
                if row["parent"] not in unmapped:
                    if parent is None or (parent["direction"], parent["kind"]) != ("in", "message"):
                        continue
                    if not self._row("incoming", "event_id", parent["event_id"])["held"]:
                        if self._row("outgoing", "source_id", row["message_id"]) is None:
                            captured.append(self._capture(core, row, parent))
                        continue
                waiting, limit = row["message_id"], row["sequence"]
                break
            last = core.execute(
                """SELECT sequence, message_id FROM events WHERE ? IS NULL OR sequence < ?
                   ORDER BY sequence DESC LIMIT 1""", (limit, limit)).fetchone()
            if last is not None and last["sequence"] > self._meta()["cursor_sequence"]:
                self._db.execute("UPDATE outbox_meta SET cursor_sequence = ?, cursor_id = ?", tuple(last))
        self._boundary("captured")
        return {"captured": captured, "waiting": waiting}

    def _capture(self, core, row, parent):
        payload = dict(v=1, project=self._project, event=parent["event_id"], recipient=self._actor,
                       action=_ACTIONS[row["operation"]])
        raw = _wire(payload)
        expected = _local_row("receipt", payload, parent["local_id"])
        if not _matches(row, expected) or len(_receipts(core, expected)) != 1:
            raise _Contradiction("incoming", "event_id", parent["event_id"])
        return self._append("outgoing", "receipt", payload, raw, "source_id", row["message_id"])

    def local_id(self, event_id):
        with self._session():
            mapping = self._row("mappings", "event_id", event_id)
        return None if mapping is None else mapping["local_id"]

    def event_id(self, local_id):
        with self._session():
            mapping = self._row("mappings", "local_id", local_id)
        return None if mapping is None else mapping["event_id"]

    def unfinished(self):
        """Return accepted or recorded events that have no local mapping yet, in order."""
        with self._session():
            outgoing = self._db.execute(
                "SELECT position FROM outgoing WHERE event_id IS NOT NULL AND applied = 0 ORDER BY position")
            incoming = self._db.execute("SELECT event_id FROM incoming WHERE applied = 0 ORDER BY position")
            return {"outgoing": [row[0] for row in outgoing], "incoming": [row[0] for row in incoming]}

    def uncertain(self):
        """Return positions and exact bytes that may have been sent but have no event ID, also behind holds."""
        with self._session():
            return [(row["position"], row["payload"]) for row in self._db.execute(
                "SELECT * FROM outgoing WHERE submitted = 1 AND event_id IS NULL ORDER BY position")]

    def check(self):
        """Verify the binding and every retained event."""
        with self._session():
            pass
