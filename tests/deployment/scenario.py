"""Run the offline A0 or A1 scenario with disposable local data."""

import ast
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from .contract import (
    DEFAULT_SCOPE, ENVELOPE_BYTES, MAX_POSITION, PAGE_BYTES, RETRY_SECONDS,
    canonical, check_argv, confirm_result, cursor_position,
    decode_envelope, decode_error, decode_receipt, page_bytes, page_limit, page_prefix,
    registered_principal, request_key, retry_result, route_result,
)


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).with_name("fixtures") / "v1.json"
CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


class Difference(Exception):
    """The scenario observed behavior that differs from the fixture."""


def require(condition, label):
    if not condition:
        raise Difference(label)


def rejects(function, *args):
    try:
        function(*args)
    except ValueError:
        return True
    return False


def _cli(store, *args, expected=0):
    argv = [sys.executable, "-IB", str(ROOT / "currierforge.py"), *args]
    check_argv(argv)
    scratch = str(store.parent)
    env = {"BUS_DIR": str(store), "TMPDIR": scratch, "TMP": scratch, "TEMP": scratch}
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    result = subprocess.run(
        argv, cwd=ROOT, env=env,
        stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
        creationflags=CREATE_NO_WINDOW,
    )
    require(result.returncode == expected, "local_" + args[0])
    return result.stdout


def _id(raw):
    require(raw.isascii() and raw.startswith(b"MSG-") and raw.count(b"\n") == 1
            and raw.endswith(b"\n"), "local_post_id")
    return raw[:-1].decode("utf-8")


def _read_page(store, *args):
    try:
        page = json.loads(_cli(store, *args))
    except ValueError as exc:
        raise Difference("local_page_json") from exc
    require(isinstance(page, dict) and isinstance(page.get("events"), list)
            and isinstance(page.get("position"), str), "local_page_shape")
    return page


def _framed_body(raw, message_id, task, body):
    body_lines = body.count(b"\n") + 1
    header = (
        f'### {message_id}\nFROM: {task["sender"]}\nTO: {",".join(task["to"])}\n'
        f'THREAD: {task["thread"]}\nTYPE: {task["type"]}\nPRIORITY: {task["priority"]}\n'
        f'STATUS: {task["status"]}\nRE: -\nBODY-LINES: {body_lines}\n---\n'
    ).encode("utf-8")
    return raw == header + body + b"\n===\n"


def _post_args(event, body_file):
    return (
        "post", f'--from={event["sender"]}', f'--to={",".join(event["to"])}',
        f'--thread={event["thread"]}', f'--request-id={event["request_id"]}',
        f'--prio={event["priority"]}', f'--status={event["status"]}', f'--type={event["type"]}',
        "--body-file", str(body_file),
    )


def _local_stores(root, task, body, observed):
    left = root / "left"
    right = root / "right"
    left.mkdir(mode=0o700)
    right.mkdir(mode=0o700)
    body_file = root / "task.txt"
    body_file.write_bytes(body)

    def control(store, label):
        source = store / "control body.txt"
        source.write_bytes(label.encode("utf-8"))
        return _id(_cli(store, "post", "--from", "LEAD", "--to", "BUILDER",
                        "--thread", label, "--body-file", str(source)))

    left_control = control(left, "left-control")
    right_control = control(right, "right-control")
    to_builder = ("--to", "BUILDER")
    read_all = ("read", *to_builder, "--all-hours", "--raw")
    read_left, read_right = _cli(left, *read_all), _cli(right, *read_all)
    observed["controls_isolated"] = (
        left_control != right_control
        and left_control.encode() in read_left and right_control.encode() not in read_left
        and right_control.encode() in read_right and left_control.encode() not in read_right
        and _cli(left, "fetch", right_control, *to_builder, expected=1) == b""
        and _cli(right, "fetch", left_control, *to_builder, expected=1) == b""
    )
    require(observed["controls_isolated"], "control_isolation")

    post = _post_args(task, body_file)
    task_id = _id(_cli(left, *post))
    read_task = (*read_all, "--open", "--thread", task["thread"], "--type", "TASK")
    observed["raw_read_exact"] = _framed_body(_cli(left, *read_task), task_id, task, body)
    require(observed["raw_read_exact"], "raw_read_exact")
    observed["task_isolated"] = (
        _cli(right, *read_task) == b""
        and _cli(right, "fetch", task_id, *to_builder, expected=1) == b""
    )
    require(observed["task_isolated"], "task_isolation")

    observed["retry_same_id"] = _id(_cli(left, *post)) == task_id
    require(observed["retry_same_id"], "retry_same_id")
    inbox = ("inbox", *to_builder, "--limit", "1")
    first = _read_page(left, *inbox)
    require(len(first["events"]) == 1 and isinstance(first["events"][0], dict)
            and first["events"][0].get("id") == left_control, "first_page")
    second = _read_page(left, *inbox, "--after", first["position"])
    require(second["events"] == [{
        "id": task_id, "op": "post", "from": task["sender"], "thread": task["thread"],
        "type": "TASK", "status": "OPEN",
    }], "task_metadata")
    observed["inbox_order"] = ["left_control", "task"]
    observed["retry_single_event"] = _cli(left, *inbox, "--after", second["position"]) == b""
    require(observed["retry_single_event"], "retry_single_event")
    observed["raw_fetch_exact"] = _framed_body(
        _cli(left, "fetch", second["events"][0]["id"], *to_builder, "--raw"),
        task_id, task, body,
    )
    require(observed["raw_fetch_exact"], "raw_fetch_exact")
    observed["body_sha256"] = hashlib.sha256(body).hexdigest()


