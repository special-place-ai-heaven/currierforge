"""K0 regressions: a disposable TLS identity is protected for one OS account.

Run all tests with `python -B tools/k0/test_identity.py`. Two classes need a prepared store and run in CI:

    python -B tools/k0/test_identity.py provision STORE CERTIFICATE
    K0_PERSISTED_STORE=STORE K0_PERSISTED_CERTIFICATE=CERTIFICATE python -B tools/k0/test_identity.py PersistedIdentity
    K0_FOREIGN_STORE=STORE python -B tools/k0/test_identity.py OtherAccount

The last command runs under a second OS account.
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


def new_identity(work):
    """Make a disposable identity. The plaintext key exists only in memory and gives the search patterns."""
    work.mkdir(parents=True)
    (work / "openssl.cnf").write_text(OPENSSL_CONFIG, encoding="ascii")
    passphrase = secrets.token_hex(24)
    key = openssl(work, "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256",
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
            start = plain.index(b"\x02\x01\x01\x04\x20") + 5
            scalar = plain[start:start + 32]
            key_needles.update((plain, scalar, scalar.hex().encode("ascii"), scalar.hex().upper().encode("ascii"),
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


def provision(directory, certificate_file):
    """Store a new disposable identity for this account. Write only its public certificate beside it."""
    with tempfile.TemporaryDirectory(prefix="k0 provision ") as work:
        made = new_identity(Path(work) / "made")
        identity.store(Path(directory), certificate=made["certificate"], key=made["key"],
                       passphrase=made["passphrase"])
    Path(certificate_file).write_bytes(made["certificate"])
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

    @unittest.skipIf(os.name == "nt", "file modes protect the store on Debian only")
    def test_wider_mode_is_refused(self):
        self.save(self.made)
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o700)
        for path in self.files(self.store):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path.name)
        for path, private in [(self.store, 0o700), *((path, 0o600) for path in self.files(self.store))]:
            for wider in (private | 0o040, private | 0o004, private | 0o020):
                with self.subTest(path=path.name, mode=oct(wider)):
                    path.chmod(wider)
                    try:
                        self.assert_refused(self.store, self.made["needles"])
                    finally:
                        path.chmod(private)
        self.assert_handshake(self.store, self.made["certificate"])

    @unittest.skipIf(os.name == "nt", "a symbolic link to the store is a Debian check")
    def test_store_reached_through_a_link_is_refused(self):
        self.save(self.made)
        link = self.work / "account" / "link"
        link.symlink_to(self.store, target_is_directory=True)
        self.assert_refused(link, self.made["needles"])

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


class PersistedIdentity(IdentityCase):
    """A store made by an earlier process, or before a container restart, still loads."""

    def test_identity_stored_earlier_still_loads_and_completes_tls(self):
        store, certificate = os.environ.get("K0_PERSISTED_STORE"), os.environ.get("K0_PERSISTED_CERTIFICATE")
        if not store or not certificate:
            self.skipTest("set K0_PERSISTED_STORE and K0_PERSISTED_CERTIFICATE to a provisioned store")
        self.assert_handshake(Path(store), Path(certificate).read_bytes())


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
        copy = self.work / "account" / "copy of foreign store"
        try:
            shutil.copytree(foreign, copy)
        except OSError:
            return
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
