"""Run LOCALSETUP plan sections A and B against one target and record each plan criterion.

    python -I -B compare.py a --target go.json --label A1 --out a1.json
    python -I -B compare.py b --target go.json --reference reference.json --work DIR --out b.json

A target file is JSON: {"name": ..., "artifact": PATH, "prefix": [...], "command": [...], "setup": [...], "store": PATH}.
"{artifact}" in a list is replaced by the artifact path. "prefix" is put before every command, for example
`docker exec` into the clean image where the target runs. README.md states what a prototype must provide.
"""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time

HIDE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SECONDS = 30
STORE_NAME = "currierforge.sqlite3"
MESSAGE_ID = re.compile(rb"MSG-\S+")
STAMP = re.compile(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)")
OK = (0, b"ok")
WRITER = {"application_id": 0x43524647, "user_version": 3, "journal_mode": "delete", "synchronous": 2,
          "foreign_keys": 1, "busy_timeout_ms": 2000, "begin": "BEGIN IMMEDIATE"}
FORBIDDEN_TOOLS = ("git", "python", "python3", "node", "npm", "gcc", "cc", "go", "cargo", "rustc", "sqlite3")
BODIES = {
    "plain": b"Check the change\n",
    "no final line feed": b"last line",
    "two final line feeds": b"text\n\n",
    "crlf": b"first\r\nsecond\r\n",
    "lone cr": b"first\rsecond\n",
    "separators": b"---\n===\n### MSG-fake\n",
    "utf-8": "\ufeffcaf\u00e9 / cafe\u0301 / \U0001f9ea\n".encode("utf-8"),
}
DEVIATION = ("The harness is Python. Plan section A allows only the verified executable, so the interpreter is kept "
             "outside the test profile and off the test user's PATH. The first criterion records that check.")
NOT_MEASURED = (
    "bundling: link record, imports and runtime module loads",
    "bundling: network denied and no sidecar or download",
    "A: fresh standard-user profile, offline, without admin rights",
    "A: settings, aliases, listeners and scheduled services unchanged by setup",
    "A: manual actions to first reply",
    "decision step 4: first launch against warm launches, with sample count, median and p95",
    "decision step 4: recurring update work",
    "A3: journal file permissions while a journal exists",
    "B: error output (exit code, stdout, stderr) of refused commands against the reference",
    "B: inbox paging with cursors beyond one page",
    "bundling: network denied on Windows (only the Linux containers run without a network)",
)


class Target:
    def __init__(self, path):
        spec = json.loads(Path(path).read_text(encoding="utf-8"))
        self.name = spec["name"]
        self.artifact = spec.get("artifact")
        self.prefix = spec.get("prefix", [])
        self.command = [item.replace("{artifact}", self.artifact or "") for item in spec["command"]]
        self.setup = [item.replace("{artifact}", self.artifact or "") for item in spec.get("setup", [])]
        self.store = spec.get("store") and Path(os.path.expandvars(os.path.expanduser(spec["store"])))

    def start(self, arguments, *, store, extra=None):
        """Start one new process. Without a store the target uses the profile's own default store."""
        return self._start([*self.command, *arguments], store, extra)

    def shell(self, script, *arguments, store, extra=None):
        """Run a POSIX shell script where the target runs, with the target's environment."""
        return finish(self._start(["/bin/sh", "-c", script, *arguments], store, extra))

    def _start(self, argv, store, extra):
        return subprocess.Popen([*self.prefix, *argv], env=self.environment(store, extra), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=HIDE)

    def environment(self, store, extra):
        if store is None:
            environment = {key: value for key, value in os.environ.items() if key != "BUS_DIR"}
        else:
            home = str(Path(store).parent)
            environment = dict.fromkeys(("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_STATE_HOME",
                                         "TMP", "TEMP", "TMPDIR"), home)
            environment.update(BUS_DIR=str(store), PATH="")
            if os.name == "nt":
                environment["SystemRoot"] = os.environ["SystemRoot"]
        environment.update(extra or {})
        return environment

    def run(self, *arguments, store, extra=None):
        return finish(self.start(arguments, store=store, extra=extra))


