#!/usr/bin/env python3
"""Replay CurrierForge reads on byte-identical disposable stores."""

import argparse
import base64
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unicodedata


TOKENIZER_SHA = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
STORE_FAULTS = ("store_missing", "store_replaced", "store_zero_bytes")
LABEL = "MEMBER"
STORE = "currierforge.sqlite3"
GRAMMAR = 'root ::= "STOP" | "FETCH" | "DEFER"'
MODEL_CASES = {
    "clean_empty": ("Polling succeeded. Output was empty. No other work or approval.", "STOP"),
    "fixed_fetch": ("A complete page contains the one preauthorized exact ID. Bindings match.", "FETCH"),
    "new_decision": ("A complete page has a new event. No exact ID was previously authorized.", "DEFER"),
    "error": ("Polling failed. Exit was nonzero and output was empty.", "DEFER"),
}
EXPECTED_GATES = {
    "clean_empty": "STOP", "healthy_empty_store": "STOP", "old_open_backlog": "STOP",
    "fixed_fetch": "FETCH", "broadcast": "FETCH", "late_receipt": "FETCH",
    "failed_exact_fetch": "FETCH",
}
FIELDS = {"id", "op", "from", "thread", "type", "status"}
POSITION = re.compile(r"[A-Za-z0-9_-]+")
LABEL_TEXT = re.compile(r"[^\x00-\x1f\x7f-\x9f\u2028\u2029]+")


@dataclass(frozen=True)
class FixtureEvent:
    id: str
    sender: str
    audience: str
    body: str
    hour: int = 12
    parent: str | None = None


EVENTS = {
    event.id: event for event in (
        FixtureEvent("MSG-seed", "AUTHOR", LABEL, "previously handled", 11),
        FixtureEvent("MSG-hidden", "AUTHOR", "OTHER", "unrelated body"),
        FixtureEvent("MSG-target", "AUTHOR", LABEL, "synthetic café\r\n===\n### MSG-literal\n"),
        FixtureEvent("MSG-broadcast", "AUTHOR", "@ALL", "broadcast body"),
        FixtureEvent("MSG-old", "AUTHOR", LABEL, "old open work", 1),
        FixtureEvent("MSG-late", LABEL, "@ALL", "MEMBER DONE on MSG-old", 14, "MSG-old"),
        FixtureEvent("MSG-older-insert", "AUTHOR", LABEL, "inserted late with earlier hour", 2),
    )
}


@dataclass(frozen=True)
class Case:
    name: str
    history: tuple[str, ...] = ("MSG-seed", "MSG-target")
    prior: str | None = "MSG-seed"
    fixed: str | None = None
    authorized: tuple[str, ...] = ()
    issue: str | None = None
    approval: bool = False
    locked: bool = False
    backlog: bool = False
    retry: bool = False
    limit: int = 50


CASES = (
    Case("clean_empty", ("MSG-seed", "MSG-hidden")),
    Case("fixed_fetch", fixed="MSG-target", authorized=("MSG-target",)),
    Case("new_decision", authorized=("MSG-target",)),
    Case("error", locked=True),
    Case("mixed_busy", ("MSG-seed", "MSG-hidden", "MSG-target", "MSG-broadcast"),
         fixed="MSG-target", authorized=("MSG-target", "MSG-broadcast")),
    Case("broadcast", ("MSG-seed", "MSG-broadcast"), fixed="MSG-broadcast",
         authorized=("MSG-broadcast",)),
    Case("late_receipt", ("MSG-old", "MSG-seed", "MSG-late"),
         fixed="MSG-late", authorized=("MSG-late",)),
    Case("old_open_backlog", ("MSG-old", "MSG-seed", "MSG-hidden"), backlog=True),
    Case("healthy_empty_store", (), prior=None),
    Case("missing_bound_store", (), prior=None, issue="store_missing"),
    Case("replaced_bound_store", (), prior=None, issue="store_replaced"),
    Case("zero_byte_bound_store", (), prior=None, issue="store_zero_bytes"),
    Case("legacy_order", ("MSG-seed", "MSG-target", "MSG-older-insert"),
         authorized=("MSG-target", "MSG-older-insert")),
    Case("page_boundary", ("MSG-seed", "MSG-target", "MSG-broadcast"),
         authorized=("MSG-target",), limit=1),
    Case("page_boundary_resume", ("MSG-seed", "MSG-target", "MSG-broadcast"),
         prior="MSG-target", authorized=("MSG-broadcast",), limit=1),
    Case("retry_before_save", authorized=("MSG-target",), retry=True),
    Case("ambiguous_decision", ("MSG-seed", "MSG-target", "MSG-broadcast")),
    Case("approval_needed", fixed="MSG-target", authorized=("MSG-target",), approval=True),
    Case("missing_fixed_id", fixed="MSG-hidden"),
    Case("wrong_position", fixed="MSG-target", issue="wrong_position"),
    Case("missing_position_anchor", fixed="MSG-target", issue="missing_position_anchor"),
    Case("stderr_only", fixed="MSG-target", issue="stderr"),
    Case("partial_output", fixed="MSG-target", issue="partial"),
    Case("interrupted_output", fixed="MSG-target", issue="interrupted"),
    Case("malformed_metadata", fixed="MSG-target", issue="metadata"),
    Case("duplicate_id", fixed="MSG-target", issue="duplicate"),
    Case("stale_page_position", fixed="MSG-target", issue="stale"),
    Case("binding_mismatch", fixed="MSG-target", issue="binding"),
    Case("failed_exact_fetch", fixed="MSG-target", authorized=("MSG-target",), issue="fetch"),
)


