"""Offline CurrierForge migration checks with disposable data.

Linux with Bash and Python zoneinfo data is required. Cases that exercise
real old-reader and queue behavior additionally need
CURRIERFORGE_TEST_LEGACY_DIR, an offline fixture directory with bus.sh.
Those operator cases also need BUS-PROTOCOL.md and three original files
under callers/ in the same layout as the new wrappers. Other operator
cases use an inert archive stub and disposable caller files.
Set CURRIERFORGE_TEST_EXT4 under an ext4 mount for operator tests if neither
/var/tmp nor the system temporary directory is ext4. Never use a live store
as a legacy fixture.
"""

import hashlib
import json
import os
import runpy
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if sys.platform.startswith("linux"):
    import fcntl


STAMP = "2026-01-17T09:34:56+01:00"
FOLLOWUP = "2026-01-17T10:02:03+01:00"
PARENT_ID = f"MSG-{STAMP}-FIXTURE_SENDER-a100"
QUEUED_ID = f"MSG-{FOLLOWUP}-FIXTURE_SENDER-a200"
ACK_ID = f"MSG-{FOLLOWUP}-FIXTURE_FIRST-a300"
DONE_ID = f"MSG-{FOLLOWUP}-FIXTURE_SECOND-a400"
DANGLING_ID = f"MSG-{FOLLOWUP}-FIXTURE_SENDER-a500"
TYPED_ID = f"MSG-{FOLLOWUP}-FIXTURE_FIRST-a600"
PAIRED_REPEAT_ID = f"MSG-{FOLLOWUP}-FIXTURE_FIRST-a700"
ABSENT_ID = f"MSG-{STAMP}-FIXTURE_SENDER-ffff"
THREAD = "fixture-local-migration"
AUDIENCE = "FIXTURE_FIRST,FIXTURE_SECOND"
BODY = (
    "Synthetic zażółć, čebela, 東京 🔧\n"
    "### MSG-embedded-marker-is-part-of-the-body\n"
    "READ synthetic marker is also part of the body\n"
    "---\n"
    "Preserve the two spaces at the end of this line.  \n\n"
    "Last line."
).encode("utf-8")
QUEUED_BODY = b"Synthetic queued continuation."


def legacy_block(message_id, sender, body, *, to=AUDIENCE, thread=THREAD,
                 kind="TASK", priority="normal", status="OPEN", ref="-"):
    header = (
        f"### {message_id}\nFROM: {sender}\nTO: {to}\nTHREAD: {thread}\n"
        f"TYPE: {kind}\nPRIORITY: {priority}\nSTATUS: {status}\nRE: {ref}\n---\n"
    )
    return header.encode("utf-8") + body + b"\n===\n"


def read_receipt(message_id, who):
    return f"READ {message_id} BY {who} @ {FOLLOWUP}\n".encode("ascii")


def typed_receipt(receipt_id, who, status, parent=PARENT_ID):
    return legacy_block(
        receipt_id, who, f"{who} {status} on {parent}".encode("ascii"),
        to="@ALL", thread="-", kind="STATUS", status=status, ref=parent,
    )


def seed_legacy(root):
    """Write known historical bytes without running or sampling the live bus."""
    root.mkdir(mode=0o700)
    archive = root / "archive"
    queue = root / "queue"
    archive.mkdir(parents=True)
    queue.mkdir()
    archived = archive / "BUS-2026-01-17-09.md"
    active = root / "BUS-2026-01-17-10.md"
    queued = queue / "2026-01-17T10-02-03-01-00-a200.msg"
    archived.write_bytes(legacy_block(PARENT_ID, "FIXTURE_SENDER", BODY, priority="high"))
    active.write_bytes(
        read_receipt(QUEUED_ID, "FIXTURE_SECOND")
        + read_receipt(PARENT_ID, "FIXTURE_FIRST")
        + typed_receipt(ACK_ID, "FIXTURE_FIRST", "ACK")
        + read_receipt(PARENT_ID, "FIXTURE_FIRST")
        + typed_receipt(PAIRED_REPEAT_ID, "FIXTURE_FIRST", "ACK")
        + read_receipt(PARENT_ID, "FIXTURE_SECOND")
        + typed_receipt(DONE_ID, "FIXTURE_SECOND", "DONE")
        + typed_receipt(TYPED_ID, "FIXTURE_FIRST", "ACK", parent=QUEUED_ID)
        + legacy_block(
            DANGLING_ID, "FIXTURE_SENDER", b"Ordinary dangling reference.",
            kind="FYI", status="CLOSED", ref=ABSENT_ID,
        )
    )
    queued.write_bytes(legacy_block(
        QUEUED_ID, "FIXTURE_SENDER", QUEUED_BODY, ref=PARENT_ID,
    ))
    return archived, active, queued