def _portable_headers(root, task, fixture, observed):
    source = (ROOT / "examples" / "debian-adapter" / "cf_bus.py").read_text(encoding="utf-8")
    syntax = ast.parse(source)
    pattern, = [
        node.value.args[0].value for node in syntax.body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "BOT"
    ]
    event = decode_envelope(canonical({**task, **fixture["portable_headers"]}))
    labels = [event["project"], event["sender"], *event["to"]]
    observed["debian_labels_match"] = all(re.fullmatch(pattern, label) for label in labels)
    require(observed["debian_labels_match"], "debian_label_grammar")

    store = root / "left"
    cli_args = _post_args(event, root / "task.txt")
    message_id = _id(_cli(store, *cli_args))
    decoded_body = base64.b64decode(event["body_b64"])
    observed["portable_headers_exact"] = (
        _id(_cli(store, *cli_args)) == message_id and all(
            _framed_body(_cli(store, "fetch", message_id, "--to", label, "--raw"),
                         message_id, event, decoded_body)
            for label in event["to"]
        )
    )
    require(observed["portable_headers_exact"], "portable_header_roundtrip")


def _max_local_envelope(root, task, observed):
    event = _sized_task(task, ENVELOPE_BYTES, "max-envelope")
    raw = canonical(event)
    require(len(raw) == ENVELOPE_BYTES and decode_envelope(raw) == event, "max_envelope_wire")
    body = base64.b64decode(event["body_b64"])
    body_file = root / "maximum body.txt"
    body_file.write_bytes(body)
    store = root / "left"
    message_id = _id(_cli(store, *_post_args(event, body_file)))
    output = _cli(store, "fetch", message_id, "--to", event["to"][0], "--raw")
    observed["max_envelope_exact"] = body.startswith(b"\xef\xbb\xbf") and _framed_body(
        output, message_id, event, body,
    )
    require(observed["max_envelope_exact"], "max_envelope_exact")
    observed["max_envelope_body_sha256"] = hashlib.sha256(body).hexdigest()


def _wire_vectors(fixture, messages, observed):
    task = messages["task"]
    raw = canonical(task)
    observed["envelopes"] = sum(decode_envelope(canonical(event)) == event
                                for event in messages.values())
    require(observed["envelopes"] == len(messages), "valid_envelopes")
    receipts = fixture["receipts"]
    require(all(decode_receipt(canonical(row)) == row for row in receipts.values()),
            "receipt_envelopes")
    require(all(rejects(decode_envelope, canonical(row)) for row in receipts.values()),
            "separate_receipt_schema")

    unicode_task = {**task, "thread": "café"}
    wire = {
        "duplicate_field": b'{"v":1,' + raw[1:],
        "invalid_utf8": b"\xff" + raw,
        "noncanonical_order": json.dumps(task, separators=(",", ":")).encode(),
        "trailing_newline": raw + b"\n",
        "missing_field": canonical({key: value for key, value in task.items() if key != "thread"}),
        "escaped_unicode": canonical(unicode_task).replace("é".encode(), b"\\u00e9"),
        "json_bom": b"\xef\xbb\xbf" + raw,
    }
    bad = [canonical({**task, **changes}) for _, changes in fixture["errors"]["fields"]]
    bad.extend(wire[name] for name in fixture["errors"]["wire"])
    observed["rejected_message_vectors"] = sum(rejects(decode_envelope, value) for value in bad)
    require(observed["rejected_message_vectors"] == len(bad), "invalid_envelopes")
    bad_receipts = [canonical({**receipts["seen"], **changes})
                    for _, changes in fixture["errors"]["receipts"]]
    observed["rejected_receipt_vectors"] = sum(
        rejects(decode_receipt, value) for value in bad_receipts
    )
    require(observed["rejected_receipt_vectors"] == len(bad_receipts), "invalid_receipts")