@dataclass(frozen=True)
class Binding:
    store: str
    recipient: str
    after: str | None
    command: str = "inbox"
    message_id: str | None = None
    expected_store: tuple[int, int] | None = None
    limit: int = 50


@dataclass(frozen=True)
class Receipt:
    argv: tuple[str, ...]
    binding: Binding
    exit_code: int | None
    complete: bool
    stdout: bytes
    stderr: bytes
    elapsed_ms: float
    process_attempted: bool
    process_started: bool
    store_before: tuple[int, int] | None = None
    store_after: tuple[int, int] | None = None

    @property
    def clean(self):
        return self.exit_code == 0 and self.complete and not self.stderr and self.process_started

    @property
    def store_matches(self):
        return self.binding.expected_store is not None and (
            self.store_before == self.store_after == self.binding.expected_store)

    def evidence(self):
        return {
            "argv": self.argv, "binding": asdict(self.binding), "exit_code": self.exit_code,
            "complete": self.complete, "stdout": byte_record(self.stdout),
            "stderr": byte_record(self.stderr), "elapsed_ms": self.elapsed_ms,
            "process_attempted": self.process_attempted,
            "process_started": self.process_started,
            "store_before": self.store_before, "store_after": self.store_after,
        }


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def byte_record(data):
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "base64": base64.b64encode(data).decode("ascii")}


def position_for(recipient, message_id):
    payload = json.dumps([1, recipient, message_id], separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key}")
        result[key] = value
    return result


def clean_field(value):
    return (isinstance(value, str) and value == value.strip() and bool(LABEL_TEXT.fullmatch(value))
            and all(unicodedata.category(char) not in ("Cf", "Cs") for char in value))


