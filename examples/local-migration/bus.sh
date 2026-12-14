#!/usr/bin/env bash
# Staged forwarder for the existing WSL bus launcher path.
set -euo pipefail
exec /usr/bin/python3 -I -B -c "$(cat <<'PY'
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import types
from pathlib import Path

def native_path(value, *, argv_path=False):
    slashes = value.replace("\\", "/")
    # Git Bash can collapse the initial UNC pair before wsl.exe receives argv.
    if argv_path and value.startswith("\\") and re.match(r"/(?:wsl\$|wsl\.localhost|wsl)/", slashes, re.IGNORECASE):
        slashes = "/" + slashes
    unc = re.fullmatch(r"//(?:wsl\$|wsl\.localhost|wsl)/([^/]+)(/.*)", slashes, re.IGNORECASE)
    if unc:
        if unc[1].casefold() != os.environ.get("WSL_DISTRO_NAME", "").casefold():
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


READ_COMMANDS = {"read", "inbox", "fetch", "archive", "help", "-h", "--help"}


def take_token_file(argv):
    # Leading option only. Callers forward the path unchanged.
    if not argv:
        return None, argv
    if argv[0] == "--token-file":
        if len(argv) < 2 or argv[1].startswith("--"):
            raise ValueError("token file path is required")
        return native_path(argv[1], argv_path=True), argv[2:]
    if argv[0].startswith("--token-file="):
        value = argv[0].partition("=")[2]
        if value == "":
            raise ValueError("token file path is required")
        return native_path(value, argv_path=True), argv[1:]
    return None, argv


def identity_refusal(detail):
    print(f"identity: {detail}", file=sys.stderr)
    return 1


def pinned_module(source, name):
    module = types.ModuleType(name)
    exec(compile(source, f"<{name}>", "exec"), module.__dict__)
    return module


def run_guard(root, state, token_file, argv, core_source):
    guard_pin = state.get("guard_sha256")
    path = root / "tools" / "identity" / "claim.py"
    if not isinstance(guard_pin, str) or re.fullmatch(r"[0-9a-f]{64}", guard_pin) is None:
        return identity_refusal("guarded store has no guard pin")
    try:
        guard_source = path.read_bytes()
    except OSError:
        return identity_refusal("guard pin did not match")
    if hashlib.sha256(guard_source).hexdigest() != guard_pin:
        return identity_refusal("guard pin did not match")
    core = pinned_module(core_source, "pinned_currierforge")
    namespace = {"__name__": "pinned_claim", "__file__": str(path)}
    exec(compile(guard_source, "<pinned claim>", "exec"), namespace)
    namespace["_CORE"] = core
    namespace["_BEFORE_CORE"] = lambda: note_write_intent(root)
    claim_argv = ["run", "--", *argv]
    if token_file is not None:
        claim_argv = ["run", "--token-file", token_file, "--", *argv]
    return namespace["main"](claim_argv)


def sidecar_kind(store):
    path = Path(store) / "identity.sqlite3"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "error"
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if stat.S_ISREG(info.st_mode):
        return "file"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    return "other"


def store_keys(value):
    keys = {os.path.normpath(value)}
    try:
        keys.add(os.path.normpath(str(Path(value).resolve())))
    except OSError:
        pass
    return keys


def store_is_listed(state, native):
    stores = state.get("guarded_stores")
    if not isinstance(stores, list):
        return False
    wanted = store_keys(native)
    for item in stores:
        if isinstance(item, str) and store_keys(item) & wanted:
            return True
    return False