def _wire_field_limits(task, receipt, observed):
    labels = [f"R{index:02}" + "X" * 61 for index in range(16)]
    accepted = {**task, "project": "P" * 64, "sender": "S" * 64, "to": labels,
                "thread": "é" * 254 + "😀", "request_id": "é" * 64}
    require(decode_envelope(canonical(accepted)) == accepted, "maximum_message_fields")
    answer = {**accepted, "type": "ANSWER", "parent": "é" * 64}
    require(decode_envelope(canonical(answer)) == answer, "maximum_parent_field")
    receipt = {**receipt, "event": "😀" * 32}
    require(decode_receipt(canonical(receipt)) == receipt, "maximum_receipt_event")
    changes = {"project": "P" * 65, "sender": "S" * 65, "to": [*labels, "EXTRA"],
               "thread": accepted["thread"] + "x", "request_id": accepted["request_id"] + "x"}
    for field, value in changes.items():
        require(rejects(decode_envelope, canonical({**accepted, field: value})), "message_field_cap")
    require(rejects(decode_envelope, canonical({**answer, "parent": answer["parent"] + "x"})),
            "parent_field_cap")
    require(rejects(decode_receipt, canonical({**receipt, "event": receipt["event"] + "x"})),
            "receipt_event_cap")

    nfc = {**task, "thread": "café 😀"}
    nfd = {**task, "thread": "cafe\u0301 😀"}
    require(canonical(nfc) != canonical(nfd), "unicode_spelling_bytes")
    require(all(decode_envelope(canonical(event)) == event for event in (nfc, nfd)),
            "unicode_spelling_roundtrip")
    observed["unicode_spelling_retry"] = retry_result(nfc, nfd, confirmed_at=None, now=0)
    require(observed["unicode_spelling_retry"] == "conflict", "unicode_spelling_identity")

    argv = ["python", "path with spaces", "😀"]
    # 7 units for python plus space, 19 for the quoted path plus space, 2 for the
    # emoji, one separating space, and one terminating NUL.
    padding = "x" * (8192 - 30)
    check_argv([*argv, padding])
    require(rejects(check_argv, [*argv, padding + "x"]), "argv_utf16_cap")
    observed["argv_boundary"] = [8192, 8193]


def _sized_task(task, target_bytes, request_id):
    event = {**task, "request_id": request_id, "body_b64": ""}
    groups, padding = divmod(target_bytes - len(canonical(event)), 4)
    initial = b"\xef\xbb\xbf" + base64.b64decode(task["body_b64"]).removesuffix(b"\n")
    middle = b"x" * (3 * groups - len(initial) - 1)
    return {**event, "thread": event["thread"] + "x" * padding,
            "body_b64": base64.b64encode(initial + middle + b"\n").decode("ascii")}


def _delivery(payload, position, *, event_id=None, kind="message"):
    return {"position": position, "delivery_id": f"d{position}",
            "event_id": f"e{position}" if event_id is None else event_id,
            "kind": kind, "payload": payload}


def _page_vectors(vectors, observed):
    observed["page_vectors"] = []
    for name, response in vectors.items():
        scope, after, entries = response["scope"], response["after"], response["entries"]
        wire = page_bytes(entries, after=after, scope=scope)
        require(wire == canonical(response), "page_vector_wire")
        require(page_prefix(entries, after=after, scope=scope) == entries, "page_vector_entries")
        end = cursor_position(response["cursor"], scope=scope)
        require(end == after + len(entries), "page_vector_cursor")
        for field in ("relay_id", "project", "device", "generation"):
            alternate = {**scope, field: 2 if field == "generation" else "OTHER"}
            try:
                cursor_position(response["cursor"], scope=alternate)
            except ValueError:
                continue
            raise Difference("cursor_scope")
        require(rejects(cursor_position, response["cursor"] + "="), "noncanonical_cursor")
        observed["page_vectors"].append([name, len(entries), after, end])

    mixed = vectors["mixed"]
    entries, scope, after = mixed["entries"], mixed["scope"], mixed["after"]
    first = page_prefix(entries, limit=1, after=after, scope=scope)
    position = cursor_position(json.loads(page_bytes(first, after=after, scope=scope))["cursor"],
                               scope=scope)
    successor = page_prefix(entries[1:], after=position, scope=scope)
    require(position == 9 and first + successor == entries, "mixed_page_successor")

    entry = vectors["full"]["entries"][0]
    invalid = [
        [{**entry, "position": True}],
        [{**entry, "position": 2}],
        [entry, {**entry, "position": 2, "delivery_id": "d2"}],
        [entry, {**entry, "position": 2, "event_id": "e2"}],
        [{**entry, "payload": {**entry["payload"], "project": "B"}}],
        [{**entry, "kind": "receipt"}],
    ]
    observed["rejected_delivery_vectors"] = sum(rejects(page_prefix, page) for page in invalid)
    require(observed["rejected_delivery_vectors"] == len(invalid), "invalid_delivery_entries")

    for field in ("delivery_id", "event_id"):
        require(rejects(page_prefix, [{**entry, field: "é" * 64 + "x"}]), "entry_id_cap")
    for changes in ({"relay_id": "x" * 129}, {"device": "é" * 65}, {"generation": True},
                    {"generation": 0}, {"generation": MAX_POSITION + 1}):
        require(rejects(lambda: page_prefix([], scope={**DEFAULT_SCOPE, **changes})), "scope_cap")
    for after in (-1, True, MAX_POSITION + 1):
        require(rejects(lambda: page_prefix([], after=after)), "starting_position_cap")
    require(rejects(lambda: page_prefix([{**entry, "position": MAX_POSITION + 1}],
                                        after=MAX_POSITION)), "position_cap")
    require(rejects(cursor_position, "A" * 1025), "cursor_cap")


