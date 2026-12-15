"""Offline checks for the local installer. A missing entry is missing behaviour.

The product entry is `python deploy/setup.py COMMAND --profile PROFILE`.
COMMAND is plan, apply, doctor or undo. doctor also takes `--local`.
`--paired` is refused in this step. `--body-file PATH` is optional on doctor
and is the UTF-8 body for the local round trip (addition: I10 names the body
file, and the flag is how the test supplies it).

Stdout is one JSON object. Exit 0 goes with status "ok", exit 1 with "fail",
and exit 2 with "invalid". Those three status words are an addition; the task
required the fields "command" and "status" and the same exit numbers as
tests/deployment/scenario.py. Exit 2 also carries string fields "error" and
"message". error is "invalid_invocation", "not_available", "bad_profile" or
"bad_state_dir". bad_profile carries "field". bad_state_dir carries "reason":
not_absolute, inside_clone, network_path, default_store, existing_store,
foreign_owner or project_mismatch.

A valid profile is TOML. profile_version is the integer 1. runtime is
"windows" or "linux" and must match the process. project and device_role match
[A-Z][A-Z0-9_-]* and are not Windows device names (CON, PRN, AUX, NUL, COM1
through COM9, LPT1 through LPT9), from docs/offline-contract.md. [relay] mode
is "none". [memory] mode is "disabled". trust_anchor_ref and every [secrets]
value is env:NAME or file:PATH. NAME is [A-Z_][A-Z0-9_]*. The installer does
not resolve either form and does not print the variable's value or the file
contents. Unknown keys are refused. For a secrets value, field is that key.
The label and reference grammars above are the additions that make the
refusals exact.

plan prints "actions" in this order and no others: create_state_dir,
install_core, write_manifest, create_project_store. It also prints
storage.free_bytes (int, greater than 0) and ownership "ok". No quota is
stated in the contract, so a full disk is not simulated. plan writes nothing.

apply writes only under state_dir. The managed core is core/currierforge.py.
manifest.json records profile_version, project, sync_database_created false,
files (relative POSIX path to lowercase SHA-256) and privacy.restricted plus a
non-empty privacy.note. On Linux the directory mode is 0700 and restricted is
true. Windows requires a protected access list and restricted true.
The project store is the empty directory
projects/<PROJECT>/store/. No sync database and no SQLite file is created.
The second apply returns changed false and changes []. A preserved user edit
returns changed false, changes [], and lists the relative path in kept. A
newer source keeps the old bytes at previous/<relative path>. Those paths and
field names are additions. POSIX separators are required in those lists.

doctor --local prints checks.python, checks.sqlite, checks.storage,
checks.manifest, checks.privacy and checks.round_trip. python.version is
major.minor.micro and is at least 3.11. sqlite.version is the SQLite library
version of the same interpreter; the contract requires SQLite support and
states no version floor. A managed-file mismatch sets checks.manifest.status
to "fail", lists the relative path in checks.manifest.mismatched, and exits 1.
The round trip posts one distinct message and reports posted 1, read 1,
raw_match true, acked 1, finished 1 and repeat_same_id true. With no
--body-file the body bytes are exactly BODY below (non-ASCII, CRLF, a line
that is ===, and a final LF). The request key is installer-doctor-round-trip.
Output never contains those body bytes. The disposable store is removed
afterwards. The project store's files are unchanged.

undo prints removed and kept as relative POSIX paths. It deletes an unused
install, including state_dir. A second undo is a no-op. A project-store file,
a user file and an edited managed file stay.

The default store, when BUS_DIR is ignored, matches currierforge.store_directory
without BUS_DIR: on Windows LOCALAPPDATA/CurrierForge, or else
<home>/AppData/Local/CurrierForge; on Linux an absolute
XDG_STATE_HOME/currierforge, otherwise <home>/.local/state/currierforge. A
relative XDG_STATE_HOME does not move it. Network refusal on Linux is a
host-shared mount (9p and similar). The scratch directory has to be a local
filesystem the installer accepts. A filesystem name is not a failure. When
every candidate is one the installer refuses as network or host-shared, the
test skips. A UNC prefix is refused on Windows. A remote drive letter is
refused when the process can see one. tmpfs is not treated as a network path
by these tests. These tests do not stat a UNC path.

If apply refuses after it has created paths, it removes only those paths.
A state_dir that did not exist is gone afterwards. A state_dir that existed
and was empty still exists and is empty. A sibling directory beside state_dir
is unchanged. A file that appears in state_dir during the run, and that apply
did not create, stays with the same bytes. The refusal lists that relative
POSIX path in left. A directory owned by another account is refused with
reason foreign_owner and nothing is written. When another owner cannot be
created without root or an administrator prompt, that check is skipped.

On Windows, after apply, a write grant on state_dir to Everyone (*S-1-1-0),
Authenticated Users (*S-1-5-11), or Users (*S-1-5-32-545) makes
doctor --local exit 1 with checks.privacy.status "fail". The grant uses the
SID form. Each SID is a separate install. A Windows in another language is
not part of this run.

A file: reference whose path is empty or only whitespace is bad_profile.
plan and apply refuse a different project on an existing install, including
when the managed file would otherwise be upgraded, with reason
project_mismatch, and they do not change that tree. undo keeps an unmanaged
empty directory, lists its relative POSIX path in kept, and leaves
manifest.json so a second undo still runs.

plan, apply, doctor and undo resolve ancestor junctions and symlinks before
writing. The original path and the resolved path are both refused when
either is inside the clone, on the redirected default store, or on a
host-shared path, and the resolved leaf is not created. On Windows a
drive-less root path (\\name or /name) is not_absolute for those commands.

On Windows, apply removes a world read grant from an existing empty
state_dir and again on a later apply. The access list is read back: the
DACL is protected, world SIDs have no allow entry, and an allow entry for
the token user, the token default owner, Administrators or SYSTEM may
remain. doctor --local reports privacy fail if a world read grant is added
after a successful apply.
"""

import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - the contract requires 3.11+
    tomllib = None


ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "currierforge.py"
HIDDEN = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
MISSING = (
    "deploy/setup.py is missing: installer behaviour is not implemented, "
    "not a defect in shipped code"
)
MANAGED = "core/currierforge.py"
BODY = "caf\u00e9\r\n===\n".encode("utf-8")
PASTED = "LITERAL-VALUE-DO-NOT-PRINT"
HIDDEN_VALUE = "RESOLVED-VALUE-DO-NOT-PRINT"
ACTIONS = [
    "create_state_dir",
    "install_core",
    "write_manifest",
    "create_project_store",
]
HOST_SHARED = {
    "9p", "drvfs", "cifs", "nfs", "nfs4", "smb3", "fuse.drvfs", "virtiofs",
    "fuse.sshfs",
}
STATUS = {0: "ok", 1: "fail", 2: "invalid"}
_CORE_HASH = None


def setUpModule():
    global _CORE_HASH
    _CORE_HASH = hashlib.sha256(CORE.read_bytes()).hexdigest()


def tearDownModule():
    current = hashlib.sha256(CORE.read_bytes()).hexdigest()
    if current != _CORE_HASH:
        raise AssertionError("currierforge.py changed during installer tests")


def toml_basic(value):
    escaped = (
        str(value).replace("\\", "\\\\").replace('"', '\\"')
        .replace("\r", "\\r").replace("\n", "\\n")
    )
    return '"' + escaped + '"'


