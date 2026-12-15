#!/usr/bin/env python3
"""CurrierForge, a local team message bus for Windows and Linux."""

import argparse
import base64
import json
import os
import re
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone, tzinfo
from io import UnsupportedOperation
from pathlib import Path
from uuid import uuid4


STORE_NAME = "currierforge.sqlite3"
APP_ID = 0x43524647
SCHEMA_VERSION = 3
BUSY_TIMEOUT_SECONDS = 2.0
HOUR_FORMAT = "%Y-%m-%d-%H"
TERMINAL_CONTROLS = re.compile(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f-\x9f]|\r(?!\n)")
LINE_BOUNDARIES = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")
MANUAL_RECEIPT_STATUSES = ("ACK", "DONE", "REJECTED")
# The preview used a dash reference for standalone STATUS broadcasts.
IS_ORIGINAL_POST = f"""
    e.operation = 'post' AND e.parent IS NULL
    AND NOT (e.kind = 'STATUS' AND e.thread = '-' AND e.audience = '@ALL'
             AND e.status IN {MANUAL_RECEIPT_STATUSES} AND e.reference <> '-')
"""
ORIGINAL_POSTS = f"""
    SELECT e.message_id, e.audience, e.thread, e.sender, e.hour
    FROM events AS e WHERE {IS_ORIGINAL_POST}
"""
EVENT_ROUTING = f"""
    ({IS_ORIGINAL_POST}) AS is_original,
    parent.audience AS parent_audience, parent.thread AS parent_thread,
    parent.sender AS parent_sender
"""
EVENT_ROWS = """
    FROM events AS e LEFT JOIN originals AS parent ON parent.message_id = e.parent
"""
INBOX_FIELDS = """
    e.sequence, e.message_id, e.operation, e.sender, e.audience, e.thread, e.kind, e.status, e.parent
"""
INBOX_PAGE = f"""
    WITH originals AS ({ORIGINAL_POSTS})
    SELECT {INBOX_FIELDS}, {EVENT_ROUTING}
    {EVENT_ROWS}
    WHERE e.sequence > ?
    ORDER BY e.sequence
"""
INBOX_ANCHOR = f"""
    WITH originals AS ({ORIGINAL_POSTS})
    SELECT e.sequence, e.sender, e.audience, {EVENT_ROUTING}
    {EVENT_ROWS}
    WHERE e.message_id = ?
"""
FETCH_EVENT = f"""
    WITH originals AS ({ORIGINAL_POSTS})
    SELECT e.*, {EVENT_ROUTING}
    {EVENT_ROWS}
    WHERE e.message_id = ?
"""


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


def event_timestamp(event: sqlite3.Row) -> datetime:
    try:
        value = datetime.fromisoformat(event["timestamp"])
        if value.utcoffset() is not None:
            return value.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    raise BusError(f'invalid offset-aware timestamp for event {escape_header(event["message_id"])}')


def local_cutoff(current: datetime, clock: str, zone: tzinfo | None) -> datetime:
    hour, minute = map(int, clock.split(":"))
    wall = current.replace(hour=hour, minute=minute, second=0, microsecond=0, tzinfo=None, fold=0)
    current_utc = current.astimezone(timezone.utc)
    # A clock time can occur twice or be skipped altogether at a local offset change.
    while True:
        candidates = set()
        for fold in (0, 1):
            instant = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
            if instant <= current_utc and instant.astimezone(zone).replace(tzinfo=None) == wall:
                candidates.add(instant)
        if candidates:
            return max(candidates)
        wall -= timedelta(days=1)


def stored_label(value: str) -> str:
    # Keep unfamiliar line boundaries visible without matching a different label.
    return value if LINE_BOUNDARIES.intersection(value) else value.strip()


def audience_names(audience: str) -> set[str]:
    return {stored_label(name) for name in audience.split(",")}


def addressed_receipt_sender(sender: str, audience: set[str]) -> str | None:
    try:
        name = sender_value(sender)
    except argparse.ArgumentTypeError:
        return None
    return name if "@ALL" in audience or name in audience else None


