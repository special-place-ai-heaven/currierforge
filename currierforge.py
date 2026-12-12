#!/usr/bin/env python3
"""CurrierForge, a local team message bus for Windows and Linux."""

import argparse
import os
import re
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4


STORE_NAME = "currierforge.sqlite3"
APP_ID = 0x43524647
SCHEMA_VERSION = 2
BUSY_TIMEOUT_SECONDS = 2.0
HOUR_FORMAT = "%Y-%m-%d-%H"
TERMINAL_CONTROLS = re.compile(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f-\x9f]|\r(?!\n)")


class BusError(Exception):
    """A store or command failure safe to report on stderr."""


def store_directory() -> Path:
    if "BUS_DIR" in os.environ:
        explicit = os.environ["BUS_DIR"]
        if not explicit:
            raise BusError("BUS_DIR is empty")
        return Path(explicit).expanduser()
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        return (Path(local) if local else Path.home() / "AppData" / "Local") / "CurrierForge"
    state = Path(os.environ.get("XDG_STATE_HOME", ""))
    return (state if state.is_absolute() else Path.home() / ".local" / "state") / "currierforge"


def utc_hour(timestamp: datetime) -> str:
    return timestamp.astimezone(timezone.utc).strftime(HOUR_FORMAT)


def audience_names(audience: str) -> set[str]:
    return {name.strip() for name in audience.split(",")}


def addressed_receipt_sender(sender: str, audience: set[str]) -> str | None:
    try:
        name = sender_value(sender)
    except argparse.ArgumentTypeError:
        return None
    return name if "@ALL" in audience or name in audience else None


def schema_version(db: sqlite3.Connection) -> int:
    app_id = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if app_id == APP_ID and version in (1, SCHEMA_VERSION):
        return version
    has_objects = db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
    if app_id or version or has_objects:
        raise BusError("store is not an empty or supported CurrierForge database")
    return 0


