"""Authenticated local SQLite relay for canonical v1 events."""

import base64
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from hashlib import sha256
from hmac import compare_digest
import json
import os
import re
import sqlite3
import time
import unicodedata
from uuid import uuid4
from weakref import WeakKeyDictionary

from _relay_store import prepare_store


_ENVELOPE_BYTES = 1_048_576
_PAGE_BYTES = 4_194_304
_RETRY_SECONDS = 2_592_000
_MAX_POSITION = 9_007_199_254_740_991
_MAX_TIME = 2**63 - 1
_SCHEMA_VERSION = 3
_MESSAGE_FIELDS = {
    "v", "project", "sender", "to", "type", "thread", "priority",
    "status", "parent", "request_id", "body_b64",
}
_RECEIPT_FIELDS = {"v", "project", "event", "recipient", "action"}
_SCOPE_FIELDS = {"relay_id", "project", "device", "generation"}
_CONFIRM_FIELDS = {"v", "scope", "through"}
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)
}

_SCHEMA = (
    """CREATE TABLE relay_meta (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        relay_id TEXT NOT NULL, schema_version INTEGER NOT NULL
    )""",
    """CREATE TABLE events (
        event_id TEXT PRIMARY KEY NOT NULL, project TEXT NOT NULL, kind TEXT NOT NULL,
        source_device TEXT NOT NULL, source_actor TEXT NOT NULL, identity_key TEXT NOT NULL,
        parent_event_id TEXT REFERENCES events(event_id), payload BLOB NOT NULL,
        accepted_at INTEGER NOT NULL, assignments BLOB NOT NULL, origin_digest TEXT NOT NULL,
        UNIQUE (project, kind, identity_key)
    )""",
    """CREATE TABLE streams (
        project TEXT NOT NULL, device TEXT NOT NULL, actor TEXT NOT NULL,
        generation INTEGER NOT NULL, scope_digest TEXT NOT NULL,
        tail_position INTEGER NOT NULL, issued_through INTEGER NOT NULL,
        applied_through INTEGER NOT NULL, confirmed_through INTEGER NOT NULL,
        PRIMARY KEY (project, device)
    )""",
    """CREATE TABLE deliveries (
        project TEXT NOT NULL, device TEXT NOT NULL, position INTEGER NOT NULL,
        delivery_id TEXT NOT NULL, event_id TEXT NOT NULL REFERENCES events(event_id),
        route_revision INTEGER NOT NULL, issued_generation INTEGER, issued_digest TEXT,
        applied_generation INTEGER, applied_digest TEXT, confirmed_at INTEGER,
        confirmed_digest TEXT,
        PRIMARY KEY (project, device, position),
        UNIQUE (project, device, delivery_id), UNIQUE (project, device, event_id),
        FOREIGN KEY (project, device) REFERENCES streams(project, device)
    )""",
    "CREATE INDEX deliveries_by_event ON deliveries(event_id)",
    """CREATE TABLE local_applications (
        project TEXT NOT NULL, device TEXT NOT NULL, position INTEGER NOT NULL,
        event_id TEXT NOT NULL REFERENCES events(event_id),
        delivery_id TEXT NOT NULL, origin_digest TEXT NOT NULL,
        kind TEXT NOT NULL, payload BLOB NOT NULL, parent_event_id TEXT REFERENCES events(event_id),
        scope_digest TEXT NOT NULL, actor TEXT NOT NULL, generation INTEGER NOT NULL,
        route_revision INTEGER NOT NULL,
        PRIMARY KEY (project, device, position), UNIQUE (project, device, event_id),
        FOREIGN KEY (project, device, position) REFERENCES deliveries(project, device, position)
    )""",
    """CREATE TABLE retired_event_keys (
        event_id TEXT PRIMARY KEY NOT NULL REFERENCES events(event_id)
    )""",
    """CREATE TABLE retirements (
        event_id TEXT PRIMARY KEY NOT NULL REFERENCES retired_event_keys(event_id),
        observed_at INTEGER NOT NULL, evidence TEXT NOT NULL
    )""",
)