def _limits(task, vectors, observed):
    observed["envelope_boundaries"] = []
    for size, expected in vectors["envelope"]:
        raw = canonical(_sized_task(task, size, "boundary"))
        require(len(raw) == size, "envelope_vector_size")
        actual = "reject" if rejects(decode_envelope, raw) else "accept"
        observed["envelope_boundaries"].append([len(raw), actual])
        require(actual == expected, "envelope_limit")

    small = [_delivery({**task, "request_id": f"small-{position}"}, position)
             for position in range(1, 202)]
    observed["page_counts"] = []
    for limit, expected in vectors["counts"]:
        if limit is None:
            actual = len(page_prefix(small))
        elif rejects(page_limit, limit):
            actual = None
        else:
            actual = len(page_prefix(small, limit))
        observed["page_counts"].append([limit, actual])
        require(actual == expected, "page_count_limit")
    require(rejects(page_prefix, [_delivery({**task, "v": True}, 1)]), "invalid_first_event")
    require(rejects(page_prefix, [_delivery(_sized_task(task, ENVELOPE_BYTES + 1, "oversize"), 1)]),
            "oversize_first_event")

    after = 96
    first = [_delivery(_sized_task(task, ENVELOPE_BYTES, f"large-{position}"), position)
             for position in range(after + 1, after + 4)]
    last_template = _delivery(task, after + 4)
    current_size = len(page_bytes([*first, last_template], after=after))
    observed["page_boundaries"] = []
    for size, expected in vectors["page"]:
        payload_size = size - current_size + len(canonical(task))
        last = {**last_template, "payload": _sized_task(task, payload_size, "last")}
        events = [*first, last]
        encoded_size = len(page_bytes(events, after=after))
        require(encoded_size == size, "page_vector_size")
        tail = [*events, _delivery(task, after + 5)]
        prefix = page_prefix(tail, after=after)
        next_after = after + len(prefix)
        next_page = page_prefix(tail[len(prefix):], after=next_after)
        require(len(prefix) == expected and prefix + next_page == tail
                and len(page_bytes(prefix, after=after)) <= PAGE_BYTES
                and len(page_bytes(next_page, after=next_after)) <= PAGE_BYTES, "page_byte_limit")
        observed["page_boundaries"].append([encoded_size, len(prefix)])

    scope = {"relay_id": "\\" * 128, "project": "P" * 64, "device": '"' * 128,
             "generation": MAX_POSITION}
    largest_metadata = {**task, "project": scope["project"], "sender": "S" * 64,
                        "to": [f"R{index:02}" + "X" * 61 for index in range(16)],
                        "thread": "é" * 254 + "x"}
    payload = _sized_task(largest_metadata, ENVELOPE_BYTES, "r" * 128)
    biggest = {**_delivery(payload, MAX_POSITION), "delivery_id": "\\" * 128, "event_id": '"' * 128}
    full = page_prefix([biggest], after=MAX_POSITION - 1, scope=scope)
    wire = page_bytes(full, after=MAX_POSITION - 1, scope=scope)
    require(full == [biggest] and len(canonical(payload)) == ENVELOPE_BYTES
            and len(wire) <= PAGE_BYTES
            and cursor_position(json.loads(wire)["cursor"], scope=scope) == MAX_POSITION,
            "maximum_single_entry")
    observed["max_single_page_bytes"] = len(wire)


def _confirm_vectors(fixture, observed):
    observed["confirm_verdicts"] = []
    for vector in fixture["confirmations"]:
        record = vector["record"]
        wire = canonical(record)
        if "wire" in vector:
            require(wire == vector["wire"].encode(), "confirmation_wire")
        try:
            result = confirm_result(record, scope=DEFAULT_SCOPE, confirmed=vector["confirmed"],
                                    applied=vector["applied"], active=vector["active"])
        except ValueError:
            result = "invalid"
        observed["confirm_verdicts"].append(result)
        require(result == vector["expected"], "confirmation_vector")

    errors = fixture["errors"]["responses"]
    require(all(decode_error(canonical(error)) == error for error in errors), "error_vectors")
    require(rejects(decode_error, canonical({**errors[0], "payload": "synthetic"}))
            and rejects(decode_error, canonical({"v": 1, "error": "details"})), "error_privacy")
    observed["error_responses"] = len(errors)