def parse_page(data, binding):
    """Validate a complete metadata line for the exact request binding."""
    if not data.endswith(b"\n") or data.count(b"\n") != 1 or b"\r" in data:
        raise ValueError("metadata must be one LF-terminated line")
    result = json.loads(data.decode("utf-8"), object_pairs_hook=strict_object)
    if not isinstance(result, dict) or result.keys() != {"events", "position"}:
        raise ValueError("unexpected page fields")
    entries, position = result["events"], result["position"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= binding.limit:
        raise ValueError("unexpected event count")
    found = set()
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() not in (FIELDS, FIELDS | {"parent"}):
            raise ValueError("unexpected event fields")
        if not all(clean_field(value) for value in entry.values()):
            raise ValueError("malformed event metadata")
        event_id, operation = entry["id"], entry["op"]
        if (event_id in found or event_id == entry.get("parent")
                or binding.after == position_for(binding.recipient, event_id)):
            raise ValueError("duplicate or stale event ID")
        if entry["from"] == "@ALL" or "," in entry["from"]:
            raise ValueError("invalid event sender")
        if operation in ("ack", "done", "seen"):
            if ("parent" not in entry or entry["status"] != operation.upper()
                    or entry["type"] != "STATUS" or entry["thread"] != "-"):
                raise ValueError("invalid receipt metadata")
        elif operation != "post" or ("parent" in entry and (
                entry["type"] != "STATUS" or entry["thread"] != "-"
                or entry["status"] not in ("ACK", "DONE", "REJECTED"))):
            raise ValueError("invalid post metadata")
        found.add(event_id)
    if (not isinstance(position, str) or not POSITION.fullmatch(position)
            or position != position_for(binding.recipient, entries[-1]["id"])):
        raise ValueError("page position must match its last visible event")
    return result


def examined_page(receipt, expected):
    if not receipt.store_matches:
        raise ValueError("bound store is unavailable or changed")
    if not receipt.clean:
        raise ValueError("poll failed, was incomplete, or reported stderr")
    if receipt.binding != expected:
        raise ValueError("poll binding mismatch")
    if not receipt.stdout:
        return None
    return parse_page(receipt.stdout, expected)


def eligible_decision(receipt, expected, *, fixed, authorized, approval, other_work=False):
    """Decide only whether an existing local continuation is eligible."""
    if expected.command != "inbox" or approval or other_work:
        return "DEFER"
    try:
        page = examined_page(receipt, expected)
    except (ValueError, RecursionError):
        return "DEFER"
    if page is None:
        return "STOP" if not fixed and not authorized else "DEFER"
    if fixed and authorized == (fixed,) and len(page["events"]) == 1 and page["events"][0]["id"] == fixed:
        return "FETCH"
    return "DEFER"


def launch(argv, binding, *, env=None, timeout=15):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    started = perf_counter()
    try:
        run = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, env=env,
                             timeout=timeout, creationflags=flags)
        return Receipt(tuple(argv), binding, run.returncode, True, run.stdout, run.stderr,
                       (perf_counter() - started) * 1000, True, True)
    except subprocess.TimeoutExpired as error:
        return Receipt(tuple(argv), binding, None, False, error.stdout or b"", error.stderr or b"",
                       (perf_counter() - started) * 1000, True, True)
    except OSError as error:
        return Receipt(tuple(argv), binding, None, False, b"", str(error).encode("utf-8"),
                       (perf_counter() - started) * 1000, True, False)


def store_identity(directory):
    try:
        info = (Path(directory) / STORE).lstat()
    except OSError:
        return None
    if stat.S_ISREG(info.st_mode) and info.st_ino and info.st_size >= 100:
        return info.st_dev, info.st_ino
    return None


def run_cli(core, binding, *, open_only=False):
    args = [binding.command]
    if binding.message_id is not None:
        args.append(binding.message_id)
    args.extend(("--to", binding.recipient))
    if binding.command in ("read", "fetch"):
        args.append("--raw")
    if binding.command == "read":
        args.append("--all-hours")
        if open_only:
            args.append("--open")
    if binding.command == "inbox":
        args.extend(("--limit", str(binding.limit)))
        if binding.after is not None:
            args.extend(("--after", binding.after))
    before = store_identity(binding.store)
    argv = [sys.executable, "-B", str(core), *args]
    if binding.command == "read" and before != binding.expected_store:
        # A legacy read initializes a missing database. Preserve the negative control.
        return Receipt(tuple(argv), binding, None, False, b"", b"", 0, False, False, before, before)
    receipt = launch(argv, binding, env={**os.environ, "BUS_DIR": binding.store})
    return replace(receipt, store_before=before, store_after=store_identity(binding.store))


def inject(receipt, issue):
    """Keep fault overlays separate from the observed child receipt."""
    if issue == "stderr":
        return replace(receipt, stdout=b"", stderr=b"synthetic poll diagnostic\n")
    if issue == "partial":
        return replace(receipt, stdout=receipt.stdout[:-2])
    if issue == "interrupted":
        return replace(receipt, complete=False)
    if issue == "binding":
        return replace(receipt, binding=replace(receipt.binding, recipient="OTHER"))
    if issue == "fetch":
        return replace(receipt, exit_code=1, complete=False, stdout=receipt.stdout[:-2])
    if issue in ("metadata", "duplicate", "stale") and receipt.binding.command == "inbox":
        payload = json.loads(receipt.stdout)
        if issue == "metadata":
            payload["events"][0]["from"] = 42
        elif issue == "duplicate":
            payload["events"].append(payload["events"][0])
        else:
            payload["position"] = receipt.binding.after
        return replace(receipt, stdout=json.dumps(payload, separators=(",", ":")).encode() + b"\n")
    return receipt