def write_profile(path, fields):
    skip = set(fields.get("skip", ()))
    lines = []
    if "profile_version" not in skip:
        lines.append("profile_version = " + str(fields.get("profile_version", 1)))
    runtime = fields.get("runtime", "windows" if os.name == "nt" else "linux")
    if "runtime" not in skip:
        lines.append("runtime = " + toml_basic(runtime))
    if "state_dir" not in skip:
        lines.append("state_dir = " + toml_basic(fields["state_dir"]))
    if "project" not in skip:
        lines.append("project = " + toml_basic(fields.get("project", "DEMO")))
    if "device_role" not in skip:
        lines.append("device_role = " + toml_basic(fields.get("device_role", "DESK")))
    if fields.get("trust_anchor_ref") is not None and "trust_anchor_ref" not in skip:
        lines.append("trust_anchor_ref = " + toml_basic(fields["trust_anchor_ref"]))
    if "relay" not in skip:
        lines.extend(["", "[relay]", "mode = " + toml_basic(fields.get("relay", "none"))])
    if "memory" not in skip:
        lines.extend(["", "[memory]", "mode = " + toml_basic(fields.get("memory", "disabled"))])
    secrets = fields.get("secrets")
    if secrets:
        lines.append("")
        lines.append("[secrets]")
        for key, value in secrets.items():
            lines.append(key + " = " + toml_basic(value))
    lines.extend(fields.get("raw", ()))
    path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))


def fs_magic(path):
    if not sys.platform.startswith("linux"):
        return None
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    fstatfs = libc.fstatfs
    fstatfs.argtypes = (ctypes.c_int, ctypes.c_void_p)
    fstatfs.restype = ctypes.c_int
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        info = (ctypes.c_long * 32)()
        if fstatfs(fd, info) != 0:
            return None
        return info[0]
    finally:
        os.close(fd)


def mount_unescape(value):
    return value.encode("utf-8").decode("unicode_escape")


def host_shared_probe():
    """A missing leaf on a host-shared mount, or None when this process has none."""
    table = Path("/proc/mounts")
    if not table.is_file():
        return None
    for line in table.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[2] not in HOST_SHARED:
            continue
        target = Path(mount_unescape(parts[1]))
        if target.is_dir() and fs_magic(target) != 0xEF53:
            return target / "cf-installer-net-probe"
    return None


def remote_drive():
    if os.name != "nt":
        return None
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        root = letter + ":\\"
        if kernel.GetDriveTypeW(root) == 4:
            return letter
    return None


def refused_as_network(path):
    """True when the installer refuses path as network or host-shared."""
    text = os.path.abspath(path)
    if os.name == "nt":
        if text.startswith("\\\\") or text.startswith("//"):
            return True
        drive, _rest = os.path.splitdrive(text)
        if len(drive) != 2 or drive[1] != ":":
            return True
        import ctypes
        from ctypes import wintypes

        function = ctypes.WinDLL("kernel32", use_last_error=True).GetDriveTypeW
        function.argtypes = (wintypes.LPCWSTR,)
        function.restype = wintypes.UINT
        return function(drive + "\\") in (0, 1, 4)
    if not sys.platform.startswith("linux"):
        return False
    if text.startswith("//"):
        return True
    table = Path("/proc/mounts")
    if not table.is_file():
        return True
    best = None
    for line in table.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            mount = mount_unescape(parts[1])
        except UnicodeError:
            mount = parts[1]
        if text == mount or text.startswith(mount.rstrip("/") + os.sep):
            if best is None or len(mount) > len(best[0]):
                best = (mount, parts[2])
    return best is not None and best[1] in HOST_SHARED


def scratch_root():
    """A new directory on a local filesystem the installer accepts, or None."""
    if sys.platform.startswith("linux"):
        parents = []
        for item in (Path("/var/tmp"), Path("/tmp"), Path(tempfile.gettempdir())):
            if item not in parents:
                parents.append(item)
    elif os.name == "nt":
        parents = [None]
        windir = os.environ.get("SystemRoot")
        if windir:
            parents.append(Path(windir) / "Temp")
    else:
        parents = [None]
    for parent in parents:
        if parent is not None:
            try:
                parent.mkdir(exist_ok=True)
            except OSError:
                continue
            if refused_as_network(parent):
                continue
        try:
            root = Path(tempfile.mkdtemp(
                prefix="cf-inst-", dir=None if parent is None else parent
            ))
        except OSError:
            continue
        if refused_as_network(root):
            shutil.rmtree(root, ignore_errors=True)
            continue
        return root
    return None


def fingerprint(root, skip=()):
    found = {}
    if not root.exists():
        return found
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in skip)
        base = Path(dirpath)
        for name in filenames:
            path = base / name
            rel = path.relative_to(root).as_posix()
            data = path.read_bytes()
            found[rel] = (hashlib.sha256(data).hexdigest(), path.stat().st_mtime_ns)
    return found


def leaks(text, forbidden, allowed):
    redacted = text
    for path in sorted((str(item) for item in allowed if item), key=len, reverse=True):
        redacted = redacted.replace(path, "")
    return [item for item in forbidden if item and str(item) in redacted]


class Case:
    def __init__(self, root):
        self.root = Path(root)
        self.bus = self.root / "bus-sentinel"
        self.home = self.root / "home"
        self.local = self.root / "local"
        self.xdg = self.root / "xdg"
        self.scratch = self.root / "tmp"
        for path in (self.bus, self.home, self.local, self.xdg, self.scratch):
            path.mkdir()
        self.clone = ROOT

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def env(self, extra=None, drop=()):
        env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "LOCALAPPDATA": str(self.local),
            "XDG_STATE_HOME": str(self.xdg),
            "BUS_DIR": str(self.bus),
            "TMPDIR": str(self.scratch),
            "TMP": str(self.scratch),
            "TEMP": str(self.scratch),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONPATH": "",
        }
        if os.name == "nt" and "SystemRoot" in os.environ:
            env["SystemRoot"] = os.environ["SystemRoot"]
        if extra:
            env.update(extra)
        for key in drop:
            env.pop(key, None)
        return env

    def run(self, args, clone=None, extra=None, drop=(), timeout=60):
        clone = self.clone if clone is None else clone
        return subprocess.run(
            [sys.executable, "-B", str(Path(clone) / "deploy" / "setup.py"), *args],
            cwd=str(clone),
            env=self.env(extra, drop),
            capture_output=True,
            timeout=timeout,
            creationflags=HIDDEN,
        )