def initialize_schema(db: sqlite3.Connection) -> None:
    with db:
        db.execute("BEGIN")
        if schema_version(db) == SCHEMA_VERSION:
            return
    with db:
        db.execute("BEGIN IMMEDIATE")
        version = schema_version(db)
        if version == SCHEMA_VERSION:
            return
        if version == 1:
            # Version 1 stored hours in the writer's local offset.
            events = db.execute("SELECT sequence, timestamp FROM events").fetchall()
            db.executemany("UPDATE events SET hour = ? WHERE sequence = ?", (
                (utc_hour(datetime.fromisoformat(event["timestamp"])), event["sequence"])
                for event in events
            ))
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            return
        db.execute("""
            CREATE TABLE events (
                sequence INTEGER PRIMARY KEY,
                message_id TEXT NOT NULL UNIQUE,
                operation TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                hour TEXT NOT NULL,
                sender TEXT NOT NULL,
                audience TEXT NOT NULL,
                thread TEXT NOT NULL,
                kind TEXT NOT NULL,
                priority TEXT NOT NULL,
                status TEXT NOT NULL,
                reference TEXT NOT NULL,
                parent TEXT,
                body TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX events_hour ON events(hour, sequence)")
        db.execute("CREATE INDEX events_parent ON events(parent, status)")
        db.execute(f"PRAGMA application_id = {APP_ID}")
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@contextmanager
def open_store():
    root = store_directory()
    if ((root / ".lock").exists()
            or ((root / "queue").is_dir() and (root / "archive").is_dir())
            or any(root.glob("BUS-[0-9]*.md"))
            or any((root / "archive").glob("BUS-[0-9]*.md"))):
        raise BusError("BUS_DIR is a legacy Bash store; choose a separate CurrierForge directory")
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / STORE_NAME, timeout=BUSY_TIMEOUT_SECONDS,
                                 isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise BusError("store must use SQLite DELETE journal mode")
        db.execute("PRAGMA synchronous = FULL")
        initialize_schema(db)
        yield db


def add_event(db: sqlite3.Connection, args: argparse.Namespace, now: datetime | None) -> str:
    if args.command == "post":
        body = args.body_file.read_bytes().decode("utf-8") if args.body_file is not None else args.body
        if not body:
            raise BusError("empty body")
        audience, thread, kind = args.to, args.thread, args.type
        priority, status, reference = args.prio, args.status, args.re
        # Preserve the frozen helper's manually posted status receipt shape.
        parent = (reference if (kind == "STATUS" and thread == "-" and audience == "@ALL"
                                and status in {"ACK", "DONE", "REJECTED"})
                  else None)
    else:
        audience, thread, kind, priority = "@ALL", "-", "STATUS", "normal"
        status, reference = args.command.upper(), args.message_id
        parent = reference
        body = f"{args.sender} {status} on {reference}"

    with db:
        db.execute("BEGIN IMMEDIATE")
        if parent is not None:
            target = db.execute("""
                SELECT audience FROM events
                WHERE message_id = ? AND operation = 'post' AND parent IS NULL
            """, (parent,)).fetchone()
            if target is None:
                raise BusError("receipt target must be an existing original message ID")
            if addressed_receipt_sender(args.sender, audience_names(target["audience"])) is None:
                raise BusError("receipt sender is not a recipient of the original message")
        current = now if now is not None else datetime.now().astimezone()
        stamp = current.isoformat(timespec="seconds")
        message_id = f"MSG-{stamp}-{args.sender}-{uuid4().hex}"
        db.execute("""
            INSERT INTO events (
                message_id, operation, timestamp, hour, sender, audience, thread,
                kind, priority, status, reference, parent, body
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (message_id, args.command, stamp, utc_hour(current),
              args.sender, audience, thread, kind, priority, status, reference, parent, body))
    return message_id if args.command == "post" else "ok"


def escape_terminal_controls(value: str) -> str:
    return TERMINAL_CONTROLS.sub(lambda match: f"\\x{ord(match[0]):02x}", value)


def render_event(event: sqlite3.Row, *, raw: bool) -> str:
    prefix = ""
    if event["operation"] != "post":
        prefix = f'READ {event["reference"]} BY {event["sender"]} @ {event["timestamp"]}\n'
        if event["operation"] == "seen":
            return prefix if raw else escape_terminal_controls(prefix)
    body = event["body"]
    framing = ""
    if re.search(r"^===\r*$", body, re.MULTILINE) or "### MSG-" in body:
        line_count = body.count("\n") + 1
        framing = f"BODY-LINES: {line_count}\n"
    header = prefix + (
        f'### {event["message_id"]}\nFROM: {event["sender"]}\nTO: {event["audience"]}\n'
        f'THREAD: {event["thread"]}\nTYPE: {event["kind"]}\nPRIORITY: {event["priority"]}\n'
        f'STATUS: {event["status"]}\nRE: {event["reference"]}\n{framing}---\n'
    )
    if not raw:
        header = escape_terminal_controls(header)
        body = escape_terminal_controls(body)
    return f"{header}{body}\n===\n"


def read_inbox(db: sqlite3.Connection, args: argparse.Namespace, now: datetime | None) -> None:
    current = now if now is not None else datetime.now().astimezone()
    current_utc = current.astimezone(timezone.utc)
    hours = (utc_hour(current_utc - timedelta(hours=1)), utc_hour(current_utc))
    cutoff = None
    if args.since:
        hour, minute = map(int, args.since.split(":"))
        cutoff = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if current.hour == 0 and hour == 23:
            cutoff -= timedelta(days=1)
        cutoff = cutoff.astimezone(timezone.utc)
    hour_filter = "" if args.all_hours else "WHERE e.hour IN (?, ?)"
    hour_params = () if args.all_hours else hours
    finished = defaultdict(set)
    with db:
        db.execute("BEGIN")
        records = db.execute(f"""
            SELECT e.*, parent.audience AS parent_audience, parent.thread AS parent_thread,
                   parent.sender AS parent_sender
            FROM events AS e
            LEFT JOIN events AS parent ON parent.message_id = e.parent
                AND parent.operation = 'post' AND parent.parent IS NULL
            {hour_filter}
            ORDER BY e.hour, e.sequence
        """, hour_params).fetchall()
        if args.open:
            for record in db.execute(f"""
                SELECT completion.parent, completion.sender, e.audience
                FROM events AS e
                JOIN events AS completion ON completion.parent = e.message_id
                    AND completion.status IN ('DONE', 'REJECTED')
                    AND e.operation = 'post' AND e.parent IS NULL
                {hour_filter}
            """, hour_params):
                sender = addressed_receipt_sender(record["sender"], audience_names(record["audience"]))
                if sender is not None:
                    finished[record["parent"]].add(sender)

    for event in records:
        if cutoff is not None and datetime.fromisoformat(event["timestamp"]) < cutoff:
            continue
        receipt = event["parent"] is not None
        if receipt and event["parent_audience"] is None:
            continue
        audience_text = event["parent_audience"] if receipt else event["audience"]
        sender = (event["parent_sender"] if receipt else event["sender"]).strip()
        thread = event["parent_thread"] if receipt else event["thread"]
        audience = audience_names(audience_text)
        if receipt and addressed_receipt_sender(event["sender"], audience) is None:
            continue
        if args.to and "@ALL" not in audience and args.to not in audience:
            if not receipt or args.to != sender:
                continue
        if ((args.thread and args.thread != thread.strip())
                or (args.type and args.type != event["kind"].strip())):
            continue
        if args.open:
            if receipt or event["status"] != "OPEN":
                continue
            done = finished.get(event["message_id"], set())
            if args.to in done or ("@ALL" not in audience and audience <= done):
                continue
        sys.stdout.write(render_event(event, raw=args.raw))
    if not records:
        print("(no messages this hour)")


def header_value(value: str) -> str:
    label = value.strip()
    if not label or any(char in value for char in "\r\n") or TERMINAL_CONTROLS.search(label):
        raise argparse.ArgumentTypeError("expected a nonempty single-line value")
    return label


def routing_label(value: str) -> str:
    label = header_value(value)
    if "," in label:
        raise argparse.ArgumentTypeError("expected a single name without commas")
    return label


def sender_value(value: str) -> str:
    label = routing_label(value)
    if label == "@ALL":
        raise argparse.ArgumentTypeError("@ALL is reserved for the audience")
    return label


def audience_value(value: str) -> str:
    names = [routing_label(name) for name in value.split(",")]
    if "@ALL" in names and len(names) != 1:
        raise argparse.ArgumentTypeError("@ALL must be the entire audience")
    return ",".join(names)


def since_value(value: str) -> str:
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise argparse.ArgumentTypeError("expected HH:MM (00:00 through 23:59)")
    return value


def cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="currierforge", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command")
    post = commands.add_parser("post", allow_abbrev=False, help="post a message")
    post.add_argument("--from", dest="sender", required=True, type=sender_value)
    post.add_argument("--to", required=True, type=audience_value)
    post.add_argument("--thread", type=header_value, default="-")
    post.add_argument("--type", type=header_value, default="FYI")
    post.add_argument("--prio", type=header_value, default="normal")
    post.add_argument("--status", type=header_value, default="OPEN")
    post.add_argument("--re", type=header_value, default="-")
    body = post.add_mutually_exclusive_group(required=True)
    body.add_argument("--body")
    body.add_argument("--body-file", type=Path)
    read = commands.add_parser("read", allow_abbrev=False, help="read a filtered inbox snapshot")
    read.add_argument("--to", type=routing_label)
    read.add_argument("--thread", type=header_value)
    read.add_argument("--type", type=header_value)
    read.add_argument("--since", type=since_value)
    read.add_argument("--open", action="store_true")
    read.add_argument("--all-hours", action="store_true")
    read.add_argument("--raw", action="store_true", help="write stored text without escaping terminal controls")
    for operation in ("ack", "done", "seen"):
        receipt = commands.add_parser(operation, allow_abbrev=False, help=f"record {operation}")
        receipt.add_argument("message_id", type=header_value)
        receipt.add_argument("--from", dest="sender", required=True, type=sender_value)
    commands.add_parser("archive", allow_abbrev=False, help="confirm the persisted hourly history")
    commands.add_parser("help", allow_abbrev=False, help="show this help")
    return parser


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", newline="\n")
    parser = cli()
    args = parser.parse_args(argv)
    if args.command in (None, "help"):
        parser.print_help()
        return 0
    try:
        with open_store() as db:
            if args.command == "read":
                read_inbox(db, args, now)
            elif args.command == "archive":
                # Hours already live in the database; no files need rotation.
                with db:
                    db.execute("BEGIN IMMEDIATE")
                print("archived")
            else:
                print(add_event(db, args, now))
    except (BusError, OSError, UnicodeError, sqlite3.Error) as error:
        detail = str(error)
        if isinstance(error, sqlite3.Error):
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                detail = "store busy; retry"
        print(f"currierforge: {detail}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