def _retention(task, vectors, observed):
    variants = {
        "same": task, "different_body": {**task, "body_b64": "eA=="},
        "different_project": {**task, "project": "B"},
        "different_sender": {**task, "sender": "PEER"},
        "different_request": {**task, "request_id": "another"},
    }
    observed["retry_boundaries"] = []
    for confirmed_at, now, variation, expected in vectors["retention"]:
        actual = retry_result(task, variants[variation], confirmed_at=confirmed_at, now=now)
        observed["retry_boundaries"].append([confirmed_at, now, variation, actual])
        require(actual == expected, "retention_boundary")

    changes = {"to": ["PEER"], "type": "QUESTION", "thread": "other",
               "priority": "high", "body_b64": "eA=="}
    for field, value in changes.items():
        candidate = decode_envelope(canonical({**task, field: value}))
        require(retry_result(task, candidate, confirmed_at=0, now=0) == "conflict",
                "changed_immutable_field")

    child = {**task, "type": "ANSWER", "parent": "first"}
    other_parent = decode_envelope(canonical({**child, "parent": "second"}))
    require(retry_result(child, other_parent, confirmed_at=0, now=0) == "conflict",
            "changed_parent")

    # Compact only expired identities. Pending and in-window keys retain their full envelopes.
    saved = [(task, None), (variants["different_body"] | {"request_id": "recent"}, RETRY_SECONDS),
             (variants["different_request"], 0)]
    cutoff = RETRY_SECONDS + 1
    active = [[event, confirmed_at] for event, confirmed_at in saved
              if retry_result(event, event, confirmed_at=confirmed_at, now=cutoff) == "replay"]
    retired = [list(request_key(event)) for event, _ in saved
               if all(request_key(kept) != request_key(event) for kept, _ in active)]
    restored = json.loads(canonical({"active": active, "retired": retired}))
    observed["retired_key_after_restore"] = _restored_retry(
        restored, variants["different_request"], now=2 * RETRY_SECONDS,
    )
    require(observed["retired_key_after_restore"] == "stale", "retired_key_after_restore")
    require(_restored_retry(restored, task, now=2 * RETRY_SECONDS) == "replay",
            "pending_key_after_restore")
    require(_restored_retry(restored, saved[1][0], now=2 * RETRY_SECONDS) == "replay",
            "retained_key_after_restore")
    observed["restore_boundaries"] = []
    for age, evidence, expected in vectors["restore"]:
        if (age > RETRY_SECONDS or evidence["history"] != "intact"
                or not evidence["original_key"] or not evidence["mapping"]):
            result = "reconcile"
        else:
            result = "replay_pending" if evidence["rolled_back"] else "resume"
        observed["restore_boundaries"].append([age, evidence, result])
        require(result == expected, "restore_boundary")


def _restored_retry(snapshot, candidate, *, now):
    key = request_key(candidate)
    if list(key) in snapshot["retired"]:
        return "stale"
    for original, confirmed_at in snapshot["active"]:
        if key == request_key(original):
            return retry_result(original, candidate, confirmed_at=confirmed_at, now=now)
    return "new"


