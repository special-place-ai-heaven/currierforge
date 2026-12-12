#!/usr/bin/env python3
"""Import a verified private legacy CurrierForge snapshot into a fresh store."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


STORE_NAME = "currierforge.sqlite3"
HOUR = re.compile(r"BUS-(\d{4}-\d{2}-\d{2}-\d{2})\.md\Z")
QUEUE = re.compile(r"\d{4}-\d{2}-\d{2}T[\d-]+-[0-9a-f]{4,5}\.msg\Z")
STAMP = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}"
MESSAGE = re.compile(rf"MSG-({STAMP})-(.+)-[0-9a-f]{{4,5}}\Z")
AUDIT = re.compile(rf"READ (MSG-\S+) BY (\S+) @ ({STAMP})\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
FIELDS = ("FROM", "TO", "THREAD", "TYPE", "PRIORITY", "STATUS", "RE")


class MigrationError(Exception):
    pass


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def pin(value):
    if not isinstance(value, str) or DIGEST.fullmatch(value) is None:
        raise MigrationError("expected a lowercase SHA-256 pin")
    return value


def checked_bytes(path, expected=None):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise MigrationError("input must be a regular, unlinked file")
        data = stream.read()
        after = path.lstat()
        identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if identity(before) != identity(after):
            raise MigrationError("input changed while it was being read")
    if expected is not None and sha256(data) != expected:
        raise MigrationError("input hash did not match")
    return data


def distinct_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MigrationError("JSON has a repeated key")
        result[key] = value
    return result


def pinned_json(path, expected):
    if expected is None or DIGEST.fullmatch(expected) is None:
        raise MigrationError("a lowercase SHA-256 pin is required")
    return json.loads(checked_bytes(path, expected), object_pairs_hook=distinct_object)


def source_dir(root, *, private):
    if not root.is_absolute() or root != root.resolve(strict=True) or not root.is_dir():
        raise MigrationError("source directory must be absolute, canonical and local")
    if private and root.stat().st_mode & 0o077:
        raise MigrationError("private snapshot directory must deny group and other access")
    return root


def history_paths(root):
    dirs = (root / "archive", root, root / "queue")
    for folder in dirs:
        if folder.is_symlink() or not folder.is_dir():
            raise MigrationError("snapshot requires regular archive and queue directories")
        for path in sorted(folder.iterdir(), key=lambda item: item.name):
            pattern = QUEUE if folder.name == "queue" and folder != root else HOUR
            if pattern.fullmatch(path.name):
                yield path
            elif folder != root or (path.name.startswith("BUS-") and path.name != "BUS-PROTOCOL.md"):
                raise MigrationError(f"unrecognized history filename: {path.relative_to(root).as_posix()!r}")


def gap_ranges(hours):
    ordered = sorted(hours)
    step = timedelta(hours=1)
    return [f"{older + step:%Y-%m-%d-%H}..{newer - step:%Y-%m-%d-%H}"
            for older, newer in zip(ordered, ordered[1:]) if newer - older > step]


def capture(root):
    """Return ordered content pins and bytes, preserving physical append order."""
    entries = []
    content = []
    hours = set()
    for path in history_paths(root):
        label = path.relative_to(root).as_posix()
        try:
            if not label.startswith("queue/"):
                hour = datetime.strptime(HOUR.fullmatch(path.name)[1], "%Y-%m-%d-%H")
                if hour in hours:
                    raise MigrationError("duplicate hourly history file")
                hours.add(hour)
            raw = checked_bytes(path)
        except (OSError, ValueError, MigrationError):
            raise MigrationError(f"cannot verify history file {label}") from None
        entries.append({"path": label, "bytes": len(raw), "sha256": sha256(raw)})
        content.append((label, raw))
    return entries, gap_ranges(hours), content


def validate_disposition(disposition, gaps, records):
    if disposition is None:
        disposition = {"gap_ranges": [], "archive_only": {}, "reason": ""}
    required = {"gap_ranges", "archive_only", "reason"}
    if (not isinstance(disposition, dict) or not required <= set(disposition) <= required | {"drain_hour"}
            or not isinstance(disposition["gap_ranges"], list)
            or not isinstance(disposition["archive_only"], dict)
            or not isinstance(disposition["reason"], str)
            or ("drain_hour" in disposition and not isinstance(disposition["drain_hour"], str))):
        raise MigrationError("invalid disposition format")
    if disposition["gap_ranges"] != gaps:
        raise MigrationError(f"unexplained hourly gaps: {', '.join(gaps) or 'disposition is stale'}")
    expected = disposition["archive_only"]
    if (gaps or expected or "drain_hour" in disposition) and not disposition["reason"].strip():
        raise MigrationError("reconciled gaps, receipts or queue placement require a review reason")
    actual = {f"{record.location}": record.raw_hash for record in records if record.anomaly}
    if expected != actual:
        outstanding = [f"{location}={digest}" for location, digest in actual.items()
                       if expected.get(location) != digest]
        stale = len(set(expected) - set(actual))
        raise MigrationError(f"unreconciled receipt locations and pins: {', '.join(outstanding) or 'none'}"
                             f"; stale disposition entries: {stale}")


@dataclass
class Event:
    row: tuple
    location: str
    raw_hash: str
    anomaly: bool = False

    @property
    def message_id(self):
        return self.row[0]

    @property
    def parent(self):
        return self.row[-2]


def decode_utf8(raw, location):
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        raise MigrationError(f"invalid UTF-8 at {location}") from None


def parse_file(label, raw, core):
    if raw and not raw.endswith(b"\n"):
        raise MigrationError(f"incomplete final line at {label}")
    lines = raw.split(b"\n")[:-1]
    index = 0
    while index < len(lines):
        start = index
        location = f"{label}:{start + 1}"
        if lines[index] == b"":
            index += 1
            continue
        audit = AUDIT.fullmatch(decode_utf8(lines[index], location)) if lines[index].startswith(b"READ ") else None
        if audit:
            index += 1
            match = (MESSAGE.fullmatch(decode_utf8(lines[index][4:], location))
                     if index < len(lines) and lines[index].startswith(b"### ") else None)
            following = lines[index + 6] if match and index + 6 < len(lines) else b""
            if (not match or match[1] != audit[3] or match[2] != audit[2]
                    or following not in (b"STATUS: ACK", b"STATUS: DONE")):
                parent, sender, stamp = audit.groups()
                try:
                    core["sender_value"](sender)
                    timestamp = datetime.fromisoformat(stamp)
                except (ValueError, argparse.ArgumentTypeError):
                    raise MigrationError(f"invalid READ fields at {location}") from None
                key = "LEGACY-READ-" + sha256(location.encode() + b"\0" + lines[start])
                yield Event((key, "seen", stamp, core["utc_hour"](timestamp), sender, "@ALL", "-",
                             "STATUS", "normal", "SEEN", parent, parent, f"{sender} SEEN on {parent}"),
                            location, sha256(lines[start] + b"\n"))
                continue
        if not lines[index].startswith(b"### "):
            raise MigrationError(f"invalid record boundary at {location}")
        if index + len(FIELDS) + 1 >= len(lines):
            raise MigrationError(f"truncated header at {location}")
        message_id = decode_utf8(lines[index][4:], location)
        match = MESSAGE.fullmatch(message_id)
        if match is None:
            raise MigrationError(f"invalid message ID at {location}")
        header = {}
        for offset, field in enumerate(FIELDS, 1):
            prefix = field.encode() + b": "
            line = lines[index + offset]
            if not line.startswith(prefix):
                raise MigrationError(f"invalid header order at {location}")
            header[field] = decode_utf8(line[len(prefix):], location)
        body_start = index + len(FIELDS) + 2
        if lines[body_start - 1] != b"---":
            raise MigrationError(f"missing body boundary at {location}")
        try:
            end = lines.index(b"===", body_start)
        except ValueError:
            raise MigrationError(f"unterminated body at {location}") from None
        body = decode_utf8(b"\n".join(lines[body_start:end]), location)
        if not body:
            raise MigrationError(f"empty body at {location}")
        sender, audience, thread, kind, priority, status, reference = (header[field] for field in FIELDS)
        try:
            if core["sender_value"](sender) != sender or sender != match[2]:
                raise ValueError()
            core["audience_value"](audience)
            if any(core["header_value"](value) != value for value in (thread, kind, priority, status, reference)):
                raise ValueError()
            stamp = match[1]
            timestamp = datetime.fromisoformat(stamp)
        except (ValueError, argparse.ArgumentTypeError):
            raise MigrationError(f"invalid routing or timestamp fields at {location}") from None
        parent = reference if core["is_manual_receipt"](kind, thread, audience, status) and reference != "-" else None
        operation = "post"
        if audit:
            if (parent, sender, stamp) != audit.groups() or priority != "normal" or body != f"{sender} {status} on {parent}":
                raise MigrationError(f"READ and receipt disagree at {location}")
            operation = status.lower()
        end += 1
        row = (message_id, operation, stamp, core["utc_hour"](timestamp), sender, audience, thread,
               kind, priority, status, reference, parent, body)
        yield Event(row, location, sha256(b"\n".join(lines[start:end]) + b"\n"))
        index = end


def placement_key(wall_hour, zone):
    try:
        local = datetime.strptime(wall_hour, "%Y-%m-%d-%H")
    except ValueError:
        raise MigrationError("invalid local placement hour") from None
    if local.strftime("%Y-%m-%d-%H") != wall_hour:
        raise MigrationError("placement hour must use YYYY-MM-DD-HH")
    candidates = set()
    for fold in (0, 1):
        instant = local.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        if instant.astimezone(zone).replace(tzinfo=None) == local:
            candidates.add(instant)
    if len(candidates) != 1 or next(iter(candidates)).minute or next(iter(candidates)).second:
        raise MigrationError(f"ambiguous or unsupported placement hour: {wall_hour}")
    return next(iter(candidates)).strftime("%Y-%m-%d-%H")


def placements(entries, zone_name, disposition):
    try:
        zone = ZoneInfo(zone_name)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise MigrationError("an explicit available IANA placement zone is required") from None
    drain_hour = disposition.get("drain_hour") if isinstance(disposition, dict) else None
    has_queue = any(entry["path"].startswith("queue/") for entry in entries)
    if has_queue != (drain_hour is not None):
        raise MigrationError("a nonempty queue requires exactly one pinned drain_hour disposition")
    if has_queue:
        drain_key = placement_key(drain_hour, zone)
        if datetime.now(zone).strftime("%Y-%m-%d-%H") != drain_hour:
            raise MigrationError("reviewed queue placement window is not current")
    result = {}
    previous = None
    for entry in entries:
        path = entry["path"]
        if path.startswith("queue/"):
            key = drain_key
        else:
            key = placement_key(HOUR.fullmatch(Path(path).name)[1], zone)
        if previous is not None and key < previous:
            raise MigrationError("placement hours disagree with legacy physical order")
        result[path] = key
        previous = key
    return result


def parse_history(content, core, placement):
    events = {}
    standalone = {}
    for label, raw in content:
        for event in parse_file(label, raw, core):
            if event.message_id in events:
                raise MigrationError(f"duplicate message ID at {event.location}")
            if event.row[1] == "seen":
                previous = standalone.setdefault(event.raw_hash, event.location)
                if previous != event.location:
                    raise MigrationError(f"duplicate standalone READ at {previous} and {event.location}")
            event.row = (*event.row[:3], placement[label], *event.row[4:])
            events[event.message_id] = event
    for event in events.values():
        if event.parent is None:
            continue
        original = events.get(event.parent)
        sender = event.row[4]
        event.anomaly = (original is None or original.parent is not None
                         or core["addressed_receipt_sender"](sender, core["audience_names"](original.row[5])) is None)
    return list(events.values())


def pinned_core(path, expected):
    source = checked_bytes(path, pin(expected))
    core = {"__name__": "pinned_currierforge"}
    exec(compile(source, "<pinned currierforge>", "exec"), core)
    return core


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def build_store(destination, core, records):
    parent = destination.parent.resolve(strict=True)
    if not destination.is_absolute() or parent / destination.name != destination or destination.exists():
        raise MigrationError("destination must be a canonical new directory")
    with tempfile.TemporaryDirectory(prefix=".currierforge-import-", dir=parent) as scratch:
        work = Path(scratch) / STORE_NAME
        with closing(sqlite3.connect(work, isolation_level=None)) as db:
            db.execute("PRAGMA synchronous=FULL")
            core["initialize_schema"](db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.executemany("""
                    INSERT INTO events (message_id, operation, timestamp, hour, sender, audience,
                                        thread, kind, priority, status, reference, parent, body)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (event.row for event in records))
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise MigrationError("staged database failed integrity check")
        work.chmod(0o600)
        digest = sha256(checked_bytes(work))
        destination.mkdir(mode=0o700)
        os.replace(work, destination / STORE_NAME)
        sync_directory(destination)
        sync_directory(parent)
    return digest


