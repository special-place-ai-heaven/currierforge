"""K0 regressions: a disposable TLS identity is protected for one OS account.

Run all tests with `python -B tools/k0/test_identity.py`. Two classes need a prepared store and run in CI:

    python -B tools/k0/test_identity.py provision STORE CERTIFICATE COPY
    K0_PERSISTED_STORE=STORE K0_PERSISTED_CERTIFICATE=CERTIFICATE python -B tools/k0/test_identity.py PersistedIdentity
    K0_FOREIGN_STORE=STORE K0_FOREIGN_COPY=COPY python -B tools/k0/test_identity.py OtherAccount

The last command runs under a second OS account. STORE may start with `~`. `provision` prints the store path
and leaves in COPY a copy of the stored files that every account can read. On Debian, WrongOwner runs as root.
"""

import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
from threading import Thread
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity  # noqa: E402

HIDE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SECONDS = 60
CHILD_COMMANDS = ("store", "load", "connect")
OPENSSL_CONFIG = """[req]
distinguished_name=dn
x509_extensions=ext
prompt=no
[dn]
CN=k0-disposable
[ext]
subjectAltName=DNS:localhost
basicConstraints=critical,CA:TRUE
"""
PLAIN_KEY_MARKERS = (b"BEGIN PRIVATE KEY", b"BEGIN EC PRIVATE KEY")


def find_openssl():
    found = shutil.which("openssl")
    if found:
        return found
    for root in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432")):
        for part in ("Git/mingw64/bin", "Git/usr/bin", "OpenSSL/bin", "OpenSSL-Win64/bin"):
            candidate = Path(root or "missing") / part / "openssl.exe"
            if candidate.is_file():
                return str(candidate)
    raise unittest.SkipTest("the openssl command is needed to make a disposable identity")


def openssl(work, *arguments, passphrase):
    process = subprocess.run(
        [find_openssl(), *arguments], cwd=work, input=passphrase.encode("ascii") + b"\n", capture_output=True,
        timeout=SECONDS, env=dict(os.environ, OPENSSL_CONF=str(work / "openssl.cnf")), creationflags=HIDE,
    )
    if process.returncode != 0:
        raise AssertionError(f"openssl {arguments[0]} failed")
    return process.stdout


def new_identity(work, kind=("EC", "ec_paramgen_curve:P-256")):
    """Make a disposable identity. The plaintext key exists only in memory and gives the search patterns."""
    work.mkdir(parents=True)
    (work / "openssl.cnf").write_text(OPENSSL_CONFIG, encoding="ascii")
    passphrase = secrets.token_hex(24)
    key = openssl(work, "genpkey", "-algorithm", kind[0], "-pkeyopt", kind[1],
                  "-aes-256-cbc", "-pass", "stdin", passphrase=passphrase)
    (work / "key.pem").write_bytes(key)
    certificate = openssl(work, "req", "-new", "-x509", "-config", "openssl.cnf", "-key", "key.pem",
                          "-passin", "stdin", "-days", "2", passphrase=passphrase)
    (work / "certificate.pem").write_bytes(certificate)
    key_needles = set()
    for form in ("PEM", "DER"):
        plain = openssl(work, "pkey", "-in", "key.pem", "-passin", "stdin", "-outform", form, passphrase=passphrase)
        if form == "PEM":
            key_needles.update(line.strip() for line in plain.splitlines() if line.strip() and b"-----" not in line)
        else:
            key_needles.add(plain)
        if form == "DER" and kind[0] == "EC":
            start = plain.index(b"\x02\x01\x01\x04\x20") + 5
            scalar = plain[start:start + 32]
            key_needles.update((scalar, scalar.hex().encode("ascii"), scalar.hex().upper().encode("ascii"),
                                base64.b64encode(scalar)))
    passphrase_needles = {passphrase.encode("ascii"), passphrase.encode("utf-16-le")}
    return dict(certificate=certificate, key=key, passphrase=passphrase, work=work,
                key_needles=sorted(key_needles), needles=sorted(key_needles | passphrase_needles))


def exposed(data, needles):
    return any(needle in data for needle in (*needles, *PLAIN_KEY_MARKERS))


