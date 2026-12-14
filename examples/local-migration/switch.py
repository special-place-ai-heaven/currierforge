#!/usr/bin/env python3
"""Pause, exchange, or restore a reviewed local CurrierForge installation."""

import argparse
import ctypes
import fcntl
import json
import os
import re
import runpy
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


migration = runpy.run_path(str(Path(__file__).with_name("migrate.py")))
MigrationError = migration["MigrationError"]
checked_bytes = migration["checked_bytes"]
pin = migration["pin"]
pinned_json = migration["pinned_json"]
sha256 = migration["sha256"]
sync_directory = migration["sync_directory"]
source_dir = migration["source_dir"]
capture = migration["capture"]
placements = migration["placements"]
REVIEW_PINS = ("core_sha256", "legacy_sha256", "protocol_sha256")
CALLER_NAMES = {"bus.cmd", "bus", "bus.sh"}
PROTOCOL = "BUS-PROTOCOL.md"
GATE = b"#!/usr/bin/env bash\nprintf '%s\\n' 'bus: CurrierForge maintenance in progress' >&2\nexit 75\n"
GATE_SHA256 = sha256(GATE)
STATE = "switch-state.json"
ORIGINAL = "legacy-entrypoint.original"
HOLDER = "rollback-holder"


def json_bytes(data):
    return (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def inode(info):
    return [info.st_dev, info.st_ino]


def mode(info):
    return stat.S_IMODE(info.st_mode)


def file_info(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise MigrationError("launcher, caller, or gate is not a regular unlinked file")
    return info


def filesystem(path):
    mounts = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        name = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), left.split()[4])
        mount = Path(name)
        if path.is_relative_to(mount):
            mounts.append((len(mount.parts), right.split()[0]))
    return max(mounts)[1] if mounts else None


def verify_runtime_zone(zone_name):
    try:
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError):
        raise MigrationError("reviewed placement zone is unavailable") from None
    now = datetime.now(timezone.utc)
    for instant in (now, now - timedelta(hours=1)):
        if instant.astimezone().utcoffset() != instant.astimezone(zone).utcoffset():
            raise MigrationError("WSL recent-hour timezone does not match the reviewed placement zone")