class FixtureRun:
    """Run scripted steps in memory using symbolic event and local identities."""

    def __init__(self, messages, receipts, routes):
        self.messages = messages
        self.receipts = receipts
        self.routes = routes
        self.state = {
            "events": [], "queues": {}, "confirmed": {}, "local": {}, "applied": {},
            "receipt_ids": [], "confirmed_at": {}, "generation": 1, "saved_cursors": {},
            "registrations": dict(routes["registrations"]), "assignments": {},
            "inbound_receipts": [],
        }

    def restart(self):
        self.state = json.loads(canonical(self.state))
        return "restored"

    def principal(self, actor):
        registration = self.state["registrations"].get(actor)
        if (registration and registration[2] == actor
                and registration == self.routes["registrations"].get(actor)):
            return registered_principal(registration, self.routes)
        return None

    def active_assignment(self, actor, name):
        principal = self.principal(actor)
        if principal is None:
            return False
        event = self.messages.get(name) or self.receipts.get(name)
        if event is not None and event["project"] != principal[0]:
            return False
        assigned = self.state["assignments"].get(actor, {}).get(name)
        device = self.state["registrations"][actor][1]
        if name in self.state["queues"].get(actor, []):
            return assigned == device
        return assigned is None or assigned == device

    def enqueue(self, actor, name):
        project = (self.messages.get(name) or self.receipts[name])["project"]
        device, = self.routes["devices"][project][actor]
        self.state["queues"].setdefault(actor, []).append(name)
        self.state["assignments"].setdefault(actor, {})[name] = device

    def queue(self, actor, name):
        event = self.messages[name]
        parents = {(self.messages[key]["project"], key): self.messages[key]
                   for key in self.state["events"]}
        principal = self.principal(actor)
        route = route_result(event, principal, self.routes, parents=parents) if principal else "forbidden"
        if route != "accepted":
            return route
        local = self.state["local"].get(actor, {})
        parent = event["parent"]
        if parent is not None:
            if not self.active_assignment(actor, parent):
                return "forbidden"
            if parent not in local:
                return "missing_parent"
        if name in self.state["events"]:
            return "replay"
        self.state["events"].append(name)
        self.state["local"].setdefault(actor, {})[name] = self._local_message(actor, name)
        for recipient in event["to"]:
            self.enqueue(recipient, name)
        return "queued"

    def _local_message(self, actor, name):
        parent = self.messages[name]["parent"]
        local = self.state["local"].get(actor, {})
        return {"id": f"{actor}:{name}", "parent": local[parent]["id"] if parent else None}

    def _delivery_scope(self, actor):
        if self.principal(actor) is None:
            raise PermissionError("forbidden")
        project, device, _ = self.state["registrations"][actor]
        return {**DEFAULT_SCOPE, "project": project, "device": device,
                "generation": self.state["generation"]}

    def page(self, actor):
        scope = self._delivery_scope(actor)
        after = self.state["confirmed"].get(actor, 0)
        queue = self.state["queues"].get(actor, [])
        # Check the ordered pending entries before constructing a response. Stop
        # at the first page's count limit without passing a denied predecessor.
        pending = queue[after:after + page_limit()]
        if not all(self.active_assignment(actor, name) for name in pending):
            raise PermissionError("forbidden")
        entries = [
            _delivery(self.messages[name], position, event_id=name) if name in self.messages
            else _delivery(self.receipts[name], position, event_id=name, kind="receipt")
            for position, name in enumerate(pending, start=after + 1)
        ]
        return scope, after, page_prefix(entries, after=after, scope=scope)

    def save_cursor(self, actor):
        scope, after, entries = self.page(actor)
        response = json.loads(page_bytes(entries[:1], after=after, scope=scope))
        self.state["saved_cursors"][actor] = response["cursor"]
        return "saved"

    def reset_generation(self, actor):
        _, after, before = self.page(actor)
        self.state["generation"] += 1
        _, resumed, entries = self.page(actor)
        require(entries == before and after == resumed, "stable_delivery_identity")
        return "reset"

    def check_saved_cursor(self, actor):
        scope, after, _ = self.page(actor)
        try:
            cursor_position(self.state["saved_cursors"][actor], scope=scope)
        except ValueError:
            require(self.state["confirmed"].get(actor, 0) == after, "safe_confirmed_position")
            return "stale_cursor"
        return "current_cursor"

    def deliver(self, actor, name):
        if not self.active_assignment(actor, name):
            return "forbidden"
        try:
            scope, after, entries = self.page(actor)
        except PermissionError:
            return "forbidden"
        next_name = entries[0]["event_id"] if entries else None
        if name != next_name:
            return "gap"
        if next_name is None:
            empty = json.loads(page_bytes([], after=after, scope=scope))
            require(cursor_position(empty["cursor"], scope=scope) == after, "empty_cursor")
            return "empty"
        local = self.state["local"].get(actor, {})
        if name in local:
            return "replay"
        if name in self.receipts:
            target = self.receipts[name]["event"]
            if target not in local:
                return "missing_parent"
            if name not in self.state["inbound_receipts"]:
                self.state["inbound_receipts"].append(name)
            self.state["local"][actor][name] = {"id": f"{actor}:{name}", "parent": local[target]["id"]}
            self.state["applied"].setdefault(target, []).append(name)
            return "receipt_applied"
        parent = self.messages[name]["parent"]
        if parent is not None and not self.active_assignment(actor, parent):
            return "forbidden"
        if parent is not None and parent not in local:
            return "missing_parent"
        self.state["local"].setdefault(actor, {})[name] = self._local_message(actor, name)
        return "linked" if parent else "inserted"

    def confirm(self, actor, name, now):
        if not self.active_assignment(actor, name):
            return "forbidden"
        queue = self.state["queues"].get(actor, [])
        position = self.state["confirmed"].get(actor, 0)
        if name not in queue:
            return "gap"
        through = queue.index(name) + 1
        if not all(self.active_assignment(actor, pending) for pending in queue[position:through]):
            return "forbidden"
        applied = position
        local = self.state["local"].get(actor, {})
        for pending in queue[position:]:
            if pending not in local or not self.active_assignment(actor, pending):
                break
            applied += 1
        scope = self._delivery_scope(actor)
        result = confirm_result({"v": 1, "scope": scope, "through": through},
                                scope=scope, confirmed=position, applied=applied)
        if result == "confirmed":
            self.state["confirmed"][actor] = through
            for confirmed_name in queue[position:through]:
                event = self.messages.get(confirmed_name)
                if event and all(
                    confirmed_name in self.state["queues"][recipient][:self.state["confirmed"].get(recipient, 0)]
                    for recipient in event["to"]
                ):
                    self.state["confirmed_at"][confirmed_name] = now
        return result

    def receipt(self, actor, name):
        receipt = self.receipts[name]
        target = receipt["event"]
        event = self.messages[target]
        principal = self.principal(actor)
        if (not _receipt_allowed(receipt, event, principal)
                or not self.active_assignment(actor, target)
                or target not in self.state["local"].get(actor, {})):
            return "forbidden"
        identity = [receipt[key] for key in ("project", "event", "recipient", "action")]
        if identity in self.state["receipt_ids"]:
            return "replay"
        self.state["receipt_ids"].append(identity)
        self.enqueue(event["sender"], name)
        return "recorded"

    def receipt_export(self, name):
        return "suppressed" if name in self.state["inbound_receipts"] else "local"

    def pending(self, name):
        done = {self.receipts[key]["recipient"] for key in self.state["applied"].get(name, [])
                if self.receipts[key]["action"] == "DONE"}
        return [recipient for recipient in self.messages[name]["to"] if recipient not in done]

    def retention(self, name, now):
        event = self.messages[name]
        return retry_result(event, event, confirmed_at=self.state["confirmed_at"].get(name), now=now)