def watch(needles):
    """Record each file that Python code writes. Check a file before Python code removes or renames it."""
    written, leaks, busy = set(), [], []

    def check(path):
        try:
            if os.path.isfile(path) and exposed(Path(os.fsdecode(path)).read_bytes(), needles):
                leaks.append(os.fsdecode(path))
        except OSError:
            pass

    def hook(event, arguments):
        if busy or event not in ("open", "os.remove", "os.rename", "shutil.rmtree"):
            return
        busy.append(event)
        try:
            target = arguments[0]
            if not isinstance(target, (str, bytes, os.PathLike)):
                return
            if event == "open":
                mode, flags = arguments[1], arguments[2]
                if (isinstance(mode, str) and set(mode) & set("wax+")) or (
                        isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
                    written.add(os.path.abspath(os.fsdecode(target)))
            elif event == "shutil.rmtree":
                for folder, _, names in os.walk(target):
                    for name in names:
                        check(os.path.join(folder, name))
            else:
                check(target)
        finally:
            busy.pop()

    sys.addaudithook(hook)
    return written, leaks, check


def child(command, directory, *rest):
    """Run one identity operation in this fresh process and report its outcome as one JSON line."""
    request = json.loads(sys.stdin.buffer.read())
    field = {name: base64.b64decode(value) for name, value in request.items() if name != "needles"}
    written, leaks, check = watch([base64.b64decode(value) for value in request["needles"]])
    outcome = {"result": "ok"}
    try:
        if command == "store":
            identity.store(Path(directory), certificate=field["certificate"], key=field["key"],
                           passphrase=field["passphrase"].decode("ascii"))
        else:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            identity.load(Path(directory), context)
            if command == "connect":
                context.load_verify_locations(cadata=field["server"].decode("ascii"))
                with socket.create_connection(("127.0.0.1", int(rest[0])), timeout=SECONDS) as plain:
                    with context.wrap_socket(plain, server_hostname="localhost") as secure:
                        secure.sendall(b"k0")
                        outcome["reply"] = secure.recv(2).decode("ascii")
    except identity.IdentityError as error:
        outcome = {"result": "refused", "message": str(error)}
    for path in sorted(written):
        check(path)
    print(json.dumps(dict(outcome, written=sorted(written), leaks=sorted(set(leaks)))))
    return 0


def provision(directory, certificate_file, copy=None):
    """Store a new disposable identity for this account and print where. Write its public certificate.

    `copy` receives the stored files, readable by every account, so that a second account can try them.
    """
    directory = Path(directory).expanduser()
    with tempfile.TemporaryDirectory(prefix="k0 provision ") as work:
        made = new_identity(Path(work) / "made")
        identity.store(directory, certificate=made["certificate"], key=made["key"], passphrase=made["passphrase"])
    Path(certificate_file).write_bytes(made["certificate"])
    if copy:
        shutil.copytree(directory, copy)
        for path in [Path(copy), *Path(copy).iterdir()]:
            path.chmod(0o755 if path.is_dir() else 0o644)
    print(directory)
    return 0


def passphrase_file(path):
    """On Debian the design keeps the passphrase readable in one file that only the account can open."""
    return os.name != "nt" and Path(path).name == identity.PROTECTED


class IdentityCase(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="k0 identity "))).resolve()
        self.temporary = self.work / "temporary"
        self.temporary.mkdir()
        self.store = self.work / "account" / "store"
        self.store.parent.mkdir()
        self.outputs = []

    def call_child(self, command, directory, *rest, needles=(), **fields):
        request = {name: base64.b64encode(value).decode("ascii") for name, value in fields.items()}
        request["needles"] = [base64.b64encode(value).decode("ascii") for value in needles]
        environment = dict(os.environ, TMP=str(self.temporary), TEMP=str(self.temporary), TMPDIR=str(self.temporary))
        process = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), command, str(directory), *map(str, rest)],
            input=json.dumps(request).encode("ascii"), capture_output=True, timeout=SECONDS, cwd=self.work,
            env=environment, creationflags=HIDE,
        )
        self.outputs.append(process.stdout + process.stderr)
        return process.returncode, json.loads(process.stdout.splitlines()[-1]) if process.stdout.strip() else {}

    def run_child(self, *arguments, **fields):
        code, outcome = self.call_child(*arguments, **fields)
        self.assertEqual(code, 0, "the identity operation ended with an unexpected error")
        return outcome

    def save(self, made, directory=None):
        return self.run_child("store", directory or self.store, needles=made["needles"],
                              certificate=made["certificate"], key=made["key"],
                              passphrase=made["passphrase"].encode("ascii"))

    @contextmanager
    def server(self, client_certificate):
        """Serve one mutual TLS connection with a separate identity. Collect the client certificate."""
        own = new_identity(self.work / f"server {len(self.outputs)}")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(own["work"] / "certificate.pem", own["work"] / "key.pem", password=own["passphrase"])
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cadata=client_certificate.decode("ascii"))
        peers = []

        def accept():
            try:
                connection, _ = listener.accept()
                connection.settimeout(SECONDS)
                with context.wrap_socket(connection, server_side=True) as secure:
                    peers.append(secure.getpeercert(binary_form=True))
                    if secure.recv(2) == b"k0":
                        secure.sendall(b"ok")
            except OSError as error:
                peers.append(error)

        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.settimeout(SECONDS)
            thread = Thread(target=accept, daemon=True)
            thread.start()
            try:
                yield listener.getsockname()[1], own["certificate"], peers
            finally:
                listener.close()
                thread.join(SECONDS)

    def assert_handshake(self, directory, certificate, needles=()):
        with self.server(certificate) as (port, server_certificate, peers):
            outcome = self.run_child("connect", directory, port, needles=needles, server=server_certificate)
        self.assertEqual((outcome["result"], outcome.get("reply")), ("ok", "ok"))
        self.assertEqual(peers, [ssl.PEM_cert_to_DER_cert(certificate.decode("ascii"))])
        return outcome

    def assert_refused(self, directory, needles=()):
        outcome = self.run_child("load", directory, needles=needles)
        self.assertEqual(outcome["result"], "refused", f"{Path(directory).name} was loaded")
        self.assertFalse(exposed(self.outputs[-1], needles), "a refusal revealed secret material")
        return outcome

    def files(self, *roots):
        return [path for root in roots for path in sorted(root.rglob("*")) if path.is_file()]

    def assert_no_secret_in_files(self, made, *roots):
        for path in self.files(*roots):
            with self.subTest(file=path.relative_to(self.work).as_posix()):
                needles = made["key_needles"] if passphrase_file(path) else made["needles"]
                self.assertFalse(exposed(path.read_bytes(), needles))


