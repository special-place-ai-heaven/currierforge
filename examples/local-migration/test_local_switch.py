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

import difflib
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
import time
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


LIVE_LAUNCHER = r"""#!/usr/bin/env bash
# Staged forwarder for the existing WSL bus launcher path.
set -euo pipefail
exec /usr/bin/python3 -I -B -c "$(cat <<'PY'
import fcntl
import hashlib
import json
import os
import re
import sys
from pathlib import Path

CORE_SHA256 = "@CORE@"
DEFAULT_ROOT = "@ROOT@"
LEGACY_ROOT = "@LEGACY@"
OLD_WINDOWS_ALIAS = "@ALIAS@"


def native_path(value, *, argv_path=False):
    slashes = value.replace("\\", "/")
    # Git Bash can collapse the initial UNC pair before wsl.exe receives argv.
    if argv_path and value.startswith("\\") and re.match(r"/(?:wsl\$|wsl\.localhost|wsl)/", slashes, re.IGNORECASE):
        slashes = "/" + slashes
    unc = re.fullmatch(r"//(?:wsl\$|wsl\.localhost|wsl)/([^/]+)(/.*)", slashes, re.IGNORECASE)
    if unc:
        if unc[1].casefold() != "ubuntu-24.04":
            raise ValueError("WSL path belongs to a different distribution")
        return unc[2]
    drive = re.fullmatch(r"(?:([A-Za-z]):|/([A-Za-z]))/(.*)", slashes, re.DOTALL)
    if drive:
        mount = Path("/mnt") / (drive[1] or drive[2]).lower()
        if not mount.is_mount():
            raise ValueError("Windows drive is unavailable in WSL")
        return str(mount / drive[3])
    if slashes.startswith("//"):
        raise ValueError("network paths are unavailable")
    if "\\" in value or re.match(r"^[A-Za-z]:", value):
        raise ValueError("Windows path cannot be represented in WSL")
    return value


def body_file_args(argv):
    for index, value in enumerate(argv):
        if value == "--body-file" and index + 1 < len(argv):
            yield value
            yield native_path(argv[index + 1], argv_path=True)
            continue
        if index and argv[index - 1] == "--body-file":
            continue
        if value.startswith("--body-file="):
            yield "--body-file=" + native_path(value.partition("=")[2], argv_path=True)
        else:
            yield value


def note_write_intent(root):
    # A writer can commit before reporting an error. Fence off blind rollback
    # even for an explicit isolated BUS_DIR that is outside the default store.
    path = root / "cutover.write-intent"
    try:
        with path.open("xb") as marker:
            marker.write(b"A post or receipt was attempted after the launcher switch.\n")
            marker.flush()
            os.fsync(marker.fileno())
    except FileExistsError:
        return
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def run():
    root = Path(native_path(os.environ.get("CURRIERFORGE_SWITCH_ROOT", DEFAULT_ROOT)))
    if not root.is_absolute():
        raise ValueError("switch root must be absolute")
    root = root.resolve(strict=True)
    for entry in os.environ.get("WSLENV", "").split(":"):
        name, _, flags = entry.partition("/")
        if name == "BUS_DIR" and "p" in flags:
            raise ValueError("caller must forward raw BUS_DIR without WSL path conversion")
    explicit = os.environ.get("BUS_DIR", "").rstrip("\r")
    native = os.path.normpath(native_path(explicit)) if explicit else LEGACY_ROOT
    if native == LEGACY_ROOT or native.casefold() == OLD_WINDOWS_ALIAS:
        native = str(root / "store")
    argv = sys.argv[1:]
    if argv and argv[0] == "post":
        argv = list(body_file_args(argv))
    with (root / "cutover.lock").open("rb") as gate:
        try:
            fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            print("bus: CurrierForge maintenance in progress", file=sys.stderr)
            return 75
        phase = root / "switch-state.json"
        if phase.exists():
            if json.loads(phase.read_bytes()).get("phase") not in {"activating", "switched"}:
                print("bus: CurrierForge maintenance in progress", file=sys.stderr)
                return 75
        source = (root / "currierforge.py").read_bytes()
        if hashlib.sha256(source).hexdigest() != CORE_SHA256:
            raise ValueError("CurrierForge source pin did not match")
        namespace = {"__name__": "pinned_currierforge"}
        exec(compile(source, "<pinned currierforge>", "exec"), namespace)
        os.environ["BUS_DIR"] = native
        if argv and (argv[0] in {"post", "ack", "done", "seen", "archive"}
                     or (argv[0] == "read" and not (Path(native) / "currierforge.sqlite3").exists())):
            note_write_intent(root)
        return namespace["main"](argv)


try:
    raise SystemExit(run())
except (OSError, ValueError) as error:
    print(f"bus: {error}", file=sys.stderr)
    raise SystemExit(1)
PY
)" "$@"
"""


LAYOUTS = ("constant", "state")
EXAMPLE_OLD = b'  post  --from BOT --to "LARRY,GROVE|@ALL" [--thread ID] [--type TASK]\n'
EXAMPLE_NEW = b"  post  --from BOT --to LARRY,GROVE (or --to @ALL alone) [--thread ID] [--type TASK]\n"
RULE_8_OLD = b"8. Concurrency is handled by flock + a queue fallback; just call bus and trust it.\n"
RULE_8_NEW = (
    b"8. Concurrency is handled by the store. If it is busy, the call fails and nothing is\n"
    b"   stored; see rule 10.\n"
)
RULE_10 = (
    b'10. If post, ack, done or seen fails, read the error. "store busy; retry": nothing was\n'
    b'    saved, so run the same command again. "committed": it was saved, so don\'t send it\n'
    b"    again. Anything else, or no output: check with bus read first. Never pipe a bus call:\n"
    b"    a pipe hides the exit code.\n"
)
RULE_11 = b"11. After a break of more than an hour, read once with --open --all-hours.\n"
PROTOCOL_TEXT = (
    "# Synthetic bus protocol\n\n"
    "## Commands (bus is the SOLE writer)\n"
    '  post  --from BOT --to "LARRY,GROVE|@ALL" [--thread ID] [--type TASK]\n'
    '        [--prio normal|high] [--re MSGID] (--body "txt" | --body-file FILE)\n'
    "  read  --to BOT [--thread ID] [--since HH:MM] [--type T] [--open] [--all-hours]\n"
    "  ack   MSGID --from BOT     # STATUS ACK + read receipt\n\n"
    "## Rules\n"
    "8. Concurrency is handled by flock + a queue fallback; just call bus and trust it.\n"
    "9. Synthetic rule nine.\n"
).encode("utf-8")
OLD_CORE_HOOK = b'''

_fixture_main = main


def main(argv=None, **options):
    import os
    import time

    gate = os.environ.get("FIXTURE_HOLD")
    if gate:
        open(gate + ".started", "w").close()
        while not os.path.exists(gate):
            time.sleep(0.05)
    return _fixture_main(argv, **options)
'''
SMALL_FILES_RUNNER = (
    "import resource, runpy, sys\n"
    "resource.setrlimit(resource.RLIMIT_FSIZE, (int(sys.argv[1]), resource.RLIM_INFINITY))\n"
    "sys.argv = sys.argv[2:]\n"
    "runpy.run_path(sys.argv[0], run_name='__main__')\n"
)
UPGRADE_RUNNER = """
import json
import os
import runpy
import sys
import time

plan = json.loads(sys.argv[1])
main = runpy.run_path(sys.argv[2])["main"]
main.__globals__["UPGRADE_WAIT"] = plan.get("wait", 15)
seen = []
real = {name: getattr(os, name) for name in ("replace", "rename")}


def counted(name):
    def call(source, target, *args, **kwargs):
        real[name](source, target, *args, **kwargs)
        seen.append(os.fspath(target))
        if plan.get("log"):
            with open(plan["log"], "a", encoding="utf-8") as stream:
                stream.write(os.fspath(target) + "\\n")
        if plan.get("pause_after") == len(seen):
            open(plan["marker"], "w").close()
            while not os.path.exists(plan["release"]):
                time.sleep(0.05)
        if plan.get("kill_after") == len(seen):
            os._exit(93)
    return call


for name in real:
    setattr(os, name, counted(name))
raise SystemExit(main(sys.argv[3:]))
"""