def remember_store(root, state, native):
    lock_fd = os.open(root / "guarded-stores.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(lock_fd, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        path = root / "switch-state.json"
        fresh = json.loads(path.read_bytes())
        if not isinstance(fresh, dict):
            raise ValueError("switch state could not record the guarded store")
        stores = fresh.get("guarded_stores")
        if not isinstance(stores, list):
            stores = []
        else:
            stores = [item for item in stores if isinstance(item, str)]
        if native in stores:
            state["guarded_stores"] = stores
            return
        stores.append(native)
        fresh["guarded_stores"] = stores
        blob = (json.dumps(fresh, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        fd, name = tempfile.mkstemp(prefix=".currierforge-", dir=root)
        try:
            os.write(fd, blob)
            os.fsync(fd)
            os.fchmod(fd, 0o600)
            os.close(fd)
            fd = None
            os.replace(name, path)
            name = None
        finally:
            if fd is not None:
                os.close(fd)
            if name is not None:
                os.unlink(name)
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        state["guarded_stores"] = stores
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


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
    launcher = Path(sys.argv.pop(1)).resolve(strict=True)
    legacy = str(launcher.parent)
    configured_root = os.environ.get("CURRIERFORGE_SWITCH_ROOT")
    if not configured_root:
        raise ValueError("CURRIERFORGE_SWITCH_ROOT is required")
    root = Path(native_path(configured_root))
    if not root.is_absolute():
        raise ValueError("switch root must be absolute")
    root = root.resolve(strict=True)
    for entry in os.environ.get("WSLENV", "").split(":"):
        name, _, flags = entry.partition("/")
        if name in {"BUS_DIR", "CURRIERFORGE_SWITCH_ROOT", "CURRIERFORGE_LEGACY_WINDOWS_ALIAS"} and (
            "p" in flags or "l" in flags
        ):
            raise ValueError("caller must forward store and switch paths without WSL path conversion")
    explicit = os.environ.get("BUS_DIR", "").rstrip("\r")
    native = os.path.normpath(native_path(explicit)) if explicit else legacy
    alias = os.environ.get("CURRIERFORGE_LEGACY_WINDOWS_ALIAS")
    if alias:
        alias = os.path.normpath(native_path(alias))
        if not Path(alias).is_absolute():
            raise ValueError("legacy Windows alias must be absolute")
    if native == legacy or (alias and native.casefold() == alias.casefold()):
        native = str(root / "store")
    if not Path(native).is_absolute():
        raise ValueError("BUS_DIR must name an absolute local path")
    argv = sys.argv[1:]
    token_file, argv = take_token_file(argv)
    if argv and argv[0] == "post":
        argv = list(body_file_args(argv))
    with (root / "cutover.lock").open("rb") as gate:
        try:
            fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            print("bus: CurrierForge maintenance in progress", file=sys.stderr)
            return 75
        state = json.loads((root / "switch-state.json").read_bytes())
        if not isinstance(state, dict) or state.get("root") != str(root) or state.get("legacy_root") != legacy:
            raise ValueError("switch state does not belong to this launcher")
        if state.get("phase") not in {"activating", "switched"}:
            print("bus: CurrierForge maintenance in progress", file=sys.stderr)
            return 75
        directory = launcher.parent.stat()
        if state.get("new_directory") != [directory.st_dev, directory.st_ino]:
            raise ValueError("launcher directory does not match the reviewed switch")
        core_pin = state.get("core_sha256")
        if not isinstance(core_pin, str) or re.fullmatch(r"[0-9a-f]{64}", core_pin) is None:
            raise ValueError("reviewed CurrierForge source pin is required")
        source = (root / "currierforge.py").read_bytes()
        if hashlib.sha256(source).hexdigest() != core_pin:
            raise ValueError("CurrierForge source pin did not match")
        os.environ["BUS_DIR"] = native
        kind = sidecar_kind(native)
        if kind in {"symlink", "error", "other"}:
            return identity_refusal("identity file is not a supported sidecar")
        if kind == "file":
            remember_store(root, state, native)
        guarded = kind == "file" or (store_is_listed(state, native) and kind in {"missing", "directory"})
        is_read = (not argv) or argv[0] in READ_COMMANDS
        if guarded and is_read and token_file is not None:
            return identity_refusal("a read does not take a token")
        if guarded and not is_read:
            if kind != "file":
                return identity_refusal("identity file is not a supported sidecar")
            return run_guard(root, state, token_file, argv, source)
        if argv and (argv[0] in {"post", "ack", "done", "seen", "archive"}
                     or (argv[0] == "read" and not (Path(native) / "currierforge.sqlite3").exists())):
            note_write_intent(root)
        namespace = {"__name__": "pinned_currierforge"}
        exec(compile(source, "<pinned currierforge>", "exec"), namespace)
        return namespace["main"](argv)


try:
    raise SystemExit(run())
except (OSError, ValueError) as error:
    print(f"bus: {error}", file=sys.stderr)
    raise SystemExit(1)
PY
)" "${BASH_SOURCE[0]}" "$@"
