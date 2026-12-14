"""Run the offline A0, A1, or V2 scenario with disposable local data."""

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
    decode_confirmation, decode_envelope, decode_error, decode_handover, decode_page,
    decode_receipt, handover_result, page_bytes, page_limit, page_prefix,
    registered_principal, request_key, retry_result, route_result,
    seat_confirm, seat_inbox, seat_route, session_result,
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
        require(decode_page(wire, after=after, scope=scope) == response, "page_vector_decode")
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
        wire = page_bytes(events, after=after)
        encoded_size = len(wire)
        require(encoded_size == size, "page_vector_size")
        if size <= PAGE_BYTES:
            require(decode_page(wire, scope=DEFAULT_SCOPE, after=after)["entries"] == events,
                    "read_exact_page_limit")
        else:
            require(rejects(lambda: decode_page(wire, scope=DEFAULT_SCOPE, after=after)),
                    "read_oversize_page")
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
            result = confirm_result(decode_confirmation(wire), scope=DEFAULT_SCOPE, confirmed=vector["confirmed"],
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
        if (type(age) is not int or not 0 <= age <= RETRY_SECONDS or evidence["history"] != "intact"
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
            "applied_deliveries": {}, "delivery_confirmations": {},
            "registrations": {actor: list(registration) for actor, registration in routes["registrations"].items()},
            "assignments": {},
            "inbound_receipts": [], "accepted": {}, "origins": {}, "sources": {}, "requests": {},
        }

    def restart(self):
        self.state = json.loads(canonical(self.state))
        return "restored"

    def principal(self, actor):
        registration = self.state["registrations"].get(actor) if self._maps("registrations") else None
        if (self._endpoint(registration) and registration[2] == actor
                and registration == self.routes["registrations"].get(actor)):
            return registered_principal(registration, self.routes)
        return None

    def _maps(self, *fields):
        return all(type(self.state.get(field)) is dict for field in fields)

    @staticmethod
    def _endpoint(value):
        return type(value) is list and len(value) == 3 and all(type(part) is str and part for part in value)

    def active_assignment(self, actor, name):
        principal = self.principal(actor)
        if principal is None:
            return False
        if not self._maps("accepted", "assignments", "queues"):
            raise ValueError("inconsistent assignment records")
        event = self.state["accepted"].get(name)
        if type(event) is dict and type(event.get("project")) is str and event["project"] != principal[0]:
            return False
        assignments = self.state["assignments"].get(actor, {})
        if type(assignments) is not dict:
            raise ValueError("inconsistent recipient assignments")
        assigned = assignments.get(name)
        queue = self.state["queues"].get(actor)
        if assigned is not None or (type(queue) is list and name in queue):
            if type(assigned) is not dict:
                if type(event) is dict and "type" not in event:
                    raise ValueError("inconsistent receipt assignment")
                return False
            self._check_assignment(actor, name, assigned)
            return self._binding_active(assigned)
        return True

    def _destinations(self, event):
        if type(event) is dict and "type" in event:
            recipients = event.get("to")
            if type(recipients) is list and recipients and all(type(actor) is str for actor in recipients):
                return recipients
        elif type(event) is dict and type(event.get("event")) is str and self._maps("sources"):
            source = self.state["sources"].get(event["event"])
            if self._endpoint(source) and source[0] == event.get("project"):
                return [source[2]]
        raise ValueError("inconsistent retained destination")

    def _recipient_stream(self, actor, name=None):
        if not self._maps("assignments", "queues", "accepted", "confirmed"):
            raise ValueError("inconsistent recipient records")
        assigned = self.state["assignments"].get(actor, {})
        queues = self.state["queues"]
        event = self.state["accepted"].get(name)
        expected = event is not None and actor in self._destinations(event)
        queue = queues.get(actor)
        if actor not in queues and not assigned and not expected:
            queue = []
        position = self.state["confirmed"].get(actor, 0)
        if (type(assigned) is not dict or type(queue) is not list
                or type(position) is not int or not 0 <= position <= len(queue)
                or (not queue and assigned)):
            raise ValueError("reconcile")
        if expected:
            binding = assigned.get(name)
            original = binding.get("position") if type(binding) is dict else None
            if (type(original) is not int or not 1 <= original <= len(queue)
                    or queue[original - 1] != name or queue.count(name) != 1):
                raise ValueError("reconcile")
        return queue, position

    def _binding_active(self, binding):
        if not isinstance(binding, dict):
            return False
        project, *edge = binding["edge"]
        return (binding["revision"] == self.routes.get("revision", 1)
                and edge in self.routes["edges"].get(project, [])
                and all(self.principal(endpoint[2]) == (project, endpoint[2])
                        and self.state["registrations"][endpoint[2]] == endpoint
                        for endpoint in (binding["source"], binding["destination"])))

    def _return_binding(self, actor, parent):
        if not self.active_assignment(actor, parent):
            return None
        binding = self.state["assignments"].get(actor, {}).get(parent)
        if binding is None:
            return None
        return {**binding, "source": binding["destination"], "destination": binding["source"]}

    def _retained_for(self, actor, event):
        if type(event) is not dict:
            return False
        audience = event.get("to")
        if type(audience) is list:
            return actor in audience
        parent_id = event.get("event")
        if type(parent_id) is not str:
            return False
        parent = self.state["accepted"].get(parent_id)
        origin = self.state["sources"].get(parent_id)
        return ((type(parent) is dict and parent.get("sender") == actor)
                or (type(origin) is list and len(origin) == 3 and origin[2] == actor))

    def _retained_binding(self, name, binding, destination, slot):
        if (type(binding) is not dict or binding.get("event") != name
                or type(binding.get("position")) is not int or binding["position"] != slot
                or binding.get("destination") != destination
                or type(binding.get("revision")) is not int or binding["revision"] < 1
                or not self._endpoint(destination) or not self._maps("sources")):
            return False
        accepted = self.state["accepted"]
        event = accepted.get(name)
        if type(event) is not dict:
            return False
        actor = destination[2]
        source = binding.get("source")
        try:
            if "type" in event:
                message = decode_envelope(canonical(event))
                sender, parent_id = message["sender"], message["parent"]
                if actor not in message["to"] or source != self.state["sources"].get(name):
                    return False
            else:
                receipt = decode_receipt(canonical(event))
                sender, parent_id = receipt["recipient"], receipt["event"]
            if (not self._endpoint(source)
                    or source[0] != event["project"] or source[2] != sender or destination[0] != event["project"]):
                return False
            if parent_id is None:
                edge = [event["project"], sender, actor, event["type"]]
            else:
                parent = decode_envelope(canonical(accepted[parent_id]))
                if (parent["project"] != event["project"] or parent["sender"] != actor
                        or sender not in parent["to"] or self.state["sources"].get(parent_id) != destination):
                    return False
                edge = [parent["project"], actor, sender, parent["type"]]
        except (KeyError, ValueError):
            return False
        return binding.get("edge") == edge

    def _check_assignment(self, actor, name, binding):
        destination = binding.get("destination") if type(binding) is dict else None
        if (not self._endpoint(destination) or destination[2] != actor
                or not self._retained_binding(name, binding, destination, binding.get("position"))):
            raise ValueError("inconsistent retained assignment")

    def _local_digests_agree(self, name, event, recipient, digest):
        actors = (event["sender"], recipient) if "type" in event else (recipient,)
        for actor in actors:
            local = self.state["local"].get(actor, {})
            if type(local) is not dict:
                return False
            if name in local:
                record = local[name]
                if type(record) is not dict or record.get("digest") != digest:
                    return False
        return True

    def _appendable(self, bindings):
        if not self._maps("sources", "local", "origins"):
            return False
        accepted = self.state["accepted"]
        for binding in bindings:
            destination = binding["destination"]
            actor = destination[2]
            try:
                queue, _ = self._recipient_stream(actor)
            except ValueError:
                return False
            assigned = self.state["assignments"].get(actor, {})
            # Retained events still identify an inbox when both its queue and assignments disappear.
            retained = {name for name, event in accepted.items() if self._retained_for(actor, event)}
            if (type(assigned) is not dict or assigned.keys() != retained or len(queue) != len(assigned)
                    or not all(type(name) is str and name in assigned
                               and self._retained_binding(name, assigned[name], destination, slot)
                               and self._origin_agrees(name, accepted[name])
                               and self._local_digests_agree(
                                   name, accepted[name], actor, self.state["origins"][name]["digest"]
                               )
                               for slot, name in enumerate(queue, start=1))):
                return False
        return True

    def enqueue(self, name, binding):
        actor = binding["destination"][2]
        queue = self.state["queues"].setdefault(actor, [])
        queue.append(name)
        # A restore can lose an earlier queue member without losing its assignment.
        self.state["assignments"].setdefault(actor, {})[name] = json.loads(
            canonical({**binding, "event": name, "position": len(queue)})
        )

    def _origin_agrees(self, name, event):
        return (type(event) is dict and self._maps("origins")
                and self.state["origins"].get(name) == _event_origin(event))

    def _retained_event(self, name):
        event = self.state["accepted"].get(name) if self._maps("accepted") else None
        if not self._origin_agrees(name, event):
            raise ValueError("reconcile")
        return event

    def _recorded_event(self, identity):
        if not self._maps("accepted", "origins"):
            raise ValueError("inconsistent event records")
        accepted = self.state["accepted"]
        origins = self.state["origins"]
        retained = [name for name, event in accepted.items()
                    if type(event) is dict and _event_identity(event) == identity]
        original = [name for name, origin in origins.items()
                    if type(origin) is dict and origin.get("identity") == identity]
        if retained != original or len(original) > 1:
            raise ValueError("inconsistent retained identity")
        if not original:
            return None
        name, = original
        self._retained_event(name)
        return name

    def _request_original(self, event):
        key = request_key(event)
        name = self._recorded_event(["message", *key])
        index_key = canonical(key).decode()
        requests = self.state["requests"]
        if index_key in requests and (name is None or requests[index_key] != name):
            raise ValueError("inconsistent retained request")
        if name is None:
            # A missing original key cannot prove that a new key is unused.
            origins, sources = self.state["origins"], self.state["sources"]
            names = self.state["events"]
            if any(type(retained) is not str for retained in names):
                raise ValueError("inconsistent retained messages")
            for retained in set(names) | sources.keys():
                origin = origins.get(retained)
                identity = origin.get("identity") if type(origin) is dict else None
                if (type(identity) is list and len(identity) == 4 and identity[0] == "message"
                        and all(type(part) is str and part for part in identity)):
                    continue
                source = sources.get(retained)
                if not self._endpoint(source) or (source[0], source[2]) == key[:2]:
                    raise ValueError("unverifiable retained request")
        return name

    def queue(self, actor, name, now=0):
        event = self.messages[name]
        principal = self.principal(actor)
        if principal != (event["project"], event["sender"]):
            return "forbidden"
        if (not self._maps("accepted", "assignments", "confirmed", "local", "origins",
                           "queues", "requests", "sources")
                or type(self.state.get("events")) is not list
                or type(self.state["local"].get(actor, {})) is not dict
                or type(self.state["assignments"].get(actor, {})) is not dict):
            return "reconcile"
        accepted = self.state["accepted"]
        try:
            original_id = self._request_original(event)
        except ValueError:
            return "reconcile"
        if original_id is not None:
            return self._retry(original_id, event, now, check_authority=True)
        parent_id = event["parent"]
        parents = {}
        if type(parent_id) is str and parent_id in self.state["events"]:
            parent_event = accepted.get(parent_id)
            if type(parent_event) is dict and parent_event.get("project") == event["project"]:
                parents[event["project"], parent_id] = parent_event
        route = route_result(event, principal, self.routes, parents=parents)
        if route != "accepted":
            return route
        try:
            snapshot = decode_envelope(canonical(event))
        except ValueError:
            return "invalid"

        parent = event["parent"]
        if parent is not None:
            try:
                binding = self._return_binding(actor, parent)
                if binding is None:
                    return "forbidden"
                problem = self._parent_status(actor, event)
            except ValueError:
                return "reconcile"
            if problem is not None:
                return problem
            bindings = [binding]
        else:
            registrations = self.state["registrations"]
            bindings = [{
                "source": list(registrations[actor]), "destination": list(registrations[recipient]),
                "edge": [event["project"], actor, recipient, event["type"]],
                "revision": self.routes.get("revision", 1),
            } for recipient in event["to"] if self._endpoint(registrations.get(recipient))]
            if len(bindings) != len(event["to"]) or not all(map(self._binding_active, bindings)):
                return "forbidden"

        if not self._appendable(bindings):
            return "reconcile"

        event_id = name
        suffix = len(accepted)
        while event_id in accepted:
            suffix += 1
            event_id = f"{name}-{suffix}"
        if (event_id in self.state["assignments"].get(actor, {}) or event_id in self.state["origins"]
                or event_id in self.state["local"].get(actor, {}) or event_id in self.state["sources"]
                or event_id in self.state["events"]):
            return "reconcile"
        accepted[event_id] = snapshot
        self.state["origins"][event_id] = _event_origin(snapshot)
        self.state["sources"][event_id] = list(self.state["registrations"][actor])
        self.state["requests"][canonical(request_key(event)).decode()] = event_id
        self.state["events"].append(event_id)
        self._write_local(actor, event_id)
        for binding in bindings:
            self.enqueue(event_id, binding)
        return "queued"

    def _local_identity(self, actor, name):
        if not self._maps("accepted", "assignments", "sources"):
            raise ValueError("inconsistent local identity records")
        assignments = self.state["assignments"].get(actor, {})
        if type(assignments) is not dict:
            raise ValueError("inconsistent local assignments")
        binding = assignments.get(name)
        origin = binding.get("destination") if type(binding) is dict else self.state["sources"].get(name)
        if not self._endpoint(origin):
            raise ValueError("inconsistent local origin")
        return {"id": f"{actor}:{name}", "origin": list(origin),
                "digest": hashlib.sha256(canonical(self.state["accepted"][name])).hexdigest()}

    def _local_record(self, actor, name):
        event = self.state["accepted"][name]
        parent = event["parent"] if "type" in event else event["event"]
        return {**self._local_identity(actor, name),
                "parent": f"{actor}:{parent}" if parent is not None else None}

    def _write_local(self, actor, name):
        self.state["local"].setdefault(actor, {})[name] = self._local_record(actor, name)

    def _parent_status(self, actor, event, *, check_authority=True):
        parent = event.get("parent") if "type" in event else event["event"]
        if parent is None:
            return None
        if check_authority and not self.active_assignment(actor, parent):
            return "forbidden"
        if not self._maps("local") or type(self.state["local"].get(actor, {})) is not dict:
            raise ValueError("inconsistent parent mapping")
        local = self.state["local"].get(actor, {}).get(parent)
        if local is None or parent not in self.state["accepted"]:
            return "missing_parent"
        self._retained_event(parent)
        if local != self._local_record(actor, parent):
            return "mismatched_parent"
        return None

    def _receipt_provenance(self, actor, name, event):
        if self._recorded_receipt(event) != name:
            raise ValueError("inconsistent receipt marker")
        if not self._maps("assignments", "queues", "local", "applied_deliveries"):
            raise ValueError("inconsistent receipt records")
        sender, parent_id = event["recipient"], event["event"]
        self._recipient_stream(sender, parent_id)
        assignments = self.state["assignments"]
        parent = assignments.get(sender, {}).get(parent_id)
        self._check_assignment(sender, parent_id, parent)
        if self._parent_status(sender, event, check_authority=False) is not None:
            raise ValueError("inconsistent receipt original")
        deliveries = assignments.get(actor, {})
        assigned = deliveries.get(name) if type(deliveries) is dict else None
        if (type(assigned) is not dict or assigned.get("source") != parent["destination"]
                or assigned.get("destination") != parent["source"]
                or assigned.get("revision") != parent["revision"]):
            raise ValueError("inconsistent receipt assignment")
        for field, container in (("assignments", dict), ("queues", list), ("local", dict),
                                 ("applied_deliveries", list)):
            if any(other != actor and type(records) is container and name in records
                   for other, records in self.state[field].items()):
                raise ValueError("duplicate receipt delivery")

    def _receipt_effects(self, name, event):
        target = event["event"]
        applied = self.state.get("applied")
        inbound = self.state.get("inbound_receipts")
        if (type(applied) is not dict or type(inbound) is not list
                or type(applied.get(target, [])) is not list):
            raise ValueError("inconsistent receipt evidence")
        return (inbound.count(name),
                applied.get(target, []).count(name),
                sum(effects.count(name) for effects in applied.values() if type(effects) is list))

    def _applied_status(self, actor, name, *, confirmed=False):
        event = self._retained_event(name)
        if "type" not in event:
            self._receipt_provenance(actor, name, event)
        return self._application_status(actor, name, event, confirmed=confirmed)

    def _application_status(self, actor, name, event, *, confirmed=False):
        if not self._maps("local", "applied_deliveries", "delivery_confirmations", "confirmed_at"):
            return "reconcile"
        local = self.state["local"].get(actor, {})
        deliveries = self.state["applied_deliveries"].get(actor, [])
        history = self.state["delivery_confirmations"].get(name, {})
        if type(local) is not dict or type(deliveries) is not list or type(history) is not dict:
            return "reconcile"
        proofs = deliveries.count(name)
        receipt = "type" not in event
        intents, matching, effects = self._receipt_effects(name, event) if receipt else (0, 0, 0)
        if (confirmed or actor in history or name in self.state["confirmed_at"]
                or name in local or proofs or effects):
            if (proofs != 1 or local.get(name) != self._local_record(actor, name)
                    or (receipt and ((intents, matching, effects) != (1, 1, 1)
                                     or self._parent_status(actor, event, check_authority=False) is not None))):
                return "reconcile"
            return "applied"
        # One inbound intent can survive the first attempt before any effect.
        return "reconcile" if intents > 1 else "unapplied"

    def _confirmed_prefix_time(self, actor, names):
        latest = 0
        for name in names:
            event = self.state["accepted"].get(name) if type(name) is str else None
            if (event is None or self._applied_status(actor, name, confirmed=True) != "applied"
                    or ("type" in event and self._parent_status(actor, event, check_authority=False) is not None)):
                raise ValueError("inconsistent confirmed delivery")
            _, confirmed_at = self._confirmation_history(name)
            latest = max(latest, confirmed_at)
        return latest

    def _confirmation_history(self, name):
        if not self._maps("accepted", "delivery_confirmations", "confirmed_at"):
            raise ValueError("inconsistent confirmation records")
        event = self._retained_event(name)
        recipients = self._destinations(event)
        message = "type" in event
        ledger = self.state["delivery_confirmations"]
        history = ledger.get(name, {})
        if (type(history) is not dict or (name in ledger and not history)
                or any(actor not in recipients or type(at) is not int or at < 0
                       for actor, at in history.items())):
            raise ValueError("inconsistent delivery confirmation")
        for actor in recipients:
            queue, position = self._recipient_stream(actor, name)
            self._check_assignment(actor, name, self.state["assignments"].get(actor, {}).get(name))
            if actor not in history and queue.index(name) < position:
                raise ValueError("inconsistent delivery confirmation")
        latest = max(history.values(), default=0)
        final = self.state["confirmed_at"]
        if message and len(history) == len(recipients):
            if type(final.get(name)) is not int or final[name] != latest:
                raise ValueError("inconsistent final confirmation")
        elif name in final:
            raise ValueError("inconsistent final confirmation")
        return history, latest

    def _retry(self, name, candidate, now, *, check_authority=False):
        try:
            if (not self._maps("accepted", "local", "origins", "sources")
                    or type(self.state.get("events")) is not list):
                return "reconcile"
            event = decode_envelope(canonical(self._retained_event(name)))
            if check_authority and not all(self.active_assignment(actor, name) for actor in event["to"]):
                return "forbidden"
            sender = event["sender"]
            local = self.state["local"].get(sender, {})
            if (self.state["events"].count(name) != 1 or type(local) is not dict
                    or local.get(name) != self._local_record(sender, name)
                    or self._parent_status(sender, event, check_authority=False) is not None):
                return "reconcile"
            history, latest = self._confirmation_history(name)
            for actor in event["to"]:
                status = self._applied_status(actor, name, confirmed=actor in history)
                if status == "reconcile" or (
                    status == "applied" and self._parent_status(actor, event, check_authority=False) is not None
                ):
                    return "reconcile"
        except ValueError:
            return "reconcile"
        if type(now) is not int or now < latest:
            return "reconcile"
        return retry_result(event, candidate, confirmed_at=self.state["confirmed_at"].get(name), now=now)

    def _delivery_scope(self, actor):
        if self.principal(actor) is None:
            raise PermissionError("forbidden")
        project, device, _ = self.state["registrations"][actor]
        return {**DEFAULT_SCOPE, "project": project, "device": device,
                "generation": self.state["generation"]}

    def page(self, actor):
        scope = self._delivery_scope(actor)
        queue, after = self._recipient_stream(actor)
        # Check the ordered pending entries before constructing a response. Stop
        # at the first page's count limit without passing a denied predecessor.
        pending = queue[after:after + page_limit()]
        if any(type(name) is not str or name not in self.state["accepted"] for name in pending):
            raise ValueError("reconcile")
        try:
            if not all(self.active_assignment(actor, name) for name in pending):
                raise PermissionError("forbidden")
            entries = []
            for position, name in enumerate(pending, start=after + 1):
                self._recipient_stream(actor, name)
                event = self._retained_event(name)
                kind = "message" if "type" in event else "receipt"
                if kind == "receipt":
                    self._receipt_provenance(actor, name, event)
                entries.append(_delivery(json.loads(canonical(event)), position, event_id=name, kind=kind))
        except ValueError:
            raise ValueError("reconcile") from None
        return scope, after, page_prefix(entries, after=after, scope=scope)

    def save_cursor(self, actor):
        scope, after, entries = self.page(actor)
        response = json.loads(page_bytes(entries[:1], after=after, scope=scope))
        self.state["saved_cursors"][actor] = response["cursor"]
        return "saved"

    def reset_generation(self, actor):
        try:
            _, after, before = self.page(actor)
        except ValueError:
            return "reconcile"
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

    def deliver(self, actor, name, raw=None):
        try:
            if not self.active_assignment(actor, name):
                return "forbidden"
            queue, _ = self._recipient_stream(actor, name)
            scope, after, entries = self.page(actor)
        except PermissionError:
            return "forbidden"
        except ValueError:
            return "reconcile"
        if raw is None:
            raw = page_bytes(entries, after=after, scope=scope)
        try:
            received = decode_page(raw, scope=scope, after=after)
        except ValueError:
            return "invalid"
        if received["entries"] != entries:
            return "invalid"
        next_name = entries[0]["event_id"] if entries else None
        confirmed = queue[:after]
        if name != next_name and name not in confirmed:
            return "gap"
        try:
            covered = confirmed if name == next_name else confirmed[:confirmed.index(name) + 1]
            self._confirmed_prefix_time(actor, covered)
        except ValueError:
            return "reconcile"
        if name != next_name:
            return "gap"
        if next_name is None:
            empty = json.loads(page_bytes([], after=after, scope=scope))
            require(cursor_position(empty["cursor"], scope=scope) == after, "empty_cursor")
            return "empty"
        try:
            self._confirmation_history(name)
            # The page already verified the retained bytes and receipt provenance.
            event = self.state["accepted"][name]
            status = self._application_status(actor, name, event)
            if status == "reconcile":
                return status
            problem = None
            if status == "unapplied" or "type" in event:
                problem = self._parent_status(actor, event)
        except ValueError:
            return "reconcile"
        if problem is not None:
            return problem
        if status == "applied":
            return "replay"
        receipt = "type" not in event
        if receipt and name not in self.state["inbound_receipts"]:
            self.state["inbound_receipts"].append(name)
        self._write_local(actor, name)
        self.state["applied_deliveries"].setdefault(actor, []).append(name)
        if receipt:
            self.state["applied"].setdefault(event["event"], []).append(name)
            return "receipt_applied"
        return "linked" if event["parent"] is not None else "inserted"

    def confirm(self, actor, name, now, raw=None):
        try:
            if not self.active_assignment(actor, name):
                return "forbidden"
        except ValueError:
            return "reconcile"
        scope = self._delivery_scope(actor)
        if raw is not None:
            try:
                record = decode_confirmation(raw)
            except ValueError:
                return "invalid"
        try:
            queue, position = self._recipient_stream(actor, name)
        except ValueError:
            return "reconcile"
        if name not in queue:
            return "gap"
        through = queue.index(name) + 1
        suffix = queue[position:through]
        if any(type(pending) is not str or pending not in self.state["accepted"] for pending in suffix):
            return "reconcile"
        try:
            if not all(self.active_assignment(actor, pending) for pending in suffix):
                return "forbidden"
        except ValueError:
            return "reconcile"
        if raw is None:
            record = decode_confirmation(canonical({"v": 1, "scope": scope, "through": through}))
        try:
            result = confirm_result(record, scope=scope, confirmed=position, applied=len(queue))
        except ValueError:
            return "invalid"
        if result not in ("confirmed", "replay"):
            return result
        # Both forms cover the confirmed prefix up to the requested position.
        # An advance also validates the new suffix before any writes.
        requested = record["through"]
        try:
            latest = self._confirmed_prefix_time(actor, queue[:min(position, requested)])
        except ValueError:
            return "reconcile"
        histories = {}
        for pending in queue[position:requested]:
            if type(pending) is not str or pending not in self.state["accepted"]:
                return "reconcile"
            try:
                if not self.active_assignment(actor, pending):
                    return "gap"
                status = self._applied_status(actor, pending)
                if status == "reconcile":
                    return status
                event = self.state["accepted"][pending]
                if status == "unapplied" or ("type" in event and self._parent_status(actor, event) is not None):
                    return "gap"
                history, confirmed_at = self._confirmation_history(pending)
            except ValueError:
                return "reconcile"
            histories[pending] = history
            latest = max(latest, confirmed_at)
        if requested != through:
            return "invalid"
        if type(now) is not int or now < latest:
            return "reconcile"
        if result == "confirmed":
            self.state["confirmed"][actor] = through
            for pending, history in histories.items():
                history.setdefault(actor, now)
                self.state["delivery_confirmations"][pending] = history
                event = self.state["accepted"][pending]
                if "type" in event and len(history) == len(event["to"]):
                    self.state["confirmed_at"].setdefault(pending, max(history.values()))
        return result

    def _recorded_receipt(self, receipt):
        recorded = self.state.get("receipt_ids")
        if type(recorded) is not list:
            raise ValueError("inconsistent receipt markers")
        identity = _receipt_identity(receipt)
        name = self._recorded_event(["receipt", *identity])
        if recorded.count(identity) != int(name is not None):
            raise ValueError("inconsistent receipt marker")
        return name

    def _receipt_delivery(self, name):
        event = self._retained_event(name)
        actor, = self._destinations(event)
        history, _ = self._confirmation_history(name)
        status = self._applied_status(actor, name, confirmed=actor in history)
        if status == "unapplied" and self._parent_status(actor, event, check_authority=False) is not None:
            return "reconcile"
        return status

    def receipt(self, actor, name):
        try:
            receipt = decode_receipt(canonical(self.receipts[name]))
        except ValueError:
            return "invalid"
        if not self._maps("accepted"):
            return "reconcile"
        target = receipt["event"]
        event = self.state["accepted"].get(target)
        principal = self.principal(actor)
        if not _receipt_allowed(receipt, event, principal):
            return "forbidden"
        try:
            binding = self._return_binding(actor, target)
            if binding is None:
                # Only a validated original assignment can establish withdrawal.
                assigned = self.state["assignments"].get(actor, {}).get(target)
                if type(assigned) is dict:
                    return "forbidden"
            original = self._recorded_receipt(receipt)
            if original is not None and (
                canonical(self.state["accepted"][original]) != canonical(receipt)
                or self._receipt_delivery(original) == "reconcile"
            ):
                return "reconcile"
            if binding is None:
                return "forbidden"
            if original is not None:
                return "replay"
            self._recipient_stream(actor, target)
            problem = self._parent_status(actor, receipt, check_authority=False)
        except ValueError:
            return "reconcile"
        if problem is not None:
            return problem
        if name in self.state["accepted"]:
            return "conflict"
        if name in self.state["origins"]:
            return "reconcile"
        if not self._appendable([binding]):
            return "reconcile"
        self.state["receipt_ids"].append(_receipt_identity(receipt))
        self.state["accepted"][name] = receipt
        self.state["origins"][name] = _event_origin(receipt)
        self.enqueue(name, binding)
        return "recorded"

    def receipt_export(self, name):
        inbound = self.state.get("inbound_receipts")
        if type(inbound) is not list or name in inbound or not self._maps("accepted", "origins"):
            return "suppressed"
        event = self.state["accepted"].get(name)
        try:
            if type(event) is not dict:
                if name in self.state["accepted"] or name in self.state["origins"]:
                    return "suppressed"
                receipt = self.receipts.get(name)
                if type(receipt) is dict:
                    if self._recorded_receipt(receipt) is not None:
                        return "suppressed"
                    # A lost receipt may survive only as a gap in its return inbox.
                    parent = receipt.get("event")
                    if type(parent) is str and self._maps("sources"):
                        destination = self.state["sources"].get(parent)
                        if self._endpoint(destination) and not self._appendable([{"destination": destination}]):
                            return "suppressed"
            elif "type" not in event:
                if self._receipt_delivery(name) != "unapplied":
                    return "suppressed"
            elif not self._origin_agrees(name, event):
                return "suppressed"
        except ValueError:
            return "suppressed"
        return "local"

    def pending(self, name):
        try:
            task = decode_envelope(canonical(self._retained_event(name)))
            if not self._maps("applied") or type(self.state.get("receipt_ids")) is not list:
                raise ValueError("reconcile")
            effects = self.state["applied"].get(name, [])
            if type(effects) is not list or any(type(effect) is not str for effect in effects):
                raise ValueError("reconcile")

            # Either the original identity or the retained copy can identify a
            # receipt whose effect was lost. Limit this read to the current task.
            receipts = set(effects)
            for key, origin in self.state["origins"].items():
                identity = origin.get("identity") if type(origin) is dict else None
                if type(identity) is list and identity[:1] == ["receipt"] and identity[2:3] == [name]:
                    receipts.add(key)
            receipts.update(key for key, event in self.state["accepted"].items()
                            if type(event) is dict and "type" not in event and event.get("event") == name)

            done, known = set(), []
            for key in receipts:
                receipt = decode_receipt(canonical(self._retained_event(key)))
                if receipt["event"] != name:
                    raise ValueError("reconcile")
                status = self._receipt_delivery(key)
                if status == "reconcile":
                    raise ValueError("reconcile")
                known.append(_receipt_identity(receipt))
                if status == "applied" and receipt["action"] == "DONE":
                    done.add(receipt["recipient"])
            if any(type(marker) is list and marker[1:2] == [name] and marker not in known
                   for marker in self.state["receipt_ids"]):
                raise ValueError("reconcile")
        except ValueError:
            raise ValueError("reconcile") from None
        return [recipient for recipient in task["to"] if recipient not in done]

    def retention(self, name, now):
        original = self.state["accepted"].get(name) if self._maps("accepted") else None
        return self._retry(name, original, now)


def _receipt_allowed(receipt, event, principal):
    return (principal == (receipt["project"], receipt["recipient"])
            and type(event) is dict and event.get("project") == receipt["project"]
            and type(event.get("to")) is list and receipt["recipient"] in event["to"])


def _receipt_identity(receipt):
    return [receipt.get(field) for field in ("project", "event", "recipient", "action")]


def _event_identity(event):
    if "type" in event:
        return ["message", *(event.get(field) for field in ("project", "sender", "request_id"))]
    return ["receipt", *_receipt_identity(event)]


def _event_origin(event):
    return {"identity": _event_identity(event), "digest": hashlib.sha256(canonical(event)).hexdigest()}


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
            run.state["assignments"]["LEAD"]["task"] = "former-left"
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


def _review_checks(fixture, messages, observed):
    def fresh():
        return FixtureRun(json.loads(canonical(messages)), fixture["receipts"],
                          json.loads(canonical(fixture["routing"])))

    def pull(run, actor):
        try:
            run.page(actor)
        except PermissionError as exc:
            require(exc.args == ("forbidden",), "review_pull_denial")
            return "forbidden"
        return "returned"

    def ready(*names):
        run = fresh()
        for index, name in enumerate(names, 1):
            require(run.queue("LEAD", name) == "queued" and run.deliver("BUILDER", name) == "inserted"
                    and run.confirm("BUILDER", name, index) == "confirmed", "review_ready")
        return run

    run = fresh()
    require(run.queue("LEAD", "task") == "queued", "review_request_setup")
    task = json.loads(canonical(run.messages["task"]))
    run.messages["alias"] = json.loads(canonical(task))
    run.restart()
    before = canonical(run.state)
    retries = [run.queue("LEAD", "alias", RETRY_SECONDS + 1)]
    run.messages["task"]["body_b64"] = "eA=="
    retries.append(run.queue("LEAD", "task", 1))
    require(canonical(run.state) == before and run.page("BUILDER")[2][0]["payload"] == task,
            "review_original_snapshot")
    require(run.deliver("BUILDER", "task") == "inserted"
            and run.confirm("BUILDER", "task", 10) == "confirmed", "review_request_confirm")
    before = canonical(run.state)
    retries.extend([run.confirm("BUILDER", "task", 11)]
                   + [run.queue("LEAD", "alias", now)
                      for now in (10 + RETRY_SECONDS, 11 + RETRY_SECONDS, 9, None)])
    require(canonical(run.state) == before and run.state["confirmed_at"]["task"] == 10,
            "review_frozen_confirmation")
    retries.append(run.queue("LEAD", "next_task", now=None))

    authority = {}
    for mode in ("edge", "revision"):
        run = fresh()
        require(run.queue("LEAD", "task") == "queued" and run.deliver("BUILDER", "task") == "inserted",
                "review_edge_setup")
        if mode == "edge":
            run.routes["edges"]["A"].remove(["LEAD", "BUILDER", "TASK"])
        else:
            run.routes["revision"] += 1
        before = canonical(run.state)
        authority[mode] = [pull(run, "BUILDER"), run.deliver("BUILDER", "task"),
                           run.confirm("BUILDER", "task", 10), run.queue("BUILDER", "answer"),
                           run.queue("LEAD", "task", now=10)]
        require(canonical(run.state) == before, "review_revoked_edge_state")

    run = ready("task", "multi_task")
    require(run.queue("BUILDER", "answer") == "queued"
            and run.receipt("BUILDER", "done") == "recorded", "review_pending_returns")
    reassigned = ["A", "left-next", "LEAD"]
    run.routes["devices"]["A"]["LEAD"] = ["left-next"]
    run.routes["registrations"]["LEAD"] = reassigned
    run.state["registrations"]["LEAD"] = reassigned
    run.messages["new_answer"] = {**run.messages["answer"], "request_id": "answer-new"}
    before = canonical(run.state)
    authority["reassignment"] = [
        pull(run, "LEAD"), run.deliver("LEAD", "answer"), run.confirm("LEAD", "answer", 10),
        run.deliver("LEAD", "done"), run.confirm("LEAD", "done", 10),
        run.receipt("BUILDER", "seen"), run.queue("BUILDER", "new_answer", now=10),
    ]
    require(canonical(run.state) == before, "review_reassignment_state")

    parent_results = {}
    for child, original in (("answer", "task"), ("done", "multi_task")):
        parent_results[child] = {}
        for field in ("id", "origin", "digest", "exact"):
            run = ready("task", "multi_task")
            if child == "answer":
                require(run.queue("BUILDER", child) == "queued"
                        and run.receipt("BUILDER", "seen") == "recorded", "review_answer_setup")
                successor = "seen"
            else:
                require(run.receipt("BUILDER", child) == "recorded"
                        and run.queue("BUILDER", "answer") == "queued", "review_receipt_setup")
                successor = "answer"
            mapping = run.state["local"]["LEAD"][original]
            require(mapping["digest"] == hashlib.sha256(canonical(run.messages[original])).hexdigest(),
                    "review_parent_digest")
            if field != "exact":
                mapping[field] = "changed"
            run.restart()
            before = canonical(run.state)
            parent_results[child][field] = [run.deliver("LEAD", child),
                                          run.confirm("LEAD", child, 10),
                                          run.deliver("LEAD", successor)]
            if field != "exact":
                require(canonical(run.state) == before, "review_mismatched_parent_state")

    run = ready("multi_task")
    run.receipts = {**run.receipts, "multi_task": run.receipts["seen"], "alias": run.receipts["seen"]}
    before = canonical(run.state)
    receipts = [run.receipt("BUILDER", "multi_task")]
    require(canonical(run.state) == before, "review_message_symbol_collision")
    receipts.append(run.receipt("BUILDER", "seen"))
    run.receipts["seen"] = run.receipts["done"]
    before = canonical(run.state)
    receipts.extend([run.receipt("BUILDER", "seen"), run.receipt("BUILDER", "alias")])
    require(canonical(run.state) == before, "review_receipt_symbol_collision")

    run = fresh()
    require(run.queue("LEAD", "task") == "queued" and run.deliver("BUILDER", "task") == "inserted",
            "review_clock_setup")
    before = canonical(run.state)
    clocks = [run.confirm("BUILDER", "task", now) for now in (None, True, 1.5)]
    require(canonical(run.state) == before, "review_uncertain_final_clock")
    clocks.append(run.confirm("BUILDER", "task", 10))
    require(run.state["confirmed_at"]["task"] == 10, "review_valid_final_clock")

    observed["request_recovery"] = retries
    observed["route_recovery"] = authority
    observed["parent_recovery"] = parent_results
    observed["receipt_collision"] = receipts
    observed["confirmation_clocks"] = clocks
    wanted = fixture["review"]
    require(retries == wanted["requests"] and authority == wanted["routes"]
            and parent_results == wanted["parents"] and receipts == wanted["receipt_collision"]
            and clocks == wanted["confirmation_clocks"], "review_model_vectors")
    _received_wire_checks(ready, wanted["wire"], observed)


def _received_wire_checks(ready, wanted, observed):
    run = ready("task", "multi_task")
    require(run.queue("BUILDER", "answer") == "queued"
            and run.receipt("BUILDER", "seen") == "recorded", "review_mixed_setup")
    scope, after, entries = run.page("LEAD")
    wire = page_bytes(entries, scope=scope, after=after)
    child, tail = entries
    alternate_scope = {**scope, "device": "another"}
    invalid = {
        "duplicate_outer": b'{"v":1,' + wire[1:],
        "invalid_encoding": b"\xff" + wire,
        "alternate_encoding": wire + b"\n",
        "oversize": b" " * (PAGE_BYTES + 1),
        "wrong_start": page_bytes(entries, scope=scope, after=1),
        "wrong_scope": page_bytes(entries, scope=alternate_scope, after=after),
        "wrong_cursor": canonical({**json.loads(wire), "cursor": json.loads(page_bytes([], scope=scope))["cursor"]}),
        "wrong_position": page_bytes([child, {**tail, "position": 3}], scope=scope, after=after),
        "unsafe_number": page_bytes([{**child, "position": MAX_POSITION + 1}], scope=scope),
        "duplicate_delivery": page_bytes([child, {**tail, "delivery_id": child["delivery_id"]}],
                                         scope=scope, after=after),
        "malformed_tail": page_bytes([child, {**tail, "payload": {**tail["payload"], "v": True}}],
                                     scope=scope, after=after),
        "changed_payload": page_bytes([{**child, "payload": {**child["payload"], "body_b64": "eA=="}},
                                       tail], scope=scope, after=after),
        "changed_tail": page_bytes([child, {**tail, "event_id": "other"}], scope=scope, after=after),
        "wrong_destination": page_bytes([{**child, "payload": {**child["payload"], "to": ["PEER"]}},
                                         tail], scope=scope, after=after),
    }
    before = canonical(run.state)
    page_results = {name: run.deliver("LEAD", "answer", raw) for name, raw in invalid.items()}
    require(canonical(run.state) == before and rejects(
        lambda: decode_page(wire, scope=scope, after=after, limit=1)
    ), "review_raw_page_atomicity")
    require(run.deliver("LEAD", "answer", wire) == "linked", "review_raw_page_roundtrip")

    good = canonical({"v": 1, "scope": scope, "through": 1})
    confirmations = {
        "duplicate_outer": b'{"v":1,' + good[1:],
        "invalid_encoding": b"\xff" + good,
        "unsafe_number": canonical({"v": 1, "scope": scope, "through": MAX_POSITION + 1}),
        "stale_scope": canonical({"v": 1, "scope": alternate_scope, "through": 1}),
        "gap": canonical({"v": 1, "scope": scope, "through": 2}),
    }
    before = canonical(run.state)
    confirm_results = {name: run.confirm("LEAD", "answer", 10, raw)
                       for name, raw in confirmations.items()}
    require(canonical(run.state) == before, "review_raw_confirmation_atomicity")
    confirm_results["valid"] = run.confirm("LEAD", "answer", 10, good)
    confirm_results["replay"] = run.confirm("LEAD", "answer", 11, good)
    observed["incoming_wire"] = {"pages": page_results, "confirmations": confirm_results}
    require(observed["incoming_wire"] == wanted, "review_wire_vectors")


def _restoration_checks(fixture, messages, observed):
    vectors = fixture["restoration"]

    def fresh():
        return FixtureRun(messages, fixture["receipts"], json.loads(canonical(fixture["routing"])))

    def restore(run, actor, *, rollback=False):
        if rollback:
            run.state["confirmed"][actor] = 0
        run.restart()
        run.reset_generation(actor)

    def frame(run, actor, through):
        scope, _, _ = run.page(actor)
        return canonical({"v": 1, "scope": scope, "through": through})

    def ready(name):
        run = fresh()
        if name != "done":
            require(run.queue("LEAD", "task") == "queued", "restore_task_setup")
        if name in ("answer", "done"):
            require(run.queue("LEAD", "multi_task") == "queued", "restore_return_setup")
            if name == "answer":
                require(run.deliver("BUILDER", "task") == "inserted"
                        and run.confirm("BUILDER", "task", 1) == "confirmed"
                        and run.queue("BUILDER", "answer") == "queued", "restore_answer_setup")
            require(run.deliver("BUILDER", "multi_task") == "inserted"
                    and run.receipt("BUILDER", "done") == "recorded", "restore_done_setup")
            if name == "done":
                require(run.deliver("PEER", "multi_task") == "inserted"
                        and run.receipt("PEER", "peer_done") == "recorded", "restore_peer_setup")
            return run, "LEAD"
        require(run.queue("LEAD", "next_task") == "queued", "restore_successor_setup")
        return run, "BUILDER"

    def denial(run, actor, name, successor=None):
        before = canonical(run.state)
        outcomes = [run.confirm(actor, name, 20, frame(run, actor, 1)),
                    run.confirm(actor, name, 20), run.deliver(actor, name)]
        if successor is not None:
            outcomes.append(run.deliver(actor, successor))
        require(canonical(run.state) == before, "restore_denial_atomic")
        return outcomes

    records = {}
    for name, inserted, successor, next_effect in vectors["deliveries"]:
        run, actor = ready(name)
        before = canonical(run.state)
        require(run.confirm(actor, name, 10, frame(run, actor, 1)) == "gap"
                and run.confirm(actor, name, 10) == "gap"
                and canonical(run.state) == before, "restore_never_applied")
        require(run.deliver(actor, name) == inserted, "restore_first_delivery")
        local = run.state["local"][actor][name]
        payload = run.state["accepted"][name]
        parent = payload["event"] if name == "done" else payload["parent"]
        require(local == {
            "id": f"{actor}:{name}", "origin": run.routes["registrations"][actor],
            "digest": hashlib.sha256(canonical(payload)).hexdigest(),
            "parent": f"{actor}:{parent}" if parent else None,
        }, "restore_independent_local_record")
        restore(run, actor)
        before = canonical(run.state)
        scope, after, entries = run.page(actor)
        exact = [run.deliver(actor, name, page_bytes(entries, after=after, scope=scope)),
                 run.deliver(actor, name)]
        require(canonical(run.state) == before, "restore_exact_replay")
        exact.extend([run.confirm(actor, name, 10, frame(run, actor, 1)),
                      run.confirm(actor, name, 11)])
        restore(run, actor, rollback=True)
        exact.extend([run.confirm(actor, name, 20), run.deliver(actor, successor),
                      run.deliver(actor, successor)])
        require(exact == ["replay", "replay", "confirmed", "replay", "confirmed", next_effect, "replay"],
                "restore_lost_responses")
        records[name] = {"intact": exact}
        for phase in ("before_confirmation", "rolled_back", "confirmed"):
            for change in vectors["record_changes"]:
                run, actor = ready(name)
                require(run.deliver(actor, name) == inserted, "restore_damaged_setup")
                if phase != "before_confirmation":
                    require(run.confirm(actor, name, 10) == "confirmed", "restore_confirmed_setup")
                restore(run, actor, rollback=phase == "rolled_back")
                local = run.state["local"][actor]
                if change == "missing_mapping":
                    del local[name]
                elif change == "missing_apply_proof":
                    run.state["applied_deliveries"][actor].remove(name)
                elif change.startswith("missing_"):
                    del local[name][change.removeprefix("missing_")]
                else:
                    local[name][change] = None if change == "parent" and parent else "different"
                actual = denial(run, actor, name, successor if phase != "confirmed" else None)
                expected = vectors["inconsistent"] + ([] if phase == "confirmed" else ["gap"])
                require(actual == expected, "restore_damaged_record")
            records[name][phase] = len(vectors["record_changes"])

    receipts = {}
    for change in vectors["receipt_changes"]:
        run, actor = ready("done")
        require(run.deliver(actor, "done") == "receipt_applied", "restore_receipt_setup")
        if change == "lost_after_confirmation":
            require(run.confirm(actor, "done", 10) == "confirmed", "restore_receipt_confirmed_setup")
        restore(run, actor, rollback=change == "lost_after_confirmation")
        effects = run.state["applied"]["multi_task"]
        intents = run.state["inbound_receipts"]
        if change == "missing_effect":
            effects.remove("done")
        elif change == "duplicate_effect":
            effects.append("done")
        elif change == "wrong_original":
            effects.remove("done")
            run.state["applied"]["task"] = ["done"]
        elif change == "missing_intent":
            intents.remove("done")
        elif change == "duplicate_intent":
            intents.append("done")
        else:
            effects.remove("done")
            intents.remove("done")
            del run.state["local"][actor]["done"]
            run.state["applied_deliveries"][actor].remove("done")
        actual = denial(run, actor, "done", "peer_done") + [run.receipt_export("done")]
        require(actual == vectors["inconsistent"] + ["gap", "suppressed"], "restore_receipt_evidence")
        receipts[change] = actual

    run, actor = ready("done")
    run.state["inbound_receipts"].append("done")
    restore(run, actor)
    receipts["intent_only"] = [run.confirm(actor, "done", 10), run.deliver(actor, "done"),
                               run.deliver(actor, "done"), run.confirm(actor, "done", 10)]
    require(receipts["intent_only"] == vectors["intent_only"]
            and run.state["applied"]["multi_task"] == ["done"]
            and run.state["inbound_receipts"] == ["done"]
            and run.state["applied_deliveries"][actor] == ["done"]
            and run.receipt_export("done") == "suppressed"
            and run.pending("multi_task") == ["PEER"], "restore_receipt_intent_once")

    run, actor = ready("task")
    require(run.deliver(actor, "task") == "inserted" and run.confirm(actor, "task", 10) == "confirmed"
            and run.deliver(actor, "next_task") == "inserted", "restore_cumulative_setup")
    restore(run, actor, rollback=True)
    run.state["local"][actor]["next_task"]["digest"] = "0" * 64
    before = canonical(run.state)
    cumulative = [run.confirm(actor, "next_task", 20, frame(run, actor, 2)),
                  run.confirm(actor, "next_task", 20)]
    require(cumulative == ["reconcile", "reconcile"] and canonical(run.state) == before,
            "restore_cumulative_atomic")
    cumulative.append(run.confirm(actor, "task", 20, frame(run, actor, 1)))
    require(cumulative[-1] == "confirmed" and run.state["confirmed"] == {actor: 1}
            and run.state["confirmed_at"] == {"task": 10}, "restore_safe_prefix")

    successors = {}
    for change in vectors["confirmed_changes"]:
        for preapplied in (False, True):
            name, next_name = ("done", "peer_done") if change == "missing_effect" else ("task", "next_task")
            run, actor = ready(name)
            if name == "done":
                effect = "receipt_applied"
                third = "ack"
                require(run.receipt("BUILDER", third) == "recorded", "restore_third_receipt")
            else:
                effect = "inserted"
                third = "third_task"
                run.messages = {**run.messages, third: {**run.messages["task"], "request_id": "third"}}
                require(run.queue("LEAD", third) == "queued", "restore_third_task")
            require(run.deliver(actor, name) == effect and run.confirm(actor, name, 10) == "confirmed",
                    "restore_confirmed_predecessor")
            if preapplied:
                require(run.deliver(actor, next_name) == effect, "restore_preapplied_successor")
            restore(run, actor)
            if change == "missing_effect":
                run.state["applied"]["multi_task"].remove(name)
            elif change == "missing_mapping":
                del run.state["local"][actor][name]
            else:
                run.state["local"][actor][name]["digest"] = "0" * 64
            before = canonical(run.state)
            outcomes = [run.deliver(actor, third), run.confirm(actor, name, 20),
                        run.confirm(actor, next_name, 20, frame(run, actor, 2)),
                        run.confirm(actor, next_name, 20), run.deliver(actor, next_name)]
            require(outcomes == vectors["held_successor"] and canonical(run.state) == before,
                    "restore_hold_confirmed_prefix")
            successors[f"{change}/{int(preapplied)}"] = outcomes
    observed["delivery_recovery"] = {"records": records, "receipts": receipts,
                                     "cumulative": cumulative, "successors": successors}
    _restored_confirmation_checks(fresh, restore, frame, vectors, observed)
    _covered_history_checks(fresh, ready, restore, frame, fixture["covered_history"], observed)
    _stream_recovery_checks(fresh, restore, frame, fixture["stream_recovery"], observed)


def _restored_confirmation_checks(fresh, restore, frame, vectors, observed):
    retained = {}
    for name, actors in (("task", ["BUILDER"]), ("multi_task", ["BUILDER", "PEER"])):
        run = fresh()
        require(run.queue("LEAD", name) == "queued", "restore_time_setup")
        for index, actor in enumerate(actors, start=1):
            now = 10 - (len(actors) - index) * 2
            require(run.deliver(actor, name) == "inserted" and run.confirm(actor, name, now) == "confirmed"
                    and run.confirm(actor, name, now + 1, frame(run, actor, 1)) == "replay",
                    "restore_first_confirmations")
        restore(run, actor, rollback=True)
        before = canonical(run.state)
        clocks = [run.confirm(actor, name, now, frame(run, actor, 1)) for now in (9, None)]
        clocks.extend(run.queue("LEAD", name, now) for now in (9, None))
        require(canonical(run.state) == before, "restore_time_denial_atomic")
        clocks.extend([run.confirm(actor, name, 20, frame(run, actor, 1)), run.state["confirmed_at"][name]])
        clocks.extend(run.queue("LEAD", name, 10 + RETRY_SECONDS + delta) for delta in (-1, 0, 1))
        require(clocks == vectors["clock"] and run.state["events"] == [name], "restore_original_cutoff")
        retained[name] = clocks

        for damage in vectors["time_changes"]:
            value = run.state["confirmed_at"][name]
            if damage is None:
                del run.state["confirmed_at"][name]
            else:
                run.state["confirmed_at"][name] = damage
            before = canonical(run.state)
            require(run.confirm(actor, name, 20) == "reconcile"
                    and run.confirm(actor, name, 20, frame(run, actor, 1)) == "reconcile"
                    and run.queue("LEAD", name, 20) == "reconcile"
                    and canonical(run.state) == before, "restore_invalid_final_time")
            run.state["confirmed_at"][name] = value

        history = run.state["delivery_confirmations"][name]
        original_time = history[actor]
        for change in (None, "10", 11):
            if change is None:
                del history[actor]
            else:
                history[actor] = change
            before = canonical(run.state)
            require(run.confirm(actor, name, 20) == "reconcile"
                    and run.queue("LEAD", name, 20) == "reconcile"
                    and canonical(run.state) == before, "restore_invalid_delivered_time")
            history[actor] = original_time

    run = fresh()
    require(run.queue("LEAD", "multi_task") == "queued"
            and run.deliver("BUILDER", "multi_task") == "inserted"
            and run.confirm("BUILDER", "multi_task", 8) == "confirmed"
            and "multi_task" not in run.state["confirmed_at"], "restore_partial_initial")
    restore(run, "BUILDER", rollback=True)
    require(run.deliver("PEER", "multi_task") == "inserted"
            and run.confirm("PEER", "multi_task", 10) == "confirmed"
            and run.confirm("BUILDER", "multi_task", 20) == "confirmed"
            and run.state["confirmed_at"] == {"multi_task": 10}, "restore_partial_finality")

    run = fresh()
    require(run.queue("LEAD", "task") == "queued" and run.queue("LEAD", "next_task") == "queued",
            "restore_two_times_setup")
    for through, name in enumerate(("task", "next_task"), 1):
        require(run.deliver("BUILDER", name) == "inserted"
                and run.confirm("BUILDER", name, through * 10) == "confirmed", "restore_two_times_initial")
    restore(run, "BUILDER", rollback=True)
    before = canonical(run.state)
    require(run.confirm("BUILDER", "next_task", 19, frame(run, "BUILDER", 2)) == "reconcile"
            and canonical(run.state) == before, "restore_time_cumulative_atomic")
    require(run.confirm("BUILDER", "next_task", 30, frame(run, "BUILDER", 2)) == "confirmed",
            "restore_time_cumulative_resume")
    retained["cumulative"] = run.state["confirmed_at"]
    require(retained["cumulative"] == vectors["cumulative_times"], "restore_time_cumulative_exact")
    observed["confirmation_recovery"] = retained


def _covered_history_checks(fresh, ready, restore, frame, vectors, observed):
    def stream(name):
        run, actor = ready(name)
        if name == "task":
            third = {**run.messages["task"], "request_id": "third-history"}
            run.messages = {**run.messages, "third_task": third}
            result = run.queue("LEAD", "third_task")
            require(result == "queued", "history_third_task")
        elif name == "answer":
            require(run.deliver("PEER", "multi_task") == "inserted"
                    and run.receipt("PEER", "peer_done") == "recorded", "history_third_return")
        else:
            require(run.receipt("BUILDER", "ack") == "recorded", "history_third_receipt")
        return run, actor, run.state["queues"][actor]

    def damage(run, actor, name, field, value):
        state = run.state
        ledger, final, local = state["delivery_confirmations"], state["confirmed_at"], state["local"][actor]
        event = state["accepted"][name]
        if field == "both":
            del ledger[name]
            del final[name]
        elif field == "effect":
            state["applied"][event["event"]].remove(name)
        elif field == "provenance":
            state["inbound_receipts"].remove(name)
        else:
            records = {
                "recipient": (ledger[name], actor),
                "unexpected": (ledger[name], "UNEXPECTED"),
                "history": (ledger, name),
                "final": (final, name),
                "mapping": (local, name),
                "parent": (local, event.get("parent", event.get("event"))),
            }
            table, key = records[field]
            if value:
                table[key] = value[0]
            else:
                del table[key]

    checks = {}
    for starter, index, kind in vectors["prefixes"]:
        count = 0
        for field, *value in vectors["damage"][kind]:
            for phase in ("apply", "advance", "replay"):
                run, actor, queue = stream(starter)
                for position, event in enumerate(queue[:2], 1):
                    require(run.deliver(actor, event) in ("inserted", "linked", "receipt_applied")
                            and run.confirm(actor, event, position * 10) == "confirmed", "history_prefix")
                if phase != "apply":
                    require(run.deliver(actor, queue[2]) in ("inserted", "linked", "receipt_applied"),
                            "history_successor_apply")
                if phase == "replay":
                    require(run.confirm(actor, queue[2], 30) == "confirmed", "history_successor_confirm")
                restore(run, actor)
                damage(run, actor, queue[index], field, value)
                before = canonical(run.state)
                scope, after, entries = run.page(actor)
                raw_page = page_bytes(entries, after=after, scope=scope)
                actual = [run.deliver(actor, queue[2]), run.deliver(actor, queue[2], raw_page),
                          run.confirm(actor, queue[2], 40), run.confirm(actor, queue[2], 40, frame(run, actor, 3))]
                require(actual == vectors["denials"] and canonical(run.state) == before,
                        "history_covered_damage")
                if index == 1:
                    require(run.confirm(actor, queue[0], 40) == "replay"
                            and run.confirm(actor, queue[0], 40, frame(run, actor, 1)) == "replay"
                            and canonical(run.state) == before, "history_earlier_intact_prefix")
                count += 1
        checks[f"{starter}/{index + 1}"] = count

    run = fresh()
    require(run.queue("LEAD", "multi_task") == "queued" and run.queue("LEAD", "next_task") == "queued"
            and run.deliver("BUILDER", "multi_task") == "inserted"
            and run.confirm("BUILDER", "multi_task", 8) == "confirmed"
            and "multi_task" not in run.state["confirmed_at"]
            and run.deliver("PEER", "multi_task") == "inserted"
            and run.confirm("PEER", "multi_task", 10) == "confirmed", "history_fanout_setup")
    actor = "BUILDER"
    restore(run, actor)
    require(run.deliver(actor, "next_task") == "inserted", "history_apply_without_clock")
    before = canonical(run.state)
    for now in vectors["invalid_clocks"]:
        require(run.confirm(actor, "next_task", now) == "reconcile"
                and run.confirm(actor, "next_task", now, frame(run, actor, 2)) == "reconcile"
                and canonical(run.state) == before, "history_covered_clock")
    require(run.confirm(actor, "next_task", 10, frame(run, actor, 2)) == "confirmed"
            and run.confirm(actor, "next_task", 10) == "replay"
            and run.state["confirmed_at"] == {"multi_task": 10, "next_task": 10}, "history_equal_clock")
    observed["covered_history"] = {"damage_checks": checks, "clocks": vectors["invalid_clocks"],
                                   "equal_time": run.state["confirmed_at"]}


def _stream_recovery_checks(fresh, restore, frame, vectors, observed):
    def damage(run, actor, name, change):
        kind, *value = change
        queues = run.state["queues"]
        if kind == "missing":
            del queues[actor]
        elif kind == "queue":
            queues[actor] = value[0]
        elif kind == "substitute":
            queues[actor] = ["replacement" if entry == name else entry for entry in queues[actor]]
        elif kind == "duplicate":
            queues[actor].append(name)
        else:
            run.state["confirmed"][actor] = value[0]

    def fanout(complete):
        run = fresh()
        require(run.queue("LEAD", "multi_task") == "queued" and run.queue("LEAD", "next_task") == "queued"
                and run.deliver("BUILDER", "multi_task") == "inserted"
                and run.confirm("BUILDER", "multi_task", 10) == "confirmed", "stream_first_recipient")
        if complete:
            require(run.deliver("PEER", "multi_task") == "inserted"
                    and run.confirm("PEER", "multi_task", 11) == "confirmed", "stream_sibling_recipient")
        return run

    actor = "BUILDER"
    counts = {}
    for complete in (False, True):
        for damaged in (actor, "PEER"):
            count = 0
            for change in vectors["changes"]:
                for phase in ("apply", "advance", "replay"):
                    run = fanout(complete)
                    if phase != "apply":
                        require(run.deliver(actor, "next_task") == "inserted", "stream_applied_successor")
                    if phase == "replay":
                        require(run.confirm(actor, "next_task", 12) == "confirmed", "stream_confirmed_successor")
                    restore(run, actor)
                    raw_first, raw_second = frame(run, actor, 1), frame(run, actor, 2)
                    scope, after, entries = run.page(actor)
                    raw_page = page_bytes(entries, after=after, scope=scope)
                    damage(run, damaged, "multi_task", change)
                    before = canonical(run.state)
                    actual = [run.queue("LEAD", "multi_task", 20),
                              run.confirm(actor, "multi_task", 20, raw_first),
                              run.confirm(actor, "next_task", 20),
                              run.confirm(actor, "next_task", 20, raw_second)]
                    if phase == "apply":
                        actual.extend([run.deliver(actor, "next_task"), run.deliver(actor, "next_task", raw_page)])
                    require(all(result == vectors["hold"] for result in actual)
                            and canonical(run.state) == before, "stream_damage_atomic")
                    count += 1
            counts[f"{damaged}/{int(complete)}"] = count

    for change in vectors["changes"]:
        run = fanout(False)
        require(run.receipt(actor, "done") == "recorded", "stream_receipt_setup")
        restore(run, "LEAD")
        require(run.receipt_export("done") == vectors["intact_export"], "stream_intact_unapplied_receipt")
        raw = frame(run, "LEAD", 1)
        damage(run, "LEAD", "done", change)
        before = canonical(run.state)
        require(run.receipt_export("done") == vectors["held_export"]
                and run.deliver("LEAD", "done") == vectors["hold"]
                and run.confirm("LEAD", "done", 20, raw) == vectors["hold"]
                and canonical(run.state) == before, "stream_receipt_no_echo")

    run = fresh()
    require(run.page("PEER")[1:] == (0, []) and run.deliver("PEER", None) == "empty",
            "stream_genuine_empty_inbox")
    require(run.queue("LEAD", "task") == "queued" and run.queue("LEAD", "multi_task") == "queued"
            and run.deliver(actor, "task") == "inserted", "stream_safe_prefix_setup")
    restore(run, actor)
    del run.state["queues"]["PEER"]
    require(run.confirm(actor, "task", 10, frame(run, actor, 1)) == "confirmed"
            and run.state["confirmed"] == {actor: 1}
            and run.deliver(actor, "multi_task") == vectors["hold"], "stream_safe_prefix")

    for complete in (False, True):
        run = fanout(complete)
        restore(run, actor, rollback=True)
        require(run.deliver(actor, "multi_task") == "replay"
                and run.confirm(actor, "multi_task", 20) == "confirmed"
                and run.deliver(actor, "next_task") == "inserted"
                and run.queue("LEAD", "multi_task", 20) == "replay", "stream_intact_rollback")

    shortened = {}
    for kind in ("task", "receipt"):
        for preapplied in (False, True):
            run = fanout(False)
            if kind == "receipt":
                dest, first, second, effect = "LEAD", "done", "peer_done", "receipt_applied"
                require(run.deliver("PEER", "multi_task") == "inserted"
                        and run.receipt(actor, first) == "recorded"
                        and run.receipt("PEER", second) == "recorded"
                        and run.deliver(dest, first) == effect
                        and run.confirm(dest, first, 10) == "confirmed", "stream_receipt_predecessor")
            else:
                dest, first, second, effect = actor, "multi_task", "next_task", "inserted"
            if preapplied:
                require(run.deliver(dest, second) == effect, "stream_shortened_preapplied")
            restore(run, dest, rollback=True)
            raw_shifted, raw_original = frame(run, dest, 1), frame(run, dest, 2)
            run.state["queues"][dest].remove(first)
            before = canonical(run.state)
            actual = [run.deliver(dest, second), run.confirm(dest, second, 20),
                      run.confirm(dest, second, 20, raw_shifted),
                      run.confirm(dest, second, 20, raw_original)]
            require(actual == vectors["shortened"] and canonical(run.state) == before,
                    "stream_predecessor_without_queue_member")
            if kind == "receipt":
                require(run.receipt_export(second) == vectors["held_export"]
                        and canonical(run.state) == before, "stream_shortened_receipt_no_echo")
            shortened[f"{kind}/{int(preapplied)}"] = actual

    admission = {}
    for kind, expected in vectors["admission"].items():
        actual = []
        for missing in (True, False):
            run = fresh()
            if kind in ("reply", "receipt"):
                require(run.queue("LEAD", "task") == "queued"
                        and run.deliver(actor, "task") == "inserted"
                        and run.confirm(actor, "task", 1) == "confirmed"
                        and run.queue("LEAD", "multi_task") == "queued"
                        and run.deliver(actor, "multi_task") == "inserted"
                        and run.deliver("PEER", "multi_task") == "inserted"
                        and run.receipt(actor, "done") == "recorded", "admission_return_setup")
                dest, first, effect = "LEAD", "done", "receipt_applied"
                admit = (lambda: run.queue(actor, "answer")) if kind == "reply" else (
                    lambda: run.receipt("PEER", "peer_done"))
            else:
                first, dest = ("multi_task", "PEER") if kind == "fanout" else ("task", actor)
                require(run.queue("LEAD", first) == "queued", "admission_task_setup")
                if kind == "fanout":
                    run.messages = {**run.messages, "next_task": {
                        **run.messages["next_task"], "to": [actor, "PEER"],
                    }}
                effect = "inserted"
                admit = lambda: run.queue("LEAD", "next_task")
            require(run.deliver(dest, first) == effect and run.confirm(dest, first, 10) == "confirmed",
                    "admission_confirmed_predecessor")
            restore(run, dest, rollback=True)
            if missing:
                del run.state["queues"][dest]
            before = canonical(run.state)
            actual.append(admit())
            if missing:
                require(canonical(run.state) == before, "admission_atomic")
            else:
                require([binding["position"] for binding in run.state["assignments"][dest].values()] == [1, 2],
                        "admission_intact_slots")
        require(actual == expected, "admission_recovery")
        admission[kind] = actual
    observed["stream_recovery"] = {"fanout_cases": counts, "receipt_cases": len(vectors["changes"]),
                                    "held_export": vectors["held_export"], "shortened": shortened,
                                    "admission": admission}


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
    event_actions = {"deliver": run.deliver, "receipt": run.receipt}
    observed["step_results"] = []
    for now, (operation, actor, name, expected) in enumerate(fixture["steps"], start=1):
        if operation == "restart":
            actual = run.restart()
        elif operation == "queue":
            actual = run.queue(actor, name, now)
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


def _version_two(fixture, observed):
    registration = fixture["registration"]
    events = fixture["events"]
    sessions = fixture["sessions"]
    builder = ("A", "seat-builder")
    observed["own_inbox"] = [
        item["id"] for item in seat_inbox(fixture["deliveries"], builder, registration)
    ]
    observed["wrong_seat"] = seat_route(events["lead-task"], builder, registration)
    observed["ambiguous_receive"] = seat_route(
        events["to-auditor"], ("A", "seat-lead"), registration)
    observed["revoked_seat"] = seat_route(events["old-note"], ("A", "seat-old"), registration)
    observed["sibling_live"] = seat_route(events["builder-note"], builder, registration)
    observed["revoked_device"] = seat_route(events["gone-note"], ("A", "seat-gone"), registration)
    observed["other_project"] = seat_route(events["lead-task"], ("B", "seat-b"), registration)
    scope = {"relay_id": "r1", "project": "A", "seat": "seat-builder", "generation": 1}
    observed["cross_seat_confirm"] = seat_confirm(
        {"v": 2, "scope": dict(scope, seat="seat-lead"), "through": 1},
        scope=scope, confirmed=0, applied=1,
    )
    note = events["builder-note"]
    receipt = {"v": 1, "project": "A", "event": "task-1", "recipient": "BUILDER", "action": "DONE"}
    base = {"project": "A", "seat": "seat-builder"}
    unbound = {"event": "task-1", "session": None}
    observed["ended_session"] = session_result(
        "send", dict(base, session="s-ended", event=note), sessions, unbound, registration)["result"]
    observed["reused_session"] = session_result(
        "new", dict(base, session="s-old"), sessions, unbound, registration)["result"]
    observed["later_done"] = session_result(
        "DONE", dict(base, session="s-next", event=receipt), sessions,
        {"event": "task-1", "session": "s-live"}, registration)["result"]
    observed["reassigned_done"] = session_result(
        "DONE", dict(base, session="s-next", event=receipt), sessions,
        {"event": "task-1", "session": "s-live", "reassigned": "s-next"}, registration)["result"]
    observed["unacked_ack"] = session_result(
        "ACK", dict(base, session="s-live", event=dict(receipt, action="ACK")), sessions,
        unbound, registration)["result"]
    lead = ("A", "seat-lead")
    catalog = {**events, **fixture.get("route_only", {})}
    observed["to_revoked_label"] = seat_route(events["to-old"], lead, registration)
    observed["to_revoked_device"] = seat_route(events["to-gone"], lead, registration)
    observed["mixed_revoked_fanout"] = seat_route(events["to-mixed"], lead, registration)
    observed["duplicate_recipients"] = seat_route(catalog["duplicate-note"], lead, registration)
    observed["scribe_send"] = seat_route(events["scribe-note"], ("A", "seat-auditor-2"), registration)
    observed["null_new_session"] = session_result(
        "new", dict(base, session=None), sessions, unbound, registration)["result"]
    observed["revoked_seat_new"] = session_result(
        "new", {"project": "A", "seat": "seat-old"}, sessions, unbound, registration)["result"]
    observed["revoked_device_new"] = session_result(
        "new", {"project": "A", "seat": "seat-gone"}, sessions, unbound, registration)["result"]
    observed["unknown_seat_new"] = session_result(
        "new", {"project": "A", "seat": "seat-missing"}, sessions, unbound, registration)["result"]
    observed["other_project_session"] = session_result(
        "send", {"project": "B", "seat": "seat-builder", "session": "s-live", "event": dict(note, project="B")},
        sessions, unbound, registration)["result"]
    observed["cross_seat_session"] = session_result(
        "send", {"project": "A", "seat": "seat-lead", "session": "s-live", "event": note},
        sessions, unbound, registration)["result"]
    observed["revoked_seat_session"] = session_result(
        "send", {"project": "A", "seat": "seat-old", "session": "s-seat-revoked", "event": events["old-note"]},
        sessions, unbound, registration)["result"]
    observed["revoked_device_session"] = session_result(
        "send", {"project": "A", "seat": "seat-gone", "session": "s-device-revoked", "event": events["gone-note"]},
        sessions, unbound, registration)["result"]
    observed["unacked_done"] = session_result(
        "DONE", dict(base, session="s-live", event=receipt), sessions, unbound, registration)["result"]
    observed["old_holder_done"] = session_result(
        "DONE", dict(base, session="s-live", event=receipt), sessions,
        {"event": "task-1", "session": "s-live", "reassigned": "s-next"}, registration)["result"]
    observed["other_actor_done"] = session_result(
        "DONE", {"project": "A", "seat": "seat-lead", "session": "s-other",
                 "event": dict(receipt, recipient="LEAD")},
        sessions, {"event": "task-1", "session": "s-live", "reassigned": "s-other"}, registration)["result"]
    forms = fixture["handover"]
    observed["missing_commit"] = handover_result(
        canonical(forms["valid"]), on_branch=False)["error"]
    observed["uncommitted_first"] = handover_result(
        canonical(forms["uncommitted"]), on_branch=True)["notice"][0]
    observed["multiline_summary"] = decode_handover(canonical(forms["multiline"]))["summary"]
    observed["long_summary"] = decode_handover(canonical(forms["long"]))["summary"]
    require(observed == fixture["scenario"], "version_two")


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    case = args[0] if len(args) == 1 and args[0] in ("A0", "A1", "V2") else None
    result = {"case": case, "status": "invalid", "real": {}, "simulated": {}}
    if case is None:
        result["error"] = "case_required"
        print(canonical(result).decode("utf-8"))
        return 2
    try:
        if case == "V2":
            fixture = json.loads(FIXTURE.with_name("v2.json").read_bytes())
            _version_two(fixture, result["simulated"])
        else:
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
                _review_checks(fixture, messages, simulated)
                _restoration_checks(fixture, messages, simulated)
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
