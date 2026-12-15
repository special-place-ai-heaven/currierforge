"""Keep one disposable TLS identity for one OS account. The private key is never written unencrypted."""

from contextlib import ExitStack, contextmanager, suppress
import hashlib
import os
from pathlib import Path
import re
import secrets
import ssl
import sys


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CERTIFICATE = "certificate.pem"
KEY = "key.pem"
PROTECTED = "passphrase.protected"
_FILES = (CERTIFICATE, KEY, PROTECTED)
_MAX_BYTES = 65_536
_KEY_PEM = re.compile(
    rb"\s*-----BEGIN ENCRYPTED PRIVATE KEY-----[A-Za-z0-9+/=\s]+-----END ENCRYPTED PRIVATE KEY-----\s*")
_NO_PROMPT = 1


class IdentityError(Exception):
    """Fixed identity error code suitable for returning to a caller."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def new_passphrase():
    return secrets.token_urlsafe(32)


def store(directory, *, certificate, key, passphrase):
    """Save an identity whose key is already encrypted, and prove that it loads before returning."""
    if (type(certificate) is not bytes or not 0 < len(certificate) <= _MAX_BYTES
            or b"-----BEGIN CERTIFICATE-----" not in certificate or b"PRIVATE KEY" in certificate
            or type(key) is not bytes or len(key) > _MAX_BYTES or _KEY_PEM.fullmatch(key) is None
            or type(passphrase) is not str or not 32 <= len(passphrase) <= 1000
            or not passphrase.isascii() or not passphrase.isprintable()):
        raise IdentityError("invalid")
    try:
        with _directory(directory, create=True) as (base, check):
            if any(os.path.lexists(base / name) for name in _FILES):
                raise IdentityError("exists")
            protected = _protect(passphrase.encode("ascii"), _binding(directory, certificate, key))
            written = []
            try:
                for name, data in ((CERTIFICATE, certificate), (KEY, key), (PROTECTED, protected)):
                    _write_new(base / name, data)
                    written.append(name)
                _load(directory, base, check, ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
            except BaseException:
                for name in written:
                    with suppress(OSError):
                        os.unlink(base / name)
                raise
    except (ssl.SSLError, TypeError, ValueError):
        raise IdentityError("invalid") from None
    except FileExistsError:
        raise IdentityError("exists") from None
    except OSError:
        raise IdentityError("refused") from None


def load(directory, context):
    """Load the identity into an SSL context, or refuse. Discard the context after an error."""
    try:
        with _directory(directory, create=False) as (base, check):
            _load(directory, base, check, context)
    except (OSError, TypeError, ValueError):
        raise IdentityError("refused") from None


def _load(directory, base, check, context):
    for name in _FILES:
        check(name)
    certificate, key, protected = (_read(base / name) for name in _FILES)
    if _KEY_PEM.fullmatch(key) is None:
        raise ValueError("the key is not encrypted")
    passphrase = _unprotect(protected, _binding(directory, certificate, key))
    asked = []

    def answer():
        asked.append(True)
        return passphrase

    context.load_cert_chain(base / CERTIFICATE, base / KEY, answer)
    if not asked:
        raise ValueError("the key opened without its passphrase")


def _binding(directory, certificate, key):
    parts = (os.fsencode(os.path.normcase(directory)), certificate, key)
    return hashlib.sha256(b"currierforge-k0-1\0" + b"".join(hashlib.sha256(part).digest() for part in parts)).digest()


def _read(path):
    with open(path, "rb") as stream:
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("the identity file is too large")
    return data


def _write_new(path, data):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        with open(fd, "wb") as stream:
            if os.name != "nt":
                os.fchmod(fd, 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(fd)
    except BaseException:
        with suppress(OSError):
            os.unlink(path)
        raise


@contextmanager
def _directory(path, *, create):
    """Yield the checked private directory and a check for one file in it."""
    path = os.fsdecode(path)
    if "\0" in path or not os.path.isabs(path) or os.path.normpath(path) != path:
        raise ValueError("use a plain absolute directory path")
    if not create:
        os.lstat(path)
    with ExitStack() as handles:
        yield (_windows_directory if os.name == "nt" else _linux_directory)(path, handles)


def _linux_directory(path, handles):
    if not sys.platform.startswith("linux"):
        raise PermissionError("no verified protector for this system")
    from _relay_store import _linux_directory as open_private, _linux_regular

    owner = os.geteuid()
    directory = open_private(Path(path), owner)
    handles.callback(os.close, directory)
    return Path(f"/proc/self/fd/{directory}"), lambda name: os.close(_linux_regular(directory, name, owner))


def _windows_directory(path, handles):
    import ctypes

    import _relay_store_windows as native

    drive, tail = os.path.splitdrive(path)
    parts = tail.split("\\")[1:]
    if not re.fullmatch(r"[a-zA-Z]:", drive) or not all(parts) or any(
        part.endswith((" ", ".")) or re.search(r'[<>:"|?*\x00-\x1f]', part)
        or native._RESERVED.fullmatch(part.split(".", 1)[0].rstrip())
        for part in parts
    ):
        raise ValueError("use a literal local NTFS directory path")
    root = Path(drive + "\\")
    filesystem = ctypes.create_unicode_buffer(32)
    if (native._drive_type(str(root)) != 3
            or not native._volume(str(root), None, 0, None, None, None, filesystem, len(filesystem))
            or filesystem.value != "NTFS"):
        raise PermissionError("the identity needs a local fixed NTFS disk")
    sid = native._account_sid()
    ancestor = root
    native._check_ancestor(ancestor, sid, handles)
    for part in parts[:-1]:
        ancestor /= part
        native._check_ancestor(ancestor, sid, handles)
    base = ancestor / parts[-1]
    if not os.path.lexists(base):
        with native._attributes(sid, directory=True) as attributes:
            if not native._create_directory(str(base), ctypes.byref(attributes)):
                raise ctypes.WinError(ctypes.get_last_error())
    native._hold_directory(base, handles)
    native._check_private(base, sid, directory=True)
    return base, lambda name: native._check_private(base / name, sid, directory=False)


def _posix_header(binding):
    return b"k0-posix-1 %d %s\n" % (os.geteuid(), binding.hex().encode("ascii"))


def _protect(secret, binding):
    if os.name == "nt":
        return _dpapi("CryptProtectData", secret, binding)
    return _posix_header(binding) + secret


def _unprotect(protected, binding):
    if os.name == "nt":
        return _dpapi("CryptUnprotectData", protected, binding)
    header = _posix_header(binding)
    if not protected.startswith(header):
        raise ValueError("the passphrase belongs to another account, directory, certificate or key")
    return protected[len(header):]


def _dpapi(name, data, binding):
    """Call Windows data protection for the current user, without any prompt."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = (("size", wintypes.DWORD), ("data", ctypes.c_void_p))

    blob = ctypes.POINTER(Blob)
    call = getattr(ctypes.WinDLL("crypt32", use_last_error=True), name)
    call.argtypes = (blob, ctypes.c_void_p, blob, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob)
    call.restype = wintypes.BOOL
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = ctypes.c_void_p
    buffers = [ctypes.create_string_buffer(value, len(value)) for value in (data, binding)]
    source, entropy = (Blob(len(buffer), ctypes.addressof(buffer)) for buffer in buffers)
    result = Blob()
    if not call(ctypes.byref(source), None, ctypes.byref(entropy), None, None, _NO_PROMPT, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(result.data, 0, result.size)
        free(result.data)
