"""Store a throwaway identity now and prove after a reboot that it still works. Uses the openssl command."""

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import time


sys.path.insert(0, str(Path(__file__).resolve().parent))
from identity import CERTIFICATE, load, new_passphrase, store  # noqa: E402


DIRECTORY = Path.home() / ".currierforge-k0-reboot-check"
_PEM = re.compile(rb"-----BEGIN ([A-Z ]+)-----.+?-----END \1-----\s*", re.DOTALL)
_REQUEST = (
    "req", "-x509", "-newkey", "rsa:3072", "-sha256", "-days", "90",
    "-subj", "/CN=k0-reboot-check", "-addext", "subjectAltName=DNS:localhost",
    "-passout", "stdin", "-keyout", "-",
)


def boot_time():
    if os.name == "nt":
        import ctypes

        ticks = ctypes.WinDLL("kernel32").GetTickCount64
        ticks.restype = ctypes.c_ulonglong
        started = time.time() - ticks() / 1000
    else:
        lines = Path("/proc/stat").read_text(encoding="ascii").splitlines()
        started = int(next(line for line in lines if line.startswith("btime ")).split()[1])
    return datetime.fromtimestamp(started, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def find_openssl():
    """Return the full path of openssl from PATH. Refuse one from the current directory."""
    found = shutil.which("openssl.exe" if os.name == "nt" else "openssl")
    if found is None or not os.path.isabs(found) or os.path.samefile(os.path.dirname(found), os.curdir):
        raise FileNotFoundError("no openssl outside the current directory")
    return found


def create(directory):
    openssl = find_openssl()
    passphrase = new_passphrase()
    made = subprocess.run(
        (openssl, *_REQUEST), cwd=os.path.dirname(openssl), input=passphrase.encode("ascii") + b"\n",
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    blocks = {match[1]: match[0] for match in _PEM.finditer(made)}
    store(directory, certificate=blocks[b"CERTIFICATE"], key=blocks[b"ENCRYPTED PRIVATE KEY"],
          passphrase=passphrase)


def handshake(directory):
    """Complete one in-memory TLS handshake in which both sides must prove the stored key."""
    trusted = (directory / CERTIFICATE).read_text(encoding="ascii")
    client, server = (ssl.SSLContext(kind) for kind in (ssl.PROTOCOL_TLS_CLIENT, ssl.PROTOCOL_TLS_SERVER))
    server.verify_mode = ssl.CERT_REQUIRED
    for context in (client, server):
        context.load_verify_locations(cadata=trusted)
        load(directory, context)
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    waiting = [
        client.wrap_bio(to_client, to_server, server_hostname="localhost"),
        server.wrap_bio(to_server, to_client, server_side=True),
    ]
    for _ in range(10):
        for side in list(waiting):
            try:
                side.do_handshake()
            except ssl.SSLWantReadError:
                continue
            waiting.remove(side)
        if not waiting:
            return
    raise ssl.SSLError("the handshake did not finish")


def main(arguments):
    if arguments not in (["store"], ["verify"]):
        print("usage: reboot_check.py store|verify")
        return 2
    try:
        if arguments == ["store"]:
            create(DIRECTORY)
        handshake(DIRECTORY)
        result = "pass"
    except Exception:
        result = "refuse"
    print(f"{result} boot {boot_time()}")
    return 0 if result == "pass" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