def cli(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("manifest", "import"):
        child = commands.add_parser(name, allow_abbrev=False)
        child.add_argument("--snapshot", type=Path, required=True)
        child.add_argument("--source", type=Path, required=True)
        child.add_argument("--source-sha256", required=True)
        child.add_argument("--legacy-sha256", required=True, help="reviewed legacy launcher SHA-256")
        if name == "manifest":
            child.add_argument("--placement-zone", required=True)
            child.add_argument("--disposition", type=Path)
            child.add_argument("--disposition-sha256")
        else:
            child.add_argument("--manifest", type=Path, required=True)
            child.add_argument("--manifest-sha256", required=True)
            child.add_argument("--destination", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv=None):
    args = cli(argv)
    try:
        root = source_dir(args.snapshot, private=True)
        core = pinned_core(args.source, args.source_sha256)
        legacy_pin = pin(args.legacy_sha256)
        entries, gaps, content = capture(root)
        if args.command == "manifest":
            if bool(args.disposition) != bool(args.disposition_sha256):
                raise MigrationError("disposition file and pin must be supplied together")
            disposition = pinned_json(args.disposition, args.disposition_sha256) if args.disposition else None
            zone = args.placement_zone
            manifest = None
        else:
            manifest = pinned_json(args.manifest, args.manifest_sha256)
            if (not isinstance(manifest, dict) or manifest.get("version") != 2
                    or manifest.get("core_sha256") != args.source_sha256
                    or manifest.get("legacy_sha256") != legacy_pin
                    or manifest.get("entries") != entries or "disposition" not in manifest):
                raise MigrationError("snapshot did not match the pinned manifest")
            disposition = manifest["disposition"]
            zone = manifest.get("placement_zone")
        placement = placements(entries, zone, disposition)
        if manifest is not None and placement != manifest.get("placement_hours"):
            raise MigrationError("computed placement hours did not match the pinned manifest")
        records = parse_history(content, core, placement)
        validate_disposition(disposition, gaps, records)
        if capture(root)[0] != entries:
            raise MigrationError("snapshot changed during validation")
        if args.command == "manifest":
            report = {"version": 2, "core_sha256": args.source_sha256, "legacy_sha256": legacy_pin,
                      "entries": entries, "placement_zone": zone, "placement_hours": placement,
                      "disposition": disposition, "disposition_sha256": args.disposition_sha256}
        else:
            placements(entries, zone, disposition)
            digest = build_store(args.destination, core, records)
            report = {"status": "built", "manifest_sha256": args.manifest_sha256, "core_sha256": args.source_sha256,
                      "database_sha256": digest, "records": len(records),
                      "archive_only": sum(record.anomaly for record in records),
                      "standalone_reads": sum(record.row[1] == "seen" for record in records)}
    except MigrationError as error:
        print(f"migrate: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, sqlite3.Error):
        print("migrate: snapshot, manifest, or destination unavailable or invalid", file=sys.stderr)
        return 1
    print(json.dumps(report, separators=(",", ":"), sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