def is_manual_receipt(kind: str, thread: str, audience: str, status: str) -> bool:
    return kind == "STATUS" and thread == "-" and audience == "@ALL" and status in MANUAL_RECEIPT_STATUSES


def schema_version(db: sqlite3.Connection) -> int:
    app_id = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if app_id == APP_ID and version in (1, 2, SCHEMA_VERSION):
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
            hours = [(utc_hour(event_timestamp(event)), event["sequence"]) for event in db.execute(
                "SELECT sequence, message_id, timestamp FROM events ORDER BY sequence"
            )]
            db.executemany("UPDATE events SET hour = ? WHERE sequence = ?", hours)
        if version == 0:
            create_events_table(db)
        db.execute("""
            CREATE TABLE IF NOT EXISTS post_requests (
                sender TEXT NOT NULL,
                request_id TEXT NOT NULL,
                message_id TEXT NOT NULL REFERENCES events(message_id),
                PRIMARY KEY (sender, request_id)
            )
        """)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def create_events_table(db: sqlite3.Connection) -> None:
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


def store_path() -> Path:
    root = store_directory()
    if ((root / ".lock").exists()
            or ((root / "queue").is_dir() and (root / "archive").is_dir())
            or any(root.glob("BUS-[0-9]*.md"))
            or any((root / "archive").glob("BUS-[0-9]*.md"))):
        raise BusError("BUS_DIR is a legacy Bash store; choose a separate CurrierForge directory")
    return root / STORE_NAME


@contextmanager
def open_store():
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS,
                                 isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise BusError("store must use SQLite DELETE journal mode")
        db.execute("PRAGMA synchronous = FULL")
        db.execute("PRAGMA foreign_keys = ON")
        initialize_schema(db)
        yield db


@contextmanager
def open_query_store():
    path = store_path()
    try:
        path.stat()
    except FileNotFoundError:
        yield None
        return
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_SECONDS,
                                 isolation_level=None)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise BusError("store must use SQLite DELETE journal mode")
        yield db if schema_version(db) else None


def add_event(db: sqlite3.Connection, args: argparse.Namespace, now: datetime | None) -> str:
    if args.command == "post":
        body = args.body_file.read_bytes().decode("utf-8") if args.body_file is not None else args.body
        if not body:
            raise BusError("empty body")
        audience, thread, kind = args.to, args.thread, args.type
        priority, status, reference = args.prio, args.status, args.re
        # Preserve the frozen helper's manually posted status receipt shape.
        parent = reference if is_manual_receipt(kind, thread, audience, status) else None
        request_id = args.request_id
    else:
        audience, thread, kind, priority = "@ALL", "-", "STATUS", "normal"
        status, reference = args.command.upper(), args.message_id
        parent = reference
        body = f"{args.sender} {status} on {reference}"
        request_id = None

    with db:
        db.execute("BEGIN IMMEDIATE")
        if request_id is not None:
            existing = db.execute("""
                SELECT e.message_id, e.audience, e.thread, e.kind, e.priority, e.status, e.reference, e.body
                FROM post_requests AS request JOIN events AS e ON e.message_id = request.message_id
                WHERE request.sender = ? AND request.request_id = ?
            """, (args.sender, request_id)).fetchone()
            if existing is not None:
                if existing[1:] != (audience, thread, kind, priority, status, reference, body):
                    raise BusError("request ID conflicts with a different post by this sender")
                return existing["message_id"]
        if parent is not None:
            target = db.execute(f"""
                WITH originals AS ({ORIGINAL_POSTS})
                SELECT audience FROM originals WHERE message_id = ?
            """, (parent,)).fetchone()
            if target is None:
                raise BusError("receipt target must be an existing original message ID")
            if addressed_receipt_sender(args.sender, audience_names(target["audience"])) is None:
                raise BusError("receipt sender is not a recipient of the original message")
            if args.command != "post":
                receipts = db.execute("""
                    SELECT sender FROM events
                    WHERE parent = ? AND operation = ? AND reference = ? AND kind = ? AND status = ?
                """, (parent, args.command, reference, kind, status))
                if any(stored_label(receipt["sender"]) == args.sender for receipt in receipts):
                    return "ok"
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
        if request_id is not None:
            db.execute("INSERT INTO post_requests (sender, request_id, message_id) VALUES (?, ?, ?)",
                       (args.sender, request_id, message_id))
    return message_id if args.command == "post" else "ok"


