#!/usr/bin/env python3
"""Run one opt-in check of a provisioned CurrierForge inbox."""

import argparse
import base64
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import unicodedata


STORE_NAME = "currierforge.sqlite3"
APP_ID = 0x43524647
SCHEMA_VERSION = 3
POSITION = re.compile(rb"[A-Za-z0-9_-]+")
CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
EVENT_FIELDS = {"id", "op", "from", "thread", "type", "status"}
READ_ONLY_CLI = """
import json
import sys
from contextlib import contextmanager
from runpy import run_path

pilot = run_path(sys.argv.pop(1))
identity, path_ctime = json.loads(sys.argv.pop(1))
expected = (tuple(identity), path_ctime)
core = {"__name__": "pilot_currierforge"}
exec(compile(sys.stdin.buffer.read(), "<pinned CurrierForge>", "exec"), core)

@contextmanager
def checked_store(legacy=False):
    root = core["store_path"]().parent
    try:
        with pilot["bound_store"](root, expected) as db:
            if legacy:
                # The existing legacy read begins its own snapshot on this connection.
                db.rollback()
            yield db
    except pilot["CheckError"] as error:
        raise core["BusError"](str(error)) from error

core["open_query_store"] = checked_store
core["open_store"] = lambda: checked_store(legacy=True)
raise SystemExit(core["main"]())
"""


class CheckError(Exception):
    """A check failed before its output could be trusted."""


def recipient_label(value):
    label = value.strip()
    if (not label or label == "@ALL" or "," in label or CONTROLS.search(value)
            or any(unicodedata.category(char) in ("Cf", "Cs") for char in label)):
        raise argparse.ArgumentTypeError("expected a single real label without control characters")
    return label


def position_token(label, message_id):
    payload = json.dumps([1, label, message_id], separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")


def read_position(path):
    if not stat.S_ISREG(path.stat().st_mode):
        raise CheckError("position file must be a regular file")
    contents = path.read_bytes()
    token = contents.removesuffix(b"\r\n" if contents.endswith(b"\r\n") else b"\n")
    if not POSITION.fullmatch(token):
        raise CheckError("position file must contain one opaque position")
    return token.decode("ascii")


def file_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def database_identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        raise CheckError("store database must be a regular file with a stable identity")
    if info.st_size < 100:
        raise CheckError("store database is truncated")
    return file_identity(info), info.st_ctime_ns


@contextmanager
def bound_store(root, expected=None):
    if not root.is_dir():
        raise CheckError("store directory is missing or unavailable")
    database = root / STORE_NAME
    if expected is None:
        expected = database_identity(database)
    elif database_identity(database) != expected:
        raise CheckError("store database changed before the check")
    with database.open("rb") as file:
        header = file.read(100)
        # Windows reports different ctime values for path and handle stat.
        if file_identity(os.fstat(file.fileno())) != expected[0]:
            raise CheckError("store database changed before the check")
        if len(header) != 100 or not header.startswith(b"SQLite format 3\0"):
            raise CheckError("invalid SQLite store header")

    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True,
                                 timeout=2, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        # Validate on the same connection used for the pinned CLI read.
        db.execute("BEGIN")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise CheckError("store must use SQLite DELETE journal mode")
        if (db.execute("PRAGMA application_id").fetchone()[0] != APP_ID
                or db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION):
            raise CheckError("expected a provisioned CurrierForge version 3 store")
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        page_count = db.execute("PRAGMA page_count").fetchone()[0]
        if expected[0][2] != page_size * page_count:
            raise CheckError("store database size does not match its page count")
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name IN ('events', 'post_requests')"
        )}
        if tables != {"events", "post_requests"}:
            raise CheckError("store is missing CurrierForge tables")
        db.execute("""SELECT sequence, message_id, operation, timestamp, hour, sender, audience,
                             thread, kind, priority, status, reference, parent, body FROM events LIMIT 0""")
        if database_identity(database) != expected:
            raise CheckError("store database changed before the check")
        yield db
        if database_identity(database) != expected:
            raise CheckError("store database changed during the check")


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CheckError("inbox JSON contains a repeated key")
        result[key] = value
    return result


