"""Windows owner and access-list helpers. Import this only on Windows."""

import ctypes
from ctypes import wintypes


# Everyone, Authenticated Users, and Builtin Users. Names change with the
# display language. These SIDs do not.
_WORLD = {"S-1-1-0", "S-1-5-11", "S-1-5-32-545"}
# Write, append, delete, change the list, take ownership, or generic write/all.
_WRITE = 0x500D0116
_INHERIT_ONLY = 0x08
_ALLOWED = 0
_DENIED = 1


class _Attributes(ctypes.Structure):
    _fields_ = (
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    )


class _Acl(ctypes.Structure):
    _fields_ = (
        ("revision", ctypes.c_byte),
        ("padding", ctypes.c_byte),
        ("size", wintypes.WORD),
        ("count", wintypes.WORD),
        ("reserved", wintypes.WORD),
    )


class _Ace(ctypes.Structure):
    _fields_ = (
        ("kind", ctypes.c_byte),
        ("flags", ctypes.c_ubyte),
        ("size", wintypes.WORD),
        ("mask", wintypes.DWORD),
        ("sid_start", wintypes.DWORD),
    )


class Unreadable(OSError):
    """The access list could not be read well enough to call it private."""


def _libraries():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    return kernel, security


def _sid_text(security, sid):
    convert = security.ConvertSidToStringSidW
    convert.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    convert.restype = wintypes.BOOL
    text = ctypes.c_void_p()
    if not convert(sid, ctypes.byref(text)):
        raise OSError(ctypes.get_last_error(), "cannot format an account SID")
    kernel, _security = _libraries()
    try:
        return ctypes.wstring_at(text).upper()
    finally:
        kernel.LocalFree(text)


def _token_sid(security, token, info_class):
    query = security.GetTokenInformation
    query.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    query.restype = wintypes.BOOL
    size = wintypes.DWORD()
    query(token, info_class, None, 0, ctypes.byref(size))
    if not size.value:
        raise OSError(ctypes.get_last_error(), "cannot size the account SID")
    buffer = ctypes.create_string_buffer(size.value)
    if not query(token, info_class, buffer, size.value, ctypes.byref(size)):
        raise OSError(ctypes.get_last_error(), "cannot read the account SID")
    return _sid_text(security, ctypes.c_void_p.from_buffer(buffer))


def _account_pair():
    """Token user (class 1) and the token's default owner (class 4).

    They match for a medium token. An elevated administrator's default owner
    is the Administrators group, and that is who a new directory is assigned to.
    """
    kernel, security = _libraries()
    process = kernel.GetCurrentProcess
    process.argtypes = ()
    process.restype = wintypes.HANDLE
    opener = security.OpenProcessToken
    opener.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))
    opener.restype = wintypes.BOOL
    token = ctypes.c_void_p()
    if not opener(process(), 0x0008, ctypes.byref(token)):
        raise OSError(ctypes.get_last_error(), "cannot open the process token")
    closer = kernel.CloseHandle
    closer.argtypes = (wintypes.HANDLE,)
    closer.restype = wintypes.BOOL
    try:
        return _token_sid(security, token, 1), _token_sid(security, token, 4)
    finally:
        closer(token)


def account_sid():
    user, _default = _account_pair()
    return user


def default_owner():
    _user, owner_sid = _account_pair()
    return owner_sid


def acceptable_owner(path):
    user, owner_sid = _account_pair()
    return owner(path) in {user, owner_sid}


def _descriptor(security, sddl):
    convert = security.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
    )
    convert.restype = wintypes.BOOL
    descriptor = ctypes.c_void_p()
    if not convert(sddl, 1, ctypes.byref(descriptor), None):
        raise OSError(ctypes.get_last_error(), "cannot build a private access list")
    return descriptor


def create_directory(path, sid):
    kernel, security = _libraries()
    descriptor = _descriptor(security, f"O:{default_owner()}D:P(A;OICI;FA;;;{sid})")
    create = kernel.CreateDirectoryW
    create.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(_Attributes))
    create.restype = wintypes.BOOL
    attributes = _Attributes(ctypes.sizeof(_Attributes), descriptor, False)
    try:
        if create(str(path), ctypes.byref(attributes)):
            return True
        if ctypes.get_last_error() != 183:
            raise OSError(ctypes.get_last_error(), "cannot create a private directory")
        return False
    finally:
        kernel.LocalFree(descriptor)


def set_security(path, sid, *, directory):
    kernel, security = _libraries()
    inherit = "OICI" if directory else ""
    owner_sid = default_owner()
    descriptor = _descriptor(security, f"O:{owner_sid}D:P(A;{inherit};FA;;;{sid})")
    setter = security.SetFileSecurityW
    setter.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p)
    setter.restype = wintypes.BOOL
    try:
        if setter(str(path), 0x80000005, descriptor):
            return
        error = ctypes.get_last_error()
        # The owner write is unnecessary when this token already owns the object.
        if owner(path) in {sid, owner_sid} and setter(str(path), 0x80000004, descriptor):
            return
        raise OSError(error, "cannot set a private access list")
    finally:
        kernel.LocalFree(descriptor)


def owner(path):
    kernel, security = _libraries()
    query = security.GetNamedSecurityInfoW
    query.argtypes = (
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    )
    query.restype = wintypes.DWORD
    found = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    error = query(str(path), 1, 1, ctypes.byref(found), None, None, None, ctypes.byref(descriptor))
    if error:
        raise OSError(error, "cannot read the directory owner")
    try:
        return _sid_text(security, found)
    finally:
        kernel.LocalFree(descriptor)


def _dacl(path):
    kernel, security = _libraries()
    query = security.GetNamedSecurityInfoW
    query.argtypes = (
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    )
    query.restype = wintypes.DWORD
    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    error = query(str(path), 1, 4, None, None, ctypes.byref(dacl), None, ctypes.byref(descriptor))
    if error:
        raise OSError(error, "cannot read the access list")
    return kernel, security, dacl, descriptor


def _ace(security, dacl, index):
    getter = security.GetAce
    getter.argtypes = (ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))
    getter.restype = wintypes.BOOL
    address = ctypes.c_void_p()
    if not getter(dacl, index, ctypes.byref(address)) or not address:
        raise Unreadable("cannot read an access entry")
    entry = _Ace.from_address(address.value)
    if entry.kind not in (_ALLOWED, _DENIED) or entry.size < ctypes.sizeof(_Ace):
        raise Unreadable("unsupported access entry")
    sid = _sid_text(security, address.value + _Ace.sid_start.offset)
    return entry.kind, entry.flags, entry.mask, sid


def restricted(path):
    """True only when the list was read and world SIDs have no write on this directory.

    None means the list could not be read. Never returns True on a guess.
    """
    try:
        kernel, security, dacl, descriptor = _dacl(path)
    except OSError:
        return None
    try:
        if not dacl:
            return False
        count = _Acl.from_address(dacl.value).count
        for index in range(count):
            kind, flags, mask, sid = _ace(security, dacl, index)
            if kind != _ALLOWED or flags & _INHERIT_ONLY:
                continue
            if sid in _WORLD and mask & _WRITE:
                return False
        return True
    except (OSError, Unreadable, ValueError):
        return None
    finally:
        kernel.LocalFree(descriptor)