class RelayError(Exception):
    """Fixed relay error code suitable for returning to a caller."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _wire(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(*parts):
    return sha256(_wire(parts)).hexdigest()


def _object(raw):
    if type(raw) is not bytes or len(raw) > _ENVELOPE_BYTES:
        raise RelayError("invalid")
    try:
        value = json.loads(raw.decode("utf-8"))
        # A duplicate key disappears when JSON is re-encoded, so this rejects it too.
        if type(value) is dict and type(value.get("v")) is int and value["v"] == 1:
            if _wire(value) == raw:
                return value
    except (ValueError, RecursionError):
        pass
    raise RelayError("invalid")


def _text(value, maximum=128):
    return (type(value) is str and 0 < len(value) <= maximum and value == value.strip()
            and not any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
                        for char in value)
            and len(value.encode("utf-8")) <= maximum)


def _label(value):
    return (type(value) is str and len(value) <= 64
            and re.fullmatch(r"[A-Z][A-Z0-9_-]*", value) is not None
            and value not in _RESERVED)


def _position(value, minimum=0):
    return type(value) is int and minimum <= value <= _MAX_POSITION


def _time(value):
    return type(value) is int and 0 <= value <= _MAX_TIME


def _body(encoded):
    if type(encoded) is not str:
        return False
    try:
        body = base64.b64decode(encoded, validate=True)
        body.decode("utf-8")
    except ValueError:
        return False
    return bool(body) and base64.b64encode(body).decode("ascii") == encoded


def _payload(raw):
    value = _object(raw)
    if value.keys() == _RECEIPT_FIELDS:
        if (_label(value["project"]) and _label(value["recipient"]) and _text(value["event"])
                and value["action"] in ("seen", "ACK", "DONE")):
            return "receipt", value
    elif value.keys() == _MESSAGE_FIELDS:
        audience = value["to"]
        if (_label(value["project"]) and _label(value["sender"])
                and _text(value["thread"], 512) and _text(value["request_id"])
                and type(audience) is list and 1 <= len(audience) <= 16
                and all(_label(actor) for actor in audience) and len(set(audience)) == len(audience)
                and value["type"] in ("TASK", "QUESTION", "ANSWER")
                and value["priority"] in ("normal", "high") and value["status"] == "OPEN"
                and (value["type"] != "QUESTION" or len(audience) == 1)
                and (_text(value["parent"]) if value["type"] == "ANSWER"
                     else value["parent"] is None)
                and _body(value["body_b64"])):
            return "message", value
    raise RelayError("invalid")


def _identity(kind, payload):
    if kind == "receipt":
        actor, parent = payload["recipient"], payload["event"]
        return actor, [actor, parent, payload["action"]], parent
    return payload["sender"], [payload["sender"], payload["request_id"]], payload["parent"]


def _valid_scope(scope):
    return (type(scope) is dict and scope.keys() == _SCOPE_FIELDS
            and _text(scope["relay_id"]) and _label(scope["project"]) and _text(scope["device"])
            and _position(scope["generation"], 1))


def _cursor(scope, position):
    fields = [scope[key] for key in ("relay_id", "project", "device", "generation")]
    return base64.urlsafe_b64encode(_wire([*fields, position])).rstrip(b"=").decode("ascii")


def _decode_cursor(token):
    if type(token) is not str or len(token) > 1024 or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise RelayError("invalid")
    try:
        fields = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8"))
        if type(fields) is list and len(fields) == 5:
            scope = dict(zip(("relay_id", "project", "device", "generation"), fields[:4]))
            position = fields[4]
            if _valid_scope(scope) and _position(position) and _cursor(scope, position) == token:
                return scope, position
    except (ValueError, RecursionError):
        pass
    raise RelayError("invalid")


class _RelaySession:
    """A live capability issued by one local relay after authentication."""

    def __init__(self, relay):
        self._relay = relay

    def submit(self, raw):
        return self._relay._submit(self._relay._session_principal(self), raw)

    def lookup(self, raw):
        return self._relay._lookup(self._relay._session_principal(self), raw)

    def pull(self, *, cursor=None, limit=50):
        return self._relay._pull(self._relay._session_principal(self), cursor=cursor, limit=limit)

    def apply(self, *, scope, position):
        return self._relay._apply(self._relay._session_principal(self), scope, position)

    def confirm(self, raw):
        return self._relay._confirm(self._relay._session_principal(self), raw)


class Relay:
    """A private local relay file with fixed server-owned routes and credentials."""

    def __init__(self, path, *, relay_id, routes, credentials):
        try:
            path = os.fsdecode(path)
        except TypeError:
            raise RelayError("invalid") from None
        if (not path or "\0" in path or path == ":memory:"
                or path.lower().startswith("file:") or not _text(relay_id)):
            raise RelayError("invalid")
        self._relay_id = relay_id
        if type(routes) is not dict or type(credentials) is not dict:
            raise RelayError("invalid")
        self._routes = deepcopy(routes)
        self._credentials = {}
        self._sessions = WeakKeyDictionary()
        for key, digest in credentials.items():
            if (type(key) is not tuple or len(key) != 2 or not _label(key[0])
                    or not _text(key[1]) or type(digest) is not bytes or len(digest) != 32):
                raise RelayError("invalid")
            self._credentials[key] = digest
        if len(set(self._credentials.values())) != len(self._credentials):
            raise RelayError("invalid")
        self._store_handles = ExitStack()
        try:
            created = prepare_store(path, _SCHEMA_VERSION, self._store_handles)
            self._path = path
            self._opened = self._store_identity()
            self._db = sqlite3.connect(path, isolation_level=None, timeout=10)
        except ValueError:
            self._store_handles.close()
            raise RelayError("invalid") from None
        except (OSError, sqlite3.Error):
            self._store_handles.close()
            raise RelayError("reconcile") from None
        except BaseException:
            self._store_handles.close()
            raise
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA temp_store = MEMORY")
            self._db.execute("PRAGMA synchronous = FULL")
            mode = "PRAGMA journal_mode = WAL" if created else "PRAGMA journal_mode"
            if self._db.execute(mode).fetchone()[0] != "wal":
                raise RelayError("reconcile")
            with self._transaction():
                if created:
                    for statement in _SCHEMA:
                        self._db.execute(statement)
                    self._db.execute("INSERT INTO relay_meta VALUES (1, ?, ?)", (relay_id, _SCHEMA_VERSION))
                    self._db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                else:
                    self._check_store()
            if created and self._db.execute("PRAGMA wal_checkpoint(FULL)").fetchone()[0] != 0:
                raise RelayError("reconcile")
        except sqlite3.Error:
            self.close()
            raise RelayError("reconcile") from None
        except BaseException:
            self.close()
            raise

    def close(self):
        self._sessions.clear()
        try:
            if self._db is not None:
                self._db.close()
                self._db = None
        finally:
            self._store_handles.close()

    def authenticate(self, *, project, device, credential):
        """Check a disposable device credential and bind a session to its registered actor."""
        if (self._db is None or not _label(project) or not _text(device)
                or type(credential) is not bytes or len(credential) != 32):
            raise RelayError("forbidden")
        expected = self._credentials.get((project, device))
        matches = compare_digest(sha256(credential).digest(), expected or bytes(32))
        if expected is None or not matches:
            raise RelayError("forbidden")
        principal = self._device_principal(project, device)
        session = _RelaySession(self)
        self._sessions[session] = principal
        return session

    def _device_principal(self, project, device):
        roster = self._routes.get("devices", {}).get(project, {})
        actors = [actor for actor, devices in roster.items() if device in devices]
        if len(actors) != 1:
            raise RelayError("forbidden")
        return self._principal((project, device, actors[0]))

    def _session_principal(self, session):
        principal = self._sessions.get(session)
        if principal is None:
            raise RelayError("forbidden")
        return self._principal(principal)

    def _utc_seconds(self):
        return time.time_ns() // 1_000_000_000

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _store_identity(self):
        try:
            info = os.lstat(self._path)
        except OSError:
            raise RelayError("reconcile") from None
        return info.st_dev, info.st_ino

    def _require_store(self):
        """Refuse once the path no longer names the file that was opened."""
        if self._store_identity() != self._opened:
            raise RelayError("reconcile")

    @contextmanager
    def _transaction(self):
        try:
            self._db.execute("BEGIN IMMEDIATE")
            self._require_store()
            yield
            self._require_store()
            self._db.commit()
            self._require_store()
        except BaseException as error:
            if self._db.in_transaction:
                self._db.rollback()
            if isinstance(error, sqlite3.Error):
                raise RelayError("reconcile") from None
            raise

    def _check_store(self):
        row = self._db.execute("SELECT relay_id, schema_version FROM relay_meta WHERE singleton = 1").fetchone()
        if row is None or tuple(row) != (self._relay_id, _SCHEMA_VERSION):
            raise RelayError("reconcile")
        if self._db.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION:
            raise RelayError("reconcile")
        tables = self._db.execute(
            """SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'
               AND name IN ('retired_event_keys', 'retirements', 'local_applications')""",
        ).fetchone()[0]
        if tables != 3:
            raise RelayError("reconcile")

    def _registered_device(self, project, actor):
        roster = self._routes.get("devices", {}).get(project, {})
        devices = roster.get(actor, [])
        if (len(devices) != 1 or not _text(devices[0])
                or sum(devices[0] in assigned for assigned in roster.values()) != 1):
            raise RelayError("forbidden")
        return devices[0]

    def _principal(self, principal):
        if (type(principal) is not tuple or len(principal) != 3 or not _label(principal[0])
                or not _text(principal[1]) or not _label(principal[2])
                or not _position(self._routes.get("revision"), 1)):
            raise RelayError("forbidden")
        project, device, actor = principal
        if self._registered_device(project, actor) != device:
            raise RelayError("forbidden")
        return principal

    def _allow_edge(self, project, edge):
        if edge not in self._routes.get("edges", {}).get(project, []):
            raise RelayError("forbidden")

    def _allow_assignment(self, event, assignment):
        project = event["project"]
        if (assignment["revision"] != self._routes["revision"]
                or self._registered_device(project, event["source_actor"]) != event["source_device"]
                or self._registered_device(project, assignment["actor"]) != assignment["device"]):
            raise RelayError("forbidden")
        self._allow_edge(project, assignment["edge"])

    def _event_id(self, project, kind, key):
        return _digest("event", self._relay_id, project, kind, key)

    def _origin_digest(self, row):
        return _digest("origin", *[row[key] for key in (
            "event_id", "project", "kind", "source_device", "source_actor",
            "identity_key", "parent_event_id", "accepted_at",
        )], sha256(row["payload"]).hexdigest(), sha256(row["assignments"]).hexdigest())

    def _manifest(self, raw):
        try:
            rows = json.loads(raw)
            if (type(rows) is not list or not rows or _wire(rows) != raw
                    or not all(self._assignment_shape(item) for item in rows)
                    or len({item["device"] for item in rows}) != len(rows)
                    or len({item["actor"] for item in rows}) != len(rows)
                    or len({item["revision"] for item in rows}) != 1):
                raise ValueError
        except (TypeError, ValueError, RecursionError):
            raise RelayError("reconcile") from None
        return rows

    @staticmethod
    def _assignment_shape(item):
        return (type(item) is dict
                and item.keys() == {"actor", "device", "position", "delivery_id", "revision", "edge"}
                and _label(item["actor"]) and _text(item["device"]) and _text(item["delivery_id"])
                and _position(item["position"], 1) and _position(item["revision"], 1)
                and type(item["edge"]) is list and len(item["edge"]) == 3
                and all(_label(actor) for actor in item["edge"][:2])
                and item["edge"][2] in ("TASK", "QUESTION"))

    def _event(self, row):
        if row is None or type(row["assignments"]) is not bytes:
            raise RelayError("reconcile")
        try:
            kind, payload = _payload(row["payload"])
        except RelayError:
            raise RelayError("reconcile") from None
        actor, key, parent = _identity(kind, payload)
        key = _wire(key).decode("utf-8")
        if ((payload["project"], kind, actor, key, parent) != tuple(row[field] for field in (
                "project", "kind", "source_actor", "identity_key", "parent_event_id"))
                or row["event_id"] != self._event_id(row["project"], kind, key)
                or not _text(row["source_device"]) or not _time(row["accepted_at"])
                or row["origin_digest"] != self._origin_digest(row)):
            raise RelayError("reconcile")
        assignments = self._manifest(row["assignments"])
        if kind == "message" and payload["to"] != [item["actor"] for item in assignments]:
            raise RelayError("reconcile")
        return payload, assignments

    def _retained(self, project, kind, key, event_id):
        rows = self._db.execute(
            """SELECT * FROM events WHERE event_id = ?
               OR (project = ? AND kind = ? AND identity_key = ?)""",
            (event_id, project, kind, key),
        ).fetchall()
        if len(rows) == 1 and rows[0]["event_id"] == event_id:
            return rows[0]
        if rows or self._db.execute(
                """SELECT 1 FROM deliveries WHERE event_id = :event_id
                   UNION ALL SELECT 1 FROM local_applications WHERE event_id = :event_id
                   UNION ALL SELECT 1 FROM retired_event_keys WHERE event_id = :event_id
                   UNION ALL SELECT 1 FROM retirements WHERE event_id = :event_id LIMIT 1""",
                {"event_id": event_id},
        ).fetchone():
            raise RelayError("reconcile")
        return None

    def _parent(self, principal, kind, payload, event_id, *, dependent=False):
        project, device, actor = principal
        parent = self._db.execute(
            "SELECT * FROM events WHERE event_id = ? AND project = ?", (event_id, project),
        ).fetchone()
        try:
            original, assignments = self._event(parent)
        except RelayError:
            if not dependent and not self._db.execute(
                    "SELECT 1 FROM deliveries WHERE event_id = ? AND project = ? AND device = ?",
                    (event_id, project, device)).fetchone():
                raise RelayError("forbidden") from None
            raise
        if parent["kind"] != "message" or actor not in original["to"]:
            raise RelayError("forbidden")
        if kind == "message" and (
            original["type"] not in ("TASK", "QUESTION") or payload["thread"] != original["thread"]
            or payload["to"] != [original["sender"]]
        ):
            raise RelayError("forbidden")
        assignment = next(item for item in assignments if item["actor"] == actor)
        if assignment["device"] != device:
            raise RelayError("forbidden")
        self._allow_assignment(parent, assignment)
        self._check_binding(parent, original, assignments)
        return parent, assignment

    def _check_binding(self, event, payload, assignments):
        if event["parent_event_id"] is None:
            if any(item["edge"] != [event["source_actor"], item["actor"], payload["type"]]
                   for item in assignments):
                raise RelayError("reconcile")
            return
        source = (event["project"], event["source_device"], event["source_actor"])
        parent, original = self._parent(source, event["kind"], payload, event["parent_event_id"],
                                        dependent=True)
        if len(assignments) != 1 or any(assignments[0][key] != expected for key, expected in (
            ("actor", parent["source_actor"]), ("device", parent["source_device"]),
            ("edge", original["edge"]), ("revision", original["revision"]),
        )):
            raise RelayError("reconcile")
        self._require_parent_application(parent, original, existing=True)

    def _require_parent_application(self, parent, assignment, *, existing=False):
        [(stream, row)] = self._delivery_rows(parent, [assignment])
        confirmed_at = self._check_evidence(stream, row, parent)
        if row["position"] > stream["applied_through"]:
            raise RelayError("reconcile" if existing else "gap")
        return confirmed_at

    def _scope(self, project, device, generation):
        return dict(relay_id=self._relay_id, project=project, device=device, generation=generation)

    def _stream(self, project, device, actor, *, check_missing=True):
        row = self._db.execute(
            "SELECT * FROM streams WHERE project = ? AND device = ?", (project, device),
        ).fetchone()
        if row is None:
            if check_missing and (
                self._db.execute("SELECT 1 FROM deliveries WHERE project = ? AND device = ? LIMIT 1",
                                 (project, device)).fetchone()
                or next(self._assignments_for(project, device), None) is not None
            ):
                raise RelayError("reconcile")
            return None
        positions = [row[column] for column in (
            "confirmed_through", "applied_through", "issued_through", "tail_position",
        )]
        if (not _position(row["generation"], 1) or not _label(row["actor"])
                or row["scope_digest"] != _digest(
                    "scope", self._scope(project, device, row["generation"]), row["actor"])
                or not all(_position(position) for position in positions)
                or positions != sorted(positions)):
            raise RelayError("reconcile")
        if row["actor"] != actor:
            raise RelayError("forbidden")
        return row

    def _assignments_for(self, project, device):
        # Match the canonical device field before decoding so damage to another
        # stream's manifest does not block this one.
        device_field = _wire({"device": device})[1:-1]
        for event_id, manifest in self._db.execute(
                "SELECT event_id, assignments FROM events WHERE project = ? AND instr(assignments, ?) > 0",
                (project, device_field)):
            for item in self._manifest(manifest):
                if item["device"] == device:
                    yield (item["position"], item["delivery_id"], event_id, item["revision"])

    def _check_queue(self, project, device, stream):
        expected = sorted(self._assignments_for(project, device))
        existing = [tuple(row) for row in self._db.execute(
            """SELECT position, delivery_id, event_id, route_revision FROM deliveries
               WHERE project = ? AND device = ? ORDER BY position""", (project, device))]
        tail = 0 if stream is None else stream["tail_position"]
        if (existing != expected or len(existing) != tail
                or any(row[0] != position for position, row in enumerate(existing, 1))):
            raise RelayError("reconcile")

    def _delivery_rows(self, event, assignments):
        rows = []
        for item in assignments:
            stream = self._stream(event["project"], item["device"], item["actor"], check_missing=False)
            row = self._db.execute(
                "SELECT * FROM deliveries WHERE project = ? AND device = ? AND position = ?",
                (event["project"], item["device"], item["position"]),
            ).fetchone()
            if (stream is None or row is None or item["position"] > stream["tail_position"]
                    or (row["delivery_id"], row["event_id"], row["route_revision"])
                    != (item["delivery_id"], event["event_id"], item["revision"])):
                raise RelayError("reconcile")
            rows.append((stream, row))
        return rows

    def _confirmation_time(self, stream, delivery, event):
        when = delivery["confirmed_at"]
        if delivery["position"] <= stream["confirmed_through"]:
            if (not _time(when) or when < event["accepted_at"]
                    or delivery["confirmed_digest"] != _digest(
                        "confirmation", event["origin_digest"], delivery["delivery_id"],
                        delivery["position"], when)):
                raise RelayError("reconcile")
        elif when is not None or delivery["confirmed_digest"] is not None:
            raise RelayError("reconcile")
        return when

    def _retry_is_retired(self, row, raw, now):
        payload, assignments = self._event(row)
        for assignment in assignments:
            self._allow_assignment(row, assignment)
        self._check_binding(row, payload, assignments)
        times = [self._check_evidence(stream, delivery, row)
                 for stream, delivery in self._delivery_rows(row, assignments)]
        if now < max(time for time in [row["accepted_at"], *times] if time is not None):
            raise RelayError("reconcile")
        final_time = max(times) if None not in times else None
        if self._retire(row, final_time, now):
            return True
        if row["payload"] != raw:
            raise RelayError("conflict")
        return False

    def _retire(self, event, final_time, now):
        key = (event["event_id"],)
        marker = self._db.execute("SELECT 1 FROM retired_event_keys WHERE event_id = ?", key).fetchone()
        record = self._db.execute("SELECT observed_at, evidence FROM retirements WHERE event_id = ?", key).fetchone()
        if marker is not None or record is not None:
            if marker is None or record is None or final_time is None:
                raise RelayError("reconcile")
            observed_at, evidence = record
            if (not _time(observed_at) or observed_at - final_time <= _RETRY_SECONDS
                    or evidence != _digest("retirement", event["origin_digest"], final_time, observed_at)):
                raise RelayError("reconcile")
            return True
        if final_time is None or now - final_time <= _RETRY_SECONDS:
            return False
        # Keep a separate key so loss of one record cannot reopen this identity.
        self._db.execute("INSERT INTO retired_event_keys VALUES (?)", key)
        self._db.execute("INSERT INTO retirements VALUES (?, ?, ?)",
                         (*key, now, _digest("retirement", event["origin_digest"], final_time, now)))
        return True

    def _submit(self, principal, raw):
        """Admit one canonical envelope or receipt and all of its assignments."""
        kind, payload = _payload(raw)
        project, source_device, source_actor = self._principal(principal)
        actor, key, parent_id = _identity(kind, payload)
        if (project, source_actor) != (payload["project"], actor):
            raise RelayError("forbidden")
        key = _wire(key).decode("utf-8")
        event_id = self._event_id(project, kind, key)
        retired = False
        with self._transaction():
            self._check_store()
            now = self._utc_seconds()
            if not _time(now):
                raise RelayError("reconcile")
            prior = self._retained(project, kind, key, event_id)
            if prior is not None:
                if (prior["source_device"], prior["source_actor"]) != (source_device, source_actor):
                    raise RelayError("forbidden")
                retired = self._retry_is_retired(prior, raw, now)
            else:
                destinations = self._destinations(principal, kind, payload, parent_id, now)
                self._admit(project, source_device, source_actor, kind, key, parent_id, raw, now,
                            event_id, destinations)
        # An expiry is a committed observation. Other errors still roll back.
        if retired:
            raise RelayError("stale")
        return event_id

    def _lookup(self, principal, raw):
        """Return the event ID that already admitted these exact bytes, or None. Change nothing."""
        kind, payload = _payload(raw)
        project, source_device, source_actor = self._principal(principal)
        actor, key, _ = _identity(kind, payload)
        if (project, source_actor) != (payload["project"], actor):
            raise RelayError("forbidden")
        key = _wire(key).decode("utf-8")
        event_id = self._event_id(project, kind, key)
        with self._transaction():
            self._check_store()
            prior = self._retained(project, kind, key, event_id)
            if prior is None:
                return None
            if (prior["source_device"], prior["source_actor"]) != (source_device, source_actor):
                raise RelayError("forbidden")
            self._event(prior)
            if prior["payload"] != raw:
                raise RelayError("conflict")
            if self._db.execute(
                    """SELECT 1 FROM retired_event_keys WHERE event_id = :event_id
                       UNION ALL SELECT 1 FROM retirements WHERE event_id = :event_id LIMIT 1""",
                    {"event_id": event_id}).fetchone():
                raise RelayError("stale")
        return event_id

    def _destinations(self, principal, kind, payload, parent_id, now):
        project, _, actor = principal
        if parent_id is None:
            destinations = []
            for recipient in payload["to"]:
                device = self._registered_device(project, recipient)
                edge = [actor, recipient, payload["type"]]
                self._allow_edge(project, edge)
                destinations.append((recipient, device, edge))
            return destinations
        parent, original = self._parent(principal, kind, payload, parent_id)
        previous = self._require_parent_application(parent, original)
        if now < max(parent["accepted_at"], previous or 0):
            raise RelayError("reconcile")
        return [(parent["source_actor"], parent["source_device"], original["edge"])]

    def _admit(self, project, source_device, source_actor, kind, key, parent_id, raw, now,
               event_id, destinations):
        assignments, new_streams = [], []
        for actor, device, edge in destinations:
            stream = self._stream(project, device, actor, check_missing=False)
            self._check_queue(project, device, stream)
            position = 1 if stream is None else stream["tail_position"] + 1
            if not _position(position, 1):
                raise RelayError("reconcile")
            if stream is None:
                digest = _digest("scope", self._scope(project, device, 1), actor)
                new_streams.append((project, device, actor, 1, digest))
            assignments.append(dict(actor=actor, device=device, position=position,
                                    delivery_id=uuid4().hex, revision=self._routes["revision"], edge=edge))
        event = dict(event_id=event_id, project=project, kind=kind, source_device=source_device,
                     source_actor=source_actor, identity_key=key, parent_event_id=parent_id, payload=raw,
                     accepted_at=now, assignments=_wire(assignments))
        self._db.execute(
            """INSERT INTO events VALUES (:event_id, :project, :kind, :source_device, :source_actor,
               :identity_key, :parent_event_id, :payload, :accepted_at, :assignments, :origin_digest)""",
            dict(event, origin_digest=self._origin_digest(event)),
        )
        self._db.executemany("INSERT INTO streams VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0)", new_streams)
        for item in assignments:
            self._db.execute(
                """INSERT INTO deliveries (project, device, position, delivery_id, event_id, route_revision)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (project, item["device"], item["position"], item["delivery_id"], event_id, item["revision"]),
            )
            self._db.execute("UPDATE streams SET tail_position = ? WHERE project = ? AND device = ?",
                             (item["position"], project, item["device"]))

    def _proof(self, stage, stream, delivery, event):
        return _digest(stage, stream["scope_digest"], delivery["position"],
                       delivery["delivery_id"], event["origin_digest"])

    def _application_record(self, stream, delivery, event):
        return (
            stream["project"], stream["device"], delivery["position"], event["event_id"],
            delivery["delivery_id"], event["origin_digest"], event["kind"], event["payload"],
            event["parent_event_id"], stream["scope_digest"], stream["actor"],
            stream["generation"], delivery["route_revision"],
        )

    def _entry(self, delivery, event, payload):
        return dict(position=delivery["position"], delivery_id=delivery["delivery_id"],
                    event_id=event["event_id"], kind=event["kind"], payload=payload)

    def _check_evidence(self, stream, delivery, event):
        for stage, watermark in (("issued", "issued_through"), ("applied", "applied_through")):
            actual = delivery[f"{stage}_generation"], delivery[f"{stage}_digest"]
            expected = (None, None)
            if delivery["position"] <= stream[watermark]:
                expected = stream["generation"], self._proof(stage, stream, delivery, event)
            if actual != expected:
                raise RelayError("reconcile")
        applications = self._db.execute(
            """SELECT * FROM local_applications WHERE project = ? AND device = ?
               AND (position = ? OR event_id = ?)""",
            (stream["project"], stream["device"], delivery["position"], event["event_id"]),
        ).fetchall()
        if delivery["position"] <= stream["applied_through"]:
            expected = self._application_record(stream, delivery, event)
            if len(applications) != 1 or tuple(applications[0]) != expected:
                raise RelayError("reconcile")
        elif applications:
            raise RelayError("reconcile")
        return self._confirmation_time(stream, delivery, event)

    def _checked_delivery(self, stream, position):
        project, device = stream["project"], stream["device"]
        row = self._db.execute(
            "SELECT * FROM deliveries WHERE project = ? AND device = ? AND position = ?",
            (project, device, position),
        ).fetchone()
        if row is None:
            raise RelayError("reconcile")
        event = self._db.execute(
            "SELECT * FROM events WHERE event_id = ? AND project = ?", (row["event_id"], project),
        ).fetchone()
        payload, assignments = self._event(event)
        assignment = next((item for item in assignments if item["device"] == device), None)
        if assignment is None or assignment["position"] != position:
            raise RelayError("reconcile")
        self._allow_assignment(event, assignment)
        self._check_binding(event, payload, assignments)
        latest_time = event["accepted_at"]
        for related_stream, related_row in self._delivery_rows(event, assignments):
            confirmed_at = self._check_evidence(related_stream, related_row, event)
            if confirmed_at is not None:
                latest_time = max(latest_time, confirmed_at)
        entry = self._entry(row, event, payload)
        return row, event, entry, latest_time

    def _watermark(self, stream, column, position):
        # Only internal constants select the column.
        self._db.execute(f"UPDATE streams SET {column} = ? WHERE project = ? AND device = ?",
                         (position, stream["project"], stream["device"]))

    def _pull(self, principal, *, cursor=None, limit=50):
        """Return the next canonical page without advancing confirmation."""
        if type(limit) is not int or not 1 <= limit <= 200:
            raise RelayError("invalid")
        requested = None if cursor is None else _decode_cursor(cursor)
        project, device, actor = self._principal(principal)
        with self._transaction():
            self._check_store()
            stream = self._stream(project, device, actor)
            confirmed = stream["confirmed_through"] if stream is not None else 0
            issued = stream["issued_through"] if stream is not None else 0
            tail = stream["tail_position"] if stream is not None else 0
            scope = self._scope(project, device, stream["generation"] if stream is not None else 1)
            after = confirmed
            if requested is not None:
                requested_scope, after = requested
                if requested_scope != scope:
                    raise RelayError("stale")
                if after > issued:
                    raise RelayError("gap")
            for position in range(1, after + 1):
                self._checked_delivery(stream, position)
            if after == tail and stream is not None:
                self._check_queue(project, device, stream)
            return self._page(stream, scope, after, tail, issued, limit)

    def _page(self, stream, scope, after, tail, issued, limit):
        page = dict(v=1, scope=scope, after=after, entries=[], cursor=_cursor(scope, after))
        size = len(_wire(page)) - len(page["cursor"])
        pending = []
        for position in range(after + 1, min(after + limit, tail) + 1):
            row, event, entry, _ = self._checked_delivery(stream, position)
            token = _cursor(scope, position)
            next_size = size + len(_wire(entry)) + bool(page["entries"])
            if next_size + len(token) > _PAGE_BYTES:
                if not page["entries"]:
                    raise RelayError("reconcile")
                break
            size = next_size
            page["entries"].append(entry)
            page["cursor"] = token
            if position > issued:
                pending.append((stream["generation"], self._proof("issued", stream, row, event),
                                stream["project"], stream["device"], position))
        if pending:
            self._db.executemany(
                """UPDATE deliveries SET issued_generation = ?, issued_digest = ?
                   WHERE project = ? AND device = ? AND position = ?""", pending,
            )
            self._watermark(stream, "issued_through", pending[-1][-1])
        return _wire(page)

    def _apply(self, principal, scope, position):
        """Apply the exact issued delivery to the local inbox and record it atomically."""
        if not _valid_scope(scope) or not _position(position, 1):
            raise RelayError("invalid")
        project, device, actor = self._principal(principal)
        with self._transaction():
            stream = self._operation_stream(project, device, actor, scope)
            if position > stream["issued_through"] or position > stream["applied_through"] + 1:
                raise RelayError("gap")
            for index in range(1, position):
                self._checked_delivery(stream, index)
            row, event, _, _ = self._checked_delivery(stream, position)
            if position <= stream["applied_through"]:
                return "replay"
            self._db.execute(
                "INSERT INTO local_applications VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self._application_record(stream, row, event),
            )
            self._db.execute(
                """UPDATE deliveries SET applied_generation = ?, applied_digest = ?
                   WHERE project = ? AND device = ? AND position = ?""",
                (stream["generation"], self._proof("applied", stream, row, event),
                 project, device, position),
            )
            self._watermark(stream, "applied_through", position)
            return "applied"

    def _operation_stream(self, project, device, actor, scope):
        self._check_store()
        stream = self._stream(project, device, actor)
        generation = stream["generation"] if stream is not None else 1
        if scope != self._scope(project, device, generation):
            raise RelayError("stale")
        if stream is None:
            raise RelayError("gap")
        return stream

    def _confirm(self, principal, raw):
        """Confirm an applied prefix and preserve each delivery's first receipt time."""
        record = _object(raw)
        if (record.keys() != _CONFIRM_FIELDS or not _valid_scope(record["scope"])
                or not _position(record["through"], 1)):
            raise RelayError("invalid")
        project, device, actor = self._principal(principal)
        through = record["through"]
        with self._transaction():
            stream = self._operation_stream(project, device, actor, record["scope"])
            if through > stream["applied_through"]:
                raise RelayError("gap")
            now = self._utc_seconds()
            pending = []
            for position in range(1, through + 1):
                row, event, _, latest_time = self._checked_delivery(stream, position)
                if not _time(now) or now < latest_time:
                    raise RelayError("reconcile")
                if position > stream["confirmed_through"]:
                    digest = _digest("confirmation", event["origin_digest"],
                                     row["delivery_id"], position, now)
                    pending.append((now, digest, project, device, position))
            if not pending:
                return "replay"
            self._db.executemany(
                """UPDATE deliveries SET confirmed_at = ?, confirmed_digest = ?
                   WHERE project = ? AND device = ? AND position = ?""", pending,
            )
            self._watermark(stream, "confirmed_through", through)
            return "confirmed"
