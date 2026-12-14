"""Fixture-only validators for the proposed offline v1 contract."""

import base64
import binascii
import json
import re
import subprocess
import unicodedata


ENVELOPE_BYTES = 1_048_576
PAGE_BYTES = 4_194_304
RETRY_SECONDS = 2_592_000
LABEL_BYTES = 64
AUDIENCE_MAX = 16
THREAD_BYTES = 512
ID_BYTES = 128
CURSOR_BYTES = 1024
MAX_POSITION = 9_007_199_254_740_991
ARGV_UTF16_UNITS = 8192
MESSAGE_FIELDS = {
    "v", "project", "sender", "to", "type", "thread", "priority",
    "status", "parent", "request_id", "body_b64",
}
RECEIPT_FIELDS = {"v", "project", "event", "recipient", "action"}
ENTRY_FIELDS = {"position", "delivery_id", "event_id", "kind", "payload"}
PAGE_FIELDS = {"v", "scope", "after", "entries", "cursor"}
CONFIRM_FIELDS = {"v", "scope", "through"}
ERROR_CODES = {"forbidden", "stale", "gap", "conflict", "invalid", "reconcile"}
DEFAULT_SCOPE = {"relay_id": "r1", "project": "A", "device": "right", "generation": 1}
RESERVED_LABELS = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)
}


def canonical(obj):
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate field")
        fields[key] = value
    return fields


def _decode(raw, fields, *, maximum=ENVELOPE_BYTES):
    if type(raw) is not bytes or len(raw) > maximum:
        raise ValueError("invalid wire size or input type")
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
        if type(obj) is not dict or set(obj) != fields or canonical(obj) != raw:
            raise ValueError("invalid fields or noncanonical JSON")
    except (UnicodeError, RecursionError) as exc:
        raise ValueError("invalid JSON encoding") from exc
    if type(obj["v"]) is not int or obj["v"] != 1:
        raise ValueError("unsupported version")
    return obj


def _text(value, maximum=ID_BYTES):
    return (type(value) is str and bool(value) and value == value.strip()
            and len(value) <= maximum
            and not any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
                        for char in value)
            and len(value.encode("utf-8")) <= maximum)


def _label(value):
    return (type(value) is str and len(value) <= LABEL_BYTES
            and re.fullmatch(r"[A-Z][A-Z0-9_-]*", value) is not None
            and value not in RESERVED_LABELS)


def _body_bytes(encoded):
    if type(encoded) is not str:
        raise ValueError("invalid body encoding")
    try:
        body = base64.b64decode(encoded, validate=True)
        body.decode("utf-8")
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid UTF-8 or base64 body") from exc
    if not body or base64.b64encode(body).decode("ascii") != encoded:
        raise ValueError("empty or noncanonical body")
    return body


def decode_envelope(raw: bytes) -> dict:
    event = _decode(raw, MESSAGE_FIELDS)
    if not (_label(event["project"]) and _label(event["sender"])
            and _text(event["thread"], THREAD_BYTES) and _text(event["request_id"])):
        raise ValueError("invalid message metadata")
    audience = event["to"]
    if (type(audience) is not list or not 1 <= len(audience) <= AUDIENCE_MAX
            or not all(_label(x) for x in audience)):
        raise ValueError("invalid audience")
    if len(set(audience)) != len(audience):
        raise ValueError("duplicate recipient")
    if (
        event["type"] not in ("TASK", "QUESTION", "ANSWER")
        or event["priority"] not in ("normal", "high")
        or event["status"] != "OPEN"
        or (event["parent"] is not None and not _text(event["parent"]))
        or (event["type"] == "QUESTION" and len(audience) != 1)
        or (event["type"] == "ANSWER") != (event["parent"] is not None)
    ):
        raise ValueError("invalid message metadata")
    _body_bytes(event["body_b64"])
    return event


def decode_receipt(raw: bytes) -> dict:
    receipt = _decode(raw, RECEIPT_FIELDS)
    if (
        not (_label(receipt["project"]) and _label(receipt["recipient"]) and _text(receipt["event"]))
        or receipt["action"] not in ("seen", "ACK", "DONE")
    ):
        raise ValueError("invalid receipt metadata")
    return receipt


def decode_error(raw: bytes) -> dict:
    record = _decode(raw, {"v", "error"})
    if type(record["error"]) is not str or record["error"] not in ERROR_CODES:
        raise ValueError("invalid error code")
    return record


def check_argv(argv) -> None:
    units = len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 + 1
    if units > ARGV_UTF16_UNITS:
        raise ValueError("command line exceeds UTF-16 limit")


def page_limit(value=50) -> int:
    if type(value) is not int or not 1 <= value <= 200:
        raise ValueError("invalid page count")
    return value


def _scope_values(scope):
    return [scope[key] for key in ("relay_id", "project", "device", "generation")]


def _scope(scope):
    scope = DEFAULT_SCOPE if scope is None else scope
    if (type(scope) is not dict or set(scope) != set(DEFAULT_SCOPE)
            or not _text(scope["relay_id"]) or not _label(scope["project"])
            or not _text(scope["device"]) or not _position(scope["generation"], minimum=1)):
        raise ValueError("invalid scope")
    return scope


def _cursor(scope, position):
    return base64.urlsafe_b64encode(canonical([*_scope_values(scope), position])).rstrip(b"=").decode()


def _position(value, *, minimum=0):
    return type(value) is int and minimum <= value <= MAX_POSITION


def cursor_position(token, *, scope=None):
    scope = _scope(scope)
    if (type(token) is not str or len(token) > CURSOR_BYTES
            or re.fullmatch(r"[A-Za-z0-9_-]+", token) is None):
        raise ValueError("invalid cursor")
    try:
        fields = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid cursor") from exc
    if (type(fields) is not list or len(fields) != 5 or not _position(fields[-1])
            or token != _cursor(scope, fields[-1])):
        raise ValueError("invalid or stale cursor")
    return fields[-1]


