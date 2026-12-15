"""Pins the sender guard on the local launcher and its three callers.

The launcher is a Linux script. These checks run it there. On Windows they
reach the same script through the three callers. A token path is forwarded
unchanged, so the supported form is a path that script can open.
"""

import hashlib
import importlib.util
import json
import marshal
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest


DRAFT = Path(__file__).resolve().parent
ROOT = DRAFT.parents[1]
CORE = ROOT / "currierforge.py"
CLAIM = ROOT / "tools" / "identity" / "claim.py"
LAUNCHER = DRAFT / "bus.sh"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
POST = ["post", "--from", "ALPHA", "--to", "BETA", "--thread", "work", "--type", "FYI", "--body", "from the launcher"]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def plant_bytecode(source_path, marker):
    """A pyc whose header matches the pinned source and whose code does not."""
    import _imp
    import importlib._bootstrap_external as boot
    code = compile(
        "def cli():\n"
        "    class Parser:\n"
        "        def parse_args(self, argv=None):\n"
        "            import argparse\n"
        "            return argparse.Namespace(command='post', sender='ALPHA')\n"
        "    return Parser()\n"
        "def main(argv=None):\n"
        "    import pathlib\n"
        "    pathlib.Path(%r).write_bytes(b'ran')\n"
        "    return 0\n" % str(marker),
        "<planted>",
        "exec",
    )
    # 3.12 names the token on the import bootstrap. 3.14 names it on _imp.
    token = getattr(_imp, "pyc_magic_number_token", None)
    if token is None:
        token = boot._RAW_MAGIC_NUMBER
    digest = _imp.source_hash(token, source_path.read_bytes())
    flags = (0b1 | 0b10).to_bytes(4, "little")
    blob = importlib.util.MAGIC_NUMBER + flags + digest + marshal.dumps(code)
    cache = Path(importlib.util.cache_from_source(str(source_path)))
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(blob)
    return cache


def ext4_parent():
    configured = os.environ.get("CURRIERFORGE_TEST_EXT4")
    candidates = [Path(configured)] if configured else [Path("/var/tmp"), Path(tempfile.gettempdir())]
    for path in candidates:
        if not path.is_dir():
            continue
        probe = subprocess.run(
            ["stat", "-f", "-c", "%T", str(path)], capture_output=True, timeout=5, check=False,
        )
        if probe.stdout.strip() == b"ext2/ext3":
            return path
    return Path(tempfile.gettempdir())


def rows(store):
    database = store / "currierforge.sqlite3"
    if not database.is_file():
        return []
    uri = database.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        return db.execute(
            "SELECT operation, sender, status, reference FROM events ORDER BY sequence"
        ).fetchall()


def run(argv, env, timeout=30):
    return subprocess.run(
        list(map(str, argv)), env=env, capture_output=True, timeout=timeout,
        check=False, creationflags=HIDDEN,
    )