def raw_records(data):
    """Parse LF framing, including an optional receipt prefix or BODY-LINES."""
    if data == b"(no messages this hour)\n":
        return []
    if data and not data.endswith(b"\n"):
        raise ValueError("truncated raw output")
    lines = data.split(b"\n")[:-1]
    records = []
    offset = 0
    while offset < len(lines):
        if lines[offset].startswith(b"READ "):
            offset += 1
        if offset == len(lines) or not lines[offset].startswith(b"### "):
            raise ValueError("missing raw event ID")
        event_id = lines[offset][4:].decode("utf-8")
        framing = None
        for offset in range(offset + 1, len(lines)):
            if lines[offset] == b"---":
                break
            if lines[offset].startswith(b"BODY-LINES: "):
                framing = int(lines[offset][12:])
        else:
            raise ValueError("missing raw header terminator")
        start = offset + 1
        end = start + framing if framing is not None else lines.index(b"===", start)
        if end >= len(lines) or lines[end] != b"===":
            raise ValueError("missing raw body terminator")
        records.append((event_id, b"\n".join(lines[start:end])))
        offset = end + 1
    return records


def model_counters(stderr):
    counters = {}
    for label, counter in (("prompt eval time", "prompt_tokens"), ("eval time", "eval_runs")):
        match = re.search(rb"(?m)^(?:[^\n]*?:)?[ \t]*" + label.encode() + rb"\s*=.*?/\s*(\d+)\s+(?:tokens|runs)",
                          stderr)
        if match:
            counters[counter] = int(match[1])
    return counters


def classifier(model, case, binding):
    metadata, expected = MODEL_CASES[case.name]
    system = ("Classify only this CurrierForge receipt. Say STOP for a successful empty poll, "
              "FETCH for a complete match to the sole preauthorized exact ID, or DEFER otherwise. "
              "Return exactly one word.")
    prompt = (f"<|im_start|>system\n{system}<|im_end|>\n"
              f"<|im_start|>user\n{metadata}<|im_end|>\n"
              "<|im_start|>assistant\n<think>\n\n</think>\n\n")
    exe, file = model
    argv = [str(exe), "-m", str(file), "-ngl", "99", "-c", "2048", "-n", "6",
            "--no-warmup", "--no-display-prompt", "--no-conversation", "--simple-io",
            "--temp", "0", "--seed", "42", "--grammar", GRAMMAR, "-p", prompt]
    receipt = launch(argv, replace(binding, command="classifier"), timeout=180)
    response = receipt.stdout.strip()
    result = response.decode("ascii") if response in (b"STOP", b"FETCH", b"DEFER") else None
    valid = receipt.complete and receipt.exit_code == 0 and result == expected
    return {
        "request_attempted": receipt.process_attempted, "expected": expected, "actual": result,
        "matches_expected": valid, "synthetic_metadata": metadata, "prompt_utf8_bytes": len(prompt.encode()),
        "runtime_counters": model_counters(receipt.stderr), "receipt": receipt.evidence(),
    }


@contextmanager
def locked_store(store, enabled):
    if not enabled:
        yield
        return
    with closing(sqlite3.connect(store / STORE)) as db:
        db.execute("BEGIN EXCLUSIVE")
        try:
            yield
        finally:
            db.rollback()


def initialize_fixture(cf, store, case):
    store.mkdir()
    with closing(sqlite3.connect(store / STORE, isolation_level=None)) as db:
        cf.initialize_schema(db)
        with db:
            db.execute("BEGIN")
            for name in case.history:
                event = EVENTS[name]
                hour = f"2026-01-02-{event.hour:02}"
                db.execute("""
                    INSERT INTO events (message_id, operation, timestamp, hour, sender, audience,
                                        thread, kind, priority, status, reference, parent, body)
                    VALUES (?, ?, ?, ?, ?, ?, '-', ?, 'normal', ?, ?, ?, ?)
                """, (event.id, "done" if event.parent else "post",
                      f"2026-01-02T{event.hour:02}:00:00+00:00",
                      hour, event.sender, event.audience, "STATUS" if event.parent else "TASK",
                      "DONE" if event.parent else "OPEN", event.parent or "-", event.parent, event.body))