def _receipt_allowed(receipt, event, principal):
    return (principal == (receipt["project"], receipt["recipient"])
            and event["project"] == receipt["project"] and receipt["recipient"] in event["to"])


def _authority_checks(fixture, messages, observed):
    def fresh():
        return FixtureRun(messages, fixture["receipts"], json.loads(canonical(fixture["routing"])))

    def ready():
        run = fresh()
        require(run.queue("LEAD", "task") == "queued"
                and run.deliver("BUILDER", "task") == "inserted", "authority_setup")
        return run

    def pull(run):
        try:
            run.page("BUILDER")
        except PermissionError as exc:
            require(exc.args == ("forbidden",), "pull_denial_response")
            return "forbidden"
        return "returned"

    run = fresh()
    run.routes["edges"]["A"].remove(["LEAD", "PEER", "TASK"])
    before = canonical(run.state)
    outcome = {"atomic_fanout": run.queue("LEAD", "multi_task")}
    require(canonical(run.state) == before, "atomic_fanout")

    for change, registration in (
        ("revoked", None), ("reassigned", ["A", "right-next", "BUILDER"]),
        ("cross_project", ["B", "other-right", "BUILDER"]), ("wrong_actor", ["A", "left", "LEAD"]),
    ):
        run = ready()
        if registration is None:
            del run.state["registrations"]["BUILDER"]
        else:
            if change == "reassigned":
                run.routes["devices"]["A"]["BUILDER"] = ["right-next"]
            run.state["registrations"]["BUILDER"] = registration
        before = canonical(run.state)
        outcome[change] = [pull(run), run.deliver("BUILDER", "task"),
                           run.confirm("BUILDER", "task", 1), run.queue("BUILDER", "answer")]
        require(canonical(run.state) == before, "inactive_assignment_state")

    for denied, requested, label in (
        ("task", "next_task", "revoked_predecessor"), ("next_task", "task", "denied_page_tail"),
    ):
        run = ready()
        require(run.queue("LEAD", "next_task") == "queued", "pending_pair_setup")
        del run.state["assignments"]["BUILDER"][denied]
        before = canonical(run.state)
        outcome[label] = [pull(run), run.deliver("BUILDER", requested)]
        if label == "revoked_predecessor":
            outcome[label].append(run.confirm("BUILDER", requested, 1))
        require(canonical(run.state) == before, "pending_pair_safe_position")

    for issue in ("missing_parent", "forbidden_parent"):
        run = ready()
        require(run.queue("BUILDER", "answer") == "queued", "parent_setup")
        if issue == "missing_parent":
            del run.state["local"]["LEAD"]["task"]
        else:
            run.state["assignments"]["LEAD"] = {"task": "former-left", "answer": "left"}
        outcome[issue] = [run.deliver("LEAD", "answer"), run.confirm("LEAD", "answer", 1),
                          run.state["confirmed"].get("LEAD", 0)]

    run = fresh()
    require(run.queue("LEAD", "multi_task") == "queued"
            and run.deliver("BUILDER", "multi_task") == "inserted"
            and run.receipt("BUILDER", "seen") == "recorded", "receipt_intent_setup")
    classification = [run.receipt_export("seen")]
    run.state["inbound_receipts"].append("seen")
    run.restart()
    classification.extend([run.receipt_export("seen"), run.deliver("LEAD", "seen"),
                           run.receipt_export("seen")])
    require(run.state["queues"]["LEAD"] == ["seen"], "receipt_intent_no_echo")
    outcome["receipt_intent"] = classification
    observed["authority_and_provenance"] = outcome
    require(outcome == fixture["authority"], "authority_vectors")