def inbox_report(stdout, recipient, previous):
    if not stdout:
        return {"status": "idle"}
    if not stdout.endswith(b"\n") or stdout.count(b"\n") != 1 or b"\r" in stdout:
        raise CheckError("inbox returned an incomplete or invalid JSON line")
    payload = json.loads(stdout.decode("utf-8"), object_pairs_hook=strict_object)
    if not isinstance(payload, dict) or payload.keys() != {"events", "position"}:
        raise CheckError("inbox returned unexpected fields")
    events = payload["events"]
    if not isinstance(events, list) or not 1 <= len(events) <= 50:
        raise CheckError("inbox returned an invalid event count")
    found = set()
    for event in events:
        if (not isinstance(event, dict) or event.keys() not in (EVENT_FIELDS, EVENT_FIELDS | {"parent"})
                or not all(isinstance(value, str) for value in event.values())):
            raise CheckError("inbox returned invalid event metadata")
        message_id = event["id"]
        if not message_id or message_id in found or position_token(recipient, message_id) == previous:
            raise CheckError("inbox returned a missing, repeated, or stale event ID")
        found.add(message_id)
    position = payload["position"]
    if position != position_token(recipient, events[-1]["id"]):
        raise CheckError("inbox returned an invalid next position")
    return {"status": "work", "events": events, "suggested_position": position}


def read_once(args):
    source = args.source.read_bytes()
    if hashlib.sha256(source).hexdigest() != args.source_sha256:
        raise CheckError("CurrierForge source SHA-256 does not match the supplied pin")
    root = args.store.resolve(strict=True)
    if os.name == "nt" and root.drive.startswith("\\\\"):
        raise CheckError("store must be on a local drive")
    previous = read_position(args.position_file) if args.position_file is not None else None
    recipient_option = f"--to={args.to}"
    if args.recover_open:
        command = ["read", recipient_option, "--open", "--all-hours", "--raw"]
    elif args.fetch is not None:
        command = ["fetch", recipient_option, "--raw", "--", args.fetch]
    else:
        command = ["inbox", recipient_option]
        if previous is not None:
            command.append(f"--after={previous}")

    database = root / STORE_NAME
    expected = database_identity(database)
    # The parent records file identity only. The reader owns the sole SQLite
    # connection, so a pending writer can commit while the parent waits.
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", READ_ONLY_CLI, str(Path(__file__).resolve()),
         json.dumps(expected), *command], input=source, capture_output=True,
        env={**os.environ, "BUS_DIR": str(root)}, timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if database_identity(database) != expected:
        raise CheckError("store database changed during the check")
    if result.returncode != 0 or result.stderr:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise CheckError(f"CurrierForge check failed (exit {result.returncode}): {detail or 'no diagnostic'}")
    if command[0] == "inbox":
        outcome = inbox_report(result.stdout, args.to, previous)
        return json.dumps(outcome, separators=(",", ":")).encode("ascii") + b"\n"
    if ((args.fetch is not None and not result.stdout)
            or (result.stdout and not result.stdout.endswith(b"\n"))):
        raise CheckError("CurrierForge returned incomplete raw output")
    return result.stdout


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--store", type=Path, required=True, help="existing local CurrierForge store directory")
    parser.add_argument("--to", type=recipient_label, required=True, help="one case-sensitive recipient label")
    parser.add_argument("--source", type=Path, required=True, help="path to a reviewed CurrierForge Python file")
    parser.add_argument("--source-sha256", required=True, help="expected lowercase SHA-256 of --source")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--position-file", type=Path, help="read one previously saved position")
    mode.add_argument("--recover-open", action="store_true", help="return raw open work across all hours")
    mode.add_argument("--fetch", metavar="ID", help="return raw output for one exact visible event ID")
    args = parser.parse_args(argv)
    try:
        if (args.recover_open or args.fetch is not None) and sys.stdout.isatty():
            raise CheckError("capture raw output as bytes instead of displaying it in a terminal")
        output = read_once(args)
        sys.stdout.buffer.write(output)
        sys.stdout.buffer.flush()
    except (CheckError, OSError, ValueError, RecursionError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        detail = str(error).encode("unicode_escape").decode("ascii")
        print(f"wake_check: {detail}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