def escape_terminal_controls(value: str) -> str:
    return TERMINAL_CONTROLS.sub(lambda match: f"\\x{ord(match[0]):02x}", value)


def escape_header(value: str) -> str:
    result = []
    for char in value:
        if char in LINE_BOUNDARIES or TERMINAL_CONTROLS.fullmatch(char) or unicodedata.category(char) == "Cf":
            code = ord(char)
            if code <= 0xFF:
                result.append(f"\\x{code:02x}")
            elif code <= 0xFFFF:
                result.append(f"\\u{code:04x}")
            else:
                result.append(f"\\U{code:08x}")
        else:
            result.append(char)
    return "".join(result)


def render_event(event: sqlite3.Row, *, raw: bool) -> str:
    def field(name: str) -> str:
        value = event[name]
        return value if raw else escape_header(value)

    prefix = ""
    if event["operation"] != "post":
        prefix = f'READ {field("reference")} BY {field("sender")} @ {field("timestamp")}\n'
        if event["operation"] == "seen":
            return prefix
    body = event["body"]
    framing = ""
    if "===" in body.splitlines() or "### MSG-" in body:
        line_count = body.count("\n") + 1
        framing = f"BODY-LINES: {line_count}\n"
    header = prefix + (
        f'### {field("message_id")}\nFROM: {field("sender")}\nTO: {field("audience")}\n'
        f'THREAD: {field("thread")}\nTYPE: {field("kind")}\nPRIORITY: {field("priority")}\n'
        f'STATUS: {field("status")}\nRE: {field("reference")}\n{framing}---\n'
    )
    if not raw:
        body = escape_terminal_controls(body)
    return f"{header}{body}\n===\n"


def visible_audience(event: sqlite3.Row, recipient: str | None) -> set[str] | None:
    receipt = not event["is_original"]
    audience_text = event["parent_audience"] if receipt else event["audience"]
    if audience_text is None:
        return None
    audience = audience_names(audience_text)
    if receipt and addressed_receipt_sender(event["sender"], audience) is None:
        return None
    if recipient and "@ALL" not in audience and recipient not in audience:
        if not receipt or recipient != stored_label(event["parent_sender"]):
            return None
    return audience


def read_inbox(db: sqlite3.Connection, args: argparse.Namespace, now: datetime | None) -> None:
    current = now if now is not None else datetime.now().astimezone()
    current_utc = current.astimezone(timezone.utc)
    hours = (utc_hour(current_utc - timedelta(hours=1)), utc_hour(current_utc))
    cutoff = local_cutoff(current, args.since, now.tzinfo if now is not None else None) if args.since else None
    hour_filter = "" if args.all_hours else "WHERE e.hour IN (?, ?)"
    hour_params = () if args.all_hours else hours
    finished = defaultdict(set)
    with db:
        db.execute("BEGIN")
        records = db.execute(f"""
            WITH originals AS ({ORIGINAL_POSTS})
            SELECT e.*, {EVENT_ROUTING}
            {EVENT_ROWS}
            {hour_filter}
            ORDER BY e.hour, e.sequence
        """, hour_params).fetchall()
        if args.open:
            for record in db.execute(f"""
                WITH originals AS ({ORIGINAL_POSTS})
                SELECT completion.parent, completion.sender, e.audience
                FROM originals AS e
                JOIN events AS completion ON completion.parent = e.message_id
                    AND completion.status IN ('DONE', 'REJECTED')
                {hour_filter}
            """, hour_params):
                sender = addressed_receipt_sender(record["sender"], audience_names(record["audience"]))
                if sender is not None:
                    finished[record["parent"]].add(sender)

    matching = records if cutoff is None else [event for event in records if event_timestamp(event) >= cutoff]
    for event in matching:
        audience = visible_audience(event, args.to)
        if audience is None:
            continue
        receipt = not event["is_original"]
        thread = stored_label(event["parent_thread"] if receipt else event["thread"])
        if ((args.thread and args.thread != thread)
                or (args.type and args.type != stored_label(event["kind"]))):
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


