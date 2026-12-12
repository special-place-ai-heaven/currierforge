#!/usr/bin/env python3
"""Opt-in CurrierForge sender with a disposable, local recording target."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing, contextmanager


CORE_NAME = "currierforge.sqlite3"
STATE_NAME = "wake-state.sqlite3"
RECORDER_NAME = "wake-recordings.sqlite3"
CORE_ID = 0x43524647
STATE_ID = 0x43465753
RECORDER_ID = 0x43465752
STATE_SCHEMA = """
    CREATE TABLE scope (sender TEXT NOT NULL, contact TEXT NOT NULL, thread TEXT NOT NULL,
                        source_sha256 TEXT NOT NULL);
    CREATE TABLE requests (
        request_id TEXT PRIMARY KEY,
        body_hash TEXT NOT NULL,
        requires_approval INTEGER NOT NULL,
        approved INTEGER NOT NULL DEFAULT 0,
        event_id TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        settled TEXT CHECK (settled IN ('recorded', 'closed'))
    );
"""
RECORDER_SCHEMA = """
    CREATE TABLE recordings (
        idempotency_key TEXT PRIMARY KEY,
        event_id TEXT NOT NULL,
        contact TEXT NOT NULL,
        UNIQUE (event_id, contact)
    );
"""
POST_CHILD = """
import os
import sys