def _simulated_flow(fixture, messages, observed):
    routes = fixture["routing"]
    parents = {("A", key): event for key, event in messages.items()}
    parents["B", "foreign_task"] = {**messages["task"], "project": "B"}
    observed["route_verdicts"] = []
    syntactic_cases = [(row, True) for row in routes["cases"]]
    defense_cases = [(row, False) for row in routes["route_defense"]]
    for (name, principal, changes, expected), validate in syntactic_cases + defense_cases:
        event = {**messages[name], **changes}
        if validate:
            event = decode_envelope(canonical(event))
        verdict = route_result(event, principal, routes, parents=parents)
        observed["route_verdicts"].append(verdict)
        require(verdict == expected, "route_vector")
    receipts = fixture["receipts"]
    observed["binding_verdicts"] = []
    for registration, name, expected in routes["binding_cases"]:
        principal = registered_principal(registration, routes)
        verdict = "forbidden"
        if principal is not None and name in messages:
            verdict = route_result(messages[name], principal, routes, parents=parents)
        elif name in receipts and _receipt_allowed(receipts[name], messages[receipts[name]["event"]], principal):
            verdict = "accepted"
        observed["binding_verdicts"].append(verdict)
        require(verdict == expected, "binding_vector")

    run = FixtureRun(messages, receipts, routes)
    actor_actions = {"save_cursor": run.save_cursor, "reset_generation": run.reset_generation,
                     "check_cursor": run.check_saved_cursor}
    event_actions = {"queue": run.queue, "deliver": run.deliver, "receipt": run.receipt}
    observed["step_results"] = []
    for now, (operation, actor, name, expected) in enumerate(fixture["steps"], start=1):
        if operation == "restart":
            actual = run.restart()
        elif operation == "confirm":
            actual = run.confirm(actor, name, now)
        elif operation == "inspect":
            actual = ",".join(run.pending(name)) or "complete"
        elif operation == "late_retry":
            actual = run.retention(name, now + RETRY_SECONDS)
        elif operation in actor_actions:
            actual = actor_actions[operation](actor)
        else:
            actual = event_actions[operation](actor, name)
        observed["step_results"].append(actual)
        require(actual == expected, "state_step_" + operation)

    local = run.state["local"]
    summary = {
        "positions": run.state["confirmed"],
        "local_messages": {actor: sum(name in messages for name in events)
                           for actor, events in local.items()},
        "parent_links": {
            name: [local[event["sender"]][name]["parent"], local[event["to"][0]][name]["parent"]]
            for name, event in messages.items() if event["parent"]
        },
        "receipts": len(run.state["applied"]["multi_task"]),
        "pending_after_all_done": run.pending("multi_task"),
    }
    observed["state"] = summary
    require(summary == fixture["expected"], "final_state")


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    case = args[0] if len(args) == 1 and args[0] in ("A0", "A1") else None
    result = {"case": case, "status": "invalid", "real": {}, "simulated": {}}
    if case is None:
        result["error"] = "case_required"
        print(canonical(result).decode("utf-8"))
        return 2
    try:
        fixture = json.loads(FIXTURE.read_bytes())
        task = decode_envelope(canonical(fixture["task"]))
        body = base64.b64decode(task["body_b64"])
        if not (ROOT / "currierforge.py").is_file():
            raise OSError("missing core CLI")
        with tempfile.TemporaryDirectory(prefix="currierforge offline ") as scratch:
            _local_stores(Path(scratch), task, body, result["real"])
            if case == "A1":
                _portable_headers(Path(scratch), task, fixture, result["real"])
                _max_local_envelope(Path(scratch), task, result["real"])
        if case == "A1":
            messages = {name: event for name, event in fixture.items()
                        if isinstance(event, dict) and "v" in event}
            simulated = result["simulated"]
            _wire_vectors(fixture, messages, simulated)
            _wire_field_limits(task, fixture["receipts"]["seen"], simulated)
            _page_vectors(fixture["pages"], simulated)
            _limits(task, fixture["boundaries"], simulated)
            _confirm_vectors(fixture, simulated)
            _retention(task, fixture["boundaries"], simulated)
            _simulated_flow(fixture, messages, simulated)
            _authority_checks(fixture, messages, simulated)
    except Difference as exc:
        result.update(status="fail", error=str(exc))
        code = 1
    except subprocess.TimeoutExpired:
        result.update(status="fail", error="local_timeout")
        code = 1
    except (OSError, KeyError, TypeError, ValueError, SyntaxError):
        result["error"] = "invalid_setup"
        code = 2
    else:
        result["status"] = "pass"
        code = 0
    print(canonical(result).decode("utf-8"))
    return code


if __name__ == "__main__":
    sys.exit(main())