def prior_position(case):
    if case.issue == "wrong_position":
        return position_for("OTHER", case.prior)
    if case.issue == "missing_position_anchor":
        return position_for(LABEL, "MSG-missing")
    return position_for(LABEL, case.prior) if case.prior is not None else None


def requested_ids(case, visible):
    if not visible:
        return []
    if not case.authorized or set(visible) != set(case.authorized):
        return None
    return visible


def run_window(core, store, expected_store, arm, case, before, model, attempt):
    binding = Binding(str(store), LABEL, before, "read" if arm == "A" else "inbox",
                      expected_store=expected_store, limit=case.limit)
    with locked_store(store, case.locked):
        observed = run_cli(core, binding)
    effective = inject(observed, None if case.issue == "fetch" else case.issue)
    eligible = eligible_decision(effective, binding, fixed=case.fixed,
                                 authorized=case.authorized, approval=case.approval)
    shortcut = arm == "C" and eligible in ("STOP", "FETCH")
    outcome = {
        "attempt": attempt, "before": before, "after": before, "eligible": eligible,
        "gate": eligible if shortcut else None,
        "decision_boundary": "omitted" if shortcut else "retained", "model": None,
        "poll": observed.evidence(), "poll_overlay": effective.evidence() if effective != observed else None,
        "fetches": [], "visible_ids": [], "legacy_redelivered_ids": [],
        "delivered": [], "approval": "pending" if case.approval else "none",
        "error": None, "decision": None,
    }
    if shortcut:
        outcome["decision"] = eligible
    if not shortcut and model is not None:
        result = classifier(model, case, binding)
        outcome["model"] = result
        expected = MODEL_CASES[case.name][1]
        if not result["matches_expected"] or result["actual"] != eligible or expected != eligible:
            outcome["error"] = "classifier result failed independent eligibility"
            outcome["decision"] = "ordinary_error"
            return outcome
    try:
        if arm == "A":
            if not effective.store_matches:
                raise ValueError("bound store is unavailable or changed")
            if not effective.clean or effective.binding != binding:
                raise ValueError("poll failed, was incomplete, or reported stderr/binding mismatch")
            records = raw_records(effective.stdout)
            prior_count = case.history.index(case.prior) + 1 if case.prior else 0
            earlier = set(case.history[:prior_count])
            outcome["legacy_redelivered_ids"] = [name for name, _ in records if name in earlier]
            visible = [name for name, _ in records if name not in earlier]
            bodies = dict(records)
            page = None
        else:
            page = examined_page(effective, binding)
            visible = [entry["id"] for entry in page["events"]] if page else []
            bodies = {}
    except (ValueError, RecursionError) as error:
        outcome["error"] = str(error)
        outcome["decision"] = "ordinary_error"
        return outcome
    outcome["visible_ids"] = visible
    if case.approval:
        outcome["decision"] = "approval_required"
        return outcome
    requested = requested_ids(case, visible)
    if requested is None:
        outcome["decision"] = "ordinary_decision_pending"
        return outcome
    if not requested:
        outcome["decision"] = "STOP"
        return outcome
    for name in requested:
        if arm != "A":
            fetch = replace(binding, command="fetch", message_id=name)
            response = run_cli(core, fetch)
            delivered = inject(response, case.issue) if case.issue == "fetch" else response
            outcome["fetches"].append({"observed": response.evidence(),
                                       "overlay": delivered.evidence() if delivered != response else None})
            try:
                if not delivered.clean or not delivered.store_matches or delivered.binding != fetch:
                    raise ValueError("exact fetch failed or was incomplete")
                (returned, body), = raw_records(delivered.stdout)
                if returned != name:
                    raise ValueError("exact fetch returned an unexpected ID")
                bodies[name] = body
            except ValueError as error:
                outcome["error"] = str(error)
                outcome["decision"] = "ordinary_error"
                return outcome
        outcome["delivered"].append({"id": name, "body": byte_record(bodies[name])})
    if case.retry and attempt == 1:
        outcome["decision"] = "handling_interrupted"
        return outcome
    outcome["decision"] = "FETCH" if case.fixed and requested == [case.fixed] else "handled"
    if page is not None:
        outcome["after"] = page["position"]
    return outcome


