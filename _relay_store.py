"""Private creation and read-only preflight for the SQLite relay store.

On Linux, closing any descriptor of a file drops every POSIX lock that the process holds on that file.
SQLite locks the store and its sidecars this way. An ordinary open and close here would therefore let
another process write during a transaction of this one. Two rules prevent that:

- Checks use O_PATH descriptors. Closing one does not touch locks.
- A descriptor that can read or create the store is never closed. Each process keeps one per store file
  in _KEPT_DESCRIPTORS and uses it again. The kept descriptor also keeps the inode number from being reused.
"""

import errno
import os
from pathlib import Path
import stat
import sys


_HEADER = b"SQLite format 3\0"
_SIDECARS = ("-wal", "-shm", "-journal")
_KEPT_DESCRIPTORS = {}


def _check_header(header, version):
    if (len(header) != 100 or not header.startswith(_HEADER)
            or int.from_bytes(header[60:64], "big") != version
            or header[18:20] != b"\x02\x02"):
        raise PermissionError("unsupported or incomplete relay store")


def prepare_store(path, version, handles):
    """Reserve a private new file or preflight an existing store without changing it."""
    drive, tail = os.path.splitdrive(path)
    if os.name == "nt":
        tail = tail.replace("/", "\\")
    separator = os.sep
    parts = tail.split(separator)
    if (not os.path.isabs(path) or not tail.startswith(separator) or len(parts) < 3
            or any(part in ("", ".", "..") for part in parts[1:])):
        raise ValueError("use an absolute store file path inside a private directory")
    if os.name == "nt":
        from _relay_store_windows import prepare_windows

        return prepare_windows(drive, parts[1:], version, handles)
    if not sys.platform.startswith("linux"):
        raise PermissionError("no verified local filesystem backend")
    return _prepare_linux(Path(path), version)


def _linux_local_filesystem(fd):
    # Linux statfs starts with a signed long (f_type). Use an aligned buffer
    # large enough for the native structure and inspect only that first field.
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    fstatfs = libc.fstatfs
    fstatfs.argtypes = (ctypes.c_int, ctypes.c_void_p)
    fstatfs.restype = ctypes.c_int
    info = (ctypes.c_long * 32)()
    if fstatfs(fd, info) != 0:
        raise OSError(ctypes.get_errno(), "cannot inspect the relay filesystem")
    if info[0] != 0xEF53:  # Linux native ext2/ext3/ext4 filesystem magic
        raise PermissionError("unsupported relay filesystem")


def _owner_file(info, owner):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise PermissionError("unsafe relay file")


def _identity(info):
    return info.st_dev, info.st_ino


def _linux_regular(directory, name, owner):
    # Do not open a device, pipe, symlink, or nonprivate existing file.
    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    _owner_file(info, owner)
    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    try:
        current = os.fstat(fd)
        _owner_file(current, owner)
        if _identity(current) != _identity(info):
            raise PermissionError("relay path changed during open")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _linux_header(checked, directory, name):
    expected = _identity(os.fstat(checked))
    fd = _KEPT_DESCRIPTORS.get(expected)
    try:
        usable = fd is not None and _identity(os.fstat(fd)) == expected
    except OSError:
        usable = False
    if not usable:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=directory)
        current = _identity(os.fstat(fd))
        _KEPT_DESCRIPTORS[current] = fd
        if current != expected:
            raise PermissionError("relay path changed during open")
    return os.pread(fd, 100, 0)


def _linux_directory(root, owner):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for index, name in enumerate(root.parts[1:]):
            last = index == len(root.parts) - 2
            info = os.fstat(fd)
            if (info.st_uid not in (0, owner)
                    or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
                raise PermissionError("unsafe relay ancestor")
            try:
                child = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                if not last:
                    raise
                _linux_local_filesystem(fd)
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != owner or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError("unsafe relay directory")
        try:
            os.getxattr(fd, "system.posix_acl_default")
        except OSError as error:
            if error.errno != errno.ENODATA:
                raise
        else:
            raise PermissionError("unexpected inherited relay permissions")
        _linux_local_filesystem(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _prepare_linux(path, version):
    owner = os.geteuid()
    directory = _linux_directory(path.parent, owner)
    try:
        has_sidecars = False
        for suffix in _SIDECARS:
            try:
                sidecar = _linux_regular(directory, path.name + suffix, owner)
            except FileNotFoundError:
                continue
            os.close(sidecar)
            if suffix == "-journal":
                raise PermissionError("unexpected rollback journal")
            has_sidecars = True
        try:
            fd = _linux_regular(directory, path.name, owner)
        except FileNotFoundError:
            if has_sidecars:
                raise PermissionError("orphaned relay sidecars")
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = os.open(path.name, flags, 0o600, dir_fd=directory)
            _KEPT_DESCRIPTORS[_identity(os.fstat(fd))] = fd
            os.fchmod(fd, 0o600)
            _owner_file(os.fstat(fd), owner)
            return True
        try:
            _check_header(_linux_header(fd, directory, path.name), version)
        finally:
            os.close(fd)
        return False
    finally:
        os.close(directory)
