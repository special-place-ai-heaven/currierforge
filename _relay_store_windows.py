"""NTFS owner-only SQLite creation and preflight using Win32 security APIs."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import stat

from _relay_store import _SIDECARS, _check_header


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_security = ctypes.WinDLL("advapi32", use_last_error=True)
_ptr = ctypes.c_void_p
_ptr_ref = ctypes.POINTER(_ptr)
_dword_ref = ctypes.POINTER(wintypes.DWORD)


def _function(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


_process = _function(_kernel, "GetCurrentProcess", wintypes.HANDLE)
_close = _function(_kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_free = _function(_kernel, "LocalFree", _ptr, _ptr)
_open_token = _function(_security, "OpenProcessToken", wintypes.BOOL,
                        wintypes.HANDLE, wintypes.DWORD, _ptr_ref)
_token_info = _function(_security, "GetTokenInformation", wintypes.BOOL,
                        wintypes.HANDLE, ctypes.c_int, _ptr, wintypes.DWORD, _dword_ref)
_sid_to_text = _function(_security, "ConvertSidToStringSidW", wintypes.BOOL, _ptr, _ptr_ref)
_to_descriptor = _function(_security, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                            wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD, _ptr_ref, _dword_ref)
_get_security = _function(_security, "GetNamedSecurityInfoW", wintypes.DWORD,
                          wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                          _ptr_ref, _ptr_ref, _ptr_ref, _ptr_ref, _ptr_ref)
_descriptor_control = _function(_security, "GetSecurityDescriptorControl", wintypes.BOOL,
                               _ptr, ctypes.POINTER(wintypes.WORD), _dword_ref)
_ace = _function(_security, "GetAce", wintypes.BOOL, _ptr, wintypes.DWORD, _ptr_ref)
_create_directory = _function(_kernel, "CreateDirectoryW", wintypes.BOOL, wintypes.LPCWSTR, _ptr)
_create_file = _function(_kernel, "CreateFileW", wintypes.HANDLE, wintypes.LPCWSTR,
                         wintypes.DWORD, wintypes.DWORD, _ptr, wintypes.DWORD,
                         wintypes.DWORD, wintypes.HANDLE)
_drive_type = _function(_kernel, "GetDriveTypeW", wintypes.UINT, wintypes.LPCWSTR)
_volume = _function(_kernel, "GetVolumeInformationW", wintypes.BOOL, wintypes.LPCWSTR,
                    wintypes.LPWSTR, wintypes.DWORD, _dword_ref, _dword_ref, _dword_ref,
                    wintypes.LPWSTR, wintypes.DWORD)
_long_path = _function(_kernel, "GetLongPathNameW", wintypes.DWORD,
                       wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
_file_info = _function(_kernel, "GetFileInformationByHandleEx", wintypes.BOOL,
                       wintypes.HANDLE, ctypes.c_int, _ptr, wintypes.DWORD)
_handle_path = _function(_kernel, "GetFinalPathNameByHandleW", wintypes.DWORD,
                         wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)

_FULL_FILE_ACCESS = 0x001F01FF
_INHERIT_FILES_AND_DIRS = 0x03
_INHERITED = 0x10
_PROTECTED_DACL = 0x1000
_ALLOWED_ACE = 0
_DENIED_ACE = 1
_OS_AUTHORITIES = {
    "S-1-5-18", "S-1-5-32-544",  # SYSTEM and built-in administrators.
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",  # TrustedInstaller.
}
_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])",
                       re.IGNORECASE)


class _SecurityAttributes(ctypes.Structure):
    _fields_ = (("nLength", wintypes.DWORD), ("lpSecurityDescriptor", _ptr),
                ("bInheritHandle", wintypes.BOOL))


class _Acl(ctypes.Structure):
    _fields_ = (("revision", ctypes.c_byte), ("padding", ctypes.c_byte),
                ("size", wintypes.WORD), ("count", wintypes.WORD), ("reserved", wintypes.WORD))


class _AccessAce(ctypes.Structure):
    _fields_ = (("kind", ctypes.c_byte), ("flags", ctypes.c_ubyte),
                ("size", wintypes.WORD), ("mask", wintypes.DWORD), ("sid_start", wintypes.DWORD))


def _require(success):
    if not success:
        raise ctypes.WinError(ctypes.get_last_error())


def _sid_text(sid):
    buffer = _ptr()
    _require(_sid_to_text(sid, ctypes.byref(buffer)))
    try:
        return ctypes.wstring_at(buffer)
    finally:
        _free(buffer)


def _token_sid(token, information_class):
    size = wintypes.DWORD()
    if _token_info(token, information_class, None, 0, ctypes.byref(size)) or not size.value:
        raise PermissionError("could not size token SID")
    buffer = ctypes.create_string_buffer(size.value)
    _require(_token_info(token, information_class, buffer, size.value, ctypes.byref(size)))
    # TOKEN_USER and TOKEN_OWNER each start with a SID pointer.
    return _sid_text(_ptr.from_buffer(buffer))


def _account_sid():
    token = _ptr()
    _require(_open_token(_process(), 0x0008, ctypes.byref(token)))  # TOKEN_QUERY
    try:
        user = _token_sid(token, 1)
        if _token_sid(token, 4) != user:
            raise PermissionError("default NTFS owner differs from the relay account")
        return user
    finally:
        _close(token)


@contextmanager
def _attributes(sid, *, directory):
    inheritance = "OICI" if directory else ""
    descriptor = _ptr()
    sddl = f"O:{sid}D:P(A;{inheritance};FA;;;{sid})"
    _require(_to_descriptor(sddl, 1, ctypes.byref(descriptor), None))
    try:
        yield _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
    finally:
        _free(descriptor)


def _permissions(path):
    owner, dacl, descriptor = _ptr(), _ptr(), _ptr()
    error = _get_security(str(path), 1, 0x0005, ctypes.byref(owner), None,
                          ctypes.byref(dacl), None, ctypes.byref(descriptor))
    if error:
        raise ctypes.WinError(error)
    try:
        if not owner or not dacl:
            raise PermissionError("missing NTFS owner or access list")
        control, revision = wintypes.WORD(), wintypes.DWORD()
        _require(_descriptor_control(descriptor, ctypes.byref(control), ctypes.byref(revision)))
        entries = []
        for index in range(_Acl.from_address(dacl.value).count):
            address = _ptr()
            _require(_ace(dacl, index, ctypes.byref(address)))
            entry = _AccessAce.from_address(address.value)
            if entry.kind not in (_ALLOWED_ACE, _DENIED_ACE) or entry.size < ctypes.sizeof(_AccessAce):
                raise PermissionError("unsupported NTFS access entry")
            sid = _sid_text(address.value + _AccessAce.sid_start.offset)
            entries.append((entry.kind, entry.flags, entry.mask, sid))
        return _sid_text(owner), control.value, entries
    finally:
        _free(descriptor)


def _check_path_type(path, *, directory):
    info = path.lstat()
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PermissionError("NTFS reparse point in relay path")
    is_expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not is_expected or (not directory and info.st_nlink != 1):
        raise PermissionError("unsafe NTFS relay file")
    resolved = ctypes.create_unicode_buffer(32768)
    size = _long_path(str(path), resolved, len(resolved))
    if not 0 < size < len(resolved) or os.path.normcase(resolved.value) != os.path.normcase(str(path)):
        raise PermissionError("unverified NTFS path spelling")


def _hold_directory(path, handles):
    # Keep the whole name chain pinned while SQLite uses path-based opens.
    # Backup semantics opens a directory, and OPEN_REPARSE_POINT keeps the
    # handle on that component. No share-write or share-delete allows a
    # directory replacement, rename, or writable reparse-data handle.
    # FILE_LIST_DIRECTORY makes the share reservation a data-access open.
    handle = _create_file(str(path), 0x20081, 1, None, 3, 0x02200000, None)
    if handle == _ptr(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    handles.callback(_close, handle)
    attrs = (wintypes.DWORD * 2)()
    _require(_file_info(handle, 9, attrs, ctypes.sizeof(attrs)))  # FileAttributeTagInfo
    if not attrs[0] & stat.FILE_ATTRIBUTE_DIRECTORY or attrs[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PermissionError("unsafe NTFS directory handle")
    resolved = ctypes.create_unicode_buffer(32768)
    size = _handle_path(handle, resolved, len(resolved), 0)
    if (not 0 < size < len(resolved) or resolved.value[:4] != "\\\\?\\"
            or os.path.normcase(resolved.value[4:]) != os.path.normcase(str(path))):
        raise PermissionError("NTFS relay directory identity changed")


def _check_ancestor(path, sid, handles):
    _hold_directory(path, handles)
    _check_path_type(path, directory=True)
    owner, _, _ = _permissions(path)
    if owner not in _OS_AUTHORITIES | {sid}:
        raise PermissionError("unsafe NTFS relay ancestor")


def _check_private(path, sid, *, directory):
    _check_path_type(path, directory=directory)
    owner, control, entries = _permissions(path)
    flags = _INHERIT_FILES_AND_DIRS if directory else 0
    entries = [(kind, bits & ~_INHERITED, mask, account) for kind, bits, mask, account in entries]
    if (owner != sid or entries != [(_ALLOWED_ACE, flags, _FULL_FILE_ACCESS, sid)]
            or (directory and not control & _PROTECTED_DACL)):
        raise PermissionError("relay NTFS access is not owner-only")


def prepare_windows(drive, parts, version, handles):
    if not re.fullmatch(r"[a-zA-Z]:", drive) or any(
        part.endswith((" ", ".")) or re.search(r'[<>:"|?*\x00-\x1f]', part)
        or _RESERVED.fullmatch(part.split(".", 1)[0].rstrip())
        for part in parts
    ):
        raise ValueError("use a literal local NTFS file path")
    root = Path(drive + "\\")
    fs = ctypes.create_unicode_buffer(32)
    if (_drive_type(str(root)) != 3
            or not _volume(str(root), None, 0, None, None, None, fs, len(fs))
            or fs.value != "NTFS"):
        raise PermissionError("relay requires local fixed NTFS")
    sid = _account_sid()
    ancestor = root
    _check_ancestor(ancestor, sid, handles)
    for part in parts[:-2]:
        ancestor /= part
        _check_ancestor(ancestor, sid, handles)
    parent = ancestor / parts[-2]
    try:
        parent.lstat()
    except FileNotFoundError:
        with _attributes(sid, directory=True) as attributes:
            if not _create_directory(str(parent), ctypes.byref(attributes)):
                error = ctypes.get_last_error()
                if error != 183:  # Existing directory must still pass the private check.
                    raise ctypes.WinError(error)
    _hold_directory(parent, handles)
    _check_private(parent, sid, directory=True)
    path = parent / parts[-1]
    has_sidecars = False
    for suffix in _SIDECARS:
        sidecar = path.with_name(path.name + suffix)
        try:
            _check_private(sidecar, sid, directory=False)
        except FileNotFoundError:
            continue
        if suffix == "-journal":
            raise PermissionError("unexpected rollback journal")
        has_sidecars = True
    try:
        _check_private(path, sid, directory=False)
    except FileNotFoundError:
        if has_sidecars:
            raise PermissionError("orphaned relay sidecars")
        with _attributes(sid, directory=False) as attributes:
            handle = _create_file(
                str(path), 0xC0000000, 0, ctypes.byref(attributes), 1, 0x80, None,
            )  # GENERIC_READ | GENERIC_WRITE, CREATE_NEW, FILE_ATTRIBUTE_NORMAL
            if handle == _ptr(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            _close(handle)
        _check_private(path, sid, directory=False)
        return True
    with path.open("rb") as stream:
        _check_header(stream.read(100), version)
    return False