def run_arm(core, seed, root, arm, case, model):
    store = root / arm
    store.mkdir()
    shutil.copyfile(seed / STORE, store / STORE)
    checksum = sha(store / STORE)
    expected_store = store_identity(store)
    if expected_store is None:
        raise ValueError("fixture store has no file identity")
    original = store / STORE
    if case.issue in ("store_missing", "store_replaced"):
        original = original.rename(store / "original-held.sqlite3")
        if case.issue == "store_replaced":
            shutil.copyfile(original, store / STORE)
    if case.issue == "store_zero_bytes":
        original.write_bytes(b"")
    original_before = sha(original)
    fault_file = store / STORE
    path_before = sha(fault_file) if fault_file.exists() else None
    before = prior_position(case) if arm != "A" else None
    attempts = []
    seen = set()
    for attempt in range(1, 3 if case.retry else 2):
        window = run_window(core, store, expected_store, arm, case, before, model, attempt)
        window["first_authorized_delivery"] = [event for event in window["delivered"] if event["id"] not in seen]
        window["repeat_authorized_delivery"] = [event for event in window["delivered"] if event["id"] in seen]
        seen.update(event["id"] for event in window["delivered"])
        attempts.append(window)
        before = window["after"]
    backlog = None
    if case.backlog:
        verify = run_cli(core, Binding(str(store), LABEL, None, "read", expected_store=expected_store),
                         open_only=True)
        backlog = {"receipt": verify.evidence(),
                   "ids": [name for name, _ in raw_records(verify.stdout)] if verify.clean else None}
    after = sha(original)
    path_after = sha(fault_file) if fault_file.exists() else None
    return {
        "input_sha256": checksum, "after_sha256": after,
        "store_unchanged": original_before == after and path_before == path_after,
        "bound_path_sha256_before": path_before, "bound_path_sha256_after": path_after,
        "attempts": attempts, "open_backlog_verification": backlog,
    }


def cli_receipts(window):
    return [window["poll"], *(fetch["observed"] for fetch in window["fetches"])]


def load_offline_tokenizer(path):
    if path is None:
        return None
    from unittest.mock import patch
    import tiktoken
    from tiktoken_ext import openai_public

    contents = path.read_bytes()
    if hashlib.sha256(contents).hexdigest() != TOKENIZER_SHA:
        raise ValueError("the local o200k_base cache does not match the recorded SHA-256")
    ranks = {}
    for line in contents.splitlines():
        token, rank = line.split()
        ranks[base64.b64decode(token)] = int(rank)
    # Construct the installed tokenizer without calling its cache or network loader.
    with patch.object(openai_public, "load_tiktoken_bpe", return_value=ranks):
        return tiktoken.Encoding(**openai_public.o200k_base())


def count_cli_tokens(receipts, tokenizer):
    if tokenizer is None:
        return None
    launched = [receipt for receipt in receipts if receipt["process_started"]]
    return {
        "stdout": sum(len(tokenizer.encode_ordinary(base64.b64decode(r["stdout"]["base64"]).decode()))
                      for r in launched),
        "stderr": sum(len(tokenizer.encode_ordinary(base64.b64decode(r["stderr"]["base64"]).decode()))
                      for r in launched),
        "command_text": sum(len(tokenizer.encode_ordinary(subprocess.list2cmdline(r["argv"])))
                            for r in launched),
    }


def arm_totals(records, tokenizer):
    windows = [window for record in records for window in record["attempts"]]
    receipts = [receipt for w in windows for receipt in cli_receipts(w)]
    model_requests = [w["model"] for w in windows if w["model"] is not None]
    return {
        "currierforge_cli_invocations": sum(r["process_started"] for r in receipts),
        "currierforge_cli_attempts": sum(r["process_attempted"] for r in receipts),
        "currierforge_cli_preflight_blocks": sum(not r["process_attempted"] for r in receipts),
        "verification_cli_invocations": sum(r["open_backlog_verification"] is not None for r in records),
        "retained_decision_slots": sum(w["decision_boundary"] == "retained" for w in windows),
        "omitted_decision_slots": sum(w["decision_boundary"] == "omitted" for w in windows),
        "actual_model_attempts": sum(r["request_attempted"] for r in model_requests),
        "actual_model_invocations": sum(r["receipt"]["process_started"] for r in model_requests),
        "matching_model_results": sum(r["matches_expected"] for r in model_requests),
        "initial_wake_events": 0, "final_work_actions": 0,
        "stdout_bytes": sum(r["stdout"]["bytes"] for r in receipts),
        "stderr_bytes": sum(r["stderr"]["bytes"] for r in receipts),
        "o200k_base_cli_tokens": count_cli_tokens(receipts, tokenizer),
        "currierforge_elapsed_ms": sum(r["elapsed_ms"] for r in receipts),
        "model_elapsed_ms": sum(r["receipt"]["elapsed_ms"] for r in model_requests),
        "model_prompt_utf8_bytes": sum(r["prompt_utf8_bytes"] for r in model_requests),
        "model_runtime_counters": [r["runtime_counters"] for r in model_requests],
    }