class InstallerTests(unittest.TestCase):
    def begin(self):
        self.require_setup()
        root = scratch_root()
        if root is None:
            if sys.platform.startswith("linux") and not Path("/proc/mounts").is_file():
                self.skipTest(
                    "mount table is missing, so the installer treats every path as host-shared"
                )
            self.skipTest("no local filesystem the installer accepts")
        case = Case(root)
        self.addCleanup(case.cleanup)
        return case

    def expect_ok(self, payload):
        self.assertEqual(
            payload.get("status"),
            "ok",
            "error={0} reason={1} message={2}".format(
                payload.get("error"),
                payload.get("reason"),
                payload.get("message"),
            ),
        )

    def require_setup(self, clone=None):
        clone = ROOT if clone is None else Path(clone)
        if not (clone / "deploy" / "setup.py").is_file():
            self.fail(MISSING)

    def profile(self, case, state, **overrides):
        fields = {
            "state_dir": str(state),
            "runtime": "windows" if os.name == "nt" else "linux",
        }
        fields.update(overrides)
        path = overrides.get("dest", case.root / "profile.toml")
        write_profile(path, fields)
        return path

    def parsed(self, case, proc):
        self.assertNotIn(b"Traceback", proc.stdout)
        self.assertNotIn(b"Traceback", proc.stderr)
        stdout = proc.stdout.decode("utf-8")
        stderr = proc.stderr.decode("utf-8", "replace")
        decoder = json.JSONDecoder()
        stripped = stdout.lstrip()
        try:
            payload, end = decoder.raw_decode(stripped)
        except json.JSONDecodeError as exc:
            self.fail("stdout is not one JSON object: " + exc.msg)
        self.assertFalse(stripped[end:].strip(), "extra stdout after the JSON object")
        self.assertIsInstance(payload, dict)
        self.assertIn("command", payload)
        self.assertIn("status", payload)
        self.assertIn(proc.returncode, STATUS)
        self.assertEqual(payload["status"], STATUS[proc.returncode])
        if proc.returncode == 2:
            self.assertIsInstance(payload.get("error"), str)
            self.assertTrue(payload.get("message"))
            self.assertNotIn("Traceback", payload["message"])
        self.assertEqual(list(case.bus.iterdir()), [])
        return payload, stdout, stderr

    def assert_closed(self, text, state, forbidden):
        found = leaks(text, forbidden, [state])
        self.assertFalse(found, "output contains a path outside state_dir")
        if not state.is_dir():
            return
        pieces = []
        for path in state.rglob("*"):
            if path.is_file() and path.suffix in {".json", ".toml", ".txt"}:
                pieces.append(path.read_text(encoding="utf-8", errors="replace"))
        found = leaks("\n".join(pieces), forbidden, [state])
        self.assertFalse(found, "installed tree contains a path outside state_dir")

    def tree_unchanged(self, before, after, prefix):
        for rel, meta in before.items():
            if rel != prefix and not rel.startswith(prefix + "/"):
                self.assertEqual(after.get(rel), meta, rel)
        for rel in after:
            if rel not in before and rel != prefix and not rel.startswith(prefix + "/"):
                self.fail("unexpected write: " + rel)

    def test_commands_print_one_json_object(self):
        case = self.begin()
        state = case.root / "state"
        path = self.profile(case, state)
        missing = case.root / "missing.toml"
        broken = case.root / "broken.toml"
        broken.write_text("this is not toml\n", encoding="utf-8")
        calls = [
            ([], None, "invalid_invocation"),
            (["no-such", "--profile", str(path)], "no-such", "invalid_invocation"),
            (["plan"], "plan", "invalid_invocation"),
            (["plan", "--profile", str(missing)], "plan", "invalid_invocation"),
            (["apply", "--profile", str(broken)], "apply", "invalid_invocation"),
            (["doctor", "--profile", str(path)], "doctor", "invalid_invocation"),
            (["doctor", "--profile", str(path), "--local", "--paired"], "doctor", "invalid_invocation"),
            (["undo", "--profile", str(broken)], "undo", "invalid_invocation"),
        ]
        for args, command, error in calls:
            with self.subTest(args=args):
                payload, _stdout, _stderr = self.parsed(case, case.run(args))
                self.assertEqual(payload["error"], error)
                if command is not None:
                    self.assertEqual(payload["command"], command)
        payload, _stdout, _stderr = self.parsed(case, case.run(["plan", "--profile", str(path)]))
        self.assertEqual(payload["command"], "plan")
        self.expect_ok(payload)
        self.assertFalse(state.exists())

    def test_doctor_paired_is_not_available(self):
        case = self.begin()
        path = self.profile(case, case.root / "state")
        payload, stdout, stderr = self.parsed(
            case, case.run(["doctor", "--profile", str(path), "--paired"])
        )
        self.assertEqual(payload["command"], "doctor")
        self.assertEqual(payload["error"], "not_available")
        self.assertNotIn(PASTED, stdout + stderr)

    def test_profile_rules_reject_bad_values(self):
        case = self.begin()
        state = case.root / "state"
        other = "linux" if os.name == "nt" else "windows"
        samples = [
            ({"profile_version": 2}, "profile_version"),
            ({"skip": ["profile_version"], "raw": ['profile_version = "1"']}, "profile_version"),
            ({"runtime": "wsl"}, "runtime"),
            ({"runtime": other}, "runtime"),
            ({"project": "demo"}, "project"),
            ({"project": "1ABC"}, "project"),
            ({"project": "CON"}, "project"),
            ({"project": " A"}, "project"),
            ({"device_role": "NUL"}, "device_role"),
            ({"device_role": "lpt1"}, "device_role"),
            ({"relay": "local"}, "relay.mode"),
            ({"memory": "attach"}, "memory.mode"),
            ({"memory": "provision"}, "memory.mode"),
            ({"trust_anchor_ref": "env:"}, "trust_anchor_ref"),
            ({"trust_anchor_ref": "file:"}, "trust_anchor_ref"),
            ({"trust_anchor_ref": "file:   "}, "trust_anchor_ref"),
            ({"trust_anchor_ref": "file:\t"}, "trust_anchor_ref"),
            ({"secrets": {"slot": "file: "}}, "slot"),
            ({"raw": ["extra = true"]}, "extra"),
        ]
        for overrides, field in samples:
            with self.subTest(field=field):
                path = self.profile(case, state, **overrides)
                before = fingerprint(case.root)
                payload, _stdout, _stderr = self.parsed(case, case.run(["plan", "--profile", str(path)]))
                self.assertEqual(payload["command"], "plan")
                self.assertEqual(payload.get("error"), "bad_profile")
                self.assertEqual(payload["field"], field)
                self.assertFalse(state.exists())
                after = fingerprint(case.root)
                self.assertEqual(after.get("profile.toml"), before.get("profile.toml"))

    def test_literal_value_is_refused_and_never_printed(self):
        case = self.begin()
        state = case.root / "state"
        samples = (
            ({"trust_anchor_ref": PASTED}, "trust_anchor_ref"),
            ({"secrets": {"slot": PASTED}}, "slot"),
        )
        for overrides, field in samples:
            with self.subTest(field=field):
                path = self.profile(case, state, **overrides)
                payload, stdout, stderr = self.parsed(case, case.run(["plan", "--profile", str(path)]))
                combined = stdout + stderr + json.dumps(payload)
                self.assertEqual(payload["error"], "bad_profile")
                self.assertEqual(payload["field"], field)
                self.assertNotIn(PASTED, combined)
                self.assertFalse(state.exists())

    def test_references_are_not_resolved(self):
        case = self.begin()
        state = case.root / "state"
        missing = case.root / "absent-value.txt"
        path = self.profile(
            case,
            state,
            trust_anchor_ref="env:CURRIER_TRUST_ANCHOR",
            secrets={
                "slot": "file:" + str(missing),
                "note": "env:CURRIER_INSTALLER_SLOT",
            },
        )
        payload, stdout, stderr = self.parsed(
            case,
            case.run(
                ["plan", "--profile", str(path)],
                extra={
                    "CURRIER_TRUST_ANCHOR": HIDDEN_VALUE,
                    "CURRIER_INSTALLER_SLOT": HIDDEN_VALUE,
                },
            ),
        )
        self.expect_ok(payload)
        self.assertNotIn(HIDDEN_VALUE, stdout + stderr)
        self.assertFalse(missing.exists())
        self.assertFalse(state.exists())

    def test_example_profiles_parse_and_vps_plan_is_refused(self):
        case = self.begin()
        self.assertIsNotNone(tomllib)
        names = ("windows.example.toml", "debian.example.toml", "vps.example.toml")
        parsed = {}
        for name in names:
            path = ROOT / "deploy" / "profiles" / name
            if not path.is_file():
                self.fail(
                    "deploy/profiles/" + name + " is missing: installer behaviour "
                    "is not implemented, not a defect in shipped code"
                )
            raw = path.read_text(encoding="utf-8")
            self.assertNotIn(str(ROOT), raw)
            self.assertNotIn("://", raw)
            data = tomllib.loads(raw)
            parsed[name] = (path, data, raw)
        for name, runtime in (("windows.example.toml", "windows"), ("debian.example.toml", "linux")):
            data = parsed[name][1]
            self.assertEqual(data["profile_version"], 1)
            self.assertEqual(data["runtime"], runtime)
            self.assertEqual(data["relay"]["mode"], "none")
            self.assertEqual(data["memory"]["mode"], "disabled")
            self.assertNotIn(PASTED, parsed[name][2])
            if "trust_anchor_ref" in data:
                self.assertRegex(data["trust_anchor_ref"], r"^(env:[A-Z_][A-Z0-9_]*|file:\S+)$")
            for value in data.get("secrets", {}).values():
                self.assertRegex(value, r"^(env:[A-Z_][A-Z0-9_]*|file:\S+)$")
            self.assertFalse(Path(str(data["state_dir"])).exists())
        vps_path, vps, _raw = parsed["vps.example.toml"]
        self.assertNotEqual(vps["relay"]["mode"], "none")
        target = Path(str(vps["state_dir"]))
        existed = target.exists()
        before = fingerprint(case.root)
        clone_before = fingerprint(ROOT, skip={".git", "__pycache__"})
        payload, stdout, stderr = self.parsed(case, case.run(["plan", "--profile", str(vps_path)]))
        self.assertEqual(payload["command"], "plan")
        self.assertEqual(payload["status"], "invalid")
        self.assertIn("relay", (stdout + stderr + payload.get("message", "")).lower())
        self.assertEqual(target.exists(), existed)
        self.assertEqual(fingerprint(case.root), before)
        self.assertEqual(fingerprint(ROOT, skip={".git", "__pycache__"}), clone_before)

    def test_plan_writes_nothing_and_names_actions(self):
        case = self.begin()
        state = case.root / "state"
        path = self.profile(case, state)
        before = fingerprint(case.root)
        payload, stdout, _stderr = self.parsed(case, case.run(["plan", "--profile", str(path)]))
        self.assertEqual(payload["command"], "plan")
        self.expect_ok(payload)
        self.assertEqual(payload["actions"], ACTIONS)
        free = payload["storage"]["free_bytes"]
        self.assertIs(type(free), int)
        self.assertGreater(free, 0)
        self.assertEqual(payload["ownership"], "ok")
        self.assertEqual(fingerprint(case.root), before)
        self.assertFalse(state.exists())
        self.assert_closed(stdout, state, [ROOT, case.bus, case.home, path])

    def test_state_dir_must_be_absolute(self):
        case = self.begin()
        relative = "relative/state"
        path = self.profile(case, relative)
        before = fingerprint(case.root)
        self._expect_not_absolute(case, path)
        self.assertFalse((ROOT / relative).exists())
        self.assertFalse((case.root / relative).exists())
        after = fingerprint(case.root)
        self.assertEqual(after["profile.toml"][0], before["profile.toml"][0])
        if os.name != "nt":
            return
        if case.root.drive != ROOT.drive:
            self.skipTest("scratch and checkout are on different drives")
        for index, sep in enumerate(("\\", "/")):
            resolved = case.root / f"root-relative-{index}"
            raw = str(resolved)[len(resolved.drive):].replace("\\", sep)
            with self.subTest(raw=raw):
                formed = self.profile(
                    case, raw, dest=case.root / (resolved.name + ".toml")
                )
                self._expect_not_absolute(case, formed, resolved)

    def test_state_dir_inside_the_clone_is_refused(self):
        case = self.begin()
        probe = ROOT / "inside-probe"
        existed = probe.exists()

        def remove_probe():
            if existed or not probe.exists():
                return
            if probe.is_dir() and not probe.is_symlink():
                shutil.rmtree(probe)
            else:
                probe.unlink()

        self.addCleanup(remove_probe)
        for state in (ROOT, probe):
            with self.subTest(kind="root" if state == ROOT else "child"):
                path = self.profile(case, state)
                payload, _stdout, _stderr = self.parsed(
                    case, case.run(["apply", "--profile", str(path)])
                )
                self.assertEqual(payload["error"], "bad_state_dir")
                self.assertEqual(payload["reason"], "inside_clone")
        self.assertFalse(probe.exists())

    def test_state_dir_on_a_network_path_is_refused(self):
        case = self.begin()
        targets = []
        if os.name == "nt":
            targets.append(r"\\unc-probe\share\state")
            letter = remote_drive()
            if letter is not None:
                targets.append(letter + ":\\cf-installer-remote-probe")
        else:
            probe = host_shared_probe()
            if probe is None:
                self.skipTest(
                    "host-shared filesystem was not detected; "
                    "a UNC prefix is not a Linux path"
                )
            targets.append(probe)
            self.addCleanup(lambda: shutil.rmtree(probe) if probe.exists() else None)
        for target in targets:
            with self.subTest(kind="unc" if str(target).startswith("\\\\") else "mount"):
                path = self.profile(case, target)
                payload, _stdout, _stderr = self.parsed(
                    case, case.run(["plan", "--profile", str(path)], timeout=20)
                )
                self.assertEqual(payload["error"], "bad_state_dir")
                self.assertEqual(payload["reason"], "network_path")
        if os.name != "nt" and targets:
            self.assertFalse(Path(targets[0]).exists())

    def test_state_dir_default_store_is_refused(self):
        case = self.begin()
        if os.name == "nt":
            default = case.local / "CurrierForge"
        else:
            default = case.xdg / "currierforge"
        samples = {
            "equal": default,
            "inside": default / "nested",
            "contains": default.parent,
        }
        for name, state in samples.items():
            with self.subTest(name=name):
                path = self.profile(case, state)
                before = fingerprint(case.root)
                payload, _stdout, _stderr = self.parsed(
                    case, case.run(["apply", "--profile", str(path)])
                )
                self.assertEqual(payload["error"], "bad_state_dir")
                self.assertEqual(payload["reason"], "default_store")
                self.assertFalse(default.exists())
                self.assertEqual(fingerprint(case.root)["profile.toml"][0], before["profile.toml"][0])
        sibling = case.local / "OtherApp" if os.name == "nt" else case.xdg / "other"
        path = self.profile(case, sibling)
        payload, _stdout, _stderr = self.parsed(case, case.run(["plan", "--profile", str(path)]))
        self.expect_ok(payload)
        self.assertFalse(sibling.exists())
        if os.name == "nt":
            implied = case.home / "AppData" / "Local" / "CurrierForge"
            path = self.profile(case, implied)
            payload, _stdout, _stderr = self.parsed(
                case, case.run(["plan", "--profile", str(path)], drop=("LOCALAPPDATA",))
            )
            self.assertEqual(payload["reason"], "default_store")
            self.assertFalse(implied.exists())
        else:
            implied = case.home / ".local" / "state" / "currierforge"
            path = self.profile(case, implied)
            payload, _stdout, _stderr = self.parsed(
                case,
                case.run(
                    ["plan", "--profile", str(path)],
                    extra={"XDG_STATE_HOME": "relative"},
                ),
            )
            self.assertEqual(payload["reason"], "default_store")
            self.assertFalse(implied.exists())

    def test_existing_store_without_a_manifest_is_untouched(self):
        case = self.begin()
        samples = (
            ("currierforge.sqlite3", b"existing-store-bytes\n"),
            ("readme.txt", b"unrelated\n"),
        )
        for name, payload_bytes in samples:
            with self.subTest(name=name):
                state = case.root / ("store-" + Path(name).stem)
                state.mkdir()
                target = state / name
                target.write_bytes(payload_bytes)
                stamp = target.stat().st_mtime_ns
                path = self.profile(case, state)
                for command in ("plan", "apply"):
                    body, _stdout, _stderr = self.parsed(
                        case, case.run([command, "--profile", str(path)])
                    )
                    self.assertEqual(body["error"], "bad_state_dir")
                    self.assertEqual(body["reason"], "existing_store")
                    self.assertEqual(target.read_bytes(), payload_bytes)
                    self.assertEqual(target.stat().st_mtime_ns, stamp)
                    self.assertEqual({item.name for item in state.iterdir()}, {name})

    def test_apply_creates_a_private_tree_inside_state_dir(self):
        case = self.begin()
        state = case.root / "state"
        state.mkdir()
        path = self.profile(case, state)
        before = fingerprint(case.root)
        payload, stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.assertEqual(payload["command"], "apply")
        self.expect_ok(payload)
        self.assertIs(payload["changed"], True)
        self.assertTrue(payload["changes"])
        self.assert_install(case, state, path, stdout)
        after = fingerprint(case.root)
        self.tree_unchanged(before, after, "state")

    def assert_install(self, case, state, profile, stdout):
        self.assert_closed(stdout, state, [ROOT, case.bus, case.home, case.local, case.xdg, profile])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        manifest = json.loads((state / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["profile_version"], 1)
        self.assertEqual(manifest["project"], "DEMO")
        self.assertIs(manifest["sync_database_created"], False)
        digest = hashlib.sha256(CORE.read_bytes()).hexdigest()
        self.assertEqual(manifest["files"][MANAGED], digest)
        for rel, recorded in manifest["files"].items():
            self.assertNotIn("\\", rel)
            data = (state / rel).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), recorded)
            self.assertEqual(recorded, recorded.lower())
            self.assertEqual(len(recorded), 64)
        self.assertEqual((state / MANAGED).read_bytes(), CORE.read_bytes())
        store = state / "projects" / "DEMO" / "store"
        self.assertTrue(store.is_dir())
        self.assertEqual(list(store.iterdir()), [])
        for found in state.rglob("*"):
            lowered = found.name.lower()
            self.assertNotIn("sync", lowered)
            self.assertFalse(lowered.endswith((".sqlite", ".sqlite3", "-wal", "-shm")))
        note = manifest["privacy"]["note"]
        self.assertIsInstance(note, str)
        self.assertTrue(note.strip())
        restricted = manifest["privacy"]["restricted"]
        self.assertIs(type(restricted), bool)
        self.assertIs(restricted, True)
        if os.name == "nt":
            self._assert_owner_only_tree(state)
        names = {item.name for item in (state / "core").iterdir()}
        self.assertIn("currierforge.py", names)
        self.assertFalse(any(name.endswith((".tmp", ".new", ".partial")) for name in names))

    def test_second_apply_changes_nothing(self):
        case = self.begin()
        state = case.root / "state"
        path = self.profile(case, state)
        first, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.expect_ok(first)
        before = fingerprint(state)
        payload, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.expect_ok(payload)
        self.assertIs(payload["changed"], False)
        self.assertEqual(payload["changes"], [])
        self.assertEqual(fingerprint(state), before)

    def test_user_edited_managed_file_survives_apply_and_fails_doctor(self):
        case = self.begin()
        state = case.root / "state"
        path = self.profile(case, state)
        first, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.expect_ok(first)
        managed = state / "core" / "currierforge.py"
        self.assertTrue(managed.is_file(), MANAGED + " was not installed")
        original = managed.read_bytes()
        edited = original + b"\n# user edit\n"
        managed.write_bytes(edited)
        before = fingerprint(state)
        payload, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.expect_ok(payload)
        self.assertIs(payload["changed"], False)
        self.assertEqual(payload["changes"], [])
        self.assertIn(MANAGED, payload["kept"])
        self.assertEqual(managed.read_bytes(), edited)
        manifest = json.loads((state / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["files"][MANAGED], hashlib.sha256(original).hexdigest())
        after = fingerprint(state)
        self.assertEqual(set(after), set(before))
        for rel, meta in before.items():
            if rel != "manifest.json":
                self.assertEqual(after[rel], meta, rel)
        doctor = case.run(["doctor", "--profile", str(path), "--local"])
        body, stdout, stderr = self.parsed(case, doctor)
        self.assertEqual(body["command"], "doctor")
        self.assertEqual(body["status"], "fail")
        self.assertEqual(body["checks"]["manifest"]["status"], "fail")
        self.assertIn(MANAGED, body["checks"]["manifest"]["mismatched"])
        self.assertNotIn(BODY, doctor.stdout + doctor.stderr)
        self.assertNotIn(BODY.decode("utf-8"), stdout + stderr)
        self.assertEqual(managed.read_bytes(), edited)

    def test_newer_source_keeps_the_previous_managed_file(self):
        case = self.begin()
        state = case.root / "state"
        path = self.profile(case, state)
        first, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.expect_ok(first)
        clone = case.root / "clone"
        clone.mkdir()
        shutil.copytree(ROOT / "deploy", clone / "deploy")
        shutil.copy2(CORE, clone / "currierforge.py")
        old = CORE.read_bytes()
        updated = old + b"\n# source newer\n"
        (clone / "currierforge.py").write_bytes(updated)
        payload, _stdout, _stderr = self.parsed(
            case, case.run(["apply", "--profile", str(path)], clone=clone)
        )
        self.expect_ok(payload)
        previous = state / "previous" / "core" / "currierforge.py"
        self.assertEqual(previous.read_bytes(), old)
        self.assertEqual((state / "core" / "currierforge.py").read_bytes(), updated)
        manifest = json.loads((state / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["files"][MANAGED], hashlib.sha256(updated).hexdigest())
        self.assertEqual(CORE.read_bytes(), old)

    def test_doctor_local_round_trip_leaves_the_project_store_alone(self):
        case = self.begin()
        state = case.root / "state"
        path = self.profile(case, state)
        first, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.expect_ok(first)
        sentinel = state / "projects" / "DEMO" / "store" / "KEEP"
        sentinel.write_bytes(b"project-store-sentinel\n")
        before = fingerprint(state)
        proc = case.run(["doctor", "--profile", str(path), "--local"])
        payload, stdout, stderr = self.parsed(case, proc)
        self.assertEqual(payload["command"], "doctor")
        if payload.get("status") == "invalid" or "checks" not in payload:
            self.expect_ok(payload)
        checks = payload["checks"]
        for name in ("python", "sqlite", "storage", "manifest", "privacy", "round_trip"):
            self.assertEqual(
                checks[name]["status"],
                "ok",
                "{0} error={1} reason={2} message={3}".format(
                    name,
                    checks[name].get("error"),
                    checks[name].get("reason"),
                    checks[name].get("message"),
                ),
            )
        version = tuple(int(part) for part in checks["python"]["version"].split(".")[:3])
        self.assertGreaterEqual(version, (3, 11, 0))
        self.assertEqual(checks["sqlite"]["version"], sqlite3.sqlite_version)
        self.assertIs(type(checks["storage"]["free_bytes"]), int)
        self.assertGreater(checks["storage"]["free_bytes"], 0)
        trip = checks["round_trip"]
        self.assertEqual(trip["posted"], 1)
        self.assertEqual(trip["read"], 1)
        self.assertIs(trip["raw_match"], True)
        self.assertEqual(trip["acked"], 1)
        self.assertEqual(trip["finished"], 1)
        self.assertIs(trip["repeat_same_id"], True)
        combined = stdout + stderr
        self.assertNotIn(BODY, proc.stdout + proc.stderr)
        self.assertNotIn(BODY.decode("utf-8"), combined)
        self.assertEqual(fingerprint(state), before)
        self.assert_closed(combined, state, [ROOT, case.bus, case.home, path])

    def test_undo_removes_an_unused_install_and_keeps_data(self):
        case = self.begin()
        unused = case.root / "unused"
        path = self.profile(case, unused)
        first, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.expect_ok(first)
        payload, _stdout, _stderr = self.parsed(case, case.run(["undo", "--profile", str(path)]))
        self.expect_ok(payload)
        self.assertEqual(payload["command"], "undo")
        self.assertEqual(payload["kept"], [])
        self.assertTrue(payload["removed"])
        self.assertFalse(unused.exists())

        kept_state = case.root / "kept"
        kept_profile = case.root / "kept.toml"
        write_profile(kept_profile, {"state_dir": str(kept_state)})
        first, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(kept_profile)]))
        self.expect_ok(first)
        store = kept_state / "projects" / "DEMO" / "store" / "currierforge.sqlite3"
        store.write_bytes(b"project-data\n")
        note = kept_state / "notes" / "user.txt"
        note.parent.mkdir()
        note.write_bytes("user note\n".encode("utf-8"))
        managed = kept_state / "core" / "currierforge.py"
        managed_bytes = managed.read_bytes() + b"\n# keep me\n"
        managed.write_bytes(managed_bytes)
        payload, _stdout, _stderr = self.parsed(case, case.run(["undo", "--profile", str(kept_profile)]))
        self.expect_ok(payload)
        for rel in ("projects/DEMO/store/currierforge.sqlite3", "notes/user.txt", MANAGED):
            self.assertIn(rel, payload["kept"])
            self.assertNotIn(rel, payload["removed"])
        self.assertEqual(store.read_bytes(), b"project-data\n")
        self.assertEqual(note.read_bytes(), b"user note\n")
        self.assertEqual(managed.read_bytes(), managed_bytes)
        again = fingerprint(kept_state)
        payload, _stdout, _stderr = self.parsed(case, case.run(["undo", "--profile", str(kept_profile)]))
        self.expect_ok(payload)
        self.assertEqual(fingerprint(kept_state), again)

    def test_undo_twice_is_safe(self):
        case = self.begin()
        state = case.root / "state"
        path = self.profile(case, state)
        first, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.expect_ok(first)
        undone, _stdout, _stderr = self.parsed(case, case.run(["undo", "--profile", str(path)]))
        self.expect_ok(undone)
        self.assertFalse(state.exists())
        payload, _stdout, _stderr = self.parsed(case, case.run(["undo", "--profile", str(path)]))
        self.expect_ok(payload)
        self.assertEqual(payload["removed"], [])
        self.assertEqual(payload["kept"], [])
        self.assertFalse(state.exists())

    def test_spaces_and_non_ascii_paths(self):
        case = self.begin()
        base = case.root / "a b" / "na\u00efve"
        state = base / "state dir"
        body = base / "body file.txt"
        base.mkdir(parents=True)
        body.write_bytes(BODY)
        path = base / "pro file.toml"
        write_profile(path, {"state_dir": str(state)})
        first, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.expect_ok(first)
        self.assertTrue((state / "core" / "currierforge.py").is_file())
        proc = case.run(["doctor", "--profile", str(path), "--local", "--body-file", str(body)])
        payload, stdout, stderr = self.parsed(case, proc)
        if payload.get("status") == "invalid" or "checks" not in payload:
            self.expect_ok(payload)
        self.assertIs(payload["checks"]["round_trip"]["raw_match"], True)
        self.assertNotIn(BODY, proc.stdout + proc.stderr)
        self.assertNotIn(BODY.decode("utf-8"), stdout + stderr)
        self.assert_closed(stdout + stderr, state, [ROOT, case.bus, path, body])

    def test_bus_dir_is_not_the_install_location(self):
        case = self.begin()
        state = case.root / "state"
        path = self.profile(case, state)
        planned, _stdout, _stderr = self.parsed(case, case.run(["plan", "--profile", str(path)]))
        self.expect_ok(planned)
        self.assertEqual(list(case.bus.iterdir()), [])
        self.assertFalse(state.exists())
        applied, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.expect_ok(applied)
        self.assertEqual(list(case.bus.iterdir()), [])
        self.assertTrue((state / "manifest.json").is_file())
        implied = case.local / "CurrierForge" if os.name == "nt" else case.xdg / "currierforge"
        self.assertFalse(implied.exists())

    def test_outputs_omit_paths_outside_state_dir(self):
        case = self.begin()
        state = case.root / "state"
        path = self.profile(case, state)
        applied, stdout, stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
        self.expect_ok(applied)
        forbidden = [ROOT, case.bus, case.home, case.local, case.xdg, path]
        self.assert_closed(stdout + stderr, state, forbidden)
        checked, stdout, stderr = self.parsed(
            case, case.run(["doctor", "--profile", str(path), "--local"])
        )
        if checked.get("status") != "ok":
            self.expect_ok(checked)
        self.assert_closed(stdout + stderr, state, forbidden)

    def _load_setup(self):
        path = ROOT / "deploy" / "setup.py"
        spec = importlib.util.spec_from_file_location("cf_setup_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _refusal_note(self, payload):
        return "status={0} error={1} reason={2} message={3} left={4}".format(
            payload.get("status"),
            payload.get("error"),
            payload.get("reason"),
            payload.get("message"),
            payload.get("left"),
        )

    def _names(self, path):
        if not path.exists():
            return "missing"
        return ",".join(sorted(item.name for item in path.iterdir()))

    def _keep_sibling(self, case):
        sibling = case.root / "sibling"
        sibling.mkdir()
        keep = sibling / "keep.txt"
        blob = b"sibling-keep\n"
        keep.write_bytes(blob)
        return keep, blob

    def _apply_patched(self, case, state, plant):
        profile = self.profile(case, state)
        module = self._load_setup()
        original = module._atomic

        def refuse(path, data, sid, made, label):
            if plant is not None:
                (state / "appeared.txt").write_bytes(plant)
            raise module.Refuse(
                "apply", "bad_state_dir", "patched step refused", reason="existing_store"
            )

        module._atomic = refuse
        deploy = str((ROOT / "deploy").resolve())
        added = not sys.path or os.path.normcase(sys.path[0]) != os.path.normcase(deploy)
        if added:
            sys.path.insert(0, deploy)
        saved = dict(os.environ)
        buf = io.StringIO()
        try:
            os.environ.clear()
            os.environ.update(case.env())
            with contextlib.redirect_stdout(buf):
                code = module.main(["apply", "--profile", str(profile)])
        finally:
            os.environ.clear()
            os.environ.update(saved)
            module._atomic = original
            if added and sys.path and os.path.normcase(sys.path[0]) == os.path.normcase(deploy):
                sys.path.pop(0)
        text = buf.getvalue()
        self.assertNotIn("Traceback", text)
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            self.fail("stdout is not one JSON object: " + exc.msg)
        self.assertIsInstance(payload, dict)
        self.assertEqual(payload.get("status"), "invalid", self._refusal_note(payload))
        self.assertEqual(code, 2, self._refusal_note(payload))
        self.assertEqual(self._names(case.bus), "")
        return payload

    def test_refused_apply_removes_state_it_created(self):
        case = self.begin()
        state = case.root / "state"
        keep, blob = self._keep_sibling(case)
        self._apply_patched(case, state, None)
        self.assertFalse(state.exists())
        self.assertEqual(keep.read_bytes(), blob)

    def test_refused_apply_leaves_existing_empty_state_empty(self):
        case = self.begin()
        state = case.root / "state"
        state.mkdir()
        keep, blob = self._keep_sibling(case)
        self._apply_patched(case, state, None)
        self.assertTrue(state.is_dir())
        self.assertEqual(self._names(state), "")
        self.assertEqual(keep.read_bytes(), blob)

    def test_refused_apply_keeps_file_that_appeared_and_reports_it(self):
        case = self.begin()
        state = case.root / "state"
        keep, blob = self._keep_sibling(case)
        plant = b"appeared-bytes\n"
        payload = self._apply_patched(case, state, plant)
        appeared = state / "appeared.txt"
        note = self._refusal_note(payload) + " children=" + self._names(state)
        self.assertTrue(appeared.is_file(), note)
        self.assertEqual(appeared.read_bytes(), plant, note)
        self.assertFalse((state / "core").exists(), note)
        self.assertFalse((state / "projects").exists(), note)
        left = payload.get("left")
        self.assertIsInstance(left, list, note)
        self.assertIn("appeared.txt", left, note)
        self.assertEqual(keep.read_bytes(), blob)

    def _posix_other_owner(self, path):
        import pwd
        other = None
        for name in ("nobody", "nfsnobody"):
            try:
                other = pwd.getpwnam(name)
            except KeyError:
                continue
            break
        reason = "another owner cannot be created without root or an administrator prompt"
        if other is None or other.pw_uid == os.geteuid():
            self.skipTest(reason)
        try:
            os.chown(path, other.pw_uid, other.pw_gid)
        except OSError as exc:
            if exc.errno == errno.EPERM:
                self.skipTest(reason)
            raise
        if path.stat().st_uid == os.geteuid():
            self.skipTest(reason)

    def _windows_other_owner(self, path):
        reason = "another owner cannot be created without root or an administrator prompt"
        import ctypes
        if not ctypes.windll.shell32.IsUserAnAdmin():
            self.skipTest(reason)
        proc = subprocess.run(
            ["icacls", str(path), "/setowner", "*S-1-5-18"],
            capture_output=True,
            timeout=30,
            creationflags=HIDDEN,
        )
        if proc.returncode != 0:
            self.skipTest(reason)
        deploy = str((ROOT / "deploy").resolve())
        added = not sys.path or os.path.normcase(sys.path[0]) != os.path.normcase(deploy)
        if added:
            sys.path.insert(0, deploy)
        try:
            import _windows_acl
            foreign = _windows_acl.acceptable_owner(path) is False
        except OSError:
            self._restore_windows_owner(path)
            raise
        finally:
            if added and sys.path and os.path.normcase(sys.path[0]) == os.path.normcase(deploy):
                sys.path.pop(0)
        if not foreign:
            self._restore_windows_owner(path)
            self.skipTest(reason)

    def _restore_windows_owner(self, path):
        user = os.environ.get("USERNAME")
        if not user:
            return
        subprocess.run(
            ["icacls", str(path), "/setowner", user],
            capture_output=True,
            timeout=30,
            creationflags=HIDDEN,
        )

    def test_foreign_owner_is_refused_and_not_written(self):
        case = self.begin()
        state = case.root / "state"
        state.mkdir()
        if os.name == "nt":
            self._windows_other_owner(state)
            self.addCleanup(self._restore_windows_owner, state)
        else:
            self._posix_other_owner(state)

            def restore_owner():
                try:
                    os.chown(state, os.geteuid(), os.getegid())
                except OSError:
                    pass

            self.addCleanup(restore_owner)
        before = fingerprint(state)
        path = self.profile(case, state)
        payload, _stdout, _stderr = self.parsed(
            case, case.run(["apply", "--profile", str(path)])
        )
        self.assertEqual(payload.get("error"), "bad_state_dir", self._refusal_note(payload))
        self.assertEqual(payload.get("reason"), "foreign_owner", self._refusal_note(payload))
        self.assertEqual(fingerprint(state), before)
        self.assertEqual(self._names(state), "")

    def test_windows_write_grant_by_sid_fails_doctor_privacy(self):
        if os.name != "nt":
            self.skipTest("Windows access lists")
        grants = (
            ("*S-1-1-0", "everyone"),
            ("*S-1-5-11", "authenticated users"),
            ("*S-1-5-32-545", "users"),
        )
        for sid, label in grants:
            with self.subTest(sid=label):
                case = self.begin()
                state = case.root / "state"
                path = self.profile(case, state)
                applied, _stdout, _stderr = self.parsed(case, case.run(["apply", "--profile", str(path)]))
                self.expect_ok(applied)
                grant = subprocess.run(
                    ["icacls", str(state), "/grant", sid + ":(W)"],
                    capture_output=True,
                    timeout=30,
                    creationflags=HIDDEN,
                )
                self.assertEqual(grant.returncode, 0, label)
                proc = case.run(["doctor", "--profile", str(path), "--local"])
                payload, stdout, stderr = self.parsed(case, proc)
                self.assertEqual(payload["command"], "doctor")
                self.assertEqual(payload["checks"]["privacy"]["status"], "fail")
                self.assertEqual((state / MANAGED).read_bytes(), CORE.read_bytes())
                self.assert_closed(stdout + stderr, state, [ROOT, case.bus, case.home, path])

    def _expect_not_absolute(self, case, path, resolved=None):
        for command in ("plan", "apply", "doctor", "undo"):
            with self.subTest(command=command):
                args = [command, "--profile", str(path)]
                if command == "doctor":
                    args.append("--local")
                payload, _stdout, _stderr = self.parsed(case, case.run(args))
                self.assertEqual(payload.get("error"), "bad_state_dir", command)
                self.assertEqual(payload.get("reason"), "not_absolute", command)
                if resolved is not None:
                    self.assertFalse(resolved.exists(), command)

    def _make_link(self, link, target):
        if os.name == "nt":
            try:
                proc = subprocess.run(
                    ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                    capture_output=True,
                    timeout=20,
                    creationflags=HIDDEN,
                )
            except subprocess.TimeoutExpired:
                self.skipTest("a directory junction was not created")
            if proc.returncode != 0:
                self.skipTest("a directory junction was not created")
            return
        os.symlink(str(target), str(link), target_is_directory=True)

    def _drop_link(self, path):
        try:
            if os.name == "nt":
                os.rmdir(path)
            else:
                os.unlink(path)
        except OSError:
            pass

    def _refuse_ancestors(self, case, link, target, reason):
        self._make_link(link, target)
        self.addCleanup(self._drop_link, link)
        # Keep a real directory between the link and the missing leaf.
        (target / "parent").mkdir()
        for command in ("plan", "apply", "doctor", "undo"):
            with self.subTest(reason=reason, command=command):
                leaf = link / "parent" / command
                resolved = target / "parent" / command
                path = self.profile(case, leaf)
                args = [command, "--profile", str(path)]
                if command == "doctor":
                    args.append("--local")
                payload, _stdout, _stderr = self.parsed(case, case.run(args))
                self.assertFalse(resolved.exists(), command)
                self.assertEqual(payload.get("error"), "bad_state_dir", command)
                self.assertEqual(payload.get("reason"), reason, command)

    def test_ancestor_link_is_refused_before_a_write(self):
        case = self.begin()
        case.clone = case.root / "clone"
        shutil.copytree(ROOT / "deploy", case.clone / "deploy")
        shutil.copy2(CORE, case.clone / "currierforge.py")
        default = case.local / "CurrierForge" if os.name == "nt" else case.xdg / "currierforge"
        default.mkdir()
        for target, reason in ((case.clone, "inside_clone"), (default, "default_store")):
            with self.subTest(location=reason):
                self._refuse_ancestors(case, case.root / reason, target, reason)
            with self.subTest(original=reason):
                outside = case.root / ("outside-" + reason)
                outside.mkdir()
                self._refuse_ancestors(case, target / "link", outside, reason)
        with self.subTest(location="ordinary"):
            local = case.root / "local-target"
            local.mkdir()
            self._refuse_ancestors(case, case.root / "ordinary", local, "existing_store")

    def test_ancestor_link_to_shared_scratch_is_refused(self):
        case = self.begin()
        scratch = Path(tempfile.gettempdir())
        if not refused_as_network(scratch):
            self.skipTest("no host-shared temporary directory")
        with tempfile.TemporaryDirectory(dir=scratch) as shared:
            self._refuse_ancestors(case, case.root / "shared", Path(shared), "network_path")

    def _expect_same_project(self, case, state, profile, project):
        before = fingerprint(state)
        for command in ("plan", "apply"):
            with self.subTest(command=command):
                payload, _stdout, _stderr = self.parsed(
                    case, case.run([command, "--profile", str(profile)])
                )
                note = command + " " + self._refusal_note(payload)
                self.assertEqual(payload.get("error"), "bad_state_dir", note)
                self.assertEqual(payload.get("reason"), "project_mismatch", note)
                self.assertEqual(fingerprint(state), before, command)
        manifest = json.loads((state / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("project"), project)
        self.assertFalse((state / "projects" / "BETA").exists())
        self.assertFalse((state / "previous").exists())

    def test_project_mismatch_is_refused_without_mutation(self):
        case = self.begin()
        state = case.root / "state"
        alpha = self.profile(
            case, state, project="ALPHA", dest=case.root / "alpha.toml"
        )
        beta = self.profile(
            case, state, project="BETA", dest=case.root / "beta.toml"
        )
        first, _stdout, _stderr = self.parsed(
            case, case.run(["apply", "--profile", str(alpha)])
        )
        self.expect_ok(first)
        with self.subTest(kind="same"):
            self._expect_same_project(case, state, beta, "ALPHA")
        with self.subTest(kind="upgrade"):
            state = case.root / "upgrade"
            alpha = self.profile(case, state, project="ALPHA")
            self.expect_ok(self.parsed(case, case.run(["apply", "--profile", str(alpha)]))[0])
            beta = self.profile(case, state, project="BETA")
            managed = state.joinpath(*MANAGED.split("/"))
            blob = managed.read_bytes() + b"\n# upgraded-bytes\n"
            managed.write_bytes(blob)
            manifest_path = state / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["files"][MANAGED] = hashlib.sha256(blob).hexdigest()
            manifest_path.write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            self._expect_same_project(case, state, beta, "ALPHA")

    def test_undo_reports_an_unmanaged_empty_directory(self):
        case = self.begin()
        state = case.root / "state"
        path = self.profile(case, state)
        first, _stdout, _stderr = self.parsed(
            case, case.run(["apply", "--profile", str(path)])
        )
        self.expect_ok(first)
        empty = state / "unmanaged"
        empty.mkdir()
        payload, _stdout, _stderr = self.parsed(
            case, case.run(["undo", "--profile", str(path)])
        )
        self.expect_ok(payload)
        self.assertTrue(empty.is_dir())
        self.assertIn("unmanaged", payload["kept"])
        self.assertTrue((state / "manifest.json").is_file())
        again, _stdout, _stderr = self.parsed(
            case, case.run(["undo", "--profile", str(path)])
        )
        self.expect_ok(again)
        self.assertIn("unmanaged", again["kept"])
        self.assertTrue(empty.is_dir())
        self.assertTrue((state / "manifest.json").is_file())

    def _acl_module(self):
        module = getattr(self, "_acl_mod", None)
        if module is not None:
            return module
        path = ROOT / "deploy" / "_windows_acl.py"
        spec = importlib.util.spec_from_file_location("cf_acl_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self._acl_mod = module
        return module

    def _owner_only(self, path):
        # Read the DACL back. restricted() is the behaviour under test.
        # Administrators and SYSTEM stay acceptable for an elevated token.
        import ctypes
        from ctypes import wintypes

        module = self._acl_module()
        world = {"S-1-1-0", "S-1-5-11", "S-1-5-32-545"}
        safe = {
            "S-1-5-32-544",
            "S-1-5-18",
            module.account_sid(),
            module.default_owner(),
        }
        kernel, security, dacl, descriptor = module._dacl(Path(path))
        try:
            if not dacl:
                return False
            query = security.GetSecurityDescriptorControl
            query.argtypes = (
                ctypes.c_void_p,
                ctypes.POINTER(wintypes.WORD),
                ctypes.POINTER(wintypes.DWORD),
            )
            query.restype = wintypes.BOOL
            control, revision = wintypes.WORD(), wintypes.DWORD()
            if not query(descriptor, ctypes.byref(control), ctypes.byref(revision)):
                return False
            if not control.value & 0x1000:
                return False
            count = module._Acl.from_address(dacl.value).count
            allows = 0
            for index in range(count):
                kind, _flags, mask, sid = module._ace(security, dacl, index)
                if kind != 0 or not mask:
                    continue
                allows += 1
                if sid in world or sid not in safe:
                    return False
            return allows > 0
        finally:
            kernel.LocalFree(descriptor)

    def _grant_world(self, path, args):
        proc = subprocess.run(
            ["icacls", str(path), *args],
            capture_output=True,
            timeout=30,
            creationflags=HIDDEN,
        )
        self.assertEqual(proc.returncode, 0, " ".join(args))

    def _assert_owner_only_tree(self, state):
        manifest = json.loads((state / "manifest.json").read_text(encoding="utf-8"))
        self.assertIs(manifest["privacy"]["restricted"], True)
        for found in (state, *state.rglob("*")):
            self.assertTrue(self._owner_only(found), found.relative_to(state))

    def test_windows_world_read_is_removed_before_success(self):
        if os.name != "nt":
            self.skipTest("Windows access lists")
        with self.subTest(kind="existing-empty"):
            case = self.begin()
            state = case.root / "state"
            state.mkdir()
            self._grant_world(
                state, ["/grant:r", "*S-1-1-0:(OI)(CI)RX"]
            )
            self.assertFalse(self._owner_only(state))
            path = self.profile(case, state)
            payload, _stdout, _stderr = self.parsed(
                case, case.run(["apply", "--profile", str(path)])
            )
            self.expect_ok(payload)
            self._assert_owner_only_tree(state)
            checked, _stdout, _stderr = self.parsed(
                case, case.run(["doctor", "--profile", str(path), "--local"])
            )
            self.expect_ok(checked)
            self.assertEqual(checked["checks"]["privacy"]["status"], "ok")
        with self.subTest(kind="reapply"):
            case = self.begin()
            state = case.root / "state"
            path = self.profile(case, state)
            first, _stdout, _stderr = self.parsed(
                case, case.run(["apply", "--profile", str(path)])
            )
            self.expect_ok(first)
            self._grant_world(state, ["/grant", "*S-1-1-0:(OI)(CI)RX"])
            self.assertFalse(self._owner_only(state))
            second, _stdout, _stderr = self.parsed(
                case, case.run(["apply", "--profile", str(path)])
            )
            self.expect_ok(second)
            self._assert_owner_only_tree(state)
            checked, _stdout, _stderr = self.parsed(
                case, case.run(["doctor", "--profile", str(path), "--local"])
            )
            self.expect_ok(checked)
            self.assertEqual(checked["checks"]["privacy"]["status"], "ok")
        with self.subTest(kind="drift"):
            case = self.begin()
            state = case.root / "state"
            path = self.profile(case, state)
            first, _stdout, _stderr = self.parsed(
                case, case.run(["apply", "--profile", str(path)])
            )
            self.expect_ok(first)
            self._grant_world(state, ["/grant", "*S-1-1-0:(OI)(CI)RX"])
            checked, stdout, stderr = self.parsed(
                case, case.run(["doctor", "--profile", str(path), "--local"])
            )
            self.assertEqual(checked["command"], "doctor")
            self.assertEqual(checked["checks"]["privacy"]["status"], "fail")
            self.assertEqual(checked["status"], "fail")
            self.assertEqual((state / MANAGED).read_bytes(), CORE.read_bytes())
            self.assert_closed(stdout + stderr, state, [ROOT, case.bus, case.home, path])


if __name__ == "__main__":
    unittest.main(verbosity=1)