def encode_position(recipient: str, message_id: str) -> str:
    payload = json.dumps([1, recipient, message_id], separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def inbox_anchor(db: sqlite3.Connection | None, recipient: str, position: str) -> int:
    invalid = "invalid inbox position for this recipient and store"
    try:
        padded = position + "=" * (-len(position) % 4)
        payload = base64.b64decode(padded, altchars=b"-_", validate=True)
        version, label, message_id = json.loads(payload)
    except (ValueError, TypeError, RecursionError):
        raise BusError(invalid) from None
    if (type(version) is not int or version != 1 or label != recipient
            or not isinstance(message_id, str) or encode_position(recipient, message_id) != position):
        raise BusError(invalid)
    try:
        anchor = db.execute(INBOX_ANCHOR, (message_id,)).fetchone() if db is not None else None
    except UnicodeError:
        raise BusError(invalid) from None
    if anchor is None or visible_audience(anchor, recipient) is None:
        raise BusError(invalid)
    return anchor["sequence"]


def inbox_page(db: sqlite3.Connection | None, args: argparse.Namespace) -> str:
    anchor = inbox_anchor(db, args.to, args.after) if args.after is not None else 0
    if db is None:
        return ""
    events = []
    with closing(db.execute(INBOX_PAGE, (anchor,))) as rows:
        for event in rows:
            if visible_audience(event, args.to) is None:
                continue
            item = {
                "id": event["message_id"],
                "op": event["operation"],
                "from": event["sender"],
                "thread": event["thread"],
                "type": event["kind"],
                "status": event["status"],
            }
            if not event["is_original"]:
                item["parent"] = event["parent"]
            events.append(item)
            if len(events) == args.limit:
                break
    if not events:
        return ""
    position = encode_position(args.to, events[-1]["id"])
    return json.dumps({"events": events, "position": position}, separators=(",", ":")) + "\n"


def fetch_event(db: sqlite3.Connection | None, args: argparse.Namespace) -> str:
    event = db.execute(FETCH_EVENT, (args.message_id,)).fetchone() if db is not None else None
    if event is None or visible_audience(event, args.to) is None:
        raise BusError("message unavailable for this recipient")
    return render_event(event, raw=args.raw)


def header_value(value: str) -> str:
    label = value.strip()
    if not label or LINE_BOUNDARIES.intersection(value) or TERMINAL_CONTROLS.search(label):
        raise argparse.ArgumentTypeError("expected a nonempty single-line value without control characters")
    if any(unicodedata.category(char) == "Cf" for char in label):
        raise argparse.ArgumentTypeError("Unicode format controls are not allowed in headers")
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


def check_new_names(value: str) -> None:
    # Stored names keep the older, wider rule so that existing messages stay readable.
    if "|" in value or ";" in value:
        raise argparse.ArgumentTypeError("| and ; are not allowed in a name; separate recipients with commas")
    if any(name.startswith("@") and name != "@ALL" for name in map(str.strip, value.split(","))):
        raise argparse.ArgumentTypeError("a name cannot start with @; use exactly @ALL to address everyone")


def post_sender(value: str) -> str:
    check_new_names(value)
    return sender_value(value)


def post_audience(value: str) -> str:
    check_new_names(value)
    return audience_value(value)


def since_value(value: str) -> str:
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise argparse.ArgumentTypeError("expected HH:MM (00:00 through 23:59)")
    return value


def inbox_limit(value: str) -> int:
    try:
        limit = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an integer from 1 through 200") from None
    if not 1 <= limit <= 200:
        raise argparse.ArgumentTypeError("expected an integer from 1 through 200")
    return limit


def cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="currierforge", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command")
    post = commands.add_parser("post", allow_abbrev=False, help="post a message")
    post.add_argument("--from", dest="sender", required=True, type=post_sender)
    post.add_argument("--to", required=True, type=post_audience)
    post.add_argument("--thread", type=header_value, default="-")
    post.add_argument("--type", type=header_value, default="FYI")
    post.add_argument("--prio", type=header_value, default="normal")
    post.add_argument("--status", type=header_value, default="OPEN")
    post.add_argument("--re", type=header_value, default="-")
    post.add_argument("--request-id", type=header_value, help="sender-scoped key for safe retries")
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
    inbox = commands.add_parser("inbox", allow_abbrev=False, help="page through visible event metadata")
    inbox.add_argument("--to", required=True, type=sender_value)
    inbox.add_argument("--after", metavar="POSITION")
    inbox.add_argument("--limit", type=inbox_limit, default=50)
    fetch = commands.add_parser("fetch", allow_abbrev=False, help="read one visible event by ID")
    fetch.add_argument("message_id")
    fetch.add_argument("--to", required=True, type=sender_value)
    fetch.add_argument("--raw", action="store_true", help="write stored text without escaping terminal controls")
    for operation in ("ack", "done", "seen"):
        receipt = commands.add_parser(operation, allow_abbrev=False, help=f"record {operation}")
        receipt.add_argument("message_id", type=header_value)
        receipt.add_argument("--from", dest="sender", required=True, type=sender_value)
    commands.add_parser("archive", allow_abbrev=False, help="confirm the persisted hourly history")
    commands.add_parser("help", allow_abbrev=False, help="show this help")
    return parser


def require_write_stdout(operation: str) -> None:
    unavailable = f"stdout is unavailable; {operation} was not attempted"
    if sys.stdout is None or sys.stdout.closed or not sys.stdout.writable():
        raise BusError(unavailable)
    try:
        os.fstat(sys.stdout.fileno())
    except UnsupportedOperation:
        return  # In-memory streams have no file descriptor to check.
    except OSError as error:
        raise BusError(unavailable) from error


def discard_failed_output(stream) -> None:
    # Prevent a second flush to the broken destination during interpreter shutdown.
    try:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), stream.fileno())
    except (OSError, ValueError):
        pass