def snapshot_files(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def snapshot_layout(root):
    return {
        str(path.relative_to(root)): {
            "mode": stat.S_IMODE(path.stat().st_mode),
            "sha256": file_hash(path) if path.is_file() else None,
        }
        for path in sorted(root.rglob("*"))
    }


DRAFT = Path(__file__).resolve().parent
CORE = DRAFT.parents[1] / "currierforge.py"
GUARD = DRAFT.parents[1] / "tools" / "identity" / "claim.py"
LAUNCHER = DRAFT / "bus.sh"
SWITCH = DRAFT / "switch.py"
WRAPPERS = tuple(Path("callers") / name for name in (
    "local-bin/bus.cmd", "local-bin/bus", "agent-bus/bus.sh",
))
POST_ARGS = ("--from", "FIXTURE_SENDER", "--to", AUDIENCE, "--thread", THREAD)
POSTED = frozenset((PARENT_ID, QUEUED_ID, DANGLING_ID))
INTERRUPT_ACTIVATION = """
import os
import runpy
import runpy
import sys

point = sys.argv[1]
main = runpy.run_path(sys.argv[2])["main"]
namespace = main.__globals__
save_phase = namespace["save_phase"]
replace_gate = namespace["replace_gate"]

def interrupt_save(root, state, phase):
    if point == "before-journal" and phase == "switched":
        os._exit(91)
    return save_phase(root, state, phase)

def interrupt_replacement(folder, data, state, before):
    if point == "before-launcher" and state["phase"] == "activating":
        os._exit(92)
    return replace_gate(folder, data, state, before)

namespace["save_phase"] = interrupt_save
namespace["replace_gate"] = interrupt_replacement
raise SystemExit(main(sys.argv[3:]))
"""


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(sys.platform.startswith("linux"), "migration fixtures require Linux and Bash")
class LocalSwitchCases(unittest.TestCase):
    def setUp(self):
        if not Path("/bin/bash").is_file():
            self.skipTest("Bash is required for launcher and legacy migration checks")
        zone = os.environ.get("CURRIERFORGE_TEST_ZONE", "UTC")
        try:
            self.zone = ZoneInfo(zone)
        except ZoneInfoNotFoundError:
            if "CURRIERFORGE_TEST_ZONE" in os.environ:
                raise
            self.skipTest("system zoneinfo data for UTC is missing")
        scratch = tempfile.TemporaryDirectory(prefix="currierforge-local-test-", dir=self.scratch_parent())
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.snapshot = self.root / "legacy"
        self.archived, self.active, self.queued = seed_legacy(self.snapshot)
        self.destination = self.root / "new-store"
        self.manifest = self.root / "manifest.json"
        self.switch_root = self.root / "switch"
        self.switch_root.mkdir(mode=0o700)
        shutil.copyfile(CORE, self.switch_root / "currierforge.py")
        (self.switch_root / "cutover.lock").touch()

    def scratch_parent(self):
        configured = os.environ.get("CURRIERFORGE_TEST_EXT4")
        candidates = [Path(configured)] if configured else [Path("/var/tmp"), Path(tempfile.gettempdir())]
        for path in candidates:
            if not path.is_dir() or not os.access(path, os.W_OK):
                continue
            result = subprocess.run(
                ("stat", "-f", "-c", "%T", path), capture_output=True, check=True, timeout=5,
            )
            # Linux stat reports ext2/ext3/ext4 with the same filesystem magic.
            if result.stdout.strip() == b"ext2/ext3":
                return path
        if configured:
            self.fail("CURRIERFORGE_TEST_EXT4 must point to a writable ext4 directory")
        return Path(tempfile.gettempdir())

    def legacy_helper(self):
        if not hasattr(self, "copied_helper"):
            configured = os.environ.get("CURRIERFORGE_TEST_LEGACY_DIR")
            if not configured:
                self.skipTest("set CURRIERFORGE_TEST_LEGACY_DIR to an offline legacy helper fixture")
            original = Path(configured).resolve(strict=True)
            self.assertFalse(any(original.glob("BUS-[0-9]*")), "supply helper fixtures, not a live bus")
            self.assertFalse((original / "queue").exists(), "supply helper fixtures without queue data")
            self.legacy_input = original
            self.copied_helper = self.root / "legacy-helper.sh"
            shutil.copyfile(original / "bus.sh", self.copied_helper)
        return self.copied_helper

    def legacy_digest(self):
        if hasattr(self, "copied_helper"):
            return file_hash(self.copied_helper)
        return hashlib.sha256(b"synthetic legacy format").hexdigest()

    def legacy_fixture_file(self, relative):
        path = self.legacy_input / relative
        if not path.is_file():
            self.skipTest(f"offline legacy fixture is missing {relative}")
        return path

    def invoke(self, argv, *, store=None):
        env = os.environ.copy()
        env.pop("BUS_DIR", None)
        env["TZ"] = self.zone.key
        env["CURRIERFORGE_SWITCH_ROOT"] = str(self.switch_root)
        env.pop("WSLENV", None)
        env["WSL_DISTRO_NAME"] = "FixtureLinux"
        env["CURRIERFORGE_LEGACY_WINDOWS_ALIAS"] = str(self.root / "legacy-alias")
        if store is not None:
            env["BUS_DIR"] = str(store)
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        return subprocess.run(
            list(map(str, argv)), cwd=self.root, env=env, capture_output=True,
            timeout=30, check=False, creationflags=flags,
        )

    def success(self, result):
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
        return result.stdout

    def run_migration(self, *args):
        return self.invoke((sys.executable, "-I", "-B", DRAFT / "migrate.py", *args))

    def run_manifest(self, archive_only=None):
        disposition = self.root / "disposition.json"
        document = {
            "gap_ranges": [], "reason": "Synthetic fixture queue and archive review.",
            "archive_only": archive_only or {},
        }
        if any((self.snapshot / "queue").glob("*.msg")):
            document["drain_hour"] = datetime.now(self.zone).strftime("%Y-%m-%d-%H")
        disposition.write_text(json.dumps(document), encoding="utf-8")
        return self.run_migration(
            "manifest", "--snapshot", self.snapshot, "--source", CORE, "--source-sha256", file_hash(CORE),
            "--legacy-sha256", self.legacy_digest(),
            "--placement-zone", self.zone.key, "--disposition", disposition,
            "--disposition-sha256", file_hash(disposition),
        )

    def save_plan(self, archive_only=None):
        output = self.success(self.run_manifest(archive_only))
        json.loads(output)
        self.manifest.write_bytes(output)

    def run_import(self, *, digest=None):
        return self.run_migration(
            "import", "--snapshot", self.snapshot, "--manifest", self.manifest,
            "--manifest-sha256", digest or file_hash(self.manifest), "--source", CORE, "--source-sha256", file_hash(CORE),
            "--legacy-sha256", self.legacy_digest(),
            "--destination", self.destination,
        )

    def launcher(self, *args, store=None):
        launcher = self.root / "standalone-launcher" / "bus.sh"
        if not launcher.exists():
            launcher.parent.mkdir()
            shutil.copyfile(LAUNCHER, launcher)
            info = launcher.parent.stat()
            (self.switch_root / "switch-state.json").write_text(json.dumps({
                "phase": "switched", "root": str(self.switch_root), "legacy_root": str(launcher.parent),
                "new_directory": [info.st_dev, info.st_ino], "core_sha256": file_hash(CORE),
            }), encoding="utf-8")
        return self.invoke(("/bin/bash", launcher, *args), store=store)

    def db_rows(self, store):
        database = store / "currierforge.sqlite3"
        self.assertTrue(database.is_file(), str(database))
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            return list(db.execute("SELECT * FROM events ORDER BY sequence"))

    def pending(self, first, second):
        parent_header = f"### {PARENT_ID}".encode("ascii")
        queued_header = f"### {QUEUED_ID}".encode("ascii")
        self.assertIn(parent_header, first.splitlines())
        self.assertNotIn(parent_header, second.splitlines())
        self.assertIn(queued_header, first.splitlines())
        self.assertIn(queued_header, second.splitlines())

    def test_baseline_legacy_reader_drains_queue_and_keeps_recipient_pending(self):
        args = ("read", "--open", "--all-hours", "--thread", THREAD, "--to")
        before = snapshot_files(self.snapshot)
        first, second = (
            self.success(self.invoke(("/bin/bash", self.legacy_helper(), *args, recipient), store=self.snapshot))
            for recipient in ("FIXTURE_FIRST", "FIXTURE_SECOND")
        )
        self.pending(first, second)
        self.assertIn(BODY, first)
        self.assertNotEqual(snapshot_files(self.snapshot), before)
        self.assertFalse(self.queued.exists())
        self.assertFalse(self.destination.exists())

    def queue_real_legacy_write(self, root, launcher, *, expect_existing=False):
        body = "Synthetic content from a real flock-timeout queue write."
        with (root / ".lock").open("a+b") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            output = self.success(self.invoke((
                "/bin/bash", launcher, "post", *POST_ARGS, "--type", "TASK", "--body", body,
            ), store=root)).strip().decode("ascii")
            queued = list((root / "queue").glob("*.msg"))
            self.assertEqual(len(queued), 1)
            self.assertIn(f"### {output}".encode("ascii"), queued[0].read_bytes().splitlines())
            self.assertIn(body.encode("ascii"), queued[0].read_bytes())
            hours = list(root.glob("BUS-[0-9]*.md"))
            self.assertEqual(bool(hours), expect_existing)
            self.assertTrue(all(f"### {output}".encode("ascii") not in hour.read_bytes().splitlines() for hour in hours))
        return output

    def test_baseline_real_legacy_lock_timeout_queues_and_preserves_receipt(self):
        root = self.root / "legacy-real-writer"
        root.mkdir(mode=0o700)
        protocol = root / "BUS-PROTOCOL.md"
        protocol.write_bytes(b"# Synthetic protocol marker\n")
        old_launcher = root / "bus.sh"
        shutil.copyfile(self.legacy_helper(), old_launcher)
        old_launcher.chmod(0o750)
        message = self.queue_real_legacy_write(root, old_launcher)
        self.success(self.invoke((
            "/bin/bash", old_launcher, "ack", message, "--from", "FIXTURE_FIRST",
        ), store=root))
        layout = snapshot_layout(root)
        current = list(root.glob("BUS-[0-9]*.md"))
        self.assertEqual(len(current), 1)
        self.assertFalse(list((root / "queue").glob("*.msg")))
        content = current[0].read_bytes()
        self.assertIn(f"### {message}".encode("ascii"), content.splitlines())
        self.assertIn(f"FIXTURE_FIRST ACK on {message}".encode("ascii"), content.splitlines())
        self.assertEqual(layout["BUS-PROTOCOL.md"]["sha256"], file_hash(protocol))
        self.assertEqual(layout["bus.sh"], {"mode": 0o750, "sha256": self.legacy_digest()})

    def test_default_read_preserves_late_drained_and_still_queued_posts(self):
        # A legacy message ID records when the sender started, while the hourly
        # file records when the bus persisted it. These clocks may differ.
        self.snapshot = self.root / "delayed-history"
        self.snapshot.mkdir(mode=0o700)
        (self.snapshot / "archive").mkdir()
        (self.snapshot / "queue").mkdir()
        now = datetime.now(self.zone)
        stamp = now.isoformat(timespec="seconds")
        older_stamp = (now - timedelta(hours=6)).isoformat(timespec="seconds")
        recent_id = f"MSG-{stamp}-FIXTURE_SENDER-b101"
        drained_id = f"MSG-{older_stamp}-FIXTURE_SENDER-b102"
        queued_id = f"MSG-{older_stamp}-FIXTURE_SENDER-b103"
        active = self.snapshot / f"BUS-{now:%Y-%m-%d-%H}.md"
        active.write_bytes(
            legacy_block(recent_id, "FIXTURE_SENDER", b"Recent.")
            + legacy_block(drained_id, "FIXTURE_SENDER", b"Late and already appended.")
        )
        queued = self.snapshot / f"{older_stamp.replace(':', '-').replace('+', '-')}-b103.msg"
        (self.snapshot / "queue" / queued.name).write_bytes(
            legacy_block(queued_id, "FIXTURE_SENDER", b"Late and still queued.")
        )
        pinned_history = snapshot_files(self.snapshot)
        args = ("read", "--open", "--to", "FIXTURE_FIRST", "--thread", THREAD)
        expected = [recent_id, drained_id, queued_id]

        def ids(output):
            return [line[4:].decode("ascii") for line in output.splitlines() if line.startswith(b"### MSG-")]

        self.save_plan()
        self.success(self.run_import())
        output = self.success(self.launcher(*args, store=self.destination))
        self.assertEqual(ids(output), expected)
        rows = self.db_rows(self.destination)
        self.assertEqual([row["message_id"] for row in rows], expected)
        self.assertEqual([row["timestamp"] for row in rows], [stamp, older_stamp, older_stamp])
        self.assertEqual({row["hour"] for row in rows}, {now.astimezone(timezone.utc).strftime("%Y-%m-%d-%H")})
        self.assertEqual(snapshot_files(self.snapshot), pinned_history)

    def test_dry_run_and_import_preserve_history_and_pending(self):
        before = snapshot_files(self.snapshot)
        self.save_plan()
        self.assertEqual(snapshot_files(self.snapshot), before)
        self.assertFalse(self.destination.exists())
        self.success(self.run_import())
        self.assertEqual(snapshot_files(self.snapshot), before)

        rows = self.db_rows(self.destination)
        posts = {row["message_id"]: row for row in rows if row["parent"] is None}
        self.assertEqual(set(posts), POSTED)
        parent = posts[PARENT_ID]
        self.assertEqual(parent["timestamp"], STAMP)
        self.assertEqual(parent["sender"], "FIXTURE_SENDER")
        self.assertEqual(parent["audience"], AUDIENCE)
        self.assertEqual(parent["thread"], THREAD)
        self.assertEqual(parent["kind"], "TASK")
        self.assertEqual((parent["priority"], parent["status"]), ("high", "OPEN"))
        self.assertEqual(parent["body"].encode("utf-8"), BODY)
        self.assertEqual(posts[QUEUED_ID]["body"].encode("utf-8"), QUEUED_BODY)
        self.assertEqual(posts[QUEUED_ID]["reference"], PARENT_ID)
        self.assertEqual(posts[DANGLING_ID]["reference"], ABSENT_ID)
        receipts = {row["message_id"]: row for row in rows if row["parent"] is not None}
        self.assertEqual(len(receipts), 5)
        self.assertEqual(
            {(row["operation"], row["sender"], row["parent"]) for row in receipts.values()},
            {("seen", "FIXTURE_SECOND", QUEUED_ID), ("ack", "FIXTURE_FIRST", PARENT_ID),
             ("done", "FIXTURE_SECOND", PARENT_ID), ("post", "FIXTURE_FIRST", QUEUED_ID)},
        )
        self.assertEqual(receipts[ACK_ID]["timestamp"], FOLLOWUP)
        self.assertEqual(receipts[PAIRED_REPEAT_ID]["timestamp"], FOLLOWUP)
        self.assertEqual(receipts[DONE_ID]["timestamp"], FOLLOWUP)
        self.assertEqual(receipts[TYPED_ID]["timestamp"], FOLLOWUP)

        args = ("read", "--open", "--all-hours", "--thread", THREAD, "--to")
        self.pending(*(
            self.success(self.launcher(*args, recipient, store=self.destination))
            for recipient in ("FIXTURE_FIRST", "FIXTURE_SECOND")
        ))

    def test_import_refuses_changed_source_wrong_pin_and_existing_destination(self):
        self.save_plan()
        self.assertNotEqual(self.run_import(digest="0" * 64).returncode, 0)
        self.assertFalse(self.destination.exists())
        old_bytes = self.queued.read_bytes()
        self.queued.write_bytes(old_bytes.replace(b"continuation", b"alteration"))
        self.assertNotEqual(self.run_import().returncode, 0)
        self.assertFalse(self.destination.exists())
        self.queued.write_bytes(old_bytes)
        self.success(self.run_import())
        before = snapshot_files(self.destination)
        self.assertNotEqual(self.run_import().returncode, 0)
        self.assertEqual(snapshot_files(self.destination), before)

    def test_manifest_refuses_ambiguous_malformed_and_unauthorized_history(self):
        active = self.active.read_bytes()
        original = self.archived.read_bytes()
        nested_id = f"MSG-{STAMP}-FIXTURE_SENDER-abcd"
        nested = legacy_block(nested_id, "FIXTURE_SENDER", b"nested copy")
        damaged_inputs = {
            "duplicate id": active + original,
            "repeated receipt": active + read_receipt(QUEUED_ID, "FIXTURE_SECOND"),
            "truncated record": active + original.rsplit(b"\n===", 1)[0],
            "orphan standalone receipt": active + read_receipt(ABSENT_ID, "FIXTURE_FIRST"),
            "unauthorized closing receipt": active + typed_receipt(
                f"MSG-{FOLLOWUP}-FIXTURE_OUTSIDE-f200", "FIXTURE_OUTSIDE", "DONE",
            ),
            "ambiguous nested terminator": active + legacy_block(
                f"MSG-{FOLLOWUP}-FIXTURE_SENDER-f300", "FIXTURE_SENDER",
                b"wrapper text\n" + nested + b"outer tail",
            ),
        }
        for label, blob in damaged_inputs.items():
            with self.subTest(case=label):
                self.active.write_bytes(blob)
                before = snapshot_files(self.snapshot)
                result = self.run_manifest()
                self.assertNotEqual(result.returncode, 0)
                diagnostics = {
                    "duplicate id": b"duplicate message ID",
                    "repeated receipt": b"duplicate standalone READ",
                    "truncated record": b"incomplete final line",
                    "orphan standalone receipt": b"unreconciled receipt",
                    "unauthorized closing receipt": b"unreconciled receipt",
                    "ambiguous nested terminator": b"invalid record boundary",
                }
                self.assertIn(diagnostics[label], result.stderr)
                self.assertEqual(snapshot_files(self.snapshot), before)
                self.assertFalse(self.destination.exists())

    def test_hash_reviewed_orphan_stays_out_of_inbox_and_nested_header_stays_in_body(self):
        active = self.active.read_bytes()
        orphan = read_receipt(ABSENT_ID, "FIXTURE_FIRST")
        outer_id = f"MSG-{FOLLOWUP}-FIXTURE_SENDER-f300"
        nested_id = f"MSG-{FOLLOWUP}-FIXTURE_SENDER-f400"
        nested = legacy_block(nested_id, "FIXTURE_SENDER", b"quoted historic record")
        body = b"quoted copy follows\n" + nested.removesuffix(b"\n===\n")
        self.active.write_bytes(active + orphan + legacy_block(outer_id, "FIXTURE_SENDER", body))
        before = snapshot_files(self.snapshot)
        line = active.count(b"\n") + 1
        self.save_plan({f"{self.active.name}:{line}": hashlib.sha256(orphan).hexdigest()})
        report = json.loads(self.success(self.run_import()))
        self.assertEqual(report["archive_only"], 1)
        rows = {row["message_id"]: row for row in self.db_rows(self.destination)}
        self.assertIn(ABSENT_ID, {row["parent"] for row in rows.values()})
        self.assertNotIn(nested_id, rows)
        self.assertEqual(rows[outer_id]["body"].encode("utf-8"), body)
        inbox = json.loads(self.success(self.launcher("inbox", "--to", "FIXTURE_FIRST", store=self.destination)))
        self.assertNotIn(ABSENT_ID, {event.get("parent") for event in inbox["events"]})
        self.assertEqual(snapshot_files(self.snapshot), before)

    def test_launcher_aliases_isolation_paging_fetch_and_retry(self):
        body_file = self.root / "body with spaces.txt"
        body_file.write_bytes(BODY)
        unc_body = "\\\\wsl$\\FixtureLinux" + str(body_file).replace("/", "\\")
        unc_alias = r"\\wsl$\FixtureLinux" + str(self.root / "legacy-alias").replace("/", "\\")
        self.assertIn(b"post", self.success(self.launcher()))
        message = self.success(self.launcher(
            "post", *POST_ARGS, "--request-id", "fixture-retry", "--body-file", unc_body,
            store=self.root / "legacy-alias",
        )).strip()
        self.assertTrue(message.startswith(b"MSG-"))
        for alias in (None, self.root / "legacy-alias", unc_alias):
            output = self.success(self.launcher("read", "--all-hours", "--to", "FIXTURE_FIRST", store=alias))
            self.assertIn(message, output)
            self.assertIn(BODY, output)
        retry = self.success(self.launcher(
            "post", *POST_ARGS, "--request-id", "fixture-retry",
            f"--body-file={body_file}", store=unc_alias,
        )).strip()
        self.assertEqual(retry, message)
        other = self.success(self.launcher("post", *POST_ARGS, "--body", "Second page.")).strip()
        self.assertEqual(len(self.db_rows(self.switch_root / "store")), 2)

        isolated = self.root / "isolated"
        isolated_id = self.success(self.launcher("post", *POST_ARGS, "--body", "Isolated.", store=isolated)).strip()
        self.assertEqual([row["message_id"] for row in self.db_rows(isolated)], [isolated_id.decode()])
        first = json.loads(self.success(self.launcher("inbox", "--limit", "1", "--to", "FIXTURE_FIRST")))
        second = json.loads(self.success(self.launcher(
            "inbox", "--limit", "1", "--to", "FIXTURE_FIRST", "--after", first["position"],
        )))
        self.assertEqual([row["id"] for row in first["events"] + second["events"]], [message.decode(), other.decode()])
        self.assertNotIn("body", first["events"][0])
        self.assertIn(BODY, self.success(self.launcher("fetch", message.decode(), "--to", "FIXTURE_FIRST", "--raw")))
        self.assertNotEqual(self.launcher("fetch", isolated_id.decode(), "--to", "FIXTURE_FIRST").returncode, 0)
        self.assertNotEqual(self.launcher("inbox", "--to", "FIXTURE_SECOND", "--after", first["position"]).returncode, 0)

    def test_bad_launcher_pin_refuses_to_write_or_fall_back(self):
        self.success(self.launcher())
        pinned_copy = self.switch_root / "currierforge.py"
        pinned_copy.write_bytes(pinned_copy.read_bytes() + b"\n# test mismatch\n")
        before = snapshot_files(self.switch_root)
        result = self.launcher("post", *POST_ARGS, "--body", "Must stay unwritten.", store=self.root / "legacy-alias")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"pin", result.stderr.lower())
        self.assertEqual(snapshot_files(self.switch_root), before)

    def prepare_operator_fixture(self, *, real_legacy=False):
        operator = runpy.run_path(str(SWITCH))
        if operator["filesystem"](self.root) != "ext4":
            self.skipTest("operator exchange requires an ext4 fixture directory")
        if real_legacy:
            self.legacy_helper()
        else:
            self.legacy_input = self.root / "previous-fixture"
            self.legacy_input.mkdir()
            self.copied_helper = self.legacy_input / "bus.sh"
            self.copied_helper.write_text(
                '#!/usr/bin/env bash\n[[ $# == 1 && $1 == archive ]]\n', encoding="utf-8",
            )
            (self.legacy_input / "BUS-PROTOCOL.md").write_text("Synthetic protocol.\n", encoding="utf-8")
            for index, relative in enumerate(WRAPPERS):
                original = self.legacy_input / relative
                original.parent.mkdir(parents=True, exist_ok=True)
                original.write_text(f"# Synthetic original caller {index}\n", encoding="utf-8")
        self.legacy_root = self.root / "installed-bus"
        self.legacy_root.mkdir(mode=0o750)
        (self.legacy_root / "archive").mkdir()
        (self.legacy_root / "queue").mkdir()
        self.live_launcher = self.legacy_root / "bus.sh"
        shutil.copyfile(self.legacy_helper(), self.live_launcher)
        self.live_launcher.chmod(0o750)
        protocol = self.legacy_root / "BUS-PROTOCOL.md"
        shutil.copyfile(self.legacy_fixture_file(protocol.name), protocol)
        protocol.chmod(0o640)
        self.protocol_sha = file_hash(protocol)
        self.snapshot = self.switch_root / "snapshot"
        self.destination = self.switch_root / "store"
        self.review = self.root / "review.json"
        self.callers_root = self.root / "callers"
        entries = []
        self.original_callers = []
        for index, relative in enumerate(WRAPPERS):
            candidate = DRAFT / relative
            original = self.legacy_fixture_file(relative)
            self.original_callers.append(original)
            target = self.callers_root / str(index) / original.name
            target.parent.mkdir(parents=True)
            shutil.copyfile(original, target)
            target.chmod(0o751)
            entries.append({
                "target": str(target), "staged": str(candidate), "original_sha256": file_hash(original),
                "staged_sha256": file_hash(candidate),
            })
        self.callers = entries
        self.review.write_text(json.dumps({
            "version": 1, "legacy_root": str(self.legacy_root), "root": str(self.switch_root),
            "legacy_sha256": self.legacy_digest(), "core_sha256": file_hash(CORE), "protocol_sha256": self.protocol_sha,
            "placement_zone": self.zone.key, "launcher": {
                "path": str(DRAFT / "bus.sh"), "sha256": file_hash(LAUNCHER),
            }, "callers": entries,
        }), encoding="utf-8")
        self.before_callers = snapshot_layout(self.callers_root)

    def run_operator(
        self, command, *, database_pin=None, manifest_pin=None, review_pin=None, interrupt_at=None,
    ):
        options = {
            "pause": ("--snapshot", self.snapshot),
            "swap": (
                "--manifest", self.manifest, "--manifest-sha256", manifest_pin or file_hash(self.manifest),
                "--database-sha256", database_pin or file_hash(self.destination / "currierforge.sqlite3"),
            ) if command == "swap" else (),
        }
        return self.invoke((
            sys.executable, "-I", "-B",
            *(("-c", INTERRUPT_ACTIVATION, interrupt_at) if interrupt_at else ()),
            SWITCH, command,
            "--legacy-root", self.legacy_root, "--root", self.switch_root,
            "--review", self.review, "--review-sha256", review_pin or file_hash(self.review),
            *options.get(command, ()),
        ))

    def call_installed(self, *args, legacy=False, store=None):
        return self.invoke(
            ("/bin/bash", self.live_launcher, *args),
            store=self.legacy_root if legacy else store,
        )

    def assert_protocol_unchanged(self):
        protocol = self.legacy_root / "BUS-PROTOCOL.md"
        self.assertEqual(file_hash(protocol), self.protocol_sha)
        self.assertEqual(stat.S_IMODE(protocol.stat().st_mode), 0o640)

    def prepare_pause_with_real_write(self):
        self.prepare_operator_fixture(real_legacy=True)
        prior = self.success(self.call_installed(
            "post", *POST_ARGS, "--type", "TASK", "--body", "Synthetic task before maintenance.",
            legacy=True,
        )).strip().decode("ascii")
        self.success(self.call_installed("done", prior, "--from", "FIXTURE_SECOND", legacy=True))
        queued = self.queue_real_legacy_write(self.legacy_root, self.live_launcher, expect_existing=True)
        self.assertFalse(self.snapshot.exists())
        paused = json.loads(self.success(self.run_operator("pause")))
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["snapshot"], str(self.snapshot))
        self.assertFalse(list((self.legacy_root / "queue").glob("*.msg")))
        self.assertFalse(list((self.snapshot / "queue").glob("*.msg")))
        hour = list(self.snapshot.glob("BUS-[0-9]*.md"))
        self.assertEqual(len(hour), 1)
        lines = hour[0].read_bytes().splitlines()
        self.assertEqual(file_hash(hour[0]), file_hash(self.legacy_root / hour[0].name))
        self.assertIn(f"### {queued}".encode("ascii"), lines)
        self.assertIn(f"FIXTURE_SECOND DONE on {prior}".encode("ascii"), lines)
        self.assertTrue(self.snapshot.stat().st_mode & 0o077 == 0)
        self.assert_protocol_unchanged()
        self.assertEqual(snapshot_layout(self.callers_root), self.before_callers)
        refused_before = snapshot_layout(self.legacy_root), snapshot_layout(self.snapshot)
        refused = self.call_installed("post", *POST_ARGS, "--body", "Refuse while paused.", legacy=True)
        self.assertEqual(refused.returncode, 75)
        self.assertIn(b"maintenance", refused.stderr)
        self.assertEqual((snapshot_layout(self.legacy_root), snapshot_layout(self.snapshot)), refused_before)
        return prior, queued

    def prepare_exchange(self):
        prior, queued = self.prepare_pause_with_real_write()
        self.save_plan()
        self.success(self.run_import())
        gated = snapshot_layout(self.legacy_root)
        gated["bus.sh"]["sha256"] = self.legacy_digest()
        return prior, queued, gated

    def activate(self):
        switched = json.loads(self.success(self.run_operator("swap")))
        self.assertEqual(switched["status"], "switched")
        retired = Path(switched["rollback_copy"])
        self.assertEqual(retired, self.switch_root / "rollback-holder")
        self.assertEqual(file_hash(self.live_launcher), file_hash(LAUNCHER))
        self.assertEqual(set(snapshot_layout(self.legacy_root)), {"bus.sh", "BUS-PROTOCOL.md"})
        self.assertEqual(stat.S_IMODE(self.live_launcher.stat().st_mode), 0o750)
        for caller in self.callers:
            target = Path(caller["target"])
            self.assertEqual(file_hash(target), caller["staged_sha256"])
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o751)
        self.assert_protocol_unchanged()
        return retired

    def test_operator_pause_drains_actual_writer_and_resume_restores_original_callers(self):
        prior, queued = self.prepare_pause_with_real_write()
        expected = snapshot_layout(self.legacy_root)
        expected["bus.sh"]["sha256"] = self.legacy_digest()
        resumed = json.loads(self.success(self.run_operator("resume")))
        self.assertEqual(resumed["status"], "resumed")
        self.assertEqual(snapshot_layout(self.legacy_root), expected)
        self.assertEqual(snapshot_layout(self.callers_root), self.before_callers)
        self.assert_protocol_unchanged()
        pending = self.success(self.call_installed("read", "--open", "--to", "FIXTURE_SECOND", legacy=True))
        self.assertNotIn(f"### {prior}".encode("ascii"), pending.splitlines())
        self.assertIn(f"### {queued}".encode("ascii"), pending.splitlines())

    def test_operator_exchange_retires_legacy_and_rollback_restores_exact_layout(self):
        prior, queued, expected_retired = self.prepare_exchange()
        database = snapshot_layout(self.destination)
        retired = self.activate()
        self.assertEqual(snapshot_layout(retired), expected_retired)
        self.assertTrue(self.switch_root.stat().st_mode & 0o077 == 0)
        for recipient, expected in (("FIXTURE_FIRST", {prior, queued}), ("FIXTURE_SECOND", {queued})):
            output = self.success(self.call_installed("read", "--open", "--to", recipient))
            posts = {line[4:].decode("ascii") for line in output.splitlines() if line.startswith(b"### MSG-")}
            self.assertEqual(posts.intersection({prior, queued}), expected)
        self.assertFalse((self.switch_root / "cutover.write-intent").exists())
        restored = json.loads(self.success(self.run_operator("rollback")))
        self.assertEqual(restored, {"status": "resumed", "retained_store": True})
        self.assertEqual(snapshot_layout(self.legacy_root), expected_retired)
        self.assertEqual(snapshot_layout(self.callers_root), self.before_callers)
        self.assertEqual(snapshot_layout(self.destination), database)
        self.assert_protocol_unchanged()

    def prepare_interrupted_activation(self, *, interrupt_at="before-journal"):
        self.prepare_operator_fixture()
        self.success(self.run_operator("pause"))
        self.save_plan()
        self.success(self.run_import())
        self.imported_database = self.destination / "currierforge.sqlite3"
        self.imported_pin = file_hash(self.imported_database)
        self.retired = self.switch_root / "rollback-holder"
        self.journal = self.switch_root / "switch-state.json"
        interrupted = self.run_operator("swap", interrupt_at=interrupt_at)
        if interrupt_at == "before-launcher":
            self.assertEqual(interrupted.returncode, 92, interrupted.stderr)
            gated = self.call_installed("post", *POST_ARGS, "--body", "Maintenance should refuse this.")
            self.assertEqual(gated.returncode, 75, gated.stderr)
            self.assertFalse((self.switch_root / "cutover.write-intent").exists())
        else:
            self.assertEqual(interrupted.returncode, 91, interrupted.stderr)
            self.assertEqual(file_hash(self.live_launcher), file_hash(LAUNCHER))
        self.assert_activation_phase("activating")
        for caller in self.callers:
            self.assertEqual(file_hash(Path(caller["target"])), caller["staged_sha256"])

    def assert_activation_phase(self, phase):
        self.assertEqual(json.loads(self.journal.read_bytes())["phase"], phase)

    def activation_layout(self):
        return tuple(
            (path.stat().st_ino, snapshot_layout(path))
            for path in (self.legacy_root, self.switch_root, self.retired, self.callers_root)
        )

    def assert_retry_refused(self, phase, **options):
        before = self.activation_layout()
        result = self.run_operator("swap", database_pin=options.pop("database_pin", self.imported_pin), **options)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.activation_layout(), before)
        self.assert_activation_phase(phase)

    def confirm_retry(self):
        result = json.loads(self.success(self.run_operator("swap", database_pin=self.imported_pin)))
        self.assertEqual(result, {"status": "switched", "rollback_copy": str(self.retired)})
        self.assert_activation_phase("switched")

    def test_operator_retry_requires_each_persisted_import_pin(self):
        self.prepare_interrupted_activation()
        for phase in ("activating", "switched"):
            if phase == "switched":
                self.confirm_retry()
            for pin_name in ("manifest_pin", "database_pin"):
                with self.subTest(phase=phase, pin=pin_name):
                    self.assert_retry_refused(phase, **{pin_name: "0" * 64})

    def test_operator_retry_requires_every_reviewed_caller(self):
        self.prepare_interrupted_activation()
        for phase in ("activating", "switched"):
            if phase == "switched":
                self.confirm_retry()
            for caller, original in zip(self.callers, self.original_callers, strict=True):
                with self.subTest(phase=phase, caller=caller["target"]):
                    target = Path(caller["target"])
                    staged = target.read_bytes()
                    target.write_bytes(original.read_bytes())
                    try:
                        self.assert_retry_refused(phase)
                    finally:
                        target.write_bytes(staged)

    def test_operator_retry_requires_directory_identities_protocol_and_layout(self):
        self.prepare_interrupted_activation()
        for phase in ("activating", "switched"):
            if phase == "switched":
                self.confirm_retry()
            for directory in (self.legacy_root, self.retired):
                with self.subTest(phase=phase, swapped_identity=directory.name):
                    original = self.root / "original-directory"
                    replacement = self.root / "replacement-directory"
                    directory.rename(original)
                    shutil.copytree(original, directory)
                    try:
                        self.assertEqual(snapshot_layout(directory), snapshot_layout(original))
                        self.assert_retry_refused(phase)
                    finally:
                        directory.rename(replacement)
                        original.rename(directory)
                        shutil.rmtree(replacement)
            protocol = self.legacy_root / "BUS-PROTOCOL.md"
            original_protocol = protocol.read_bytes()
            with self.subTest(phase=phase, check="changed active protocol"):
                protocol.write_bytes(original_protocol + b"\nfixture protocol drift\n")
                try:
                    self.assert_retry_refused(phase)
                finally:
                    protocol.write_bytes(original_protocol)
            extra = self.legacy_root / "unexpected.fixture"
            with self.subTest(phase=phase, check="unexpected active entry"):
                extra.write_bytes(b"synthetic extra file\n")
                try:
                    self.assert_retry_refused(phase)
                finally:
                    extra.unlink()

    def test_operator_retry_requires_intact_database_before_any_write(self):
        self.prepare_interrupted_activation()
        contents = self.imported_database.read_bytes()
        for phase in ("activating", "switched"):
            if phase == "switched":
                self.confirm_retry()
            missing = self.root / "held-database"
            with self.subTest(phase=phase, database="missing"):
                self.imported_database.rename(missing)
                try:
                    self.assert_retry_refused(phase)
                finally:
                    missing.rename(self.imported_database)
            with self.subTest(phase=phase, database="tampered"):
                self.imported_database.write_bytes(contents + b"synthetic tampering")
                try:
                    self.assert_retry_refused(phase)
                finally:
                    self.imported_database.write_bytes(contents)

    def test_operator_retry_before_write_and_rollback(self):
        self.prepare_interrupted_activation()
        original_layout = snapshot_layout(self.retired)
        self.confirm_retry()
        self.confirm_retry()
        self.assertEqual(file_hash(self.imported_database), self.imported_pin)
        result = json.loads(self.success(self.run_operator("rollback")))
        self.assertEqual(result, {"status": "resumed", "retained_store": True})
        self.assertEqual(snapshot_layout(self.legacy_root), original_layout)
        self.assertEqual(snapshot_layout(self.callers_root), self.before_callers)
        self.assertEqual(file_hash(self.imported_database), self.imported_pin)

    def test_operator_retry_while_maintenance_launcher_is_installed(self):
        self.prepare_interrupted_activation(interrupt_at="before-launcher")
        for pin_name in ("manifest_pin", "database_pin"):
            with self.subTest(pin=pin_name):
                self.assert_retry_refused("activating", **{pin_name: "0" * 64})
        self.confirm_retry()
        self.assertEqual(file_hash(self.live_launcher), file_hash(LAUNCHER))
        self.assertEqual(file_hash(self.imported_database), self.imported_pin)

    def test_operator_retry_after_write_uses_import_pin_and_keeps_rollback_fenced(self):
        self.prepare_interrupted_activation()
        message = self.success(self.call_installed(
            "post", *POST_ARGS, "--body", "First post during interrupted activation.",
        )).strip().decode("ascii")
        self.assertIn(message, {row["message_id"] for row in self.db_rows(self.destination)})
        changed_pin = file_hash(self.imported_database)
        self.assertNotEqual(changed_pin, self.imported_pin)
        self.assertTrue((self.switch_root / "cutover.write-intent").is_file())
        self.assert_retry_refused("activating", database_pin=changed_pin)
        self.confirm_retry()
        self.confirm_retry()
        self.assertEqual(file_hash(self.imported_database), changed_pin)
        before = self.activation_layout()
        rollback = self.run_operator("rollback")
        self.assertNotEqual(rollback.returncode, 0)
        self.assertIn(b"possible CurrierForge write", rollback.stderr)
        self.assertEqual(self.activation_layout(), before)
        self.assert_activation_phase("switched")

    def test_operator_refuses_wrong_review_idle_lock_changed_history_and_database_pin(self):
        self.prepare_operator_fixture()
        before = snapshot_layout(self.legacy_root)
        self.assertNotEqual(self.run_operator("pause", review_pin="0" * 64).returncode, 0)
        with (self.switch_root / "cutover.lock").open("rb") as gate:
            fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
            busy = self.run_operator("pause")
        self.assertNotEqual(busy.returncode, 0)
        self.assertEqual(snapshot_layout(self.legacy_root), before)
        self.success(self.run_operator("pause"))
        self.save_plan()
        self.success(self.run_import())
        gated = snapshot_layout(self.legacy_root)
        bad_db = self.run_operator("swap", database_pin="0" * 64)
        self.assertNotEqual(bad_db.returncode, 0)
        self.assertIn(b"hash", bad_db.stderr.lower())
        mutation = self.legacy_root / "archive/BUS-2026-01-17-09.md"
        mutation.write_bytes(b"synthetic stale snapshot path")
        bad_snapshot = self.run_operator("swap")
        self.assertNotEqual(bad_snapshot.returncode, 0)
        self.assertIn(b"inventory", bad_snapshot.stderr.lower())
        mutation.unlink()
        self.assertEqual(snapshot_layout(self.legacy_root), gated)
        self.assertEqual(snapshot_layout(self.callers_root), self.before_callers)
        self.success(self.run_operator("resume"))

    def test_operator_refuses_changed_protocol_without_closing_entrypoint(self):
        self.prepare_operator_fixture()
        protocol = self.legacy_root / "BUS-PROTOCOL.md"
        protocol.write_bytes(protocol.read_bytes() + b"\nfixture protocol change\n")
        before = snapshot_layout(self.legacy_root)
        refused = self.run_operator("pause")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(b"hash", refused.stderr.lower())
        self.assertEqual(snapshot_layout(self.legacy_root), before)
        self.assertEqual(file_hash(self.live_launcher), self.legacy_digest())
        self.assertFalse(self.snapshot.exists())
        self.assertEqual(snapshot_layout(self.callers_root), self.before_callers)

    def test_failed_pause_refuses_unknown_bus_filename_and_can_resume(self):
        self.prepare_operator_fixture()
        unexpected = self.legacy_root / "BUS-UNREVIEWED.md"
        unexpected.write_bytes(b"synthetic unknown file\n")
        before = snapshot_layout(self.legacy_root)
        refused = self.run_operator("pause")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(b"unrecognized history filename", refused.stderr.lower())
        self.assertFalse(self.snapshot.exists())
        closed = self.call_installed("post", *POST_ARGS, "--body", "Refuse after failed pause.", legacy=True)
        self.assertEqual(closed.returncode, 75)
        resumed = json.loads(self.success(self.run_operator("resume")))
        self.assertEqual(resumed["status"], "resumed")
        self.assertEqual(snapshot_layout(self.legacy_root), before)
        self.assertEqual(snapshot_layout(self.callers_root), self.before_callers)
        self.assert_protocol_unchanged()

    def test_interrupted_legacy_drain_keeps_gate_closed_and_retains_queue(self):
        self.prepare_operator_fixture(real_legacy=True)
        queued_id = self.queue_real_legacy_write(self.legacy_root, self.live_launcher)
        queue = self.legacy_root / "queue"
        pending_before = snapshot_layout(queue)
        self.assertEqual(len(pending_before), 1)
        with (self.legacy_root / ".lock").open("rb") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            interrupted = self.run_operator("pause")
        self.assertNotEqual(interrupted.returncode, 0)
        self.assertIn(b"archive/drain did not complete", interrupted.stderr)
        self.assertEqual(snapshot_layout(queue), pending_before)
        self.assertFalse(self.snapshot.exists())
        before = snapshot_layout(self.legacy_root)
        refused = self.run_operator("resume")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(b"reconcil", refused.stderr.lower())
        self.assertEqual(snapshot_layout(self.legacy_root), before)
        self.assertEqual(snapshot_layout(self.callers_root), self.before_callers)
        self.assertFalse(list(self.legacy_root.glob("BUS-[0-9]*.md")))
        queued_bytes = next(queue.glob("*.msg")).read_bytes()
        self.assertIn(f"### {queued_id}".encode("ascii"), queued_bytes.splitlines())
        self.assertEqual(self.call_installed("read", "--to", "FIXTURE_FIRST", legacy=True).returncode, 75)
        self.assert_protocol_unchanged()

    def test_operator_refuses_rollback_after_first_post_to_default(self):
        self.verify_rollback_refuses_divergence(False)

    def test_operator_refuses_rollback_after_first_post_to_isolated_store(self):
        self.verify_rollback_refuses_divergence(True)

    def verify_rollback_refuses_divergence(self, isolated):
        self.prepare_interrupted_activation()
        expected_retired = snapshot_layout(self.retired)
        self.confirm_retry()
        live = snapshot_layout(self.legacy_root)
        database_before = snapshot_layout(self.destination)
        target = self.root / "isolated-posts" if isolated else self.destination
        message = self.success(self.call_installed(
            "post", *POST_ARGS, "--body", "First post after retirement.", store=target if isolated else None,
        )).strip().decode("ascii")
        self.assertIn(message, {row["message_id"] for row in self.db_rows(target)})
        self.assertEqual(snapshot_layout(self.legacy_root), live)
        self.assertEqual(snapshot_layout(self.retired), expected_retired)
        self.assertTrue((self.switch_root / "cutover.write-intent").is_file())
        if isolated:
            self.assertEqual(snapshot_layout(self.destination), database_before)
        before_rollback = snapshot_layout(self.switch_root)
        rollback = self.run_operator("rollback")
        self.assertNotEqual(rollback.returncode, 0)
        self.assertIn(b"possible CurrierForge write", rollback.stderr)
        self.assertEqual(snapshot_layout(self.switch_root), before_rollback)
        self.assertEqual(snapshot_layout(self.legacy_root), live)

    def put_guard(self, guard):
        document = json.loads(self.review.read_text(encoding="utf-8"))
        if guard is None:
            document.pop("guard", None)
        else:
            document["guard"] = guard
        self.review.write_text(json.dumps(document), encoding="utf-8")

    def guard_copy(self):
        return self.switch_root / "tools" / "identity" / "claim.py"

    def test_a_review_without_a_guard_copies_nothing_and_stores_no_pin(self):
        self.prepare_operator_fixture()
        paused = json.loads(self.success(self.run_operator("pause")))
        self.assertEqual(paused["status"], "paused")
        self.assertFalse(self.guard_copy().exists())
        state = json.loads((self.switch_root / "switch-state.json").read_bytes())
        self.assertNotIn("guard_sha256", state)

    def test_a_reviewed_guard_is_copied_and_a_repeat_keeps_it(self):
        self.prepare_operator_fixture()
        claim = GUARD.resolve()
        digest = file_hash(claim)
        self.put_guard({"path": str(claim), "sha256": digest})
        paused = json.loads(self.success(self.run_operator("pause")))
        self.assertEqual(paused["status"], "paused")
        copied = self.guard_copy()
        state_path = self.switch_root / "switch-state.json"
        pin = json.loads(state_path.read_bytes()).get("guard_sha256") if state_path.is_file() else None
        self.assertEqual(file_hash(copied) if copied.is_file() else None, digest, "guard bytes were not copied")
        self.assertEqual(pin, digest, "guard pin was not stored")
        again = json.loads(self.success(self.run_operator("pause")))
        self.assertEqual(again["status"], "paused")
        self.assertEqual(file_hash(copied), digest)
        self.assertEqual(json.loads(state_path.read_bytes()).get("guard_sha256"), digest)

    def test_a_guard_whose_hash_differs_from_the_review_is_refused(self):
        self.prepare_operator_fixture()
        claim = GUARD.resolve()
        self.put_guard({"path": str(claim), "sha256": "0" * 64})
        refused = self.run_operator("pause")
        copied = self.guard_copy()
        state_path = self.switch_root / "switch-state.json"
        self.assertFalse(copied.exists(), "guard file was copied")
        self.assertFalse(
            state_path.exists(),
            state_path.read_text(encoding="utf-8")[:400] if state_path.exists() else "",
        )
        detail = (refused.stderr or refused.stdout).decode("utf-8", "replace")[:400]
        self.assertEqual(refused.returncode, 1, detail)
        self.assertEqual(refused.stdout, b"")
        self.assertEqual(refused.stderr, b"switch: input hash did not match\n")

    def test_a_later_review_that_drops_the_guard_or_names_another_pin_is_refused(self):
        self.prepare_operator_fixture()
        claim = GUARD.resolve()
        digest = file_hash(claim)
        self.put_guard({"path": str(claim), "sha256": digest})
        held_review = self.review.read_bytes()
        self.success(self.run_operator("pause"))
        copied = self.guard_copy()
        held_copy = copied.read_bytes() if copied.is_file() else None
        state_path = self.switch_root / "switch-state.json"
        held_state = state_path.read_bytes()
        other = self.root / "other-guard.py"
        other.write_bytes(claim.read_bytes() + b"\n")
        cases = (
            ("dropped", None),
            ("different pin", {"path": str(other.resolve()), "sha256": file_hash(other)}),
        )
        for label, guard in cases:
            with self.subTest(review=label):
                self.review.write_bytes(held_review)
                if held_copy is None:
                    copied.unlink(missing_ok=True)
                else:
                    copied.parent.mkdir(parents=True, exist_ok=True)
                    copied.write_bytes(held_copy)
                state_path.write_bytes(held_state)
                self.put_guard(guard)
                result = self.run_operator("pause")
                now = copied.read_bytes() if copied.is_file() else None
                self.assertEqual(now, held_copy, "refused review changed the copied guard")
                self.assertEqual(state_path.read_bytes(), held_state, "refused review changed the stored pin")
                detail = (result.stderr or result.stdout).decode("utf-8", "replace")[:400]
                self.assertEqual(result.returncode, 1, detail)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(
                    result.stderr,
                    b"switch: existing switch state belongs to another reviewed operation\n",
                )

    def test_a_command_without_maintenance_state_does_not_copy_the_guard(self):
        self.prepare_operator_fixture()
        claim = GUARD.resolve()
        self.put_guard({"path": str(claim), "sha256": file_hash(claim)})
        refused = self.run_operator("rollback")
        copied = self.guard_copy()
        self.assertFalse(copied.exists(), "a command with no maintenance state copied the guard")
        detail = (refused.stderr or refused.stdout).decode("utf-8", "replace")[:400]
        self.assertEqual(refused.returncode, 1, detail)
        self.assertEqual(refused.stdout, b"")
        self.assertEqual(refused.stderr, b"switch: no reviewed maintenance state exists\n")

    def test_docs_say_how_an_existing_installation_adds_the_guard(self):
        root = DRAFT.parents[1]
        upgrade = (
            "An existing installation adds the guard by rolling back and switching again "
            "with a review that names the guard. The new review is not applied in place."
        )
        debian = "examples/debian-adapter/cf_bus.py is not wired to the guard."
        integrations = (root / "docs" / "local-integrations.md").read_text(encoding="utf-8")
        self.assertIn(upgrade, integrations)
        identity = (root / "tools" / "identity" / "README.md").read_text(encoding="utf-8")
        proposal = (root / "docs" / "proposals" / "sender-identity.md").read_text(encoding="utf-8")
        self.assertTrue(
            debian in identity or debian in proposal,
            "neither identity document says the Debian adapter is not wired to the guard",
        )


if __name__ == "__main__":
    unittest.main()