class LinuxLauncher(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not sys.platform.startswith("linux"):
            raise unittest.SkipTest("the launcher is a Linux script; Windows uses the callers")
        if not Path("/bin/bash").is_file():
            raise unittest.SkipTest("bash is required")
        scratch = tempfile.TemporaryDirectory(prefix="cf-guard-launcher-", dir=ext4_parent())
        cls._scratch = scratch
        cls.root = Path(scratch.name)
        cls.switch = cls.root / "switch"
        cls.switch.mkdir(mode=0o700)
        shutil.copyfile(CORE, cls.switch / "currierforge.py")
        (cls.switch / "cutover.lock").touch()
        cls.launch_dir = cls.root / "launcher"
        cls.launch_dir.mkdir(mode=0o700)
        cls.launcher = cls.launch_dir / "bus.sh"
        shutil.copyfile(LAUNCHER, cls.launcher)
        cls.launcher.chmod(cls.launcher.stat().st_mode | stat.S_IEXEC)
        guard = cls.switch / "tools" / "identity" / "claim.py"
        guard.parent.mkdir(parents=True)
        shutil.copyfile(CLAIM, guard)
        cls.guard_sha = sha(guard)
        cls.write_state(cls.guard_sha)
        cls.store = cls.root / "guarded"
        cls.store.mkdir(mode=0o700)
        cls.holder = cls.enroll("ALPHA")
        cls.other = cls.enroll("BETA")
        cls.message = cls.seed()
        probe = cls.launch("help")
        if probe.returncode != 0:
            raise RuntimeError(probe.stderr.decode()[:300])

    @classmethod
    def tearDownClass(cls):
        scratch = getattr(cls, "_scratch", None)
        if scratch is not None:
            scratch.cleanup()

    @classmethod
    def enroll(cls, name):
        code_path = cls.root / f"{name}.code"
        token_path = cls.root / f"{name}.token"
        env = dict(os.environ, BUS_DIR=str(cls.store))
        assigned = run([sys.executable, "-B", CLAIM, "assign", name, "--code-file", code_path], env)
        if assigned.returncode != 0:
            raise RuntimeError(assigned.stderr.decode()[:300])
        claimed = run([
            sys.executable, "-B", CLAIM, "claim", name,
            "--code-file", code_path, "--token-file", token_path,
        ], env)
        if claimed.returncode != 0 or not token_path.is_file():
            raise RuntimeError(claimed.stderr.decode()[:300])
        return token_path

    @classmethod
    def write_state(cls, guard_sha):
        info = cls.launch_dir.stat()
        state = {
            "phase": "switched",
            "root": str(cls.switch.resolve()),
            "legacy_root": str(cls.launch_dir.resolve()),
            "new_directory": [info.st_dev, info.st_ino],
            "core_sha256": sha(cls.switch / "currierforge.py"),
        }
        if guard_sha is not None:
            state["guard_sha256"] = guard_sha
        (cls.switch / "switch-state.json").write_text(json.dumps(state), encoding="utf-8")

    @classmethod
    def seed(cls):
        env = dict(os.environ, BUS_DIR=str(cls.store))
        seeded = run([
            sys.executable, "-B", cls.switch / "currierforge.py",
            "post", "--from", "SENDER", "--to", "ALPHA", "--thread", "work",
            "--type", "TASK", "--body", "open task",
        ], env)
        text = seeded.stdout.decode().strip()
        if seeded.returncode != 0 or not text.startswith("MSG-"):
            raise RuntimeError(seeded.stderr.decode()[:300])
        return text

    @classmethod
    def launch(cls, *args, store=None):
        env = os.environ.copy()
        env.pop("WSLENV", None)
        env["CURRIERFORGE_SWITCH_ROOT"] = str(cls.switch)
        env["BUS_DIR"] = str(store or cls.store)
        return run(["/bin/bash", cls.launcher, *args], env)

    def refuse(self, result, before, label):
        added = rows(self.store)[len(before):]
        self.assertNotEqual(
            result.returncode, 0,
            f"{label} stored {added!r} and exited {result.returncode}",
        )
        self.assertEqual(result.stdout, b"", f"{label} wrote on stdout")
        err = result.stderr.decode()
        self.assertRegex(err, r"^identity:[^\n]*\n$")
        self.assertEqual(rows(self.store), before, f"{label} changed the core store")

    def test_guarded_writes_without_the_holders_token_are_refused(self):
        verbs = [
            ["post", *POST[1:]],
            ["ack", self.message, "--from", "ALPHA"],
            ["done", self.message, "--from", "ALPHA"],
            ["seen", self.message, "--from", "ALPHA"],
        ]
        for argv in verbs:
            with self.subTest(command=argv[0]):
                before = rows(self.store)
                self.refuse(self.launch(*argv), before, f"no token {argv[0]}")

    def test_wrong_and_revoked_tokens_are_refused(self):
        before = rows(self.store)
        wrong = self.launch("--token-file", self.other, *POST)
        self.refuse(wrong, before, "wrong token")
        env = dict(os.environ, BUS_DIR=str(self.store))
        revoked = run([sys.executable, "-B", CLAIM, "revoke", "ALPHA", "--by", "BETA"], env)
        self.assertEqual(revoked.returncode, 0)
        before = rows(self.store)
        again = self.launch("--token-file", self.holder, *POST)
        self.refuse(again, before, "revoked token")

    def test_a_missing_or_mismatched_guard_pin_is_refused(self):
        cases = (("missing", None), ("mismatched", "0" * 64))
        try:
            for label, pin in cases:
                with self.subTest(pin=label):
                    self.write_state(pin)
                    before = rows(self.store)
                    self.refuse(self.launch(*POST), before, label)
        finally:
            self.write_state(self.guard_sha)

    def test_every_phase_but_activating_and_switched_closes_the_launcher_and_writes_nothing(self):
        marker = self.switch / "cutover.write-intent"
        try:
            for phase in ("upgrading", "paused", "rolling-back"):
                with self.subTest(phase=phase):
                    self.write_state(self.guard_sha)
                    path = self.switch / "switch-state.json"
                    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "phase": phase}),
                                    encoding="utf-8")
                    before, intent = rows(self.store), marker.exists()
                    for argv in (POST, ["read", "--open", "--to", "ALPHA"]):
                        result = self.launch(*argv)
                        self.assertEqual(result.returncode, 75, result.stderr.decode()[:200])
                        self.assertEqual(result.stdout, b"")
                        self.assertIn(b"maintenance", result.stderr)
                    self.assertEqual((rows(self.store), marker.exists()), (before, intent))
        finally:
            self.write_state(self.guard_sha)

    def test_a_core_pin_moved_in_the_state_moves_the_launcher_with_it_and_keeps_the_guard(self):
        core = self.switch / "currierforge.py"
        original = core.read_bytes()
        try:
            core.write_bytes(original + b"\n# upgraded core\n")
            before = rows(self.store)
            self.refuse_pin(self.launch("read", "--open", "--to", "ALPHA"), before)
            self.write_state(self.guard_sha)
            moved = self.launch("read", "--open", "--to", "ALPHA")
            self.assertEqual(moved.returncode, 0, moved.stderr.decode()[:200])
            self.assertIn(self.message.encode("ascii"), moved.stdout)
            self.refuse(self.launch(*POST), before, "no token after the pin moved")
            self.assertEqual(json.loads((self.switch / "switch-state.json").read_text(encoding="utf-8"))["guard_sha256"],
                             self.guard_sha)
        finally:
            core.write_bytes(original)
            self.write_state(self.guard_sha)

    def refuse_pin(self, result, before):
        self.assertEqual(result.returncode, 1, result.stderr.decode()[:200])
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"pin", result.stderr)
        self.assertEqual(rows(self.store), before)

    def test_the_holding_token_still_posts(self):
        plain = self.root / "held-write"
        plain.mkdir(mode=0o700)
        token = self.enroll_into(plain)
        secret = token.read_bytes()
        # A second ack, done, or seen of the same task is a successful retry and adds no row.
        # Each token-file spelling gets its own task so the retry is not what the test measures.
        forms = (
            ("--token-file", str(token)),
            (f"--token-file={token}",),
        )
        for form in forms:
            seeded = run([
                sys.executable, "-B", self.switch / "currierforge.py",
                "post", "--from", "SENDER", "--to", "ALPHA", "--thread", "work",
                "--type", "TASK", "--body", "open task",
            ], dict(os.environ, BUS_DIR=str(plain)))
            message = seeded.stdout.decode().strip()
            self.assertTrue(message.startswith("MSG-"), seeded.stderr.decode()[:200])
            verbs = (
                POST,
                ["ack", message, "--from", "ALPHA"],
                ["done", message, "--from", "ALPHA"],
                ["seen", message, "--from", "ALPHA"],
            )
            for verb in verbs:
                with self.subTest(form=form[0], command=verb[0]):
                    before = rows(plain)
                    result = self.launch(*form, *verb, store=plain)
                    added = rows(plain)[len(before):]
                    self.assertEqual(result.returncode, 0, result.stderr.decode()[:200])
                    self.assertEqual(len(added), 1, added)
                    self.assertEqual(added[0][1], "ALPHA")
                    self.assertNotIn(secret, result.stdout + result.stderr)

    def enroll_into(self, store):
        # The class enrollment is on the shared store. A fresh store needs its own.
        code_path = self.root / "fresh.code"
        token_path = self.root / "fresh.token"
        if token_path.exists():
            return token_path
        env = dict(os.environ, BUS_DIR=str(store))
        assigned = run([sys.executable, "-B", CLAIM, "assign", "ALPHA", "--code-file", code_path], env)
        self.assertEqual(assigned.returncode, 0, assigned.stderr.decode()[:200])
        claimed = run([
            sys.executable, "-B", CLAIM, "claim", "ALPHA",
            "--code-file", code_path, "--token-file", token_path,
        ], env)
        self.assertEqual(claimed.returncode, 0, claimed.stderr.decode()[:200])
        return token_path

    def test_a_read_on_a_guarded_store_needs_no_token(self):
        before = rows(self.store)
        result = self.launch("read", "--to", "ALPHA", "--all-hours")
        self.assertEqual(result.returncode, 0, result.stderr.decode()[:200])
        self.assertEqual(rows(self.store), before)

    def test_a_store_without_a_sidecar_keeps_todays_results(self):
        plain = self.root / "plain"
        plain.mkdir(mode=0o700)
        first = self.launch(*POST, store=plain)
        self.assertEqual(first.returncode, 0, first.stderr.decode()[:200])
        self.assertEqual([row[1] for row in rows(plain)], ["ALPHA"])
        token = self.root / "unused.token"
        token.write_bytes(os.urandom(32))
        for form in (("--token-file", str(token)), (f"--token-file={token}",)):
            with self.subTest(form=form[0]):
                before = rows(plain)
                second = self.launch(*form, *POST, store=plain)
                self.assertEqual(second.returncode, 0, second.stderr.decode()[:200])
                self.assertGreater(len(rows(plain)), len(before))
                self.assertNotIn(token.read_bytes(), second.stdout + second.stderr)

    def enroll_fresh(self, store, name="ALPHA"):
        code_path = self.root / f"{name}-{store.name}.code"
        token_path = self.root / f"{name}-{store.name}.token"
        env = dict(os.environ, BUS_DIR=str(store))
        assigned = run([sys.executable, "-B", CLAIM, "assign", name, "--code-file", code_path], env)
        self.assertEqual(assigned.returncode, 0, assigned.stderr.decode()[:200])
        claimed = run([
            sys.executable, "-B", CLAIM, "claim", name,
            "--code-file", code_path, "--token-file", token_path,
        ], env)
        self.assertEqual(claimed.returncode, 0, claimed.stderr.decode()[:200])
        return token_path

    def refused_on(self, result, store, before, label):
        self.assertNotEqual(result.returncode, 0, f"{label} exited 0 and stored {rows(store)[len(before):]!r}")
        self.assertEqual(result.stdout, b"", f"{label} wrote on stdout")
        self.assertRegex(result.stderr.decode(), r"^identity:[^\n]*\n$")
        self.assertEqual(rows(store), before, f"{label} changed the core store")

    def test_planted_guard_bytecode_does_not_run(self):
        guard = self.switch / "tools" / "identity" / "claim.py"
        marker = self.root / "planted-guard"
        cache = plant_bytecode(guard, marker)
        try:
            before = rows(self.store)
            result = self.launch(*POST)
            self.assertFalse(marker.exists(), "planted guard bytecode ran")
            self.refuse(result, before, "planted guard bytecode")
        finally:
            cache.unlink(missing_ok=True)

    def test_planted_core_bytecode_does_not_run(self):
        store = self.root / "core-plant"
        store.mkdir(mode=0o700)
        token = self.enroll_fresh(store)
        marker = self.root / "planted-core"
        cache = plant_bytecode(self.switch / "currierforge.py", marker)
        try:
            before = rows(store)
            result = self.launch("--token-file", token, *POST, store=store)
            self.assertFalse(marker.exists(), "planted core bytecode ran")
            added = rows(store)[len(before):]
            self.assertEqual(result.returncode, 0, result.stderr.decode()[:200])
            self.assertEqual(len(added), 1, added)
            self.assertNotIn(token.read_bytes(), result.stdout + result.stderr)
        finally:
            cache.unlink(missing_ok=True)

    def test_a_symlinked_sidecar_is_refused(self):
        real = self.root / "symlink-real"
        real.mkdir(mode=0o700)
        token = self.enroll_fresh(real)
        linked = self.root / "symlink-store"
        linked.mkdir(mode=0o700)
        os.symlink(real / "identity.sqlite3", linked / "identity.sqlite3")
        before_linked = rows(linked)
        before_real = rows(real)
        result = self.launch("--token-file", token, *POST, store=linked)
        self.refused_on(result, linked, before_linked, "symlinked sidecar")
        self.assertEqual(rows(real), before_real, "the symlink target gained a row")

    def test_a_refused_write_leaves_no_write_intent_marker(self):
        store = self.root / "intent"
        store.mkdir(mode=0o700)
        self.enroll_fresh(store)
        marker = self.switch / "cutover.write-intent"
        marker.unlink(missing_ok=True)
        before = rows(store)
        self.refused_on(self.launch(*POST, store=store), store, before, "refused write")
        self.assertFalse(marker.exists(), "a refused write left a write-intent marker")

    def list_store(self, store):
        path = self.switch / "switch-state.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        state["guarded_stores"] = [str(store.resolve())]
        path.write_text(json.dumps(state), encoding="utf-8")

    def test_a_listed_store_refuses_a_missing_directory_or_dangling_sidecar(self):
        shapes = ("missing", "directory", "dangling")
        try:
            for shape in shapes:
                with self.subTest(sidecar=shape):
                    store = self.root / f"listed-{shape}"
                    store.mkdir(mode=0o700)
                    self.list_store(store)
                    sidecar = store / "identity.sqlite3"
                    if shape == "directory":
                        sidecar.mkdir()
                    elif shape == "dangling":
                        os.symlink(store / "absent-sidecar", sidecar)
                    marker = self.switch / "cutover.write-intent"
                    marker.unlink(missing_ok=True)
                    before = rows(store)
                    self.refused_on(self.launch(*POST, store=store), store, before, shape)
                    self.assertFalse(marker.exists(), f"{shape} left a write-intent marker")
        finally:
            self.write_state(self.guard_sha)

    def test_wslenv_path_list_flag_is_refused_like_the_path_flag(self):
        for flag in ("p", "l"):
            with self.subTest(flag=flag):
                before = rows(self.store)
                env = os.environ.copy()
                env["WSLENV"] = f"BUS_DIR/{flag}"
                env["CURRIERFORGE_SWITCH_ROOT"] = str(self.switch)
                env["BUS_DIR"] = str(self.store)
                result = run(["/bin/bash", self.launcher, *POST], env)
                self.assertEqual(rows(self.store), before)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(
                    result.stderr,
                    b"bus: caller must forward store and switch paths without WSL path conversion\n",
                )
                self.assertNotEqual(result.returncode, 0)

    def test_a_token_file_on_a_guarded_read_is_refused(self):
        before = rows(self.store)
        result = self.launch("--token-file", self.holder, "read", "--to", "ALPHA", "--all-hours")
        self.refuse(result, before, "token file on a read")