source, body = sys.stdin.buffer.read().split(b'\\0', 1)
os.environ['BUS_DIR'] = sys.argv[1]
scope = {'__name__': 'pinned_currierforge'}
exec(compile(source, '<pinned currierforge>', 'exec'), scope)
raise SystemExit(scope['main']([*sys.argv[2:], '--body=' + body.decode('utf-8')]))
"""


class WakeError(Exception):
    """An invalid or unavailable local fixture operation."""


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value):
        raise argparse.ArgumentTypeError("expected a simple fixture identifier (1–128 characters)")
    return value


def read_file(path):
    if not path.is_file():
        raise WakeError("fixture input must be a regular file")
    return path.read_bytes()


def fixture_path(path, *, new=False):
    if not path.is_absolute() or (os.name == "nt" and path.drive.startswith("\\\\")):
        raise WakeError("fixture path must be absolute and local")
    parent = path.parent.resolve(strict=True)
    if path != parent / path.name or path == parent:
        raise WakeError("fixture path must be canonical and below an existing directory")
    if new:
        path.mkdir(mode=0o700)
    if path.is_symlink() or path.is_junction() or not path.is_dir():
        raise WakeError("fixture path must be a regular directory")
    return path


def check_files(path, *, missing=False):
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            info = path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            if not suffix and not missing:
                raise WakeError("fixture database is missing") from None
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise WakeError("fixture database must be a regular, unlinked local file")


@contextmanager
def database(path, app_id, *, mode="rw", schema=None):
    check_files(path, missing=schema is not None)
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True,
                                 timeout=2, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        if schema is not None:
            db.executescript(
                f"BEGIN; PRAGMA application_id={app_id}; PRAGMA user_version=1; {schema} COMMIT;"
            )
        expected_version = 3 if app_id == CORE_ID else 1
        if (db.execute("PRAGMA application_id").fetchone()[0] != app_id
                or db.execute("PRAGMA user_version").fetchone()[0] != expected_version
                or db.execute("PRAGMA journal_mode").fetchone()[0] != "delete"):
            raise WakeError("fixture database kind, version or journal mode did not match")
        if mode != "ro":
            db.execute("PRAGMA synchronous=FULL")
        yield db


def initialize(root, args):
    with database(root / RECORDER_NAME, RECORDER_ID, mode="rwc", schema=RECORDER_SCHEMA):
        pass
    with database(root / STATE_NAME, STATE_ID, mode="rwc", schema=STATE_SCHEMA) as state:
        state.execute("INSERT INTO scope VALUES (?, ?, ?, ?)",
                      (args.sender, args.to, args.thread, args.source_sha256))


def validate_body(path):
    body = read_file(path)
    if not body.decode("utf-8"):
        raise WakeError("fixture task body is empty")
    return body


def save_intent(state, args, body):
    signature = (sha256(body), int(args.hold))
    state.execute("""
        INSERT INTO requests (request_id, body_hash, requires_approval) VALUES (?, ?, ?)
        ON CONFLICT(request_id) DO NOTHING
    """, (args.request_id, *signature))
    existing = state.execute("SELECT body_hash, requires_approval FROM requests WHERE request_id = ?",
                             (args.request_id,)).fetchone()
    if tuple(existing) != signature:
        raise WakeError("request ID conflicts with different fixture input")


def ordinary_post(root, source, scope, request_id, body):
    check_files(root / CORE_NAME, missing=True)
    command = [sys.executable, "-I", "-B", "-c", POST_CHILD, str(root), "post",
               "--from=" + scope["sender"], "--to=" + scope["contact"],
               "--thread=" + scope["thread"], "--type=TASK", "--status=OPEN",
               "--request-id=" + request_id]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        result = subprocess.run(command, input=source + b"\0" + body, capture_output=True,
                                timeout=15, creationflags=flags, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode or not result.stdout.endswith(b"\n") or result.stdout.count(b"\n") != 1:
        return None
    return result.stdout[:-1].decode("utf-8")


def committed_event(root, scope, request):
    path = root / CORE_NAME
    if not path.exists():
        check_files(path, missing=True)
        return None
    with database(path, CORE_ID, mode="ro") as db, db:
        db.execute("BEGIN")
        event = db.execute("""
            SELECT event.* FROM post_requests AS post
            JOIN events AS event ON event.message_id = post.message_id
            WHERE post.sender = ? AND post.request_id = ?
        """, (scope["sender"], request["request_id"])).fetchone()
        if event is None:
            return None
        expected = ("post", scope["sender"], scope["contact"], scope["thread"],
                    "TASK", "OPEN", "normal", "-", None, request["body_hash"])
        fields = ("operation", "sender", "audience", "thread", "kind", "status",
                  "priority", "reference", "parent")
        actual = tuple(event[field] for field in fields) + (sha256(event["body"].encode("utf-8")),)
        if actual != expected or request["event_id"] not in (None, event["message_id"]):
            return None
        completions = db.execute("""
            SELECT sender FROM events WHERE parent = ? AND status IN ('DONE', 'REJECTED')
        """, (event["message_id"],))
        closed = any(row["sender"] == scope["contact"] for row in completions)
        return event["message_id"], closed


def page_ids(path, scope):
    page = json.loads(read_file(path))
    if not isinstance(page, dict):
        raise WakeError("expected an inbox page object")
    if page == {"status": "idle"}:
        return set()
    events = page.get("events")
    if page.get("status") not in (None, "work") or not isinstance(events, list):
        raise WakeError("expected pinned inbox or wake-check page JSON")
    selected = set()
    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get("id"), str):
            raise WakeError("invalid inbox event metadata")
        if (event.get("op") == "post" and "parent" not in event
                and event.get("from") == scope["sender"] and event.get("thread") == scope["thread"]
                and event.get("type") == "TASK" and event.get("status") == "OPEN"):
            selected.add(event["id"])
    return selected


def record(root, event_id, contact):
    key = sha256(json.dumps([event_id, contact], separators=(",", ":")).encode("utf-8"))
    with database(root / RECORDER_NAME, RECORDER_ID) as target:
        target.execute("INSERT INTO recordings VALUES (?, ?, ?) ON CONFLICT(idempotency_key) DO NOTHING",
                       (key, event_id, contact))


def settle(root, state, scope, request, committed):
    event_id, closed = committed
    request_id = request["request_id"]
    state.execute("UPDATE requests SET event_id = ? WHERE request_id = ? AND event_id IS NULL",
                  (event_id, request_id))
    current = state.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
    if current["event_id"] != event_id:
        return "unconfirmed"
    if current["settled"]:
        return current["settled"]
    if current["requires_approval"] and not current["approved"]:
        return "held"
    if closed:
        state.execute("UPDATE requests SET settled = 'closed' WHERE request_id = ? AND settled IS NULL",
                      (request_id,))
        return "closed"
    # Persist that an attempt started before calling the independent target.
    updated = state.execute("""
        UPDATE requests SET attempts = attempts + 1 WHERE request_id = ? AND settled IS NULL
    """, (request_id,))
    if not updated.rowcount:
        return state.execute("SELECT settled FROM requests WHERE request_id = ?", (request_id,)).fetchone()[0]
    try:
        record(root, event_id, scope["contact"])
        state.execute("UPDATE requests SET settled = 'recorded' WHERE request_id = ?", (request_id,))
    except (OSError, sqlite3.Error, WakeError):
        return "unknown"
    return "recorded"


def counters(root, state):
    counts = dict(state.execute("""
        SELECT COALESCE(SUM(attempts), 0) AS attempted,
               COUNT(CASE WHEN settled IS NULL AND (requires_approval = 0 OR approved = 1) THEN 1 END) AS pending,
               COUNT(CASE WHEN settled IS NULL AND requires_approval = 1 AND approved = 0 THEN 1 END) AS held
        FROM requests
    """).fetchone())
    try:
        with database(root / RECORDER_NAME, RECORDER_ID, mode="ro") as target:
            counts["unique_recorded"] = target.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]
    except (OSError, sqlite3.Error, WakeError):
        counts["unique_recorded"] = None
    return {**counts, "delivery": "unverified", "handling": "unverified"}


def submit(root, state, scope, source, args):
    body = validate_body(args.body_file)
    save_intent(state, args, body)
    confirmation = ordinary_post(root, source, scope, args.request_id, body)
    if confirmation is not None:
        try:
            request = state.execute("SELECT * FROM requests WHERE request_id = ?", (args.request_id,)).fetchone()
            committed = committed_event(root, scope, request)
            if committed is not None and confirmation == committed[0]:
                return {"post_status": "confirmed", "event_id": confirmation,
                        "recording": settle(root, state, scope, request, committed)}
        except (OSError, sqlite3.Error, WakeError):
            return {"post_status": "confirmed", "event_id": confirmation, "recording": "unknown"}
    return {"post_status": "unconfirmed", "recording": "pending"}


def drain(root, state, scope, page):
    selected = page_ids(page, scope) if page is not None else None
    outcomes = {}
    if selected == set():
        return outcomes
    pending = state.execute("SELECT * FROM requests WHERE settled IS NULL ORDER BY rowid").fetchall()
    for request in pending:
        committed = committed_event(root, scope, request)
        if committed is not None and (selected is None or committed[0] in selected):
            outcomes[request["request_id"]] = settle(root, state, scope, request, committed)
    return outcomes


def cli(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--source-sha256", required=True, help="expected lowercase SHA-256 of --source")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", allow_abbrev=False)
    init.add_argument("--from", dest="sender", type=identifier, required=True)
    init.add_argument("--to", type=identifier, required=True)
    init.add_argument("--thread", type=identifier, required=True)
    post = commands.add_parser("post", allow_abbrev=False)
    post.add_argument("--request-id", type=identifier, required=True)
    post.add_argument("--body-file", type=Path, required=True)
    post.add_argument("--hold", action="store_true")
    commands.add_parser("drain", allow_abbrev=False).add_argument("--page", type=Path)
    commands.add_parser("approve", allow_abbrev=False).add_argument("--request-id", type=identifier, required=True)
    commands.add_parser("status", allow_abbrev=False)
    return parser.parse_args(argv)


def main(argv=None):
    args = cli(argv)
    try:
        source = read_file(args.source)
        if sha256(source) != args.source_sha256:
            raise WakeError("CurrierForge source pin did not match")
        root = fixture_path(args.store, new=args.command == "init")
        if args.command == "init":
            initialize(root, args)
        with database(root / STATE_NAME, STATE_ID) as state:
            scope = state.execute("SELECT * FROM scope").fetchone()
            if scope is None or scope["source_sha256"] != args.source_sha256:
                raise WakeError("fixture scope does not match the reviewed CurrierForge source")
            result = {}
            if args.command == "post":
                result = submit(root, state, scope, source, args)
            elif args.command == "drain":
                result = {"outcomes": drain(root, state, scope, args.page)}
            elif args.command == "approve":
                approved = state.execute("UPDATE requests SET approved = 1 WHERE request_id = ? AND requires_approval = 1",
                                         (args.request_id,))
                if not approved.rowcount:
                    raise WakeError("no approval-gated fixture request matches that ID")
                result = {"approved": args.request_id}
            counts = counters(root, state)
    except WakeError as error:
        print(f"wake_sender: {error}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, ValueError, sqlite3.Error):
        print("wake_sender: local fixture input or database unavailable", file=sys.stderr)
        return 1
    uncertain_recordings = {"unknown", "unconfirmed"}
    uncertain = (
        result.get("post_status") == "unconfirmed"
        or result.get("recording") in uncertain_recordings
        or any(value in uncertain_recordings for value in result.get("outcomes", {}).values())
        or counts["unique_recorded"] is None
    )
    output = {"status": "uncertain" if uncertain else "ok", **result, **counts}
    print(json.dumps(output, separators=(",", ":")), flush=True)
    return int(uncertain)


if __name__ == "__main__":
    raise SystemExit(main())