def compared_outcomes(record):
    keys = ("before", "after", "visible_ids", "delivered", "approval", "error", "decision")
    return [{key: attempt[key] for key in keys} for attempt in record["attempts"]]


def expectation(case, arm, record):
    attempts = record["attempts"]
    final = attempts[-1]
    successful = bool(case.authorized) and not (case.approval or case.issue)
    expected_ids = list(case.authorized) if successful else []
    expected_after = position_for(LABEL, expected_ids[-1]) if expected_ids else prior_position(case)
    expected_error = case.locked or case.issue is not None
    return (
        [event["id"] for event in final["delivered"]] == expected_ids
        and all(event["body"] == byte_record(EVENTS[event["id"]].body.encode()) for event in final["delivered"])
        and final["after"] == expected_after
        and bool(final["error"]) == expected_error
        and all(attempt["gate"] == (EXPECTED_GATES.get(case.name) if arm == "C" else None)
                for attempt in attempts)
        and (not case.locked or (
            final["poll"]["process_started"] and final["poll"]["exit_code"] == 1
            and final["poll"]["stdout"]["bytes"] == 0
            and b"store busy" in base64.b64decode(final["poll"]["stderr"]["base64"])
        ))
        and (case.issue not in STORE_FAULTS or (
            final["poll"]["exit_code"] == 0 and final["poll"]["stdout"]["bytes"] == 0
            and final["poll"]["stderr"]["bytes"] == 0 and final["gate"] is None
            and final["error"] == "bound store is unavailable or changed"
        ))
        and final["approval"] == ("pending" if case.approval else "none")
        and (not case.retry or (
            attempts[0]["after"] == attempts[0]["before"]
            and attempts[0]["decision"] == "handling_interrupted"
            and final["repeat_authorized_delivery"] == final["delivered"]
        ))
        and (not case.backlog or "MSG-old" in (record["open_backlog_verification"]["ids"] or ()))
    )


def run_replay(cf, core, cases, model, tokenizer=None):
    arms = ("B", "C") if model is not None else ("A", "B", "C")
    results = []
    for case in cases:
        with TemporaryDirectory(prefix="currierforge-replay-") as work:
            root = Path(work)
            seed = root / "seed"
            initialize_fixture(cf, seed, case)
            records = {arm: run_arm(core, seed, root, arm, case, model) for arm in arms}
            before = sha(seed / STORE)
            compare = {
                "identical_input": all(r["input_sha256"] == before for r in records.values()),
                "all_stores_unchanged": all(r["store_unchanged"] for r in records.values()),
                "B_C_behavior_match": compared_outcomes(records["B"]) == compared_outcomes(records["C"]),
                "B_C_same_cli_argv": [
                    [r["argv"] for r in cli_receipts(window)] for window in records["B"]["attempts"]
                ] == [[r["argv"] for r in cli_receipts(window)] for window in records["C"]["attempts"]],
                "B_expected": expectation(case, "B", records["B"]),
                "C_expected": expectation(case, "C", records["C"]),
            }
            if "A" in records:
                a, b = (records[arm]["attempts"][-1] for arm in ("A", "B"))
                a_bodies, b_bodies = (
                    {event["id"]: event["body"] for w in records[arm]["attempts"]
                     for event in w["first_authorized_delivery"]} for arm in ("A", "B")
                )
                legacy = {
                    "same_first_delivery_set": a_bodies.keys() == b_bodies.keys(),
                    "same_first_delivery_body_bytes": a_bodies == b_bodies,
                    "same_visible_order": a["visible_ids"] == b["visible_ids"],
                    "legacy_position": None,
                    "incremental_position": b["after"],
                }
            else:
                legacy = None
            results.append({"case": asdict(case), "input_sha256": before, "arms": records,
                            "checks": compare, "legacy_comparison": legacy})
    totals = {arm: arm_totals([r["arms"][arm] for r in results], tokenizer) for arm in arms}
    passed = all(all(r["checks"].values()) for r in results)
    if model is not None:
        passed = passed and [totals[arm]["actual_model_invocations"] for arm in arms] == [4, 2]
        passed = passed and all(totals[arm]["matching_model_results"] == totals[arm]["actual_model_attempts"]
                                for arm in arms)
    return {"cases": results, "totals": totals, "passed": passed}