class SameAccount(IdentityCase):
    def setUp(self):
        super().setUp()
        self.made = new_identity(self.work / "made")

    def test_fresh_process_loads_the_stored_identity_and_completes_tls(self):
        self.assertEqual(self.save(self.made)["result"], "ok")
        for _ in range(2):
            self.assert_handshake(self.store, self.made["certificate"])
        other = new_identity(self.work / "other")
        with self.server(other["certificate"]) as (port, server_certificate, peers):
            code, outcome = self.call_child("connect", self.store, port, server=server_certificate)
        self.assertFalse(code == 0 and outcome.get("reply") == "ok",
                         "a server that trusts another identity accepted the stored one")
        self.assertNotIn(ssl.PEM_cert_to_DER_cert(self.made["certificate"].decode("ascii")), peers)

    def test_no_plaintext_key_or_passphrase_reaches_any_file(self):
        needles = self.made["needles"]
        outcomes = [self.save(self.made), self.assert_handshake(self.store, self.made["certificate"], needles)]
        for outcome in outcomes:
            self.assertEqual([path for path in outcome["leaks"] if not passphrase_file(path)], [])
        self.assertTrue(outcomes[0]["written"], "storing wrote no file that the check could observe")
        self.assertTrue(self.files(self.store))
        self.assert_no_secret_in_files(self.made, self.store, self.temporary)
        for output in self.outputs:
            self.assertFalse(exposed(output, needles), "an operation printed secret material")

    def test_file_from_another_identity_is_refused(self):
        self.save(self.made)
        elsewhere = self.work / "account" / "elsewhere"
        self.save(new_identity(self.work / "replaced"), elsewhere)
        for path in self.files(self.store):
            with self.subTest(swapped=path.name):
                original = path.read_bytes()
                path.write_bytes((elsewhere / path.relative_to(self.store)).read_bytes())
                try:
                    self.assert_refused(self.store, self.made["needles"])
                finally:
                    path.write_bytes(original)
        self.assert_handshake(self.store, self.made["certificate"])

    def test_copied_or_moved_store_directory_is_refused(self):
        self.save(self.made)
        needles = self.made["needles"]
        copy = self.work / "account" / "copy"
        shutil.copytree(self.store, copy)
        if os.name != "nt":
            for path in self.files(copy):
                path.chmod(0o600)
            copy.chmod(0o700)
        self.assert_refused(copy, needles)
        moved = self.work / "account" / "moved"
        self.store.rename(moved)
        try:
            self.assert_refused(moved, needles)
            self.assert_refused(self.store, needles)
        finally:
            moved.rename(self.store)
        self.assert_handshake(self.store, self.made["certificate"])

    def test_altered_or_missing_file_is_refused(self):
        self.save(self.made)
        aside = self.work / "aside"
        for path in self.files(self.store):
            original = path.read_bytes()
            changed = bytearray(original)
            changed[len(changed) // 2] ^= 1
            for name, content in (("altered", bytes(changed)), ("truncated", original[:len(original) // 2]),
                                  ("empty", b""), ("missing", None)):
                with self.subTest(file=path.name, change=name):
                    try:
                        if content is None:
                            path.rename(aside)
                        else:
                            path.write_bytes(content)
                        self.assert_refused(self.store, self.made["needles"])
                    finally:
                        if content is None:
                            aside.rename(path)
                        else:
                            path.write_bytes(original)
        self.assert_handshake(self.store, self.made["certificate"])

    def test_file_with_a_second_hard_link_is_refused(self):
        self.save(self.made)
        for path in self.files(self.store):
            with self.subTest(file=path.name):
                second = self.work / "account" / f"second name of {path.name}"
                os.link(path, second)
                try:
                    self.assert_refused(self.store, self.made["needles"])
                finally:
                    second.unlink()
        self.assert_handshake(self.store, self.made["certificate"])

    def test_directory_in_place_of_a_file_is_refused(self):
        self.save(self.made)
        aside = self.work / "aside"
        for path in self.files(self.store):
            with self.subTest(file=path.name):
                path.rename(aside)
                path.mkdir(mode=0o700)
                try:
                    self.assert_refused(self.store, self.made["needles"])
                finally:
                    path.rmdir()
                    aside.rename(path)
        self.assert_refused(self.files(self.store)[0], self.made["needles"])
        self.assert_handshake(self.store, self.made["certificate"])

    def test_damaged_rsa_key_is_refused_at_load(self):
        made = new_identity(self.work / "rsa", ("RSA", "rsa_keygen_bits:2048"))
        self.assertEqual(self.save(made)["result"], "ok")
        self.assert_handshake(self.store, made["certificate"])
        key = self.store / identity.KEY
        original = key.read_bytes()
        lines = original.splitlines(keepends=True)
        body = [index for index, line in enumerate(lines) if b"-----" not in line]
        for share in (0.1, 0.3, 0.5, 0.7, 0.9):
            with self.subTest(position=share):
                changed = list(lines)
                target = body[int(len(body) * share)]
                changed[target] = (b"B" if lines[target][:1] == b"A" else b"A") + lines[target][1:]
                key.write_bytes(b"".join(changed))
                try:
                    self.assert_refused(self.store, made["needles"])
                finally:
                    key.write_bytes(original)
        self.assert_handshake(self.store, made["certificate"])

    def test_reboot_check_stores_then_verifies_and_prints_no_secret(self):
        home = self.work / "home"
        home.mkdir()
        environment = dict(os.environ, HOME=str(home), USERPROFILE=str(home), TMP=str(self.temporary),
                           TEMP=str(self.temporary), TMPDIR=str(self.temporary),
                           PATH=os.pathsep.join((str(Path(find_openssl()).parent), os.environ.get("PATH", ""))))

        def check(command):
            process = subprocess.run([sys.executable, "-I", "-B", str(HERE / "reboot_check.py"), command],
                                     capture_output=True, timeout=2 * SECONDS, cwd=self.work, env=environment,
                                     stdin=subprocess.DEVNULL, creationflags=HIDE)
            output = process.stdout + process.stderr
            self.assertRegex(output, rb"\A(pass|refuse) boot \d{4}-\d\d-\d\dT\d\d:\d\dZ\r?\n\Z",
                             "the check printed more than its result and the boot time")
            return process.returncode, output.split()[0]

        for command in ("store", "verify", "verify"):
            with self.subTest(command=command):
                self.assertEqual(check(command), (0, b"pass"))
        kept = home / ".currierforge-k0-reboot-check"
        before = {path: path.read_bytes() for path in self.files(kept)}
        self.assertEqual(sorted(path.name for path in before), sorted(identity._FILES))
        for path, content in before.items():
            self.assertFalse(any(marker in content for marker in PLAIN_KEY_MARKERS), path.name)
        self.assertEqual(self.files(self.temporary), [])
        self.assertEqual(check("store"), (1, b"refuse"))
        self.assertEqual({path: path.read_bytes() for path in self.files(kept)}, before)
        key = kept / identity.KEY
        key.write_bytes(before[key][:len(before[key]) // 2])
        try:
            self.assertEqual(check("verify"), (1, b"refuse"))
        finally:
            key.write_bytes(before[key])
        self.assertEqual(check("verify"), (0, b"pass"))

    def test_storing_again_never_replaces_an_identity(self):
        self.save(self.made)
        before = {path: path.read_bytes() for path in self.files(self.store)}
        self.assertEqual(self.save(new_identity(self.work / "other"))["result"], "refused")
        self.assertEqual({path: path.read_bytes() for path in self.files(self.store)}, before)
        self.assert_handshake(self.store, self.made["certificate"])

    def test_wrong_passphrase_or_plaintext_key_is_never_stored(self):
        plain = openssl(self.made["work"], "pkey", "-in", "key.pem", "-passin", "stdin",
                        passphrase=self.made["passphrase"])
        good = dict(certificate=self.made["certificate"], key=self.made["key"],
                    passphrase=self.made["passphrase"].encode("ascii"))
        for name, changes in (("wrong passphrase", dict(passphrase=secrets.token_hex(24).encode("ascii"))),
                              ("plaintext key", dict(key=plain))):
            with self.subTest(case=name):
                outcome = self.run_child("store", self.store, needles=self.made["needles"], **(good | changes))
                self.assertEqual(outcome["result"], "refused")
                self.assertEqual(outcome["leaks"], [])
                self.assertEqual(self.files(self.work / "account"), [])
                self.assert_no_secret_in_files(self.made, self.temporary)


if os.name != "nt":
    class DebianFiles(IdentityCase):
        """Each way in which the owner-only directory and files can be wrong on Debian, one test each."""

        def setUp(self):
            super().setUp()
            self.made = new_identity(self.work / "made")
            self.save(self.made)

        def assert_refused_then_restored(self, path, modes, private):
            for mode in modes:
                with self.subTest(path=path.name, mode=oct(mode)):
                    path.chmod(mode)
                    try:
                        self.assert_refused(self.store, self.made["needles"])
                    finally:
                        path.chmod(private)
            self.assert_handshake(self.store, self.made["certificate"])

        def test_store_is_created_with_owner_only_modes(self):
            self.assertEqual(self.store.stat().st_mode & 0o7777, 0o700)
            for path in self.files(self.store):
                self.assertEqual((path.name, path.stat().st_mode & 0o7777), (path.name, 0o600))
                self.assertEqual((path.stat().st_uid, path.stat().st_nlink), (os.geteuid(), 1))

        def test_directory_with_group_or_world_access_is_refused(self):
            self.assert_refused_then_restored(self.store, (0o710, 0o750, 0o770, 0o701, 0o705, 0o707), 0o700)

        def test_directory_mode_other_than_0700_is_refused(self):
            self.assert_refused_then_restored(self.store, (0o500, 0o300), 0o700)

        def test_file_with_group_or_world_access_is_refused(self):
            for path in self.files(self.store):
                self.assert_refused_then_restored(path, (0o640, 0o620, 0o604, 0o602, 0o660, 0o606), 0o600)

        def test_file_mode_other_than_0600_is_refused(self):
            for path in self.files(self.store):
                self.assert_refused_then_restored(path, (0o400, 0o700), 0o600)

        def test_store_reached_through_a_link_is_refused(self):
            link = self.work / "account" / "link"
            link.symlink_to(self.store, target_is_directory=True)
            self.assert_refused(link, self.made["needles"])
            self.assert_handshake(self.store, self.made["certificate"])

        def test_symlinked_file_is_refused(self):
            for path in self.files(self.store):
                with self.subTest(file=path.name):
                    real = self.work / "account" / f"real {path.name}"
                    path.rename(real)
                    path.symlink_to(real)
                    try:
                        self.assert_refused(self.store, self.made["needles"])
                    finally:
                        path.unlink()
                        real.rename(path)
            self.assert_handshake(self.store, self.made["certificate"])

        def test_pipe_in_place_of_a_file_is_refused_without_waiting(self):
            aside = self.work / "aside"
            for path in self.files(self.store):
                with self.subTest(file=path.name):
                    path.rename(aside)
                    os.mkfifo(path, 0o600)
                    try:
                        self.assert_refused(self.store, self.made["needles"])
                    finally:
                        path.unlink()
                        aside.rename(path)
            self.assert_handshake(self.store, self.made["certificate"])

    class WrongOwner(IdentityCase):
        """Only root can give a file to another account. The CI container runs this class as root."""

        def test_directory_or_file_owned_by_another_account_is_refused(self):
            if os.geteuid() != 0:
                self.skipTest("changing an owner needs root; the second-account run covers this otherwise")
            made = new_identity(self.work / "made")
            self.save(made)
            self.assert_handshake(self.store, made["certificate"])
            for path in (self.store, *self.files(self.store)):
                with self.subTest(path=path.name):
                    os.chown(path, 65534, -1)
                    try:
                        self.assert_refused(self.store, made["needles"])
                    finally:
                        os.chown(path, 0, -1)
            self.assert_handshake(self.store, made["certificate"])


class PersistedIdentity(IdentityCase):
    """A store made by an earlier process, or before a container restart, still loads."""

    def test_identity_stored_earlier_still_loads_and_completes_tls(self):
        store, certificate = os.environ.get("K0_PERSISTED_STORE"), os.environ.get("K0_PERSISTED_CERTIFICATE")
        if not store or not certificate:
            self.skipTest("set K0_PERSISTED_STORE and K0_PERSISTED_CERTIFICATE to a provisioned store")
        self.assert_handshake(Path(store).expanduser(), Path(certificate).read_bytes())


class OtherAccount(IdentityCase):
    """Run under a second OS account against a store that the first account provisioned."""

    def test_store_of_another_account_is_refused_and_reveals_nothing(self):
        foreign = os.environ.get("K0_FOREIGN_STORE")
        if not foreign:
            self.skipTest("set K0_FOREIGN_STORE to a store that another OS account provisioned")
        own = new_identity(self.work / "made")
        self.assertEqual(self.save(own)["result"], "ok")
        self.assert_handshake(self.store, own["certificate"])
        self.assert_refused(Path(foreign))
        copy = os.environ.get("K0_FOREIGN_COPY")
        if not copy:
            self.skipTest("set K0_FOREIGN_COPY to a readable copy of the files in that store")
        copy = Path(copy)
        self.assertEqual(sorted(path.name for path in self.files(copy)), sorted(identity._FILES))
        self.assert_refused(copy)
        originals = {path: path.read_bytes() for path in self.files(self.store)}
        names = sorted(path.relative_to(self.store) for path in originals)
        for chosen in [*([name] for name in names), names]:
            with self.subTest(transplanted=[name.as_posix() for name in chosen]):
                try:
                    for name in chosen:
                        (self.store / name).write_bytes((copy / name).read_bytes())
                    self.assert_refused(self.store)
                finally:
                    for path, data in originals.items():
                        path.write_bytes(data)
        self.assert_handshake(self.store, own["certificate"])


if __name__ == "__main__":
    if sys.argv[1:2] == ["provision"]:
        sys.exit(provision(*sys.argv[2:]))
    if sys.argv[1:2] and sys.argv[1] in CHILD_COMMANDS:
        sys.exit(child(*sys.argv[1:]))
    unittest.main()