def json_text(data):
    return (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def old_core_bytes():
    """The repository core with the recipient check taken out, so it behaves like the live old core."""
    data = CORE.read_bytes()
    for newer, older in ((b"type=post_sender", b"type=sender_value"), (b"type=post_audience", b"type=audience_value")):
        if data.count(newer) != 1:
            raise AssertionError(f"the core no longer has {newer!r} exactly once; update the old-core fixture")
        data = data.replace(newer, older)
    return data + OLD_CORE_HOOK


def live_launcher(root, legacy, core_pin):
    constants = {"@CORE@": core_pin, "@ROOT@": str(root), "@LEGACY@": str(legacy),
                 "@ALIAS@": str(legacy.parent / "legacy-alias").casefold()}
    text = LIVE_LAUNCHER
    for name, value in constants.items():
        text = text.replace(name, value)
    return text.encode("utf-8")


def capture_tree(folder):
    return {
        path.relative_to(folder).as_posix(): (
            stat.S_IMODE(path.lstat().st_mode), path.read_bytes() if path.is_file() else None,
        )
        for path in sorted(folder.rglob("*"))
    }


def restore_tree(folder, captured):
    """Put a folder back as captured without replacing the folders themselves."""
    for path in sorted(folder.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.relative_to(folder).as_posix() not in captured and os.path.lexists(path):
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    for name, (file_mode, data) in sorted(captured.items(), key=lambda item: item[0].count("/")):
        path = folder / name
        if data is None:
            path.mkdir(exist_ok=True)
        else:
            path.unlink(missing_ok=True)
            path.write_bytes(data)
        path.chmod(file_mode)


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

    # The live bus upgrade: upgrade-stage, upgrade, upgrade --check and upgrade-rollback.
    # Layout "constant" mirrors the live launcher, which pins the core with a constant.
    # Layout "state" is the repository launcher, which reads the core pin from the state.

    def environment(self, **extra):
        env = os.environ.copy()
        env.pop("BUS_DIR", None)
        env.pop("WSLENV", None)
        env.update(
            TZ=self.zone.key, CURRIERFORGE_SWITCH_ROOT=str(self.switch_root), WSL_DISTRO_NAME="FixtureLinux",
            CURRIERFORGE_LEGACY_WINDOWS_ALIAS=str(self.root / "legacy-alias"), **extra,
        )
        return env

    def spawn(self, argv, **extra):
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        process = subprocess.Popen(
            list(map(str, argv)), cwd=self.root, env=self.environment(**extra), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, creationflags=flags,
        )
        self.addCleanup(process.kill)
        return process

    def finish(self, process):
        out, err = process.communicate(timeout=30)
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)

    def wait_for(self, path, seconds=15):
        deadline = time.monotonic() + seconds
        while not path.exists():
            self.assertLess(time.monotonic(), deadline, f"{path.name} never appeared")
            time.sleep(0.05)

    def prepare_switched(self, layout, *, copy=True, written=True, guarded=False):
        """Reach the switched cutover layout with the old core installed and a synthetic store."""
        if getattr(self, "layout", None):
            self.setUp()
        self.layout = layout
        self.prepare_operator_fixture()
        archived, active, _ = seed_legacy(self.root / "seed")
        (self.legacy_root / "archive" / archived.name).write_bytes(archived.read_bytes())
        (self.legacy_root / active.name).write_bytes(
            legacy_block(QUEUED_ID, "FIXTURE_SENDER", QUEUED_BODY, ref=PARENT_ID) + active.read_bytes()
        )
        protocol = self.legacy_root / "BUS-PROTOCOL.md"
        protocol.write_bytes(PROTOCOL_TEXT)
        review = json.loads(self.review.read_bytes())
        review["protocol_sha256"] = file_hash(protocol)
        self.review.write_text(json.dumps(review), encoding="utf-8")
        self.success(self.run_operator("pause"))
        self.save_plan()
        self.success(self.run_import())
        self.assertEqual(json.loads(self.success(self.run_operator("swap")))["status"], "switched")
        self.old_core = old_core_bytes()
        self.old_pin, self.new_pin = digest(self.old_core), file_hash(CORE)
        (self.switch_root / "currierforge.py").write_bytes(self.old_core)
        manifest = self.manifest.read_bytes()
        self.assertEqual(manifest.count(self.new_pin.encode()), 1)
        self.manifest.write_bytes(manifest.replace(self.new_pin.encode(), self.old_pin.encode()))
        review["core_sha256"] = self.old_pin
        if layout == "constant":
            self.live_launcher.write_bytes(live_launcher(self.switch_root, self.legacy_root, self.old_pin))
            staged = self.root / "live-staged" / "bus.sh"
            staged.parent.mkdir()
            staged.write_bytes(self.live_launcher.read_bytes())
            review["launcher"] = {"path": str(staged), "sha256": file_hash(self.live_launcher)}
        self.review.write_text(json.dumps(review), encoding="utf-8")
        for name, source in (("manifest.json", self.manifest), ("review.json", self.review)):
            shutil.copyfile(source, self.switch_root / name)
            (self.switch_root / name).chmod(0o600)
        state = json.loads((self.switch_root / "switch-state.json").read_bytes())
        state.update(review_sha256=file_hash(self.review), manifest_sha256=file_hash(self.manifest))
        if layout == "constant":
            for key in ("core_sha256", "protocol_sha256", "guard_sha256"):
                state.pop(key, None)
        else:
            state["core_sha256"] = self.old_pin
        if guarded:
            claim = self.switch_root / "tools" / "identity" / "claim.py"
            claim.parent.mkdir(parents=True)
            claim.write_bytes(GUARD.read_bytes())
            state["guarded_stores"] = [str(self.root / "guarded-store")]
            if layout == "state":
                state["guard_sha256"] = file_hash(claim)
        (self.switch_root / "switch-state.json").write_bytes(json_text(state))
        (self.switch_root / "import.json").write_text('{"synthetic":"import record"}\n', encoding="utf-8")
        shutil.copyfile(self.root / "disposition.json", self.switch_root / "disposition.json")
        (self.switch_root / "kit").mkdir()
        (self.switch_root / "kit" / "wake_check.py").write_text("# synthetic wake check\n", encoding="utf-8")
        (self.legacy_root / "currierforge.sqlite3").write_bytes(b"")
        self.protocol_copy = None
        if copy:
            self.protocol_copy = self.root / "windows-agent-bus" / "BUS-PROTOCOL.md"
            self.protocol_copy.parent.mkdir()
            self.protocol_copy.write_bytes(PROTOCOL_TEXT)
            self.protocol_copy.chmod(0o644)
        self.new_core = self.root / "new-core" / "currierforge.py"
        self.new_core.parent.mkdir()
        self.new_core.write_bytes(CORE.read_bytes())
        self.tracked = [self.switch_root, self.legacy_root]
        if copy:
            self.tracked.append(self.protocol_copy.parent)
        if written:
            self.success(self.post("Synthetic post through the old launcher."))
        self.before = self.pinned_bytes()
        self.before_modes = self.pinned_modes()
        self.base = self.capture()

    def pinned_paths(self):
        return {
            "bus.sh": self.legacy_root / "bus.sh", "BUS-PROTOCOL.md": self.legacy_root / "BUS-PROTOCOL.md",
            "currierforge.py": self.switch_root / "currierforge.py", "manifest.json": self.switch_root / "manifest.json",
            "review.json": self.switch_root / "review.json", "switch-state.json": self.switch_root / "switch-state.json",
        }

    def pinned_bytes(self):
        return {name: path.read_bytes() for name, path in self.pinned_paths().items()}

    def pinned_modes(self):
        return {name: stat.S_IMODE(path.stat().st_mode) for name, path in self.pinned_paths().items()}

    def capture(self):
        return [(folder, capture_tree(folder)) for folder in self.tracked]

    def restore(self, captured):
        for folder, tree in captured:
            restore_tree(folder, tree)

    def layout_now(self):
        return [snapshot_layout(folder) for folder in self.tracked]

    def switch_command(self, command, *args, plan=None):
        runner = ("-c", UPGRADE_RUNNER, json.dumps(plan)) if plan is not None else ()
        return self.invoke((
            sys.executable, "-I", "-B", *runner, SWITCH, command,
            "--legacy-root", self.legacy_root, "--root", self.switch_root, *args,
        ))

    def core_args(self, core=None, core_pin=None, old_pin=None):
        return (
            "--core", core or self.new_core, "--core-sha256", core_pin or self.new_pin,
            "--old-core-sha256", old_pin or self.old_pin,
        )

    def copy_args(self):
        return ("--protocol-copy", self.protocol_copy) if self.protocol_copy else ()

    def stage(self, **options):
        out = self.root / "staged"
        result = json.loads(self.success(self.switch_command("upgrade-stage", *self.core_args(**options), "--out", out)))
        self.staged, self.new_review, self.new_review_pin = out, Path(result["review"]), result["review_sha256"]
        self.tracked.append(out)
        self.base = self.capture()
        return result

    def upgrade(self, *, check=False, review_pin=None, plan=None, copy=True, **options):
        args = (
            *self.core_args(**options), "--review", self.new_review,
            "--review-sha256", review_pin or self.new_review_pin,
            *(("--check",) if check else ()), *(self.copy_args() if copy else ()),
        )
        return self.switch_command("upgrade", *args, plan=plan)

    def backup(self):
        return self.switch_root / f"upgrade-backup-{self.old_pin}"

    def rollback(self, *, plan=None):
        return self.switch_command("upgrade-rollback", "--backup", self.backup(), *self.copy_args(), plan=plan)

    def post(self, body, *, to=AUDIENCE):
        return self.invoke((
            "/bin/bash", self.live_launcher, "post", "--from", "FIXTURE_SENDER", "--to", to,
            "--thread", THREAD, "--type", "TASK", "--body", body,
        ))

    def events(self):
        return [(row["message_id"], row["operation"]) for row in self.db_rows(self.switch_root / "store")]

    def refused(self, result, code=1):
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual(result.stdout, b"")

    def assert_unchanged_by(self, run):
        before = self.layout_now()
        result = run()
        self.refused(result)
        self.assertEqual(self.layout_now(), before)
        return result

    def assert_closed(self, *, intent=None):
        """A post is refused with exit 75 and nothing is written or acknowledged."""
        store = self.switch_root / "store"
        marker = self.switch_root / "cutover.write-intent"
        before = (snapshot_files(store), marker.exists())
        result = self.post("This post must never be stored.")
        self.refused(result, 75)
        self.assertIn(b"maintenance", result.stderr)
        self.assertEqual((snapshot_files(store), marker.exists()), before)
        self.assertNotIn(b"must never be stored", b"".join(path.read_bytes() for path in store.rglob("*") if path.is_file()))

    def assert_serves(self, *, pipe_refused):
        before = self.events()
        posted = self.success(self.post("The open bus serves this post.")).strip().decode("ascii")
        self.assertEqual(self.events(), [*before, (posted, "post")])
        piped = self.post("Names joined with a pipe.", to="FIXTURE_FIRST|FIXTURE_SECOND")
        self.assertEqual(piped.returncode, 2 if pipe_refused else 0, piped.stderr)

    def assert_before(self):
        now = self.pinned_bytes()
        self.assertEqual({k: digest(v) for k, v in now.items()}, {k: digest(v) for k, v in self.before.items()})
        self.assertEqual(self.pinned_modes(), self.before_modes)
        if self.protocol_copy:
            self.assertEqual(self.protocol_copy.read_bytes(), PROTOCOL_TEXT)
            self.assertEqual(stat.S_IMODE(self.protocol_copy.stat().st_mode), 0o644)

    def assert_upgraded(self):
        now, before = self.pinned_bytes(), self.before
        staged_protocol = (self.staged / "BUS-PROTOCOL.md").read_bytes()
        self.assertEqual(now["currierforge.py"], CORE.read_bytes())
        self.assertEqual(now["manifest.json"], before["manifest.json"].replace(self.old_pin.encode(), self.new_pin.encode()))
        self.assertEqual(now["review.json"], self.new_review.read_bytes())
        self.assertEqual(digest(now["review.json"]), self.new_review_pin)
        self.assertEqual(now["BUS-PROTOCOL.md"], staged_protocol)
        if self.layout == "constant":
            self.assertEqual(before["bus.sh"].count(self.old_pin.encode()), 1)
            self.assertEqual(now["bus.sh"], before["bus.sh"].replace(self.old_pin.encode(), self.new_pin.encode()))
            self.assertEqual(now["bus.sh"], (self.staged / "bus.sh").read_bytes())
        else:
            self.assertEqual(now["bus.sh"], before["bus.sh"])
        expected = json.loads(before["switch-state.json"])
        expected.update(review_sha256=self.new_review_pin, manifest_sha256=digest(now["manifest.json"]))
        for key, value in (("core_sha256", self.new_pin), ("protocol_sha256", digest(staged_protocol))):
            if key in expected:
                expected[key] = value
        self.assertEqual(json.loads(now["switch-state.json"]), expected)
        for name, path in self.pinned_paths().items():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), self.before_modes[name], name)
        if self.protocol_copy:
            self.assertEqual(self.protocol_copy.read_bytes(), staged_protocol)

    def test_upgrade_moves_exactly_the_pins_and_nothing_else(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                moved = {*self.pinned_paths().values(), self.protocol_copy}

                def outside():
                    return {
                        str(folder / name): record for folder in self.tracked
                        for name, record in snapshot_layout(folder).items()
                        if folder / name not in moved and not name.startswith("upgrade-backup-")
                    }

                untouched = outside()
                self.assertIn(str(self.switch_root / "kit" / "wake_check.py"), untouched)
                self.assertIn(str(self.switch_root / "rollback-holder"), untouched)
                self.assertIn(str(self.switch_root / "caller-0.original"), untouched)
                result = json.loads(self.success(self.upgrade()))
                self.assertEqual(result["status"], "upgraded")
                self.assert_upgraded()
                after = outside()
                lock = after.pop(str(self.legacy_root / ".lock"))
                self.assertEqual(after, untouched, "only the empty .lock may appear outside the pinned files")
                self.assertEqual((lock["sha256"], lock["mode"]), (digest(b""), 0o600))
                backup = self.backup()
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
                saved = {path.name: path for path in backup.iterdir()}
                self.assertEqual(set(saved), {*self.before, f"target-{self.new_pin}.json"})
                for name, data in self.before.items():
                    self.assertEqual(saved[name].read_bytes(), data, name)
                for path in saved.values():
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path.name)
                self.assertEqual(
                    {name for name in snapshot_layout(self.switch_root) if name.startswith("upgrade-backup-")},
                    {backup.name, *(f"{backup.name}/{name}" for name in saved)},
                )
                self.assertFalse(list(self.switch_root.glob(".currierforge-*")))
                self.assertFalse(list(self.legacy_root.glob(".currierforge-*")))
                self.assert_serves(pipe_refused=True)

    def test_the_new_protocol_is_exactly_the_four_approved_edits(self):
        expected = [("replace", [EXAMPLE_OLD], [EXAMPLE_NEW]), ("replace", [RULE_8_OLD], RULE_8_NEW.splitlines(True)),
                    ("insert", [], (RULE_10 + RULE_11).splitlines(True))]
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                staged = (self.staged / "BUS-PROTOCOL.md").read_bytes()
                self.success(self.upgrade())
                installed = self.pinned_bytes()["BUS-PROTOCOL.md"]
                self.assertEqual(installed, staged)
                old, new = PROTOCOL_TEXT.splitlines(keepends=True), installed.splitlines(keepends=True)
                edits = [(tag, old[i1:i2], new[j1:j2]) for tag, i1, i2, j1, j2
                         in difflib.SequenceMatcher(a=old, b=new, autojunk=False).get_opcodes() if tag != "equal"]
                self.assertEqual(edits, expected, "the protocol may change only by the three approved edits")
                self.assertEqual(new[-len(expected[2][2]):], expected[2][2], "rules 10 and 11 must be appended at the end")
                review = json.loads(self.pinned_bytes()["review.json"])
                self.assertEqual(review["protocol_sha256"], digest(installed))

    def test_stage_derives_the_launcher_protocol_and_review_without_touching_the_installation(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                before = self.layout_now()
                staged = self.stage()
                self.assertEqual(self.layout_now()[: len(before)], before)
                self.assertEqual(stat.S_IMODE(self.staged.stat().st_mode), 0o700)
                launcher = (self.staged / "bus.sh").read_bytes()
                if layout == "constant":
                    self.assertEqual(launcher, self.before["bus.sh"].replace(self.old_pin.encode(), self.new_pin.encode()))
                else:
                    self.assertEqual(launcher, self.before["bus.sh"])
                self.assertEqual(staged["launcher_sha256"], digest(launcher))
                old_review, new_review = json.loads(self.before["review.json"]), json.loads(self.new_review.read_bytes())
                moved = {key for key in {*old_review, *new_review} if old_review.get(key) != new_review.get(key)}
                self.assertEqual(moved, {"core_sha256", "launcher", "protocol_sha256"})
                self.assertEqual(new_review["launcher"], {"path": str(self.staged / "bus.sh"), "sha256": digest(launcher)})
                self.assertEqual(new_review["core_sha256"], self.new_pin)
                self.assertEqual(new_review["protocol_sha256"], digest((self.staged / "BUS-PROTOCOL.md").read_bytes()))
                self.assertEqual(staged["review_sha256"], digest(self.new_review.read_bytes()))
                inside = self.switch_root / "inside"
                other_format = self.root / "other-format" / "currierforge.py"
                other_format.parent.mkdir()
                other_format.write_bytes(CORE.read_bytes().replace(b"SCHEMA_VERSION = 3", b"SCHEMA_VERSION = 4", 1))
                for label, args in (
                    ("existing output", ("--out", self.staged)),
                    ("inside the switch root", ("--out", inside)),
                    ("inside the legacy root", ("--out", self.legacy_root / "inside")),
                    ("relative output", ("--out", "relative-out")),
                    ("another store format", ("--out", self.root / "fresh", "--core", other_format,
                                              "--core-sha256", file_hash(other_format))),
                    ("wrong old core", ("--out", self.root / "fresh", "--old-core-sha256", "0" * 64)),
                    ("same old and new core", ("--out", self.root / "fresh", "--old-core-sha256", self.new_pin)),
                ):
                    with self.subTest(refusal=label):
                        arguments = dict(zip(args[::2], args[1::2]))
                        base = {"--core": self.new_core, "--core-sha256": self.new_pin, "--old-core-sha256": self.old_pin}
                        flat = [item for pair in {**base, **arguments}.items() for item in pair]
                        self.assert_unchanged_by(lambda flat=flat: self.switch_command("upgrade-stage", *flat))
                        self.assertFalse((self.root / "fresh").exists())

    def test_preflight_prints_the_plan_and_changes_nothing(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                before = self.layout_now()
                result = json.loads(self.success(self.upgrade(check=True)))
                self.assertEqual(self.layout_now(), before)
                self.assertEqual((result["status"], result["direct_cores"]), ("ready", 0))
                order = result["order"]
                self.assertEqual((order[0], order[-1]), ("switch-state.json", "switch-state.json"))
                middle = order[1:-1]
                self.assertEqual(set(middle), set(self.before) - {"switch-state.json"})
                self.assertLess(middle.index("bus.sh"), middle.index("currierforge.py"))
                self.assertLess(middle.index("currierforge.py"), middle.index("manifest.json"))
                self.assertLess(middle.index("manifest.json"), middle.index("review.json"))
                for name, data in self.before.items():
                    self.assertEqual(result["files"][name]["now"], digest(data), name)
                self.assertEqual(result["files"]["currierforge.py"]["now"], self.old_pin)
                self.assertEqual(result["files"]["currierforge.py"]["after"], self.new_pin)
                self.assertEqual(result["files"]["review.json"]["after"], self.new_review_pin)
                self.assertEqual(result["files"]["BUS-PROTOCOL.md"]["now"], digest(PROTOCOL_TEXT))
                self.assertEqual(result["files"]["BUS-PROTOCOL.md"]["after"], digest((self.staged / "BUS-PROTOCOL.md").read_bytes()))
                self.assertEqual(result["unexpected"], ["currierforge.sqlite3"])
                self.assertEqual(result["protocol_copy"]["now"], digest(PROTOCOL_TEXT))
                self.assertEqual(result["protocol_copy"]["after"], result["files"]["BUS-PROTOCOL.md"]["after"])
                self.assertEqual(result["backup"], str(self.backup()))
                self.assertFalse(self.backup().exists())

    def disagreements(self, layout):
        fake = "0" * 63 + "1"
        paths = self.pinned_paths()

        def state(**changes):
            return lambda: self.edit_json(paths["switch-state.json"], lambda data: data.update(changes))

        def review(change):
            def run():
                self.edit_json(paths["review.json"], change)
                self.edit_json(paths["switch-state.json"], lambda data: data.update(review_sha256=file_hash(paths["review.json"])))
            return run

        def manifest():
            self.edit_json(paths["manifest.json"], lambda data: data.update(core_sha256=fake))
            self.edit_json(paths["switch-state.json"], lambda data: data.update(manifest_sha256=file_hash(paths["manifest.json"])))

        def constant():
            launcher = paths["bus.sh"]
            launcher.write_bytes(launcher.read_bytes().replace(self.old_pin.encode(), fake.encode()))
            review(lambda data: data["launcher"].update(sha256=file_hash(launcher)))()

        cases = {
            "core file": lambda: paths["currierforge.py"].write_bytes(self.old_core + b"\n# drift\n"),
            "protocol file": lambda: paths["BUS-PROTOCOL.md"].write_bytes(PROTOCOL_TEXT + b"drift\n"),
            "manifest file": lambda: paths["manifest.json"].write_bytes(paths["manifest.json"].read_bytes() + b" "),
            "review file": lambda: paths["review.json"].write_bytes(paths["review.json"].read_bytes() + b" "),
            "manifest pin in the state": state(manifest_sha256=fake),
            "review pin in the state": state(review_sha256=fake),
            "core pin in the manifest": manifest,
            "core pin in the review": review(lambda data: data.update(core_sha256=fake)),
            "launcher pin in the review": review(lambda data: data["launcher"].update(sha256=fake)),
            "protocol pin in the review": review(lambda data: data.update(protocol_sha256=fake)),
            "phase": state(phase="paused"),
            "directory identity": state(new_directory=[0, 0]),
        }
        if layout == "constant":
            cases["core constant in the launcher"] = constant
        else:
            cases["core pin in the state"] = state(core_sha256=fake)
            cases["protocol pin in the state"] = state(protocol_sha256=fake)
            cases["launcher file"] = lambda: paths["bus.sh"].write_bytes(paths["bus.sh"].read_bytes() + b"# drift\n")
        return cases

    def edit_json(self, path, change):
        data = json.loads(path.read_bytes())
        change(data)
        path.write_bytes(json_text(data))

    def test_preflight_and_upgrade_refuse_when_any_real_pin_disagrees_and_change_nothing(self):
        for layout in LAYOUTS:
            self.prepare_switched(layout)
            self.stage()
            for label, damage in self.disagreements(layout).items():
                with self.subTest(layout=layout, pin=label):
                    self.restore(self.base)
                    damage()
                    self.assert_unchanged_by(lambda: self.upgrade(check=True))
                    self.assert_unchanged_by(self.upgrade)
                    self.assertFalse(self.backup().exists())

    def test_upgrade_refuses_wrong_inputs_and_changes_nothing(self):
        for layout in LAYOUTS:
            self.prepare_switched(layout)
            self.stage()
            wrong = self.root / "wrong-core" / "currierforge.py"
            wrong.parent.mkdir()
            wrong.write_bytes(CORE.read_bytes() + b"\n# not the pinned bytes\n")
            other_format = self.root / "other-format" / "currierforge.py"
            other_format.parent.mkdir()
            other_format.write_bytes(CORE.read_bytes().replace(b"SCHEMA_VERSION = 3", b"SCHEMA_VERSION = 4", 1))
            zone = {"placement_zone": "Etc/GMT+5"}

            def repinned():
                self.edit_json(self.staged / "review.json", lambda data: data.update(zone))
                return {"review_pin": file_hash(self.staged / "review.json")}

            cases = (
                ("wrong new core bytes", {"core": wrong}, None),
                ("another store format", {"core": other_format, "core_pin": file_hash(other_format)}, None),
                ("wrong review pin", {"review_pin": "0" * 64}, None),
                ("wrong old core pin", {"old_pin": "0" * 64}, None),
                ("same old and new core", {"core_pin": self.old_pin}, None),
                ("review that changes more than it may", None, repinned),
                ("review bytes changed after staging", {}, lambda: (self.staged / "review.json").write_bytes(
                    (self.staged / "review.json").read_bytes() + b" ")),
                ("staged launcher differs", {}, lambda: (self.staged / "bus.sh").write_bytes(
                    (self.staged / "bus.sh").read_bytes() + b"# drift\n")),
                ("staged protocol differs", {}, lambda: (self.staged / "BUS-PROTOCOL.md").write_bytes(
                    (self.staged / "BUS-PROTOCOL.md").read_bytes() + b"drift\n")),
                ("database sidecar present", {}, lambda: (self.switch_root / "store" / "currierforge.sqlite3-journal").write_bytes(b"x")),
                ("protocol copy is neither version", {}, lambda: self.protocol_copy.write_bytes(PROTOCOL_TEXT + b"drift\n")),
            )
            for label, options, damage in cases:
                with self.subTest(layout=layout, case=label):
                    self.restore(self.base)
                    extra = damage() if damage else None
                    options = options if options is not None else extra
                    self.assert_unchanged_by(lambda options=options: self.upgrade(plan={"wait": 1}, **options))
                    self.assertFalse(self.backup().exists())

    def test_a_directly_started_core_blocks_the_upgrade_until_it_ends(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                core = self.switch_root / "currierforge.py"
                sleeper = self.spawn((sys.executable, "-I", "-B", "-c", "import time; time.sleep(60)", core))
                self.assertEqual(json.loads(self.success(self.upgrade(check=True)))["direct_cores"], 1)
                refused = self.assert_unchanged_by(lambda: self.upgrade(plan={"wait": 1}))
                self.assertIn(b"directly started core", refused.stderr)
                self.assertFalse(self.backup().exists())
                sleeper.kill()
                sleeper.wait()
                self.restore(self.base)
                brief = self.spawn((sys.executable, "-I", "-B", "-c", "import time; time.sleep(1.5)", core))
                self.success(self.upgrade())
                self.assertIsNotNone(brief.poll())
                self.assert_upgraded()

    def test_a_lock_held_by_someone_else_times_out_and_changes_nothing(self):
        for layout in LAYOUTS:
            self.prepare_switched(layout)
            self.stage()
            lock = self.switch_root / "cutover.lock"
            for label, kind, check in (("a post holds the lock", fcntl.LOCK_SH, False),
                                       ("another upgrade holds the lock", fcntl.LOCK_EX, True)):
                with self.subTest(layout=layout, held=label), lock.open("rb") as held:
                    fcntl.flock(held, kind)
                    refused = self.assert_unchanged_by(lambda check=check: self.upgrade(check=check, plan={"wait": 1}))
                    self.assertIn(b"retry", refused.stderr)
                    self.assertFalse(self.backup().exists())
                    if kind == fcntl.LOCK_SH:
                        self.success(self.upgrade(check=True, plan={"wait": 1}))

    def test_a_post_running_when_the_upgrade_starts_is_stored_and_the_upgrade_waits(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                hold = self.root / "hold-post"
                before = self.events()
                post = self.spawn((
                    "/bin/bash", self.live_launcher, "post", "--from", "FIXTURE_SENDER", "--to", AUDIENCE,
                    "--thread", THREAD, "--type", "TASK", "--body", "In flight when the upgrade starts.",
                ), FIXTURE_HOLD=str(hold))
                self.wait_for(Path(str(hold) + ".started"))
                upgrade = self.spawn((
                    sys.executable, "-I", "-B", SWITCH, "upgrade", "--legacy-root", self.legacy_root,
                    "--root", self.switch_root, *self.core_args(), "--review", self.new_review,
                    "--review-sha256", self.new_review_pin, *self.copy_args(),
                ))
                time.sleep(1.0)
                self.assertIsNone(upgrade.poll(), "the upgrade did not wait for the running post")
                self.assertEqual(self.pinned_bytes()["currierforge.py"], self.old_core)
                self.assertFalse(self.backup().exists())
                hold.touch()
                posted = self.finish(post)
                self.assertEqual(posted.returncode, 0, posted.stderr)
                done = self.finish(upgrade)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(json.loads(done.stdout)["status"], "upgraded")
                message = posted.stdout.strip().decode("ascii")
                self.assertEqual(self.events()[: len(before)], before)
                self.assertIn((message, "post"), self.events())
                self.assert_upgraded()

    def discover_writes(self):
        log = self.root / "writes.log"
        self.success(self.upgrade(plan={"log": str(log)}))
        writes = log.read_text(encoding="utf-8").splitlines()
        self.restore(self.base)
        return writes

    def test_posts_during_the_window_exit_75_and_nothing_is_stored(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                writes = self.discover_writes()
                state_path = str(self.switch_root / "switch-state.json")
                gate = writes.index(state_path) + 1
                marker, release = self.root / "paused", self.root / "release"
                upgrade = self.spawn((
                    sys.executable, "-I", "-B", "-c", UPGRADE_RUNNER,
                    json.dumps({"pause_after": gate + 1, "marker": str(marker), "release": str(release)}),
                    SWITCH, "upgrade", "--legacy-root", self.legacy_root, "--root", self.switch_root,
                    *self.core_args(), "--review", self.new_review, "--review-sha256", self.new_review_pin,
                    *self.copy_args(),
                ))
                self.wait_for(marker)
                self.assertEqual(json.loads((self.switch_root / "switch-state.json").read_bytes())["phase"], "upgrading")
                self.assert_closed()
                read = self.call_installed("read", "--open", "--to", "FIXTURE_FIRST")
                self.refused(read, 75)
                release.touch()
                done = self.finish(upgrade)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_upgraded()
                self.assert_serves(pipe_refused=True)

    def test_an_old_launcher_resumed_after_the_upgrade_refuses(self):
        self.prepare_switched("constant")
        stale = self.root / "stale-launcher.sh"
        stale.write_bytes(self.live_launcher.read_bytes())
        stale.chmod(0o750)
        self.stage()
        self.success(self.upgrade())
        store = self.switch_root / "store"
        before = snapshot_files(store), snapshot_files(self.switch_root)
        for args in (("post", "--from", "FIXTURE_SENDER", "--to", AUDIENCE, "--thread", THREAD, "--body", "Stale."),
                     ("read", "--open", "--to", "FIXTURE_FIRST")):
            result = self.invoke(("/bin/bash", stale, *args))
            self.refused(result)
            self.assertIn(b"pin", result.stderr)
        self.assertEqual((snapshot_files(store), snapshot_files(self.switch_root)), before)

    def test_a_kill_after_every_write_closes_the_bus_and_upgrade_and_rollback_both_finish(self):
        for layout in LAYOUTS:
            self.prepare_switched(layout)
            self.stage()
            writes = self.discover_writes()
            state_path = str(self.switch_root / "switch-state.json")
            gates = [index + 1 for index, name in enumerate(writes) if name == state_path]
            self.assertEqual(len(gates), 2, writes)
            for name in ("bus.sh", "currierforge.py", "manifest.json", "BUS-PROTOCOL.md", "review.json"):
                inside = [i + 1 for i, path in enumerate(writes) if path == str(self.pinned_paths()[name])]
                if layout == "state" and name == "bus.sh":
                    self.assertEqual(inside, [])
                else:
                    self.assertEqual(len(inside), 1, name)
                    self.assertTrue(gates[0] < inside[0] < gates[1], name)
            self.assertEqual(writes[-1], str(self.protocol_copy))
            made = writes.index(str(self.backup())) + 1
            for point in range(1, len(writes) + 1):
                with self.subTest(layout=layout, point=point, write=Path(writes[point - 1]).name):
                    self.restore(self.base)
                    killed = self.upgrade(plan={"kill_after": point})
                    self.assertEqual(killed.returncode, 93, killed.stderr)
                    if gates[0] <= point < gates[1]:
                        self.assert_closed()
                    else:
                        self.success(self.post("Open outside the window."))
                    stopped = self.capture()
                    again = self.upgrade()
                    self.assertEqual(again.returncode, 0, again.stderr)
                    self.assert_upgraded()
                    self.assert_serves(pipe_refused=True)
                    self.restore(stopped)
                    undone = self.rollback()
                    if point < made:
                        self.refused(undone)
                        self.assertFalse(self.backup().exists())
                    else:
                        self.assertEqual(undone.returncode, 0, undone.stderr)
                    self.assert_before()
                    self.assert_serves(pipe_refused=False)

    def test_a_file_that_is_neither_old_nor_new_stops_both_commands(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                writes = self.discover_writes()
                gate = writes.index(str(self.switch_root / "switch-state.json")) + 1
                self.assertEqual(self.upgrade(plan={"kill_after": gate + 1}).returncode, 93)
                (self.switch_root / "manifest.json").write_bytes(self.before["manifest.json"] + b" ")
                self.assert_unchanged_by(self.upgrade)
                self.assert_unchanged_by(self.rollback)

    def test_old_rollback_and_resume_refuse_after_an_upgrade(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                self.success(self.upgrade())
                for command in ("rollback", "resume"):
                    for review, pin in ((self.review, file_hash(self.review)), (self.new_review, self.new_review_pin)):
                        with self.subTest(command=command, review=review.parent.name):
                            before = self.layout_now()
                            result = self.invoke((
                                sys.executable, "-I", "-B", SWITCH, command, "--legacy-root", self.legacy_root,
                                "--root", self.switch_root, "--review", review, "--review-sha256", pin,
                            ))
                            self.refused(result)
                            self.assertEqual(self.layout_now(), before)
                            if review == self.new_review:
                                self.assertIn(b"upgrade-rollback", result.stderr)
                self.assert_upgraded()
                self.assert_serves(pipe_refused=True)

    def test_after_the_upgrade_recipients_are_checked_and_older_messages_stay_usable(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                self.success(self.upgrade())
                store = self.switch_root / "store"
                before, files = self.events(), snapshot_files(store)
                piped = self.post("Pipe must be refused.", to="FIXTURE_FIRST|FIXTURE_SECOND")
                self.refused(piped, 2)
                self.assertEqual(snapshot_files(store), files)
                posted = self.success(self.post("Comma list.", to="FIXTURE_FIRST,FIXTURE_SECOND")).strip().decode("ascii")
                for recipient in ("FIXTURE_FIRST", "FIXTURE_SECOND"):
                    pending = self.success(self.call_installed("read", "--open", "--to", recipient))
                    self.assertIn(f"### {posted}".encode("ascii"), pending.splitlines(), recipient)
                self.assertIn(BODY, self.success(self.call_installed("fetch", PARENT_ID, "--to", "FIXTURE_FIRST", "--raw")))
                after_post = self.events()
                self.assertEqual(after_post[: len(before)], before)
                self.assertEqual(after_post[len(before):], [(posted, "post")])
                self.success(self.call_installed("ack", QUEUED_ID, "--from", "FIXTURE_SECOND"))
                after_ack = self.events()
                self.assertEqual(after_ack[: len(after_post)], after_post)
                self.assertEqual(len(after_ack), len(after_post) + 1)

    def test_rollback_restores_every_pinned_file_and_the_old_core_serves(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                self.success(self.upgrade())
                written = self.success(self.post("Written by the new core.")).strip().decode("ascii")
                result = json.loads(self.success(self.rollback()))
                self.assertEqual(result["status"], "rolled back")
                self.assert_before()
                self.assertTrue(self.backup().is_dir())
                pending = self.success(self.call_installed("read", "--open", "--to", "FIXTURE_FIRST"))
                self.assertIn(f"### {written}".encode("ascii"), pending.splitlines())
                self.assert_serves(pipe_refused=False)
                again = json.loads(self.success(self.rollback()))
                self.assertEqual(again["status"], "already rolled back")
                self.assert_before()
                self.success(self.upgrade())
                self.assert_upgraded()

    def test_rollback_from_a_damaged_backup_refuses_and_changes_nothing(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                self.success(self.upgrade())
                for name in ("bus.sh", "currierforge.py"):
                    damaged = self.backup() / name
                    keep, mode = damaged.read_bytes(), stat.S_IMODE(damaged.stat().st_mode)
                    damaged.write_bytes(keep[:-40] + b"x" * 40)
                    try:
                        self.assertNotEqual(damaged.read_bytes(), keep)
                        self.assert_unchanged_by(self.rollback)
                    finally:
                        damaged.write_bytes(keep)
                        damaged.chmod(mode)
                self.success(self.rollback())

    def test_an_installed_file_edited_after_the_upgrade_stops_rollback_and_a_repeat(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                self.success(self.upgrade())
                for edited in (self.legacy_root / "BUS-PROTOCOL.md", self.legacy_root / "bus.sh"):
                    keep, mode = edited.read_bytes(), stat.S_IMODE(edited.stat().st_mode)
                    edited.write_bytes(keep + b"\n# edited by someone\n")
                    try:
                        for run in (self.rollback, self.upgrade):
                            result = self.assert_unchanged_by(run)
                            self.assertIn(edited.name.encode(), result.stderr, "the refusal must name the file")
                    finally:
                        edited.write_bytes(keep)
                        edited.chmod(mode)
                self.success(self.rollback())

    def test_a_new_core_with_another_store_format_is_refused(self):
        self.prepare_switched(LAYOUTS[0])
        self.stage()
        data = self.new_core.read_bytes()
        self.assertEqual(data.count(b"\nSCHEMA_VERSION = 3\n"), 1)
        other = self.root / "store-format-4" / "currierforge.py"
        other.parent.mkdir()
        other.write_bytes(data.replace(b"\nSCHEMA_VERSION = 3\n", b"\nSCHEMA_VERSION = 4\n"))
        args = self.core_args(core=other, core_pin=digest(other.read_bytes()))
        self.assert_unchanged_by(lambda: self.switch_command("upgrade-stage", *args, "--out", self.root / "staged-4"))
        self.assertFalse((self.root / "staged-4").exists())
        self.assert_unchanged_by(lambda: self.upgrade(core=other, core_pin=digest(other.read_bytes())))

    def test_a_failure_in_the_middle_keeps_the_bus_closed_and_rollback_restores_every_byte(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                before, modes = self.pinned_bytes(), self.pinned_modes()
                largest = self.root / "largest-core" / "currierforge.py"
                largest.parent.mkdir()
                largest.write_bytes(self.new_core.read_bytes() + b"#" * (max(map(len, before.values())) + 4096) + b"\n")
                core = {"core": largest, "core_pin": digest(largest.read_bytes())}
                self.stage(**core)
                limit = len(largest.read_bytes()) - 1
                result = self.invoke((
                    sys.executable, "-I", "-B", "-c", SMALL_FILES_RUNNER, str(limit), SWITCH, "upgrade",
                    "--legacy-root", self.legacy_root, "--root", self.switch_root, *self.core_args(**core),
                    "--review", self.new_review, "--review-sha256", self.new_review_pin, *self.copy_args(),
                ))
                self.assertEqual(result.returncode, 1, result.stderr)
                stopped = self.pinned_bytes()
                self.assertEqual(stopped["bus.sh"] != before["bus.sh"], layout == "constant",
                                 ("the fault must hit after the launcher", result.stderr[-300:]))
                self.assertEqual(stopped["currierforge.py"], before["currierforge.py"], "the core must still be old")
                self.assertEqual(json.loads(stopped["switch-state.json"])["phase"], "upgrading")
                self.assertIn(b"CLOSED FOR EVERYBODY", result.stderr)
                self.assertIn(b"upgrade-rollback", result.stderr)
                self.assert_closed()
                self.success(self.rollback())
                self.assertEqual((self.pinned_bytes(), self.pinned_modes()), (before, modes))

    def test_a_core_started_on_the_legacy_folder_refuses_after_the_upgrade(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                store = self.switch_root / "store"
                before, modes, stored = self.pinned_bytes(), self.pinned_modes(), snapshot_files(store)
                self.success(self.upgrade())
                legacy, stored = snapshot_files(self.legacy_root), snapshot_files(store)
                direct = self.invoke((
                    sys.executable, "-I", "-B", self.switch_root / "currierforge.py", "post", "--from", "FIXTURE_SENDER",
                    "--to", AUDIENCE, "--thread", THREAD, "--type", "TASK", "--body", "Never stored in the legacy folder.",
                ), store=self.legacy_root)
                self.refused(direct)
                self.assertEqual(snapshot_files(self.legacy_root), legacy)
                self.assertEqual(snapshot_files(store), stored)
                lock = self.legacy_root / ".lock"
                self.assertEqual(lock.read_bytes(), b"")
                self.success(self.rollback())
                self.assertEqual((self.pinned_bytes(), self.pinned_modes()), (before, modes))
                self.assertEqual(snapshot_files(store), stored)
                self.assertEqual(lock.read_bytes(), b"", "rollback leaves the protective .lock in place")

    def test_a_second_upgrade_changes_nothing(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                self.success(self.upgrade())
                before = self.layout_now()
                self.assertEqual(json.loads(self.success(self.upgrade()))["status"], "already upgraded")
                self.assertEqual(self.layout_now(), before)

    def test_the_guard_pin_and_the_guarded_stores_survive_the_upgrade_and_the_rollback(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout, guarded=True)
                self.stage()
                claim = self.switch_root / "tools" / "identity" / "claim.py"
                guard = claim.read_bytes()
                for step in (self.upgrade, self.rollback):
                    self.success(step())
                    state = json.loads((self.switch_root / "switch-state.json").read_bytes())
                    self.assertEqual(state["guarded_stores"], [str(self.root / "guarded-store")])
                    self.assertEqual(state.get("guard_sha256"), digest(guard) if layout == "state" else None)
                    self.assertEqual(claim.read_bytes(), guard)
                self.assert_before()

    def test_the_protocol_copy_is_written_last_after_the_bus_is_open(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.prepare_switched(layout)
                self.stage()
                writes = self.discover_writes()
                self.assertEqual(writes[-1], str(self.protocol_copy))
                self.assertEqual(self.upgrade(plan={"kill_after": len(writes) - 1}).returncode, 93)
                self.assertEqual(self.protocol_copy.read_bytes(), PROTOCOL_TEXT)
                self.assertEqual(self.pinned_bytes()["currierforge.py"], CORE.read_bytes())
                self.assert_serves(pipe_refused=True)
                self.assertEqual(json.loads(self.success(self.upgrade()))["status"], "already upgraded")
                self.assert_upgraded()
                self.assertEqual(self.rollback(plan={"kill_after": 1}).returncode, 93)
                self.assertEqual(self.protocol_copy.read_bytes(), (self.staged / "BUS-PROTOCOL.md").read_bytes())
                self.success(self.rollback())
                self.assert_before()

    def test_the_new_core_reads_what_the_old_core_wrote_and_the_other_way_round(self):
        old_core, new_core = self.root / "cores" / "old" / "currierforge.py", self.root / "cores" / "new" / "currierforge.py"
        for path, data in ((old_core, old_core_bytes()), (new_core, CORE.read_bytes())):
            path.parent.mkdir(parents=True)
            path.write_bytes(data)
        stores = {"old": self.root / "store-old", "new": self.root / "store-new"}
        cores = {"old": old_core, "new": new_core}
        ids = {}
        for kind, store in stores.items():
            store.mkdir(mode=0o700)
            written = self.success(self.invoke((sys.executable, "-I", "-B", cores[kind], "post", *POST_ARGS,
                                                "--type", "TASK", "--body", f"Written by the {kind} core."), store=store))
            ids[kind] = written.strip().decode("ascii")

        def schema(store):
            with sqlite3.connect((store / "currierforge.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
                return (
                    db.execute("PRAGMA application_id").fetchone(), db.execute("PRAGMA user_version").fetchone(),
                    db.execute("PRAGMA journal_mode").fetchone(),
                    db.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall(),
                )

        self.assertEqual(schema(stores["old"]), schema(stores["new"]))
        self.assertEqual(schema(stores["old"])[:2], ((0x43524647,), (3,)))
        for reader, writer in (("new", "old"), ("old", "new")):
            output = self.success(self.invoke((sys.executable, "-I", "-B", cores[reader], "read", "--open", "--to",
                                               "FIXTURE_FIRST", "--thread", THREAD), store=stores[writer]))
            self.assertIn(f"### {ids[writer]}".encode("ascii"), output.splitlines())
            self.success(self.invoke((sys.executable, "-I", "-B", cores[reader], "post", *POST_ARGS, "--type", "TASK",
                                      "--body", f"Added by the {reader} core."), store=stores[writer]))
            self.assertEqual(schema(stores[writer]), schema(stores["old"]))


if __name__ == "__main__":
    unittest.main()