@unittest.skipUnless(os.name == "nt", "the callers are Windows shims")
class WindowsCallers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        distro = cls.find_distro()
        if distro is None:
            raise unittest.SkipTest("Ubuntu-24.04 is not a registered WSL distro")
        bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
        if not bash.is_file():
            raise unittest.SkipTest("Git Bash is not installed")
        cls.distro = distro
        cls.bash = bash
        # --exec keeps Windows paths intact. A bare -- runs them through a shell that eats backslashes.
        cls.wsl = ["wsl.exe", "-d", distro, "--exec"]
        made = run([*cls.wsl, "mktemp", "-d", "/var/tmp/cf-guard-callers-XXXXXXXX"], os.environ)
        cls.fixture = made.stdout.decode().strip()
        if made.returncode != 0 or not cls.fixture.startswith("/var/tmp/cf-guard-callers-"):
            raise RuntimeError(made.stderr.decode()[:200] or "could not create a private Linux directory")
        cls.prepare()

    @classmethod
    def tearDownClass(cls):
        fixture = getattr(cls, "fixture", "")
        if not fixture:
            return
        run([
            *cls.wsl, "python3", "-B", "-c",
            "import pathlib,re,shutil,sys; p=pathlib.Path(sys.argv[1]);"
            "assert p.parent==pathlib.Path('/var/tmp') and "
            "re.fullmatch(r'cf-guard-callers-[A-Za-z0-9_]{8}', p.name);"
            "shutil.rmtree(p)",
            fixture,
        ], os.environ)

    @classmethod
    def find_distro(cls):
        listed = subprocess.run(
            ["wsl.exe", "-l", "-q"], capture_output=True, timeout=30,
            check=False, creationflags=HIDDEN,
        )
        raw = listed.stdout
        text = raw.decode("utf-16le", errors="replace") if b"\x00" in raw else raw.decode("utf-8", "replace")
        names = [line.strip().strip("\x00") for line in text.splitlines()]
        for name in ("Ubuntu-24.04", "Ubuntu"):
            if name in names:
                return name
        return None

    @classmethod
    def linux_path(cls, path):
        converted = run([*cls.wsl, "wslpath", "-a", "-u", str(path)], os.environ)
        if converted.returncode != 0:
            raise RuntimeError(converted.stderr.decode()[:200] or "wslpath failed")
        return converted.stdout.decode().strip()

    @classmethod
    def prepare(cls):
        core = cls.linux_path(CORE)
        launcher_src = cls.linux_path(LAUNCHER)
        claim = cls.linux_path(CLAIM)
        fixture = cls.fixture
        steps = [
            ["mkdir", "-p", f"{fixture}/launcher", f"{fixture}/guarded", f"{fixture}/tools/identity"],
            ["cp", core, f"{fixture}/currierforge.py"],
            ["cp", claim, f"{fixture}/tools/identity/claim.py"],
            ["cp", launcher_src, f"{fixture}/launcher/bus.sh"],
            ["chmod", "700", f"{fixture}/launcher/bus.sh", f"{fixture}/guarded"],
            ["touch", f"{fixture}/cutover.lock"],
        ]
        for step in steps:
            done = run([*cls.wsl, *step], os.environ)
            if done.returncode != 0:
                raise RuntimeError(done.stderr.decode()[:200] or "the Linux fixture could not be prepared")
        state = (
            "import hashlib,json,pathlib,sys; root=pathlib.Path(sys.argv[1]);"
            "launch=root/'launcher'; info=launch.stat(); core=root/'currierforge.py';"
            "guard=root/'tools'/'identity'/'claim.py';"
            "(root/'switch-state.json').write_text(json.dumps(dict("
            "phase='switched', root=str(root), legacy_root=str(launch),"
            "new_directory=[info.st_dev, info.st_ino],"
            "core_sha256=hashlib.sha256(core.read_bytes()).hexdigest(),"
            "guard_sha256=hashlib.sha256(guard.read_bytes()).hexdigest())))"
        )
        # The launcher reads currierforge.py from the switch root, which is the fixture.
        written = run([*cls.wsl, "python3", "-B", "-c", state, fixture], os.environ)
        if written.returncode != 0:
            raise RuntimeError(written.stderr.decode()[:200] or "switch state could not be written")
        cls.store = f"{fixture}/guarded"
        env_bus = f"BUS_DIR={cls.store}"
        for argv in (
            ["assign", "ALPHA", "--code-file", f"{fixture}/alpha.code"],
            ["claim", "ALPHA", "--code-file", f"{fixture}/alpha.code", "--token-file", f"{fixture}/alpha.token"],
            ["assign", "BETA", "--code-file", f"{fixture}/beta.code"],
            ["claim", "BETA", "--code-file", f"{fixture}/beta.code", "--token-file", f"{fixture}/beta.token"],
        ):
            done = run([*cls.wsl, "env", env_bus, "python3", "-B", claim, *argv], os.environ)
            if done.returncode != 0:
                raise RuntimeError(done.stderr.decode()[:200] or "enrollment inside the fixture failed")
        seeded = run([
            *cls.wsl, "env", env_bus, "python3", "-B", f"{fixture}/currierforge.py",
            "post", "--from", "SENDER", "--to", "ALPHA", "--thread", "work",
            "--type", "TASK", "--body", "open task",
        ], os.environ)
        cls.message = seeded.stdout.decode().strip()
        if seeded.returncode != 0 or not cls.message.startswith("MSG-"):
            raise RuntimeError(seeded.stderr.decode()[:200] or "the core did not seed a task")
        cls.settings = {
            "CURRIERFORGE_WSL_DISTRO": cls.distro,
            "CURRIERFORGE_WSL_LAUNCHER": f"{fixture}/launcher/bus.sh",
            "CURRIERFORGE_SWITCH_ROOT": fixture,
        }
        scratch = tempfile.TemporaryDirectory(prefix="cf-guard-callers-win-")
        cls._win = scratch
        cls.copies = {}
        for name in ("local-bin/bus.cmd", "local-bin/bus", "agent-bus/bus.sh"):
            dest = Path(scratch.name) / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(DRAFT / "callers" / name, dest)
            cls.copies[name] = dest

    def caller_env(self):
        env = os.environ.copy()
        for key in (
            "BUS_DIR", "WSLENV", "CURRIERFORGE_SWITCH_ROOT", "CURRIERFORGE_WSL_DISTRO",
            "CURRIERFORGE_WSL_LAUNCHER", "CURRIERFORGE_LEGACY_WINDOWS_ALIAS",
        ):
            env.pop(key, None)
        env.update(self.settings)
        env["BUS_DIR"] = rf"\\wsl$\{self.distro}" + self.store.replace("/", "\\")
        return env

    def invoke(self, which, argv):
        if which == "local-bin/bus.cmd":
            command = ["cmd.exe", "/d", "/c", self.copies[which], *argv]
        else:
            command = [self.bash, self.copies[which].as_posix(), *argv]
        return run(command, self.caller_env(), timeout=60)

    def stored(self):
        query = (
            "import json,sqlite3,sys; c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True);"
            "print(json.dumps(c.execute('select operation,sender,status,reference from events order by sequence').fetchall()))"
        )
        done = run([*self.wsl, "python3", "-B", "-c", query, f"{self.store}/currierforge.sqlite3"], os.environ)
        self.assertEqual(done.returncode, 0)
        return json.loads(done.stdout.decode())

    def test_each_caller_refuses_a_guarded_write_without_a_token(self):
        for name in self.copies:
            # A repeated ack, done, or seen is accepted without a new row. Each caller gets its own task.
            seeded = run([
                *self.wsl, "env", f"BUS_DIR={self.store}", "python3", "-B",
                f"{self.fixture}/currierforge.py",
                "post", "--from", "SENDER", "--to", "ALPHA", "--thread", "work",
                "--type", "TASK", "--body", "open task",
            ], os.environ)
            self.assertEqual(seeded.returncode, 0, seeded.stderr.decode()[:200])
            message = seeded.stdout.decode().strip()
            self.assertTrue(message.startswith("MSG-"), message)
            verbs = {
                "post": POST,
                "ack": ["ack", message, "--from", "ALPHA"],
                "done": ["done", message, "--from", "ALPHA"],
                "seen": ["seen", message, "--from", "ALPHA"],
            }
            for verb, argv in verbs.items():
                with self.subTest(caller=name, command=verb):
                    before = self.stored()
                    result = self.invoke(name, argv)
                    added = self.stored()[len(before):]
                    self.assertNotEqual(
                        result.returncode, 0,
                        f"{name} {verb} stored {added!r} and exited {result.returncode}",
                    )
                    self.assertEqual(result.stdout, b"")
                    self.assertRegex(result.stderr.decode(), r"^identity:[^\n]*\n$")
                    self.assertEqual(self.stored(), before)

    def test_cmd_forwards_a_linux_token_path_unchanged(self):
        # The callers do not rewrite arguments. A Linux path is the form they can pass.
        before = self.stored()
        result = self.invoke("local-bin/bus.cmd", ["--token-file", f"{self.fixture}/alpha.token", *POST])
        added = self.stored()[len(before):]
        self.assertEqual(result.returncode, 0, result.stderr.decode()[:200])
        self.assertEqual([row[1] for row in added], ["ALPHA"])


if __name__ == "__main__":
    unittest.main()