def atomic_file(path, data, file_mode, *, prior=None, owner=None):
    temp = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".currierforge-", dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            info = os.fstat(stream.fileno())
            if owner is not None and (info.st_uid, info.st_gid) != tuple(owner):
                raise MigrationError("replacement cannot preserve original file ownership")
            os.fchmod(stream.fileno(), file_mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if prior is not None:
            checked_bytes(path, prior)
        os.replace(temp, path)
        sync_directory(path.parent)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def write_once(path, data, file_mode=0o600):
    if os.path.lexists(path):
        checked_bytes(path, sha256(data))
    else:
        atomic_file(path, data, file_mode)


def save_phase(root, state, phase):
    state["phase"] = phase
    atomic_file(root / STATE, json_bytes(state), 0o600)


def guard_review(review):
    guard = review.get("guard")
    if guard is None:
        return None
    if not isinstance(guard, dict):
        raise MigrationError("reviewed guard path and pin required")
    digest = pin(guard.get("sha256"))
    return digest, checked_bytes(file_path(guard.get("path")), digest)


def align_guard(args, review, state):
    # Optional. Reviews that omit it keep today's switch, including retries.
    found = guard_review(review)
    if found is None:
        if state is not None and state.get("guard_sha256") is not None:
            raise MigrationError("persisted switch pins differ from the review")
        return
    digest, data = found
    if state is not None and state.get("guard_sha256") not in {None, digest}:
        raise MigrationError("persisted switch pins differ from the review")
    destination = args.root / "tools" / "identity" / "claim.py"
    destination.parent.mkdir(parents=True, exist_ok=True)
    write_once(destination, data)
    if state is not None and state.get("guard_sha256") != digest:
        state["guard_sha256"] = digest
        save_phase(args.root, state, state["phase"])


def state_for(args):
    path = args.root / STATE
    if not path.exists():
        return None
    state = json.loads(checked_bytes(path))
    if (state.get("review_sha256") != args.review_sha256 or state.get("legacy_root") != str(args.legacy_root)
            or state.get("root") != str(args.root)):
        raise MigrationError("existing switch state belongs to another reviewed operation")
    return state


def file_path(value):
    if not isinstance(value, str):
        raise MigrationError("reviewed paths must be strings")
    path = Path(value)
    if not path.is_absolute() or path != path.resolve(strict=True):
        raise MigrationError("reviewed file path must be absolute and canonical")
    return path


def reviewed_inputs(args):
    review = pinned_json(args.review, pin(args.review_sha256))
    if (not isinstance(review, dict) or review.get("version") != 1
            or review.get("legacy_root") != str(args.legacy_root) or review.get("root") != str(args.root)
            or not isinstance(review.get("placement_zone"), str)):
        raise MigrationError("review does not match the installation")
    for key in REVIEW_PINS:
        pin(review.get(key))
    launch = review.get("launcher")
    if not isinstance(launch, dict):
        raise MigrationError("reviewed launcher path and pin required")
    new_launcher = checked_bytes(file_path(launch.get("path")), pin(launch.get("sha256")))
    if not new_launcher.startswith(b"#!/usr/bin/env bash\n") or launch["sha256"] in {
        GATE_SHA256, review["legacy_sha256"],
    }:
        raise MigrationError("reviewed new launcher was not distinct")
    callers = review.get("callers")
    if not isinstance(callers, list) or len(callers) != len(CALLER_NAMES):
        raise MigrationError("review must name the three caller wrappers")
    names = set()
    targets = set()
    sources = set()
    for row in callers:
        if not isinstance(row, dict):
            raise MigrationError("invalid reviewed caller")
        target = file_path(row.get("target"))
        source = file_path(row.get("staged"))
        original = pin(row.get("original_sha256"))
        staged = pin(row.get("staged_sha256"))
        if (target.name not in CALLER_NAMES or target.name in names
                or target.is_relative_to(args.legacy_root) or target.is_relative_to(args.root) or original == staged):
            raise MigrationError("reviewed caller paths or pins conflict")
        checked_bytes(source, staged)
        names.add(target.name)
        targets.add(target)
        sources.add(source)
    if targets & sources:
        raise MigrationError("reviewed callers and staged sources overlap")
    checked_bytes(args.root / "currierforge.py", review["core_sha256"])
    return review, new_launcher


def caller_backups(root, callers, *, new=False):
    for index, row in enumerate(callers):
        target = Path(row["target"])
        backup = root / f"caller-{index}.original"
        if new:
            write_once(backup, checked_bytes(target, row["original_sha256"]))
        checked_bytes(backup, row["original_sha256"])
        if sha256(checked_bytes(target)) not in {row["original_sha256"], row["staged_sha256"]}:
            raise MigrationError("an installed caller differs from both reviewed versions")


def install_callers(root, callers, *, restore=False):
    caller_backups(root, callers)
    for index, row in enumerate(callers):
        target = Path(row["target"])
        original, staged = row["original_sha256"], row["staged_sha256"]
        destination_pin, prior = (original, staged) if restore else (staged, original)
        if sha256(checked_bytes(target)) == destination_pin:
            continue
        source = root / f"caller-{index}.original" if restore else Path(row["staged"])
        info = file_info(target)
        atomic_file(target, checked_bytes(source, destination_pin), mode(info), prior=prior,
                    owner=(info.st_uid, info.st_gid))
    for row in callers:
        checked_bytes(Path(row["target"]), row["original_sha256" if restore else "staged_sha256"])


def live_legacy_processes(legacy, root, old_inode):
    candidates = []
    names = {os.fsencode(str(legacy / "bus.sh")), os.fsencode(str(root / ORIGINAL)), b"./bus.sh", b"bus.sh"}
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal() or int(process.name) == os.getpid():
            continue
        try:
            args = (process / "cmdline").read_bytes().split(b"\0")
            if names.intersection(args):
                candidates.append(int(process.name))
                continue
            if any(argument.endswith(b"/bus.sh") for argument in args):
                for descriptor in (process / "fd").iterdir():
                    try:
                        if inode(descriptor.stat()) == old_inode:
                            candidates.append(int(process.name))
                            break
                    except (FileNotFoundError, PermissionError):
                        continue
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return candidates


def wait_old(legacy, root, state):
    deadline = time.monotonic() + 15
    quiet = 0
    while quiet < 3:
        quiet = 0 if live_legacy_processes(legacy, root, state["old_inode"]) else quiet + 1
        if time.monotonic() >= deadline:
            raise MigrationError("old launcher processes still active; maintenance remains closed")
        if quiet < 3:
            time.sleep(0.1)


def inventory(folder):
    result = {}
    for path in sorted(folder.rglob("*")):
        info = path.lstat()
        record = {"mode": mode(info), "owner": [info.st_uid, info.st_gid]}
        if stat.S_ISDIR(info.st_mode):
            record["kind"] = "directory"
        elif stat.S_ISREG(info.st_mode):
            record.update(kind="file", sha256=sha256(checked_bytes(path)))
        else:
            raise MigrationError("legacy inventory includes a link or unsupported file kind")
        result[path.relative_to(folder).as_posix()] = record
    return result


def verify_inventory(folder, state, *, gated=False):
    expected = state["retired_inventory"]
    actual = inventory(folder)
    if gated and actual.get("bus.sh", {}).get("sha256") == GATE_SHA256:
        actual["bus.sh"] = {**actual["bus.sh"], "sha256": state["legacy_sha256"]}
    if actual != expected:
        raise MigrationError("legacy rollback inventory changed")


def replace_gate(directory, data, state, before):
    atomic_file(directory / "bus.sh", data, state["launcher_mode"], prior=before, owner=state["launcher_owner"])


def archive_once(args):
    code = subprocess.run(["/usr/bin/bash", str(args.root / ORIGINAL), "archive"],
                          env={**os.environ, "BUS_DIR": str(args.legacy_root)},
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12, check=False)
    if code.returncode:
        raise MigrationError("legacy archive/drain did not complete; maintenance remains closed")


def snapshot_history(legacy, snapshot):
    entries, _, contents = capture(legacy)
    if any(entry["path"].startswith("queue/") for entry in entries):
        raise MigrationError("queue is not drained; maintenance remains closed for reconciliation")
    if not os.path.lexists(snapshot):
        with tempfile.TemporaryDirectory(prefix=".currierforge-snapshot-", dir=snapshot.parent) as scratch:
            draft = Path(scratch) / "snapshot"
            draft.mkdir(mode=0o700)
            for name in ("archive", "queue"):
                (draft / name).mkdir(mode=0o700)
            for name, data in contents:
                atomic_file(draft / name, data, 0o600)
            sync_directory(draft)
            os.rename(draft, snapshot)
            sync_directory(snapshot.parent)
    source_dir(snapshot, private=True)
    if capture(snapshot)[0] != entries or capture(legacy)[0] != entries:
        raise MigrationError("legacy histories changed during the paused snapshot")


def pause(args, review, state):
    snapshot = args.snapshot
    legacy_pin = review["legacy_sha256"]
    if snapshot != args.root / "snapshot":
        raise MigrationError("snapshot must be the dedicated snapshot path under the private switch root")
    verify_runtime_zone(review["placement_zone"])
    launcher = args.legacy_root / "bus.sh"
    if state is None:
        checked_bytes(args.legacy_root / PROTOCOL, review["protocol_sha256"])
        info = file_info(launcher)
        original = checked_bytes(launcher, legacy_pin)
        caller_backups(args.root, review["callers"], new=True)
        write_once(args.root / ORIGINAL, original)
        state = {"root": str(args.root), "legacy_root": str(args.legacy_root), "snapshot": str(snapshot),
                 "review_sha256": args.review_sha256, "old_directory": inode(args.legacy_root.stat()),
                 "old_inode": inode(info), "launcher_mode": mode(info), "launcher_owner": [info.st_uid, info.st_gid],
                 **{key: review[key] for key in REVIEW_PINS}}
        found = guard_review(review)
        if found is not None:
            state["guard_sha256"] = found[0]
        save_phase(args.root, state, "closing")
    if state["snapshot"] != str(snapshot) or state["phase"] not in {"closing", "draining", "drained", "paused"}:
        raise MigrationError("pause arguments or persisted phase do not permit retry")
    if inode(args.legacy_root.stat()) != state["old_directory"]:
        raise MigrationError("original legacy directory changed before maintenance")
    checked_bytes(args.root / ORIGINAL, legacy_pin)
    current_pin = sha256(checked_bytes(launcher))
    if state["phase"] == "closing" and current_pin == legacy_pin:
        if inode(file_info(launcher)) != state["old_inode"]:
            raise MigrationError("legacy launcher identity changed before maintenance")
        replace_gate(args.legacy_root, GATE, state, legacy_pin)
    checked_bytes(launcher, GATE_SHA256)
    wait_old(args.legacy_root, args.root, state)
    if state["phase"] == "closing":
        capture(args.legacy_root)
        save_phase(args.root, state, "draining")
        archive_once(args)
        save_phase(args.root, state, "drained")
    checked_bytes(launcher, GATE_SHA256)
    wait_old(args.legacy_root, args.root, state)
    snapshot_history(args.legacy_root, snapshot)
    if "retired_inventory" in state:
        verify_inventory(args.legacy_root, state, gated=True)
    else:
        original_inventory = inventory(args.legacy_root)
        original_inventory["bus.sh"]["sha256"] = legacy_pin
        state["retired_inventory"] = original_inventory
    save_phase(args.root, state, "paused")
    return {"status": "paused", "snapshot": str(snapshot), "state": str(args.root / STATE)}


def verify_manifest(args, review, legacy, state):
    manifest = pinned_json(args.manifest, pin(args.manifest_sha256))
    if (not isinstance(manifest, dict) or manifest.get("version") != 2
            or manifest.get("core_sha256") != review["core_sha256"]
            or manifest.get("legacy_sha256") != review["legacy_sha256"]
            or manifest.get("placement_zone") != review["placement_zone"]):
        raise MigrationError("manifest does not match the reviewed placement and frozen inputs")
    entries, gaps, content = capture(legacy)
    if entries != manifest.get("entries") or entries != capture(Path(state["snapshot"]))[0]:
        raise MigrationError("live legacy history differs from the private snapshot or manifest")
    placement = placements(entries, manifest["placement_zone"], manifest["disposition"])
    if placement != manifest.get("placement_hours"):
        raise MigrationError("reviewed legacy placement changed")
    core = migration["pinned_core"](args.root / "currierforge.py", review["core_sha256"])
    events = migration["parse_history"](content, core, placement)
    migration["validate_disposition"](manifest["disposition"], gaps, events)
    return [event.row for event in events]


def verify_database(root, expected, *, events=None, activated=False):
    db = source_dir(root / "store", private=True) / migration["STORE_NAME"]
    if any(os.path.lexists(db.with_name(db.name + suffix)) for suffix in ("-journal", "-wal", "-shm")):
        raise MigrationError("database sidecar present during maintenance")
    if os.path.lexists(root / "cutover.write-intent"):
        if not activated:
            raise MigrationError("a possible CurrierForge write needs reconciliation before switching")
        # A live write can change the bytes without changing the original import pin.
        file_info(db)
    else:
        checked_bytes(db, expected)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        if (db.execute("PRAGMA application_id").fetchone()[0] != 0x43524647
                or db.execute("PRAGMA user_version").fetchone()[0] != 3
                or db.execute("PRAGMA journal_mode").fetchone()[0] != "delete"):
            raise MigrationError("staged database does not have the pinned CurrierForge format")
        if events is not None:
            rows = db.execute("""
                SELECT message_id, operation, timestamp, hour, sender, audience, thread,
                       kind, priority, status, reference, parent, body FROM events ORDER BY sequence
            """).fetchall()
            if rows != events or db.execute("SELECT 1 FROM post_requests LIMIT 1").fetchone() is not None:
                raise MigrationError("staged database rows do not match the reviewed migration manifest")


def exchange(left, right):
    if left.stat().st_dev != right.stat().st_dev:
        raise MigrationError("atomic exchange requires one filesystem")
    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        raise MigrationError("atomic directory exchange is unavailable") from None
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    if renameat2(-100, os.fsencode(left), -100, os.fsencode(right), 2) != 0:
        raise OSError(ctypes.get_errno(), "atomic directory exchange failed")
    sync_directory(left.parent)
    sync_directory(right.parent)


def prepare_holder(args, state):
    holder = args.root / HOLDER
    old_dir = args.legacy_root.stat()
    if not os.path.lexists(holder):
        holder.mkdir(mode=mode(old_dir))
        holder.chmod(mode(old_dir))
    folder = source_dir(holder, private=False)
    holder_info = folder.stat()
    if ((holder_info.st_dev, holder_info.st_uid, holder_info.st_gid, mode(holder_info))
            != (old_dir.st_dev, old_dir.st_uid, old_dir.st_gid, mode(old_dir))):
        raise MigrationError("prepared holder cannot preserve active directory filesystem, ownership and mode")
    if set(item.name for item in folder.iterdir()) - {"bus.sh", PROTOCOL}:
        raise MigrationError("rollback holder is not empty or prepared by this switch")
    write_once(holder / "bus.sh", GATE, state["launcher_mode"])
    protocol = args.legacy_root / PROTOCOL
    info = file_info(protocol)
    write_once(holder / PROTOCOL, checked_bytes(protocol, state["protocol_sha256"]), mode(info))
    if inventory(holder)[PROTOCOL] != state["retired_inventory"][PROTOCOL]:
        raise MigrationError("prepared protocol cannot preserve its mode and ownership")
    return holder


def restore_old_gate(folder, root, state):
    current = sha256(checked_bytes(folder / "bus.sh"))
    saved = root / ORIGINAL
    legacy_pin = state["legacy_sha256"]
    if current == GATE_SHA256:
        replace_gate(folder, checked_bytes(saved, legacy_pin), state, GATE_SHA256)
    else:
        checked_bytes(folder / "bus.sh", legacy_pin)
    if saved.exists():
        checked_bytes(saved, legacy_pin)
        saved.unlink()
        sync_directory(root)


def verify_exchange_directories(live, holder, state):
    if inode(live.stat()) != state["new_directory"] or inode(holder.stat()) != state["old_directory"]:
        raise MigrationError("directory identities do not match the durable exchange record")


def verify_active_layout(live, state, callers, launcher_pin):
    expected = {
        "bus.sh": {**state["retired_inventory"]["bus.sh"], "sha256": launcher_pin},
        PROTOCOL: state["retired_inventory"][PROTOCOL],
    }
    if {path.name for path in live.iterdir()} != set(expected) or inventory(live) != expected:
        raise MigrationError("active directory layout, launcher, or protocol changed")
    for row in callers:
        checked_bytes(Path(row["target"]), row["staged_sha256"])


def swap(args, review, new_launcher, state):
    new_pin = review["launcher"]["sha256"]
    live = args.legacy_root
    holder = args.root / HOLDER
    phase = state["phase"]
    if phase not in {"paused", "exchanging", "activating", "switched"}:
        raise MigrationError("swap requires paused or recoverable exchange state")
    if phase != "paused" and (state.get("database_sha256") != args.database_sha256
                              or state.get("manifest_sha256") != args.manifest_sha256):
        raise MigrationError("swap retry pins differ from the persisted exchange")
    if phase in {"activating", "switched"}:
        verify_exchange_directories(live, holder, state)
        verify_inventory(holder, state)
        launcher_pin = sha256(checked_bytes(live / "bus.sh"))
        if phase == "activating" and launcher_pin == GATE_SHA256:
            verify_active_layout(live, state, review["callers"], GATE_SHA256)
            verify_runtime_zone(review["placement_zone"])
            events = verify_manifest(args, review, holder, state)
            verify_database(args.root, state["database_sha256"], events=events)
            replace_gate(live, new_launcher, state, GATE_SHA256)
        else:
            verify_active_layout(live, state, review["callers"], new_pin)
            verify_database(args.root, state["database_sha256"], activated=True)
        if phase == "activating":
            save_phase(args.root, state, "switched")
        return {"status": "switched", "rollback_copy": str(holder)}
    verify_runtime_zone(review["placement_zone"])
    old_live = inode(live.stat()) == state["old_directory"]
    legacy = live if old_live else holder
    if inode(legacy.stat()) != state["old_directory"]:
        raise MigrationError("original directory cannot be found at either exchange path")
    checked_bytes(live / "bus.sh", GATE_SHA256)
    wait_old(live, args.root, state)
    verify_inventory(legacy, state, gated=True)
    events = verify_manifest(args, review, legacy, state)
    verify_database(args.root, pin(args.database_sha256), events=events)
    checked_bytes(live / PROTOCOL, state["protocol_sha256"])
    if old_live:
        holder = prepare_holder(args, state)
        if state.get("new_directory", inode(holder.stat())) != inode(holder.stat()):
            raise MigrationError("prepared exchange directory identity changed")
        state.update(new_directory=inode(holder.stat()), manifest_sha256=args.manifest_sha256,
                     database_sha256=args.database_sha256)
        save_phase(args.root, state, "exchanging")
        install_callers(args.root, review["callers"])
        verify_inventory(live, state, gated=True)
        events = verify_manifest(args, review, live, state)
        verify_database(args.root, args.database_sha256, events=events)
        exchange(live, holder)
    verify_exchange_directories(live, holder, state)
    restore_old_gate(holder, args.root, state)
    verify_inventory(holder, state)
    verify_active_layout(live, state, review["callers"], GATE_SHA256)
    verify_database(args.root, state["database_sha256"])
    save_phase(args.root, state, "activating")
    replace_gate(live, new_launcher, state, GATE_SHA256)
    save_phase(args.root, state, "switched")
    return {"status": "switched", "rollback_copy": str(holder)}


def recover(args, review, state):
    live = args.legacy_root
    holder = args.root / HOLDER
    legacy_pin = state["legacy_sha256"]
    old_live = inode(live.stat()) == state["old_directory"]
    phase = state["phase"]
    if phase == "resumed":
        checked_bytes(live / "bus.sh", legacy_pin)
        return {"status": "resumed"}
    if args.command == "resume" and (not old_live or phase in {"activating", "switched", "rolling-back"}):
        raise MigrationError("an exchanged installation requires guarded rollback")
    if args.command == "rollback" and phase not in {"exchanging", "activating", "switched", "rolling-back"}:
        raise MigrationError("rollback requires a prepared or exchanged installation")
    if phase in {"draining", "drained"}:
        wait_old(live, args.root, state)
        entries, _, _ = capture(live)
        if any(entry["path"].startswith("queue/") for entry in entries):
            raise MigrationError("interrupted drain may have appended queued data; reconcile before reopening")
    if phase in {"exchanging", "activating", "switched", "rolling-back"}:
        verify_database(args.root, state["database_sha256"])
    if not old_live:
        if inode(live.stat()) != state["new_directory"] or inode(holder.stat()) != state["old_directory"]:
            raise MigrationError("retired and active directories do not match the exchange record")
        verify_inventory(holder, state, gated=True)
        if set(inventory(live)) != {"bus.sh", PROTOCOL}:
            raise MigrationError("active directory changed since exchange")
        checked_bytes(live / PROTOCOL, state["protocol_sha256"])
        new_pin = review["launcher"]["sha256"]
        caller_backups(args.root, review["callers"])
        save_phase(args.root, state, "rolling-back")
        if sha256(checked_bytes(live / "bus.sh")) == new_pin:
            replace_gate(live, GATE, state, new_pin)
        checked_bytes(live / "bus.sh", GATE_SHA256)
        if sha256(checked_bytes(holder / "bus.sh")) == legacy_pin:
            write_once(args.root / ORIGINAL, checked_bytes(holder / "bus.sh", legacy_pin))
            replace_gate(holder, GATE, state, legacy_pin)
        checked_bytes(holder / "bus.sh", GATE_SHA256)
        verify_inventory(holder, state, gated=True)
        verify_database(args.root, state["database_sha256"])
        exchange(live, holder)
    else:
        save_phase(args.root, state, "rolling-back" if args.command == "rollback" else "resuming")
    wait_old(live, args.root, state)
    checked_bytes(live / PROTOCOL, state["protocol_sha256"])
    install_callers(args.root, review["callers"], restore=True)
    if "retired_inventory" in state:
        verify_inventory(live, state, gated=True)
    restore_old_gate(live, args.root, state)
    save_phase(args.root, state, "resumed")
    return {"status": "resumed", "retained_store": (args.root / "store").exists()}


def cli(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("pause", "swap", "resume", "rollback"):
        child = commands.add_parser(command, allow_abbrev=False)
        for field in ("legacy-root", "root", "review"):
            child.add_argument("--" + field, type=Path, required=True)
        child.add_argument("--review-sha256", required=True)
        if command == "pause":
            child.add_argument("--snapshot", type=Path, required=True)
        if command == "swap":
            child.add_argument("--manifest", type=Path, required=True)
            child.add_argument("--manifest-sha256", required=True)
            child.add_argument("--database-sha256", required=True)
    return parser.parse_args(argv)


def main(argv=None):
    args = cli(argv)
    try:
        source_dir(args.root, private=True)
        source_dir(args.legacy_root, private=False)
        if args.root.is_relative_to(args.legacy_root) or args.legacy_root.is_relative_to(args.root):
            raise MigrationError("legacy and private switch directories must be separate")
        if (args.root.stat().st_dev != args.legacy_root.stat().st_dev
                or filesystem(args.root) != "ext4" or filesystem(args.legacy_root) != "ext4"):
            raise MigrationError("legacy and private switch paths must share one ext4 filesystem")
        gate = args.root / "cutover.lock"
        file_info(gate)
        with gate.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            review, new_launcher = reviewed_inputs(args)
            state = state_for(args)
            if state is not None and any(state.get(key) != review[key] for key in REVIEW_PINS):
                raise MigrationError("persisted switch pins differ from the review")
            if args.command == "pause":
                result = pause(args, review, state)
                align_guard(args, review, state_for(args))
            elif state is None:
                raise MigrationError("no reviewed maintenance state exists")
            elif args.command == "swap":
                align_guard(args, review, state)
                result = swap(args, review, new_launcher, state)
            else:
                align_guard(args, review, state)
                result = recover(args, review, state)
    except BlockingIOError:
        print("switch: active launcher or maintenance call; retry after it exits", file=sys.stderr)
        return 1
    except MigrationError as error:
        print(f"switch: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired):
        print("switch: local inputs unavailable or stage interrupted; inspect the durable phase", file=sys.stderr)
        return 1
    print(json_bytes(result).decode().rstrip(), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
