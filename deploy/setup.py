"""Local CurrierForge installer. Standard library only. One computer, no network."""

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import uuid


COMMANDS = ("plan", "apply", "doctor", "undo")
ROOT = Path(__file__).resolve().parent.parent
MANAGED = "core/currierforge.py"
MARKER = "currierforge-local"
BODY = "caf\u00e9\r\n===\n".encode("utf-8")
REQUEST = "installer-doctor-round-trip"
PLAN_ACTIONS = [
    "create_state_dir",
    "install_core",
    "write_manifest",
    "create_project_store",
]
HOST_SHARED = {
    "9p", "drvfs", "cifs", "nfs", "nfs4", "smb3", "fuse.drvfs", "virtiofs",
    "fuse.sshfs",
}
_LABEL = re.compile(r"[A-Z][A-Z0-9_-]*\Z")
_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])\Z")
_ENV = re.compile(r"env:[A-Z_][A-Z0-9_]*\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_CHILD_KEEPS = {"LD_LIBRARY_PATH", "PATH", "SYSTEMDRIVE", "SYSTEMROOT", "WINDIR"}
_TOP = {
    "profile_version", "runtime", "state_dir", "project", "device_role",
    "trust_anchor_ref", "relay", "memory", "secrets",
}
_CREATE_NO_WINDOW = 0x08000000


class Refuse(Exception):
    def __init__(self, command, error, message, **extra):
        super().__init__(message)
        self.command = command
        self.error = error
        self.message = message
        self.extra = extra


def _emit(payload, code):
    sys.stdout.write(json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return code


def _host():
    if os.name == "nt":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return ""


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _kind(path):
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if os.name == "nt" and getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return "symlink"
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if stat.S_ISREG(info.st_mode):
        return "file"
    return "other"


def _read_file(path):
    if _kind(path) != "file":
        return None
    return path.read_bytes()


def _reference(value):
    if not isinstance(value, str) or "\n" in value or "\r" in value or "\x00" in value:
        return False
    if value.startswith("env:"):
        return _ENV.fullmatch(value) is not None
    return value.startswith("file:") and bool(value[5:].strip())


def _label(value):
    if not isinstance(value, str) or not 1 <= len(value.encode("utf-8")) <= 64:
        return False
    return _LABEL.fullmatch(value) is not None and _DEVICE.fullmatch(value) is None


def _bad_profile(command, field, message="bad profile"):
    raise Refuse(command, "bad_profile", message, field=field)


def _bad_state(command, reason, message="state_dir was refused"):
    raise Refuse(command, "bad_state_dir", message, reason=reason)


def _load_profile(command, path_text):
    path = Path(path_text)
    if _kind(path) != "file":
        raise Refuse(command, "invalid_invocation", "invalid invocation")
    try:
        data = tomllib.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise Refuse(command, "invalid_invocation", "invalid invocation") from None
    if not isinstance(data, dict):
        raise Refuse(command, "invalid_invocation", "invalid invocation")
    unknown = sorted(set(data) - _TOP)
    if unknown:
        _bad_profile(command, unknown[0])
    if type(data.get("profile_version")) is not int or data["profile_version"] != 1:
        _bad_profile(command, "profile_version")
    relay = data.get("relay")
    if not isinstance(relay, dict):
        _bad_profile(command, "relay.mode", "relay mode is not none")
    extra = sorted(set(relay) - {"mode"})
    if extra:
        _bad_profile(command, "relay." + extra[0], "relay mode is not none")
    if relay.get("mode") != "none":
        _bad_profile(command, "relay.mode", "relay mode is not none")
    memory = data.get("memory")
    if not isinstance(memory, dict):
        _bad_profile(command, "memory.mode")
    extra = sorted(set(memory) - {"mode"})
    if extra:
        # The profile test appends a bare key after the table. Report that key.
        _bad_profile(command, extra[0])
    if memory.get("mode") != "disabled":
        _bad_profile(command, "memory.mode")
    if data.get("runtime") != _host():
        _bad_profile(command, "runtime")
    if not _label(data.get("project")):
        _bad_profile(command, "project")
    if not _label(data.get("device_role")):
        _bad_profile(command, "device_role")
    if "trust_anchor_ref" in data and not _reference(data["trust_anchor_ref"]):
        _bad_profile(command, "trust_anchor_ref")
    secrets = data.get("secrets", {})
    if not isinstance(secrets, dict):
        _bad_profile(command, "secrets")
    for key, value in secrets.items():
        if not isinstance(key, str) or not _reference(value):
            _bad_profile(command, key if isinstance(key, str) else "secrets")
    if not isinstance(data.get("state_dir"), str):
        _bad_profile(command, "state_dir")
    return data


def _norm(value):
    path = os.path.normcase(os.path.abspath(value))
    if os.name == "nt" and path.startswith(("\\\\?\\", "\\\\.\\")):
        return path[4:]
    return path


def _within(child, parent):
    child_n = _norm(child)
    parent_n = _norm(parent)
    if child_n == parent_n:
        return True
    prefix = parent_n if parent_n.endswith(os.sep) else parent_n + os.sep
    return child_n.startswith(prefix)


def _default_store():
    # BUS_DIR is ignored. The doctor child sets it for the managed core only.
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        return base / "CurrierForge"
    state = Path(os.environ.get("XDG_STATE_HOME", ""))
    base = state if state.is_absolute() else Path.home() / ".local" / "state"
    return base / "currierforge"


def _unc(raw):
    text = raw.replace("/", "\\")
    folded = text.upper()
    if folded.startswith("\\\\?\\UNC\\") or folded.startswith("\\\\.\\UNC\\"):
        return True
    if folded.startswith("\\\\?\\") or folded.startswith("\\\\.\\"):
        text = text[4:]
        folded = text.upper()
    if folded.startswith("UNC\\"):
        return True
    drive, _ = os.path.splitdrive(text)
    return drive.startswith("\\\\") or drive.startswith("//")


def _unescape_mount(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def _linux_shared(raw):
    if os.path.abspath(raw).startswith("//"):
        return True
    table = Path("/proc/mounts")
    if not table.is_file():
        return True
    path = os.path.abspath(raw)
    best = None
    for line in table.read_text(encoding="utf-8", errors="surrogateescape").split("\n"):
        parts = line.split(" ")
        if len(parts) < 3:
            continue
        mount = _unescape_mount(parts[1])
        if path == mount or path.startswith(mount.rstrip("/") + os.sep):
            if best is None or len(mount) > len(best[0]):
                best = (mount, parts[2])
    return best is not None and best[1] in HOST_SHARED


def _drive_type(root):
    import ctypes
    from ctypes import wintypes

    function = ctypes.WinDLL("kernel32", use_last_error=True).GetDriveTypeW
    function.argtypes = (wintypes.LPCWSTR,)
    function.restype = wintypes.UINT
    return function(root)


def _drive_remote(raw):
    text = os.path.abspath(raw).replace("/", "\\")
    if text[:4].upper() in ("\\\\?\\", "\\\\.\\"):
        text = text[4:]
    drive, _ = os.path.splitdrive(text)
    if not re.fullmatch(r"[A-Za-z]:", drive):
        return True
    return _drive_type(drive + "\\") in (0, 1, 4)


def _check_location(command, raw, default):
    # A checkout on a host-shared mount is still inside the clone.
    if _within(raw, ROOT):
        _bad_state(command, "inside_clone")
    if os.name == "nt":
        if _unc(raw):
            _bad_state(command, "network_path")
        if _drive_remote(raw):
            _bad_state(command, "network_path")
    elif _linux_shared(raw):
        _bad_state(command, "network_path")
    if _within(raw, default) or _within(default, raw):
        _bad_state(command, "default_store")


def _state_path(command, profile):
    raw = profile["state_dir"]
    original = Path(raw)
    if not original.is_absolute():
        _bad_state(command, "not_absolute")
    default = _default_store()
    resolved_default = os.path.realpath(default)
    _check_location(command, raw, default)
    _check_location(command, os.path.realpath(raw), resolved_default)
    state = Path(os.path.abspath(raw))
    for parent in state.parents:
        resolved = os.path.realpath(parent)
        if _within(resolved, ROOT):
            _bad_state(command, "inside_clone")
        if _within(resolved, resolved_default):
            _bad_state(command, "default_store")
    for parent in reversed(original.parents):
        if _kind(parent) == "symlink":
            _bad_state(command, "existing_store")
    return state


@contextlib.contextmanager
def _exclusive(command, profile):
    state = _state_path(command, profile)
    if _kind(state.parent) != "dir":
        _bad_state(command, "not_absolute")
    import _state_lock
    try:
        release = _state_lock.acquire(state.parent, _norm(os.path.realpath(state)))
    except TimeoutError:
        _bad_state(command, "existing_store", "another installer command is using state_dir")
    except OSError:
        _bad_state(command, "existing_store", "could not lock state_dir")
    try:
        yield
    finally:
        release()


def _check_state(command, profile):
    state = _state_path(command, profile)
    kind = _kind(state)
    if kind not in ("missing", "dir"):
        _bad_state(command, "existing_store")
    if kind == "dir":
        owned = _owned(state)
        if owned is not True:
            _bad_state(
                command,
                "foreign_owner",
                "state_dir is owned by another account"
                if owned is False
                else "state_dir owner could not be read",
            )
    if kind == "missing" and _kind(state.parent) != "dir":
        _bad_state(command, "not_absolute")
    manifest = _load_manifest(state) if kind == "dir" else None
    if kind == "dir" and manifest is None and _occupied(state):
        _bad_state(command, "existing_store")
    if manifest is not None:
        if command != "doctor" and manifest.get("project") != profile["project"]:
            _bad_state(command, "project_mismatch")
        if command != "doctor" and not _exact(manifest, profile["project"]):
            _bad_state(command, "existing_store", "manifest.json is not one this installer writes")
        for rel in _dirs(profile["project"], "previous/" + MANAGED in manifest["files"]):
            if _kind(state / rel) == "symlink":
                _bad_state(command, "existing_store")
    return state, manifest


def _manifest_file(state):
    return state / "manifest.json"


def _load_manifest(state):
    data = _read_file(_manifest_file(state))
    if data is None:
        return None
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("installer") != MARKER:
        return None
    files = parsed.get("files")
    if not isinstance(files, dict):
        return None
    return parsed


def _exact(manifest, project):
    """True only for a manifest this installer writes for this project.

    "pending" records an upgrade in progress: the digests that "files" will hold.
    """
    files = manifest["files"]
    previous = "previous/" + MANAGED
    digests = list(files.values())
    if "pending" in manifest:
        pending = manifest["pending"]
        if not isinstance(pending, dict) or set(pending) != {MANAGED, previous}:
            return False
        if pending[previous] != files.get(MANAGED) or pending[MANAGED] == files.get(MANAGED):
            return False
        digests.extend(pending.values())
    return (
        manifest.get("project") == project
        and set(files) in ({MANAGED}, {MANAGED, previous})
        and all(isinstance(digest, str) and _DIGEST.fullmatch(digest) for digest in digests)
        and manifest.get("directories") == _dirs(project, previous in files)
    )


def _occupied(state):
    try:
        with os.scandir(state) as scan:
            return any(True for _ in scan)
    except OSError:
        return True


def _free(path):
    target = path if _kind(path) == "dir" else path.parent
    return shutil.disk_usage(target).free


def _project_store(project):
    return f"projects/{project}/store"


def _dirs(project, previous):
    found = ["core", "projects", f"projects/{project}", _project_store(project)]
    if previous:
        found.extend(("previous", "previous/core"))
    return found


def _safe(state, rel):
    if not isinstance(rel, str) or not rel or "\\" in rel or rel.startswith("/"):
        return None
    parts = Path(rel).parts
    if any(part in ("", ".", "..") for part in parts):
        return None
    path = state.joinpath(*parts)
    if _norm(path) == _norm(state) or not _within(path, state):
        return None
    for parent in path.parents:
        if parent == state:
            break
        if _kind(parent) == "symlink":
            return None
    return path


def _source():
    data = _read_file(ROOT / "currierforge.py")
    if data is None:
        raise Refuse("", "invalid_invocation", "invalid invocation")
    return data


def _private_file(path):
    if os.name == "nt":
        acl = _acl()
        return acl.acceptable_owner(path) and path.stat().st_nlink == 1 and acl.restricted(path) is True
    info = path.lstat()
    return info.st_uid == os.geteuid() and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600


def _resume(state, source, manifest, seen):
    """Return the backup bytes of the recorded upgrade. Refuse any state it cannot have left."""
    previous = "previous/" + MANAGED
    files, pending = manifest["files"], manifest["pending"]
    if _sha(source) != pending[MANAGED]:
        _bad_state("apply", "existing_store", "an upgrade was interrupted, run apply from the clone version that started it")
    held = {rel: None if data is None else _sha(data) for rel, data in seen.items()}
    published = [rel for rel in (previous, MANAGED) if held[rel] == pending[rel]]
    waiting = [rel for rel in (previous, MANAGED) if rel not in published]
    if (
        published == [MANAGED]
        or any(held[rel] != files.get(rel) for rel in waiting)
        or previous in waiting and previous not in files and _kind(state / previous) != "missing"
        or not all(_private_file(state / rel) for rel in published)
    ):
        _bad_state("apply", "existing_store", "the files do not match the interrupted upgrade")
    return seen[previous] if MANAGED in published else seen[MANAGED]


def _decide(state, source, manifest):
    """Return the choice, the path it keeps, the bytes previous/ must hold, and the bytes found."""
    if manifest is None:
        return "install", None, None, {}
    previous = "previous/" + MANAGED
    recorded = manifest["files"].get(previous)
    seen = {rel: _read_file(state / rel) for rel in (previous, MANAGED)}
    if "pending" in manifest:
        return "resume", None, _resume(state, source, manifest, seen), seen
    data, prev = seen[MANAGED], seen[previous]
    if data is None or _sha(data) != manifest["files"][MANAGED]:
        return "keep", MANAGED, None, seen
    if recorded is not None and (prev is None or _sha(prev) != recorded):
        return "keep", previous, None, seen
    if data == source:
        return "same", None, None, seen
    if recorded is None and _kind(state / previous) != "missing":
        return "keep", previous, None, seen
    return "upgrade", None, data, seen


def _acl():
    import _windows_acl
    return _windows_acl


def _privacy(state):
    if os.name != "nt":
        info = state.stat()
        restricted = stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.geteuid()
        note = "mode 0700, owner only" if restricted else "directory mode is not 0700"
        return {"note": note, "restricted": restricted}
    checked = _acl().restricted(state)
    if checked is True:
        return {
            "note": "Owner-only access list with inheritance protected. Administrators can take ownership. POSIX mode 0700 is not applied.",
            "restricted": True,
        }
    if checked is None:
        return {
            "note": "The Windows access list could not be read, so it is not restricted. POSIX mode 0700 is not applied.",
            "restricted": False,
        }
    return {
        "note": "The Windows access list is not restricted to the owner. POSIX mode 0700 is not applied.",
        "restricted": False,
    }


def _manifest(project, files, previous, state):
    return {
        "directories": _dirs(project, previous),
        "files": files,
        "installer": MARKER,
        "privacy": _privacy(state),
        "profile_version": 1,
        "project": project,
        "sync_database_created": False,
    }


def _dump(payload):
    return (json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _owned(path):
    """True when this account owns path, False for another owner, None if unread."""
    try:
        if os.name != "nt":
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                return False
            return info.st_uid == os.geteuid()
        return True if _acl().acceptable_owner(path) else False
    except (OSError, PermissionError):
        return None


def _sid():
    if os.name != "nt":
        return None
    return _acl().account_sid()


def _mkdir(path, sid, made, label):
    if _kind(path) == "dir":
        _tighten(path, sid)
        return
    if _kind(path) != "missing" or _kind(path.parent) != "dir":
        _bad_state("", "existing_store")
    if os.name == "nt":
        fresh = _acl().create_directory(path, sid)
    else:
        os.mkdir(path, 0o700)
        fresh = True
    if fresh:
        made.append(("dir", label))
    _tighten(path, sid)


def _tighten(path, sid, *, directory=True):
    if os.name != "nt":
        os.chmod(path, 0o700)
        return
    acl = _acl()
    if not acl.acceptable_owner(path):
        _bad_state("apply", "foreign_owner")
    if acl.restricted(path) is True:
        return False
    if not directory and path.stat().st_nlink != 1:
        _bad_state("apply", "existing_store")
    acl.set_security(path, sid, directory=directory)
    if acl.restricted(path) is not True:
        _bad_state("apply", "existing_store", "could not verify private access")
    return True


def _windows_paths(state, manifest):
    yield ".", state, True
    previous = "previous/" + MANAGED in manifest["files"]
    for rel in _dirs(manifest["project"], previous):
        yield rel, state / rel, True
    yield "manifest.json", _manifest_file(state), False
    yield MANAGED, state / MANAGED, False
    if previous:
        yield "previous/" + MANAGED, state / "previous" / MANAGED, False


def _write_new(path, data):
    """Create path, never replacing one that exists. Remove it again if writing fails."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("incomplete write")
                view = view[written:]
            if os.name != "nt":
                os.fchmod(fd, 0o600)
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        with contextlib.suppress(OSError):
            path.unlink()
        raise


def _atomic(path, data, sid, made, label):
    if _kind(path.parent) != "dir" or _kind(path) == "symlink":
        _bad_state("", "existing_store")
    fresh = _kind(path) != "file"
    stage = path.with_name(f"{path.name}.{uuid.uuid4().hex}.new")
    _write_new(stage, data)
    try:
        if os.name == "nt":
            _tighten(stage, sid, directory=False)
        else:
            os.chmod(stage, 0o600)
        os.replace(stage, path)
    except BaseException:
        with contextlib.suppress(OSError):
            stage.unlink()
        raise
    if fresh:
        made.append(("file", label))


def _plan(profile_path):
    profile = _load_profile("plan", profile_path)
    state, _ = _check_state("plan", profile)
    return _emit({
        "actions": list(PLAN_ACTIONS),
        "command": "plan",
        "ownership": "ok",
        "status": "ok",
        "storage": {"free_bytes": _free(state)},
    }, 0)


def _made_path(state, label):
    if label == "state_dir":
        return state
    return state.joinpath(*label.split("/"))


def _restore(replaced, sid):
    """Put replaced files back, newest first. Stop at a failure so its backup stays."""
    for path, old, label in reversed(replaced):
        try:
            _atomic(path, old, sid, [], label)
        except (OSError, Refuse):
            return [label]
    return []


def _unmake(state, made):
    """Remove only paths this apply created. Files first, then empty directories, newest first."""
    stuck = []
    files = [label for kind, label in made if kind == "file"]
    dirs = [label for kind, label in made if kind == "dir"]
    for label in reversed(files):
        path = _made_path(state, label)
        try:
            if _kind(path) != "missing":
                path.unlink()
        except OSError:
            stuck.append(label)
    for label in reversed(dirs):
        path = _made_path(state, label)
        try:
            if _kind(path) != "missing":
                path.rmdir()
        except OSError:
            stuck.append(label)
    return stuck


def _remaining(state):
    if _kind(state) != "dir":
        return []
    found = []
    for dirpath, dirnames, filenames in os.walk(state, followlinks=False):
        base = Path(dirpath)
        for name in dirnames:
            found.append((base / name).relative_to(state).as_posix())
        for name in filenames:
            found.append((base / name).relative_to(state).as_posix())
    found.sort()
    return found


def _apply(profile_path):
    profile = _load_profile("apply", profile_path)
    with _exclusive("apply", profile):
        return _install(profile)


def _install(profile):
    state, manifest = _check_state("apply", profile)
    source = _source()
    choice, kept_rel, backup, seen = _decide(state, source, manifest)
    if choice in ("same", "keep"):
        changes = []
        if os.name == "nt":
            sid = _sid()
            previous = "previous/" + MANAGED
            edited = seen[previous] is not None and _sha(seen[previous]) != manifest["files"].get(previous)
            for rel, path, directory in _windows_paths(state, manifest):
                if rel == previous and edited:
                    continue
                kind = _kind(path)
                if kind == "missing" and choice == "keep":
                    continue
                if kind != ("dir" if directory else "file"):
                    _bad_state("apply", "existing_store")
                if _tighten(path, sid, directory=directory):
                    changes.append(rel)
        return _emit({
            "changed": bool(changes),
            "changes": changes,
            "command": "apply",
            "kept": [] if choice == "same" else [kept_rel],
            "status": "ok",
        }, 0)
    project = profile["project"]
    sid = _sid()
    made = []
    replaced = []
    committed = []
    changes = []
    manifest_path = _manifest_file(state)
    try:
        _mkdir(state, sid, made, "state_dir")
        files = {MANAGED: _sha(source)}
        writes = [(MANAGED, source)]
        if backup is not None:
            files["previous/" + MANAGED] = _sha(backup)
            writes.insert(0, ("previous/" + MANAGED, backup))
        if choice == "upgrade":
            old = _read_file(manifest_path)
            _atomic(manifest_path, _dump({**manifest, "pending": files}), sid, made, "manifest.json")
            committed.append((manifest_path, old, "manifest.json"))
        for rel in _dirs(project, backup is not None):
            _mkdir(state.joinpath(*rel.split("/")), sid, made, rel)
        payload = _manifest(project, files, backup is not None, state)
        if not payload["privacy"]["restricted"]:
            _bad_state("apply", "existing_store", "could not verify private access")
        for rel, data in writes:
            path = state / rel
            old = _read_file(path)
            if old != seen.get(rel):
                _bad_state("apply", "existing_store", "a managed file changed during apply")
            if old == data:
                continue
            _atomic(path, data, sid, made, rel)
            if old is not None:
                replaced.append((path, old, rel))
            changes.append(rel)
        _atomic(manifest_path, _dump(payload), sid, made, "manifest.json")
        changes.append("manifest.json")
    except Exception as exc:
        note = "could not restore "
        stuck = _restore(replaced, sid)
        if not stuck:
            note = "could not remove "
            stuck = _unmake(state, made)
        if not stuck:
            note = "could not restore "
            stuck = _restore(committed, sid)
        left = _remaining(state)
        if not stuck and not left:
            raise
        message = exc.message if isinstance(exc, Refuse) else ""
        if stuck:
            note += ", ".join(stuck)
            message = message + "; " + note if message else note
        if not message:
            message = "invalid invocation"
        extra = dict(exc.extra) if isinstance(exc, Refuse) else {}
        if left:
            extra["left"] = left
        command = exc.command if isinstance(exc, Refuse) and exc.command else "apply"
        error = exc.error if isinstance(exc, Refuse) else "invalid_invocation"
        raise Refuse(command, error, message, **extra) from None
    return _emit({
        "changed": True,
        "changes": changes,
        "command": "apply",
        "kept": [],
        "status": "ok",
    }, 0)


def _child_env(scratch):
    env = {key: value for key, value in os.environ.items() if key.upper() in _CHILD_KEEPS}
    home = str(scratch / "home")
    env.update({
        "BUS_DIR": str(scratch / "bus"),
        "HOME": home,
        "LOCALAPPDATA": str(scratch / "local"),
        "TEMP": str(scratch),
        "TMP": str(scratch),
        "TMPDIR": str(scratch),
        "USERPROFILE": home,
        "XDG_STATE_HOME": str(scratch / "xdg"),
    })
    return env


def _python(args, cwd, env):
    kwargs = {"creationflags": _CREATE_NO_WINDOW} if os.name == "nt" else {}
    return subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", *args],
        check=False,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        **kwargs,
    )


def _run(core, args, env):
    return _python([str(core), *args], core.parent, env)


def _starts(cwd, env):
    try:
        return _python(["-c", "import sqlite3"], cwd, env).returncode == 0
    except OSError:
        return False


def _raw_body(text):
    start = text.find("\n---\n")
    end = text.rfind("\n===\n")
    if start < 0 or end < start:
        return None
    return text[start + 5:end].encode("utf-8")


def _round_trip(state, body):
    result = {
        "acked": 0,
        "finished": 0,
        "posted": 0,
        "raw_match": False,
        "read": 0,
        "repeat_same_id": False,
        "status": "fail",
    }
    scratch = Path(tempfile.mkdtemp(prefix="doctor-", dir=state))
    try:
        for name in ("home", "local", "xdg", "bus"):
            (scratch / name).mkdir()
        body_path = scratch / "body.txt"
        body_path.write_bytes(body)
        env = _child_env(scratch)
        if not _starts(scratch, env):
            result["error"] = "startup_failed"
            result["message"] = "the Python process for the round trip did not start"
            return result
        core = state.joinpath(*MANAGED.split("/"))
        post = [
            "post", "--from", "DOCTOR", "--to", "DOCTOR", "--thread", "doctor",
            "--type", "TASK", "--request-id", REQUEST, "--body-file", str(body_path),
        ]
        first = _run(core, post, env)
        message = first.stdout.decode("utf-8", "replace").strip()
        if first.returncode != 0 or not message or "\n" in message:
            return result
        result["posted"] = 1
        read = _run(core, ["read", "--to", "DOCTOR", "--thread", "doctor", "--all-hours"], env)
        if read.returncode != 0 or "### " + message not in read.stdout.decode("utf-8", "replace").splitlines():
            return result
        result["read"] = 1
        fetched = _run(core, ["fetch", message, "--to", "DOCTOR", "--raw"], env)
        if fetched.returncode != 0:
            return result
        result["raw_match"] = _raw_body(fetched.stdout.decode("utf-8", "replace")) == body
        ack = _run(core, ["ack", message, "--from", "DOCTOR"], env)
        if ack.returncode != 0 or ack.stdout.decode("utf-8", "replace").strip() != "ok":
            return result
        result["acked"] = 1
        done = _run(core, ["done", message, "--from", "DOCTOR"], env)
        if done.returncode != 0 or done.stdout.decode("utf-8", "replace").strip() != "ok":
            return result
        result["finished"] = 1
        second = _run(core, post, env)
        result["repeat_same_id"] = (
            second.returncode == 0 and second.stdout.decode("utf-8", "replace").strip() == message
        )
        if result["raw_match"] and result["repeat_same_id"]:
            result["status"] = "ok"
        return result
    finally:
        shutil.rmtree(scratch)


def _doctor(profile_path, body_file):
    profile = _load_profile("doctor", profile_path)
    with _exclusive("doctor", profile):
        return _examine(profile, body_file)


def _examine(profile, body_file):
    state, manifest = _check_state("doctor", profile)
    if body_file is None:
        body = BODY
    else:
        try:
            body = Path(body_file).read_bytes()
        except OSError:
            raise Refuse("doctor", "invalid_invocation", "invalid invocation") from None
        if not body:
            raise Refuse("doctor", "invalid_invocation", "invalid invocation")
    version = "{}.{}.{}".format(*sys.version_info[:3])
    python_ok = sys.version_info >= (3, 11)
    free = _free(state) if _kind(state) == "dir" or _kind(state.parent) == "dir" else 0
    mismatched = []
    if manifest is None:
        mismatched.append(MANAGED)
    else:
        for rel in (MANAGED, "previous/" + MANAGED):
            if rel != MANAGED and rel not in manifest["files"]:
                continue
            path = _safe(state, rel)
            data = _read_file(path) if path is not None else None
            if data is None or _sha(data) != manifest["files"].get(rel):
                mismatched.append(rel)
        if not mismatched and ("pending" in manifest or not _exact(manifest, profile["project"])):
            mismatched.append("manifest.json")
    manifest_status = "ok" if manifest is not None and not mismatched else "fail"
    if os.name == "nt":
        privacy_ok = manifest_status == "ok" and manifest.get("project") == profile["project"] and all(
            _kind(path) == ("dir" if directory else "file")
            and _owned(path) is True and _acl().restricted(path) is True
            for _, path, directory in _windows_paths(state, manifest)
        )
    else:
        info = state.stat() if _kind(state) == "dir" else None
        privacy_ok = (
            info is not None and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.geteuid()
            and not stat.S_ISLNK(info.st_mode)
        )
    trip = {
        "acked": 0, "finished": 0, "posted": 0, "raw_match": False, "read": 0,
        "repeat_same_id": False, "status": "fail",
    }
    if manifest_status == "ok" and privacy_ok and python_ok:
        try:
            trip = _round_trip(state, body)
        except (OSError, Refuse):
            pass
    privacy_status = "ok" if privacy_ok else "fail"
    storage_status = "ok" if isinstance(free, int) and free > 0 else "fail"
    checks = {
        "manifest": {"mismatched": mismatched, "status": manifest_status},
        "privacy": {"status": privacy_status},
        "python": {"status": "ok" if python_ok else "fail", "version": version},
        "round_trip": trip,
        "sqlite": {"status": "ok", "version": sqlite3.sqlite_version},
        "storage": {"free_bytes": free, "status": storage_status},
    }
    healthy = all(item["status"] == "ok" for item in checks.values())
    return _emit({"checks": checks, "command": "doctor", "status": "ok" if healthy else "fail"}, 0 if healthy else 1)


def _extras(state, known, directories):
    def unreadable(error):
        _bad_state("undo", "existing_store", "state_dir could not be fully read, so nothing was removed")

    found = []
    for dirpath, dirnames, filenames in os.walk(state, onerror=unreadable, followlinks=False):
        base = Path(dirpath)
        for name in dirnames[:]:
            rel = (base / name).relative_to(state).as_posix()
            if _kind(base / name) == "symlink":
                dirnames.remove(name)
                found.append(rel)
            elif rel not in directories:
                found.append(rel)
        for name in filenames:
            rel = (base / name).relative_to(state).as_posix()
            if rel != "manifest.json" and rel not in known:
                found.append(rel)
    return found


def _undo(profile_path):
    profile = _load_profile("undo", profile_path)
    with _exclusive("undo", profile):
        return _remove(profile)


def _same_directory(path, info):
    return _kind(path) == "dir" and os.path.samestat(path.lstat(), info)


def _remove_last(state, info, manifest):
    """Remove the manifest and state_dir. Return why not, with the manifest put back where possible."""
    path = _manifest_file(state)
    record = _read_file(path)
    if not _same_directory(state, info) or _load_manifest(state) != manifest:
        return "state_dir changed during undo"
    path.unlink()
    try:
        state.rmdir()
        return None
    except OSError:
        message = "state_dir could not be removed"
    try:
        if not _same_directory(state, info):
            return message + " and is no longer the same directory, so manifest.json was not put back"
        _write_new(path, record)
    except OSError:
        return message + " and manifest.json could not be put back"
    if os.name == "nt":
        with contextlib.suppress(OSError, Refuse):
            _tighten(path, _sid(), directory=False)
    return message + ", run undo again"


def _remove(profile):
    state, manifest = _check_state("undo", profile)
    if _kind(state) == "missing":
        return _emit({"command": "undo", "kept": [], "removed": [], "status": "ok"}, 0)
    info = state.lstat()
    if manifest is None:
        _bad_state("undo", "existing_store")
    if "pending" in manifest:
        _bad_state("undo", "existing_store", "an upgrade was interrupted, run apply again before undo")
    removed = []
    kept = []
    files = manifest["files"]
    directories = manifest["directories"]
    extras = _extras(state, set(files), directories)
    for rel, digest in files.items():
        path = _safe(state, rel)
        if path is None or not _same_directory(state, info):
            raise Refuse("undo", "invalid_invocation", "invalid invocation")
        data = _read_file(path)
        if data is None and _kind(path) == "missing":
            removed.append(rel)
            continue
        if data is None or _sha(data) != digest:
            kept.append(rel)
            continue
        path.unlink()
        removed.append(rel)
    kept.extend(rel for rel in extras if rel not in kept)
    if kept:
        return _emit({"command": "undo", "kept": kept, "removed": removed, "status": "ok"}, 0)
    for rel in sorted(directories, key=len, reverse=True):
        path = _safe(state, rel)
        if path is None or _kind(path) != "dir" or not _same_directory(state, info):
            continue
        try:
            path.rmdir()
        except OSError:
            kept.append(rel)
    message = "a directory could not be removed, run undo again" if kept else _remove_last(state, info, manifest)
    if message:
        kept.append(".")
        return _emit({"command": "undo", "kept": kept, "message": message, "removed": removed, "status": "fail"}, 1)
    removed.append("manifest.json")
    return _emit({"command": "undo", "kept": [], "removed": removed, "status": "ok"}, 0)


def _parse(argv):
    command = argv[0] if argv else ""
    if not argv or command not in COMMANDS:
        raise Refuse(command, "invalid_invocation", "invalid invocation")
    profile = None
    local = False
    paired = False
    body_file = None
    index = 1
    while index < len(argv):
        item = argv[index]
        if item == "--profile" and profile is None and index + 1 < len(argv):
            profile = argv[index + 1]
            index += 2
            continue
        if item == "--local" and command == "doctor" and not local:
            local = True
            index += 1
            continue
        if item == "--paired" and command == "doctor" and not paired:
            paired = True
            index += 1
            continue
        if item == "--body-file" and command == "doctor" and body_file is None and index + 1 < len(argv):
            body_file = argv[index + 1]
            index += 2
            continue
        raise Refuse(command, "invalid_invocation", "invalid invocation")
    if profile is None:
        raise Refuse(command, "invalid_invocation", "invalid invocation")
    if paired and local:
        raise Refuse(command, "invalid_invocation", "invalid invocation")
    if paired:
        raise Refuse(command, "not_available", "paired mode is not available")
    if command == "doctor" and not local:
        raise Refuse(command, "invalid_invocation", "invalid invocation")
    if command != "doctor" and (local or body_file is not None):
        raise Refuse(command, "invalid_invocation", "invalid invocation")
    return command, profile, body_file


def main(argv=None):
    sys.dont_write_bytecode = True
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else ""
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        command, profile, body_file = _parse(argv)
        if command == "plan":
            return _plan(profile)
        if command == "apply":
            return _apply(profile)
        if command == "doctor":
            return _doctor(profile, body_file)
        return _undo(profile)
    except Refuse as exc:
        payload = {
            "command": exc.command,
            "error": exc.error,
            "message": exc.message,
            "status": "invalid",
        }
        payload.update(exc.extra)
        return _emit(payload, 2)
    except Exception:
        return _emit({
            "command": command if command in COMMANDS else command,
            "error": "invalid_invocation",
            "message": "invalid invocation",
            "status": "invalid",
        }, 2)


if __name__ == "__main__":
    sys.exit(main())