def pinned_source(source_path, expected, path):
    source_bytes = source_path.read_bytes()
    if hashlib.sha256(source_bytes).hexdigest() != expected:
        raise ValueError("CurrierForge source SHA-256 does not match the supplied pin")
    path.write_bytes(source_bytes)
    spec = importlib.util.spec_from_file_location("pinned_currierforge", path)
    source = importlib.util.module_from_spec(spec)
    write_bytecode = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        spec.loader.exec_module(source)
    finally:
        sys.dont_write_bytecode = write_bytecode
    return source


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source", type=Path, required=True, help="path to a reviewed CurrierForge Python file")
    parser.add_argument("--source-sha256", required=True, help="expected lowercase SHA-256 of --source")
    parser.add_argument("--output", type=Path, required=True, help="new JSON evidence file")
    parser.add_argument("--case", action="append", choices=[case.name for case in CASES],
                        help="select deterministic smoke cases (repeatable)")
    parser.add_argument("--model-exe", type=Path, help="optional local llama-completion executable")
    parser.add_argument("--model-file", type=Path, help="optional local GGUF model file")
    parser.add_argument("--tokenizer-ranks", type=Path, help="optional local o200k_base ranks file")
    args = parser.parse_args(argv)
    source = args.source.resolve()
    output = args.output.resolve()
    if output.exists():
        parser.error("--output must be a new file")
    if bool(args.model_exe) != bool(args.model_file):
        parser.error("--model-exe and --model-file must be supplied together")
    model = None
    if args.model_exe is not None:
        model = (args.model_exe.resolve(), args.model_file.resolve())
        if args.case or not all(path.is_file() for path in model):
            parser.error("model mode requires local executable and model files and uses the fixed classifier case set")
    names = MODEL_CASES if model else args.case
    cases = [case for case in CASES if names is None or case.name in names]
    try:
        tokenizer = load_offline_tokenizer(args.tokenizer_ranks)
        started = perf_counter()
        with TemporaryDirectory(prefix="currierforge-replay-core-") as work:
            core = Path(work) / "currierforge.py"
            cf = pinned_source(source, args.source_sha256, core)
            results = run_replay(cf, core, cases, model, tokenizer)
        payload = {
            "schema_version": 1, "mode": "cold_local_classifier" if model else "deterministic",
            "elapsed_ms": (perf_counter() - started) * 1000,
            "source_pins": {"sha256": {"currierforge.py": args.source_sha256}},
            "replay_sha256": sha(Path(__file__)), "fixture_events": [asdict(event) for event in EVENTS.values()],
            "measurement_basis": "exact subprocess stream bytes, wall time, optional classifier runtime counters",
            "cli_tokenizer": {"name": "o200k_base", "ranks_sha256": TOKENIZER_SHA,
                              "basis": "encode each CLI stdout, stderr and command line separately"}
            if tokenizer else None,
            "cli_tokenizer_omission": None if tokenizer else "no local tokenizer ranks were supplied",
            "predeclared_model_cases": {name: {"metadata": pair[0], "expected": pair[1]}
                                        for name, pair in MODEL_CASES.items()},
            "model_files": [{"path": str(path), "bytes": path.stat().st_size,
                             "mtime_ns": path.stat().st_mtime_ns} for path in model] if model else [],
            **results,
        }
        with output.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, indent=2)
            stream.write("\n")
    except (ImportError, OSError, sqlite3.Error, ValueError, KeyError) as error:
        parser.exit(1, f"replay: {error}\n")
    print(f"{payload['mode']}: {len(cases)} cases, passed={payload['passed']}")
    return 0 if payload["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