def page_bytes(entries, *, after=0, scope=None) -> bytes:
    scope = DEFAULT_SCOPE if scope is None else scope
    last = entries[-1]["position"] if entries else after
    return canonical({"v": 1, "scope": scope, "after": after, "entries": entries,
                      "cursor": _cursor(scope, last)})


def page_prefix(entries, limit=50, *, after=0, scope=None) -> list[dict]:
    count = page_limit(limit)
    scope = _scope(scope)
    if not _position(after):
        raise ValueError("invalid starting position")
    prefix = []
    empty_cursor = _cursor(scope, after)
    empty_size = len(page_bytes([], after=after, scope=scope))
    if empty_size > PAGE_BYTES:
        raise ValueError("empty delivery page exceeds byte limit")
    size = empty_size - len(empty_cursor)
    deliveries = set()
    events = set()
    for entry in entries:
        if len(prefix) == count:
            break
        position = after + len(prefix) + 1
        if (type(entry) is not dict or set(entry) != ENTRY_FIELDS
                or not _position(entry["position"]) or entry["position"] != position
                or not _text(entry["delivery_id"]) or not _text(entry["event_id"])
                or entry["delivery_id"] in deliveries or entry["event_id"] in events
                or entry["kind"] not in ("message", "receipt")):
            raise ValueError("invalid delivery entry")
        decode = decode_envelope if entry["kind"] == "message" else decode_receipt
        try:
            payload = decode(canonical(entry["payload"]))
            entry_bytes = len(canonical(entry))
        except (TypeError, UnicodeError, RecursionError) as exc:
            raise ValueError("invalid page event") from exc
        if payload["project"] != scope["project"]:
            raise ValueError("wrong delivery project")
        next_size = size + entry_bytes + bool(prefix)
        if next_size + len(_cursor(scope, position)) > PAGE_BYTES:
            if not prefix:
                raise ValueError("first delivery entry exceeds page byte limit")
            break
        prefix.append(entry)
        deliveries.add(entry["delivery_id"])
        events.add(entry["event_id"])
        size = next_size
    return prefix


def decode_page(raw: bytes, *, scope, after, limit=50) -> dict:
    record = _decode(raw, PAGE_FIELDS, maximum=PAGE_BYTES)
    if (type(record["scope"]) is not dict or _scope(record["scope"]) != _scope(scope)
            or not _position(after) or not _position(record["after"]) or record["after"] != after):
        raise ValueError("wrong delivery scope or start")
    entries = record["entries"]
    if (type(entries) is not list or len(entries) > page_limit(limit)
            or page_prefix(entries, limit, after=after, scope=scope) != entries
            or cursor_position(record["cursor"], scope=scope) != after + len(entries)):
        raise ValueError("invalid delivery page")
    return record


def _confirmation(record):
    if (type(record) is not dict or set(record) != CONFIRM_FIELDS
            or type(record["v"]) is not int or record["v"] != 1
            or type(record["scope"]) is not dict or not _position(record["through"], minimum=1)):
        raise ValueError("invalid confirmation")
    return _scope(record["scope"])


def decode_confirmation(raw: bytes) -> dict:
    record = _decode(raw, CONFIRM_FIELDS)
    _confirmation(record)
    return record


def confirm_result(record, *, scope, confirmed, applied, active=True) -> str:
    requested_scope = _confirmation(record)
    if (not _position(confirmed) or not _position(applied) or confirmed > applied
            or type(active) is not bool):
        raise ValueError("invalid confirmation state")
    expected_scope = _scope(scope)
    if not active:
        return "forbidden"
    if requested_scope != expected_scope:
        return "stale"
    if record["through"] <= confirmed:
        return "replay"
    if record["through"] > applied:
        return "gap"
    return "confirmed"


def request_key(event):
    return event["project"], event["sender"], event["request_id"]


def retry_result(original, candidate, *, confirmed_at, now) -> str:
    if request_key(original) != request_key(candidate):
        return "new"
    if type(now) is not int or (confirmed_at is not None and now < confirmed_at):
        return "reconcile"
    if confirmed_at is not None and now - confirmed_at > RETRY_SECONDS:
        return "stale"
    return "replay" if canonical(original) == canonical(candidate) else "conflict"


def route_result(event, principal, routes, *, parents=None):
    """Evaluate synthetic identities and directed edges without an auth service."""
    project, actor = principal
    if project not in routes["devices"] or (event["project"], event["sender"]) != (project, actor):
        return "forbidden"
    if "@ALL" in event["to"]:
        return "broadcast"
    devices = routes["devices"][project]
    if actor not in devices:
        return "forbidden"
    for recipient in event["to"]:
        count = len(devices.get(recipient, []))
        if count == 0:
            return "unknown_route"
        if count != 1:
            return "ambiguous_route"
    if event["type"] == "ANSWER":
        parent = (parents or {}).get((project, event["parent"]))
        if (
            event["parent"] is None
            or parent is None
            or parent["project"] != project
            or actor not in parent["to"]
            or event["to"] != [parent["sender"]]
            or parent["type"] not in ("TASK", "QUESTION")
            or (parent["type"] == "QUESTION" and len(parent["to"]) != 1)
            or event["thread"] != parent["thread"]
        ):
            return "forbidden"
    elif event["parent"] is not None or any(
        [actor, recipient, event["type"]] not in routes["edges"][project]
        for recipient in event["to"]
    ):
        return "forbidden"
    return "accepted"


def registered_principal(registration, routes):
    project, device, actor = registration
    if device in routes["devices"].get(project, {}).get(actor, []):
        return project, actor
    return None