def emit_write_result(result: str, command: str) -> None:
    try:
        print(result, flush=True)
    except (OSError, ValueError) as error:
        discard_failed_output(sys.stdout)
        if command == "post":
            raise BusError(f"post committed as {result}; could not write ID to stdout: {error}") from error
        raise BusError(f"{command} receipt committed; could not write confirmation to stdout: {error}") from error


def emit_query_result(result: str) -> None:
    if not result:
        return
    require_write_stdout("output")
    try:
        sys.stdout.write(result)
        sys.stdout.flush()
    except (OSError, ValueError) as error:
        discard_failed_output(sys.stdout)
        raise BusError(f"could not write output to stdout: {error}") from error


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.closed:
            stream.reconfigure(encoding="utf-8", newline="\n")
    parser = cli()
    args = parser.parse_args(argv)
    if args.command in (None, "help"):
        parser.print_help()
        return 0
    try:
        if args.command in ("inbox", "fetch"):
            query = inbox_page if args.command == "inbox" else fetch_event
            with open_query_store() as db:
                result = query(db, args)
            emit_query_result(result)
            return 0
        writes_event = args.command not in ("read", "archive")
        if writes_event:
            require_write_stdout("post" if args.command == "post" else "receipt")
        with open_store() as db:
            if args.command == "read":
                read_inbox(db, args, now)
            elif args.command == "archive":
                # Hours already live in the database; no files need rotation.
                with db:
                    db.execute("BEGIN IMMEDIATE")
                print("archived")
            else:
                result = add_event(db, args, now)
        if writes_event:
            emit_write_result(result, args.command)
    except (BusError, OSError, UnicodeError, sqlite3.Error) as error:
        detail = str(error)
        if isinstance(error, sqlite3.Error):
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                detail = "store busy; retry"
        if sys.stderr is not None:
            try:
                print(f"currierforge: {detail}", file=sys.stderr, flush=True)
            except (OSError, ValueError):
                discard_failed_output(sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