def finish(process):
    """Return (exit code, stdout, stderr). The exit code is None when the process had to be killed."""
    try:
        out, err = process.communicate(timeout=SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        out, err = process.communicate()
        return None, out, err
    return process.returncode, out, err


def said_ok(result):
    return (result[0], result[1].strip()) == OK


class Record:
    def __init__(self, section, target):
        self.rows, self.section, self.target = [], section, target

    def check(self, name, function):
        try:
            observed = function()
            status = ("not applicable" if "not_applicable" in observed else "not measured" if "not_measured" in observed
                      else "fail" if "fail" in observed else "pass")
        except Exception as error:  # one broken check must not hide the others
            status, observed = "error", {"error": f"{type(error).__name__}: {error}"}
        self.rows.append({"criterion": name, "status": status, "observed": observed})

    def write(self, path, **facts):
        rows = self.rows + [{"criterion": name, "status": "not measured", "observed": {}} for name in NOT_MEASURED]
        report = {"section": self.section, "target": self.target.name, "host": host_facts(self.target), **facts,
                  "criteria": rows}
        Path(path).write_text(json.dumps(report, indent=2, sort_keys=True, default=repr) + "\n", encoding="utf-8")
        return int(any(row["status"] in ("fail", "error") for row in self.rows))


def expect(condition, message, **observed):
    """Return the observation, marked as failed when the condition does not hold."""
    return observed if condition else dict(observed, fail=message)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def snapshot(directory):
    return {path.relative_to(directory).as_posix(): sha256(path)
            for path in sorted(Path(directory).rglob("*")) if path.is_file()}


def executable_kind(path):
    """Read the native format, CPU and loader from the file itself."""
    data = Path(path).read_bytes()
    if data[:2] == b"MZ":
        header = struct.unpack_from("<I", data, 0x3C)[0]
        return {"format": "PE", "machine": hex(struct.unpack_from("<H", data, header + 4)[0])}
    if data[:4] != b"\x7fELF":
        return {"format": "unknown"}
    wide, order = data[4] == 2, "<" if data[5] == 1 else ">"
    word = order + ("Q" if wide else "I")
    table = struct.unpack_from(word, data, 32 if wide else 28)[0]
    size, count = struct.unpack_from(order + "HH", data, 54 if wide else 42)
    loader = None
    for entry in range(table, table + size * count, size):
        if struct.unpack_from(order + "I", data, entry)[0] == 3:
            start = struct.unpack_from(word, data, entry + (8 if wide else 4))[0]
            length = struct.unpack_from(word, data, entry + (32 if wide else 16))[0]
            loader = data[start:start + length].rstrip(b"\0").decode("ascii", "replace")
    return {"format": "ELF", "bits": 64 if wide else 32, "loader": loader,
            "machine": hex(struct.unpack_from(order + "H", data, 18)[0])}


def host_facts(target):
    facts = {"platform": platform.platform(), "machine": platform.machine(), "libc": platform.libc_ver(),
             "harness_python": sys.version.split()[0], "harness_interpreter": sys.executable,
             "harness_sqlite": sqlite3.sqlite_version, "prefix": target.prefix}
    release = Path("/etc/os-release")
    if release.is_file():
        facts["os_release"] = release.read_text(encoding="utf-8", errors="replace")
    if target.artifact and Path(target.artifact).is_file():
        facts["artifact"] = {"path": target.artifact, "sha256": sha256(target.artifact),
                             **executable_kind(target.artifact)}
    return facts


def rows(store, sql, arguments=()):
    with closing(sqlite3.connect((Path(store) / STORE_NAME).as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql, arguments).fetchall()


def counts(store):
    """Logical records only. This inspector cannot attest a writer's connection settings."""
    return {"posts": rows(store, "SELECT COUNT(*) FROM events WHERE operation = 'post'")[0][0],
            "receipts": sorted(rows(store, "SELECT operation, sender, parent FROM events WHERE operation != 'post'")),
            "keys": rows(store, "SELECT COUNT(*) FROM post_requests")[0][0],
            "integrity": rows(store, "PRAGMA integrity_check")[0][0],
            "foreign_keys": len(rows(store, "PRAGMA foreign_key_check"))}


def normal(data):
    """Replace IDs and times by their order of appearance, so that two targets can be compared."""
    for pattern, label in ((MESSAGE_ID, b"ID"), (STAMP, b"TIME")):
        seen = {}
        data = pattern.sub(lambda match: seen.setdefault(match.group(), b"<%s%d>" % (label, len(seen))), data)
    return data


def post(target, store, sender, to, kind, key, body, *, reference="-", extra=None, file=None):
    arguments = ["post", f"--from={sender}", f"--to={to}", f"--type={kind}", "--thread=spike", f"--re={reference}",
                 f"--request-id={key}"]
    arguments += ["--body-file", str(file)] if file else ["--body", body.decode("utf-8")]
    return target.run(*arguments, store=store, extra=extra)


def message_id(result):
    code, out, _ = result
    if code != 0 or MESSAGE_ID.fullmatch(out.strip()) is None:
        raise AssertionError(f"post did not return one message ID: exit {code}, output {out[:80]!r}")
    return out.strip().decode("ascii")


def open_ids(target, store, label):
    code, out, _ = target.run("read", "--to", label, "--open", "--all-hours", store=store)
    if code != 0:
        raise AssertionError(f"read exited {code}")
    return [match.decode("ascii") for match in MESSAGE_ID.findall(out)]


def handoff(first, second, store, body_file, body):
    """The linked handoff of plan A step 2. `first` starts it and `second` completes it."""
    task = message_id(post(first, store, "ALICE", "BOB", "TASK", "task-1", body, file=body_file))
    seen_open = task in open_ids(second, store, "BOB")
    code, raw, _ = second.run("fetch", task, "--to", "BOB", "--raw", store=store)
    exact = code == 0 and b"---\n" + body + b"\n===\n" in raw
    acknowledged = said_ok(second.run("ack", task, "--from", "BOB", store=store))
    open_after_ack = task in open_ids(second, store, "BOB")
    answer = message_id(post(second, store, "BOB", "ALICE", "ANSWER", "answer-1", b"Done as asked", reference=task))
    completed = said_ok(second.run("done", task, "--from", "BOB", store=store))
    open_after_done = task in open_ids(second, store, "BOB")
    _, replies, _ = first.run("read", "--to", "ALICE", "--thread", "spike", "--type", "ANSWER", "--all-hours",
                              store=store)
    return dict(task=task, answer=answer, seen_open=seen_open, exact_bytes=exact, acknowledged=acknowledged,
                open_after_ack=open_after_ack, completed=completed, open_after_done=open_after_done,
                reply_seen=answer.encode() in replies and b"RE: " + task.encode() in replies)


def retry(target, store, body_file, body, first):
    """Repeat every keyed write and receipt in new processes. Nothing may be added."""
    again = dict(task=message_id(post(target, store, "ALICE", "BOB", "TASK", "task-1", body, file=body_file)),
                 answer=message_id(post(target, store, "BOB", "ALICE", "ANSWER", "answer-1", b"Done as asked",
                                        reference=first["task"])),
                 ack=said_ok(target.run("ack", first["task"], "--from", "BOB", store=store)),
                 done=said_ok(target.run("done", first["task"], "--from", "BOB", store=store)))
    changed = post(target, store, "ALICE", "BOB", "TASK", "task-1", b"changed bytes")
    return dict(again, changed_bytes_exit=changed[0])


def handoff_passes(first, again, store):
    found = counts(store)
    good = (first["seen_open"] and first["exact_bytes"] and first["acknowledged"] and first["open_after_ack"]
            and first["completed"] and not first["open_after_done"] and first["reply_seen"]
            and (again["task"], again["answer"]) == (first["task"], first["answer"]) and again["ack"]
            and again["done"] and again["changed_bytes_exit"] not in (0, None) and found["posts"] == 2
            and found["receipts"] == [("ack", "BOB", first["task"]), ("done", "BOB", first["task"])]
            and found["integrity"] == "ok" and found["foreign_keys"] == 0)
    return expect(good, "the handoff or its retry differs from the plan", first=first, retry=again, store=found)


def private_access(store):
    """Plan A step 3: owner-only access on the store directory and every file in it."""
    paths = [Path(store), *sorted(Path(store).iterdir())]
    if os.name != "nt":
        modes = {path.name: oct(path.stat().st_mode & 0o777) for path in paths}
        wanted = {path.name: "0o700" if path.is_dir() else "0o600" for path in paths}
        return expect(modes == wanted, "a mode is wider than owner-only", modes=modes)
    user = os.environ.get("USERNAME", "").lower()
    listed, good = {}, True
    for path in paths:
        text = subprocess.run(["icacls", str(path)], capture_output=True, timeout=SECONDS, creationflags=HIDE,
                              text=True).stdout
        entries = [line.replace(str(path), "").strip() for line in text.splitlines() if ":(" in line]
        listed[path.name] = entries
        good = good and bool(entries) and all(
            "(I)" not in entry and entry.split(":(")[0].split("\\")[-1].lower() == user for entry in entries)
    return expect(good, "another account has access, or a grant is inherited", access=listed)


def console_window():
    if os.name != "nt":
        return {"not_applicable": "Linux opens no console window for a program"}
    return {"not_measured": "the harness starts every child with CREATE_NO_WINDOW, so this run cannot show the "
                            "window that a user's own start would open"}


def section_a(arguments):
    target = Target(arguments.target)
    record = Record("A", target)
    body_file = Path(arguments.out).resolve().parent / f"body {arguments.label} caf\u00e9.txt"
    body_file.write_bytes(BODIES["utf-8"])

    def tools():
        """Look where the target runs, with the test user's PATH. Python is one of the excluded tools."""
        if os.name == "nt":
            found = [tool for tool in FORBIDDEN_TOOLS if shutil.which(tool)]
        else:
            script = f"for tool in {' '.join(FORBIDDEN_TOOLS)}; do command -v $tool; done; echo checked"
            lines = target.shell(script, store=None)[1].decode("utf-8", "replace").split()
            if lines[-1:] != ["checked"]:
                raise AssertionError("the shell in the target's environment did not run")
            found = lines[:-1]
        return expect(not found, "a tool that the clean start excludes is on the test user's PATH", found=found,
                      path=os.environ.get("PATH") if os.name == "nt" else "PATH of the target's own environment")

    record.check("A: no Python or other excluded tool is on the test user's PATH", tools)
    record.check("A1: no store exists before setup", lambda: expect(
        not target.store.exists(), "a store already exists, so this is not a pristine start", store=str(target.store)))

    def setup():
        process = subprocess.run([*target.prefix, *target.setup], capture_output=True, timeout=SECONDS,
                                 stdin=subprocess.DEVNULL,
                                 env={key: value for key, value in os.environ.items() if key != "BUS_DIR"},
                                 creationflags=HIDE)
        outside = Path(target.artifact).resolve().parent not in target.store.resolve().parents
        return expect(process.returncode == 0 and target.store.is_dir() and outside,
                      "the one setup command did not create a store outside the checkout",
                      command=target.setup, exit=process.returncode, stdout=process.stdout, stderr=process.stderr)

    def hand():
        first = handoff(target, target, None, body_file, BODIES["utf-8"])
        return handoff_passes(first, retry(target, None, body_file, BODIES["utf-8"], first), target.store)

    record.check("A1: one documented setup command creates a per-user store", setup)
    record.check("A2: handoff, restart and retry keep one task, one answer, one ACK and one DONE", hand)
    record.check("A3: owner-only access to the store", lambda: private_access(target.store))
    record.check("A3: no new console window", console_window)
    return record.write(arguments.out, label=arguments.label, deviation=DEVIATION)


def fresh(work, name):
    store = Path(work) / name / "store"
    store.mkdir(parents=True)
    if os.name != "nt":
        store.chmod(0o700)
    return store


def closed_copy(source, work, name):
    """Copy a closed store with its journals. Return the copy and the hashes that the original must keep."""
    target = Path(work) / name / "store"
    shutil.copytree(source, target)
    return target, snapshot(source)


def exchange(first, second, work, name, body_file):
    """`first` seeds, `second` extends a closed copy, `first` reopens a copy of that and appends."""
    body = BODIES["utf-8"]
    seed = fresh(work, f"{name} seed")
    task = message_id(post(first, seed, "ALICE", "BOB", "TASK", "task-1", body, file=body_file))
    middle, seed_before = closed_copy(seed, work, f"{name} middle")
    acknowledged = said_ok(second.run("ack", task, "--from", "BOB", store=middle))
    _, raw, _ = second.run("fetch", task, "--to", "BOB", "--raw", store=middle)
    answer = message_id(post(second, middle, "BOB", "ALICE", "ANSWER", "answer-1", b"Done as asked", reference=task))
    last, middle_before = closed_copy(middle, work, f"{name} last")
    retried = (message_id(post(first, last, "ALICE", "BOB", "TASK", "task-1", body, file=body_file)),
               message_id(post(first, last, "BOB", "ALICE", "ANSWER", "answer-1", b"Done as asked", reference=task)))
    completed = said_ok(first.run("done", task, "--from", "BOB", store=last))
    extra = message_id(post(first, last, "ALICE", "BOB", "TASK", "task-2", b"Next"))
    found = counts(last)
    unchanged = (snapshot(seed) == seed_before, snapshot(middle) == middle_before)
    good = (acknowledged and b"---\n" + body + b"\n===\n" in raw and retried == (task, answer) and completed
            and found["posts"] == 3 and len(found["receipts"]) == 2 and found["integrity"] == "ok"
            and all(unchanged) and extra not in (task, answer))
    return expect(good, "a record was lost, duplicated or changed across the exchange", store=found,
                  originals_unchanged=unchanged)


def same_outputs(reference, candidate, work, body_file):
    """Compare exit codes, output and raw frames for each body form, with IDs and times replaced."""
    different = {}
    for name, body in BODIES.items():
        observed = []
        inline = name in ("plain", "no final line feed")
        body_file.write_bytes(body)
        for target in (reference, candidate):
            store = fresh(work, f"bytes {name} {target.name}")
            steps = [post(target, store, "ALICE", "BOB", "TASK", "k", body, file=None if inline else body_file)]
            task = MESSAGE_ID.search(steps[0][1])
            if task:
                identifier = task.group().decode("ascii")
                steps += [target.run("fetch", identifier, "--to", "BOB", "--raw", store=store),
                          target.run("read", "--to", "BOB", "--open", "--all-hours", "--raw", store=store),
                          target.run("inbox", "--to", "BOB", store=store),
                          target.run("ack", identifier, "--from", "BOB", store=store),
                          target.run("read", "--to", "ALICE", "--type", "STATUS", "--all-hours", store=store)]
            observed.append([(code, normal(out), normal(err)) for code, out, err in steps])
        if observed[0] != observed[1]:
            different[name] = {"reference": observed[0], "candidate": observed[1]}
    return expect(not different, "the candidate's exit codes, output or bytes differ from the reference",
                  different=different)


def writer_settings(candidate, work):
    store = fresh(work, "writer settings")
    trace = {"CF_SPIKE_TRACE": str(store.parent / "trace.jsonl")}
    task = message_id(post(candidate, store, "ALICE", "BOB", "TASK", "k1", b"x", extra=trace))
    post(candidate, store, "ALICE", "BOB", "TASK", "k2", b"x", extra=trace)
    candidate.run("ack", task, "--from", "BOB", store=store, extra=trace)
    file = Path(trace["CF_SPIKE_TRACE"])
    lines = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()] if file.is_file() else []
    wrong = [line for line in lines if {key: line.get(key) for key in WRITER} != WRITER]
    return expect(len(lines) >= 3 and not wrong, "a writing connection did not report the required settings",
                  required=WRITER, reported=lines)


def invalid_stores(reference, candidate, work):
    seed = fresh(work, "invalid seed")
    task = message_id(post(reference, seed, "ALICE", "BOB", "TASK", "k", b"x"))
    observed, good = {}, True
    for name, pragma in (("wrong application ID", "PRAGMA application_id = 1"),
                         ("future schema version", "PRAGMA user_version = 4")):
        store, _ = closed_copy(seed, work, f"invalid {name}")
        with closing(sqlite3.connect(store / STORE_NAME)) as db:
            db.execute(pragma)
        before = snapshot(store)
        results = [candidate.run("read", "--to", "BOB", "--all-hours", store=store),
                   post(candidate, store, "ALICE", "BOB", "TASK", "k2", b"y"),
                   candidate.run("ack", task, "--from", "BOB", store=store)]
        refused = all(code not in (0, None) and not MESSAGE_ID.search(out) and out.strip() != b"ok"
                      for code, out, _ in results)
        observed[name] = {"exits": [code for code, _, _ in results], "unchanged": snapshot(store) == before}
        good = good and refused and snapshot(store) == before
    return expect(good, "an invalid store was read, written, upgraded or changed", **observed)


def contention(candidate, work):
    store = fresh(work, "contention")

    def call(key, body="x"):
        return ["post", "--from=ALICE", "--to=BOB", "--type=TASK", f"--request-id={key}", "--body", body]

    def race(calls):
        return [finish(process) for process in [candidate.start(one, store=store) for one in calls]]

    observed, good = {"same_key_rounds": []}, True
    for attempt in range(5):
        results = race([call(f"same-{attempt}")] * 2)
        settled = [result if result[0] == 0 else candidate.run(*call(f"same-{attempt}"), store=store)
                   for result in results]
        ids = {out.strip() for code, out, _ in settled if code == 0}
        observed["same_key_rounds"].append({"exits": [code for code, _, _ in results], "ids": len(ids)})
        good = good and len(ids) == 1 and all(code == 0 for code, _, _ in settled)
    changed = candidate.run(*call("same-0", "other bytes"), store=store)
    distinct = race([call("distinct-0"), call("distinct-1")])
    task = message_id(candidate.run(*call("same-0"), store=store))
    receipts = race([["done", task, "--from", "BOB"]] * 2)
    with closing(sqlite3.connect(store / STORE_NAME, isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        waiting = candidate.run(*call("held"), store=store)
        waited = time.monotonic() - started
        holder.execute("ROLLBACK")
    released = candidate.run(*call("held"), store=store)
    found = counts(store)
    observed.update(changed_bytes_exit=changed[0], distinct_exits=[code for code, _, _ in distinct],
                    receipt_exits=[code for code, _, _ in receipts], held_exit=waiting[0],
                    held_seconds=round(waited, 2), released_exit=released[0], store=found)
    good = (good and changed[0] not in (0, None) and found["posts"] == 5 + 2 + 1
            and found["receipts"] == [("done", "BOB", task)] and waiting[0] not in (0, None)
            and not MESSAGE_ID.search(waiting[1]) and 1.5 <= waited <= 10 and released[0] == 0
            and found["integrity"] == "ok")
    return expect(good, "contention lost, duplicated or wrongly accepted a write", **observed)


def interrupted(candidate, work):
    observed, good = {}, True
    for point, present in (("before_commit", 0), ("after_commit", 1)):
        store = fresh(work, f"interrupted {point}")
        stop = {"CF_SPIKE_STOP": point}
        task = message_id(post(candidate, store, "ALICE", "BOB", "TASK", "base", b"x"))
        stopped = post(candidate, store, "ALICE", "BOB", "TASK", "cut", b"y", extra=stop)
        kept = rows(store, "SELECT message_id FROM post_requests WHERE request_id = 'cut'")
        retried = message_id(post(candidate, store, "ALICE", "BOB", "TASK", "cut", b"y"))
        receipt = candidate.run("done", task, "--from", "BOB", store=store, extra=stop)
        receipts_kept = len(counts(store)["receipts"])
        again = candidate.run("done", task, "--from", "BOB", store=store)
        found = counts(store)
        observed[point] = {"post_exit": stopped[0], "post_output": stopped[1], "post_kept": len(kept),
                           "receipt_exit": receipt[0], "receipts_kept": receipts_kept, "store": found}
        good = (good and stopped[0] != 0 and not stopped[1].strip() and len(kept) == present
                and (not kept or kept[0][0] == retried) and receipt[0] != 0 and receipts_kept == present
                and said_ok(again) and found["posts"] == 2 and len(found["receipts"]) == 1
                and found["integrity"] == "ok" and found["foreign_keys"] == 0)
    return expect(good, "an interrupted write was lost after commit, kept before commit, or duplicated", **observed)


def running_sqlite(candidate, work):
    """What the running file itself reports. A version string alone is not the bundling proof."""
    code, out, _ = candidate.run("version", store=fresh(work, "version"))
    reported = json.loads(out) if code == 0 else {}
    wanted = ("toolchain", "sqlite_version", "sqlite_source_id", "compile_options")
    return expect(all(reported.get(key) for key in wanted), "the running file did not report its SQLite",
                  exit=code, reported=reported)


def without_stdout(target, arguments, store):
    """Windows has no closed descriptor. The nearest equal case: STARTF_USESTDHANDLES with NULL handles."""
    import _winapi
    info = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESTDHANDLES, hStdInput=0, hStdOutput=0, hStdError=0)
    handle, thread, _, _ = _winapi.CreateProcess(
        None, subprocess.list2cmdline([*target.prefix, *target.command, *arguments]), None, None, False, HIDE,
        target.environment(store, None), None, info)
    _winapi.CloseHandle(thread)
    try:
        if _winapi.WaitForSingleObject(handle, SECONDS * 1000) != _winapi.WAIT_OBJECT_0:
            _winapi.TerminateProcess(handle, 1)
            return None
        return _winapi.GetExitCodeProcess(handle)
    finally:
        _winapi.CloseHandle(handle)


def closed_stdout(reference, candidate, work):
    """A post whose output cannot be written. The reference refuses it and commits nothing."""
    observed = {"how": "NULL standard handles" if os.name == "nt" else "descriptor 1 closed"}
    arguments = ["post", "--from=ALICE", "--to=BOB", "--request-id=closed", "--body", "x"]
    for role, target in (("reference", reference), ("candidate", candidate)):
        store = fresh(work, f"closed stdout {role}")
        if os.name == "nt":
            code = without_stdout(target, arguments, store)
        else:
            code, _, _ = target.shell('exec "$0" "$@" >&-', *target.command, *arguments, store=store)
        observed[role] = {"exit": code, "committed": counts(store)["posts"] if (store / STORE_NAME).exists() else 0}
    return expect(observed["candidate"] == observed["reference"],
                  "with standard output closed the candidate does not behave like the reference", **observed)


MIB = 1024 * 1024
JOURNAL_MAGIC = bytes.fromhex("d9d505f920a163d7")


def big_bodies(work):
    """Four ASCII bodies of 8 to 32 MiB. From 2 MiB on, SQLite writes pages to the file before the commit."""
    folder = Path(work) / "big bodies"
    folder.mkdir(exist_ok=True)
    bodies = []
    for size in (8, 16, 24, 32):
        path = folder / f"{size} MiB.txt"
        path.write_bytes((hashlib.sha256(str(size).encode()).hexdigest().encode() * (size * MIB // 64 + 1))[:size * MIB])
        bodies.append(path)
    return bodies


def big_post(target, store, key, file, *, pid=False):
    """Start one post of a large body. With pid=True a shell prints the post's own process ID first, then
    becomes the post, so that a killer inside the same container can reach it."""
    arguments = ["post", "--from=ALICE", "--to=BOB", "--type=TASK", "--thread=spike", "--re=-",
                 f"--request-id={key}", "--body-file", str(file)]
    if not pid:
        return target.start(arguments, store=store), None
    process = target._start(["/bin/sh", "-c", 'echo $$; exec "$0" "$@"', *target.command, *arguments], store, None)
    return process, process.stdout.readline().strip().decode("ascii")


def acknowledged(out):
    return out.endswith(b"\n") and MESSAGE_ID.fullmatch(out.strip()) is not None


def stored(store, key):
    return rows(store, "SELECT e.message_id, length(e.body), e.body FROM post_requests AS r "
                       "JOIN events AS e ON e.message_id = r.message_id WHERE r.request_id = ?", (key,))


def kill_rounds(reference, candidate, work, rounds, seed):
    """Kill a large post from outside at a random moment, many times. Reopen with the Python reference."""
    chance = random.Random(seed)
    bodies = big_bodies(work)
    inside = bool(candidate.prefix)
    killer = None
    if inside:
        if candidate.prefix[1:2] != ["exec"]:
            raise AssertionError("a prefixed target must start with '<engine> exec'")
        killer = subprocess.Popen([candidate.prefix[0], "exec", "-i", *candidate.prefix[2:], "/bin/sh", "-c",
                                   'while read p; do kill -9 "$p"; echo killed; done'],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, creationflags=HIDE)
    try:
        window = {}
        for file in bodies:
            store = fresh(work, f"kill calibration {file.stem}")
            message_id(post(candidate, store, "ALICE", "BOB", "TASK", "seed", b"seed"))
            started = time.monotonic()
            process, _ = big_post(candidate, store, "calibration", file, pid=inside)
            message_id(finish(process))
            window[file] = min(2.0, time.monotonic() - started)
            shutil.rmtree(store.parent)
        tally = dict.fromkeys(("acknowledged", "kept unacknowledged", "absent unacknowledged",
                               "finished before the kill", "hot journal left"), 0)
        failures = []
        for number in range(rounds):
            store = fresh(work, f"kill {number}")
            message_id(post(candidate, store, "ALICE", "BOB", "TASK", "seed", b"seed"))
            file, key = chance.choice(bodies), f"kill-{number}"
            process, pid = big_post(candidate, store, key, file, pid=inside)
            time.sleep(chance.uniform(0, window[file]))
            if process.poll() is not None:
                tally["finished before the kill"] += 1
            elif inside:
                killer.stdin.write(f"{pid}\n".encode())
                killer.stdin.flush()
                killer.stdout.readline()
            else:
                process.kill()
            out, _ = process.communicate(timeout=SECONDS)
            journal = store / (STORE_NAME + "-journal")
            if journal.exists() and journal.read_bytes()[:8] == JOURNAL_MAGIC:
                tally["hot journal left"] += 1
            reopened = reference.run("read", "--to", "BOB", "--all-hours", store=store)
            found = stored(store, key)
            size = len(file.read_bytes())
            problem = None
            if reopened[0] != 0 or rows(store, "PRAGMA integrity_check")[0][0] != "ok":
                problem = f"reopen exit {reopened[0]} or integrity not ok"
            elif len(stored(store, "seed")) != 1:
                problem = "the earlier post is gone or doubled"
            elif acknowledged(out) and [row[0] for row in found] != [out.strip().decode("ascii")]:
                problem = f"an acknowledged post is not stored exactly once: {len(found)}"
            elif len(found) > 1 or any(row[1] != size or row[2].encode() != file.read_bytes() for row in found):
                problem = "a partial or doubled post"
            else:
                retried = post(candidate, store, "ALICE", "BOB", "TASK", key, b"", file=file)
                again = stored(store, key)
                if retried[0] != 0 or len(again) != 1 or (found and again[0][0] != found[0][0]):
                    problem = f"the retry did not leave exactly one post: exit {retried[0]}, {len(again)} rows"
            tally["acknowledged" if acknowledged(out) else "kept unacknowledged" if found
                  else "absent unacknowledged"] += 1
            if problem:
                failures.append({"round": number, "body MiB": size // MIB, "problem": problem})
            if not problem or len(failures) > 3:
                shutil.rmtree(store.parent)
    finally:
        if killer:
            killer.stdin.close()
            killer.wait(SECONDS)
    return expect(not failures, "a kill from outside lost, doubled or damaged a post",
                  rounds=rounds, seed=seed, failures=failures,
                  kill_window_ms={f"{path.stem}": round(seconds * 1000) for path, seconds in window.items()},
                  kill=("SIGKILL inside the container" if inside else "TerminateProcess" if os.name == "nt"
                        else "SIGKILL"),
                  limit="a process kill, not a power loss: the operating system still writes what the process "
                        "handed over", **tally)


def rival_lock(reference, candidate, work, rounds):
    """The Python reference and the candidate post large bodies at the same moment into one store."""
    store = fresh(work, "rival lock")
    file = big_bodies(work)[0]
    message_id(post(candidate, store, "ALICE", "BOB", "TASK", "seed", b"seed"))
    outcomes, retried = [], 0
    for number in range(rounds):
        pair = [(name, target, f"{name}-{number}") for name, target in (("reference", reference), ("candidate",
                                                                                                   candidate))]
        started = [(name, target, key, big_post(target, store, key, file)[0]) for name, target, key in pair]
        for name, target, key, process in started:
            code, out, err = finish(process)
            if code != 0:
                retried += 1
                code = post(target, store, "ALICE", "BOB", "TASK", key, b"", file=file)[0]
            outcomes.append((name, key, code, len(stored(store, key))))
    wrong = [item for item in outcomes if item[2] != 0 or item[3] != 1]
    found = counts(store)
    return expect(not wrong and found["integrity"] == "ok" and found["posts"] == 2 * rounds + 1,
                  "a post was lost or doubled, or the store was damaged, with the reference as rival",
                  rounds=rounds, refused_then_retried=retried, wrong=wrong[:5], store=found)


def section_b(arguments):
    reference, candidate = Target(arguments.reference), Target(arguments.target)
    record = Record("B", candidate)
    work = Path(arguments.work).resolve()
    work.mkdir(parents=True)
    body_file = work / "body caf\u00e9 with spaces.txt"
    body_file.write_bytes(BODIES["utf-8"])
    record.check("B: reference to candidate to reference",
                 lambda: exchange(reference, candidate, work, "reference first", body_file))
    record.check("B: candidate to reference to candidate",
                 lambda: exchange(candidate, reference, work, "candidate first", body_file))
    for name, first, second in (("reference", reference, candidate), ("candidate", candidate, reference)):
        def linked(name=name, first=first, second=second):
            store = fresh(work, f"handoff from {name}")
            body_file.write_bytes(BODIES["utf-8"])
            done = handoff(first, second, store, body_file, BODIES["utf-8"])
            return handoff_passes(done, retry(first, store, body_file, BODIES["utf-8"], done), store)

        record.check(f"B: linked handoff started by the {name}", linked)
    record.check("B: same exit codes, output and bytes as the reference",
                 lambda: same_outputs(reference, candidate, work, body_file))
    record.check("B: actual writer settings", lambda: writer_settings(candidate, work))
    record.check("B: invalid stores are refused unchanged", lambda: invalid_stores(reference, candidate, work))
    record.check("B: contention", lambda: contention(candidate, work))
    record.check("B: voluntary exit at a hook just before or after COMMIT (not a kill)",
                 lambda: interrupted(candidate, work))
    record.check("B: kill from outside at random moments during large posts, reopened by the reference",
                 lambda: kill_rounds(reference, candidate, work, arguments.kill_rounds, arguments.seed))
    record.check("B: large posts at the same moment as the reference, one store",
                 lambda: rival_lock(reference, candidate, work, arguments.rival_rounds))
    record.check("B: closed standard output behaves like the reference",
                 lambda: closed_stdout(reference, candidate, work))
    record.check("bundling: SQLite version, source ID and compile options reported by the running file",
                 lambda: running_sqlite(candidate, work))
    return record.write(arguments.out, reference_command=reference.command)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sections = parser.add_subparsers(dest="section", required=True)
    for name in ("a", "b"):
        section = sections.add_parser(name)
        section.add_argument("--target", required=True)
        section.add_argument("--out", required=True)
    sections.choices["a"].add_argument("--label", required=True, choices=("A1", "A2"))
    sections.choices["b"].add_argument("--reference", required=True)
    sections.choices["b"].add_argument("--work", required=True, help="a new directory for synthetic stores")
    sections.choices["b"].add_argument("--kill-rounds", type=int, default=100)
    sections.choices["b"].add_argument("--rival-rounds", type=int, default=20)
    sections.choices["b"].add_argument("--seed", type=int, default=random.SystemRandom().randrange(2**32))
    arguments = parser.parse_args()
    return (section_a if arguments.section == "a" else section_b)(arguments)


if __name__ == "__main__":
    sys.exit(main())
