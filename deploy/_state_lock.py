"""Serialize installer commands for one state directory. The system drops the lock when the process ends."""

import hashlib
import os
import time


WAIT_SECONDS = 30
_ACQUIRED = 0
_PREVIOUS_HOLDER_DIED = 0x80
_TIMED_OUT = 0x102


def _posix(parent):
    import fcntl

    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("another installer command is running") from None
                time.sleep(0.1)
    except BaseException:
        os.close(fd)
        raise
    return lambda: os.close(fd)


def _windows(key):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateMutexW
    create.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    create.restype = wintypes.HANDLE
    wait = kernel.WaitForSingleObject
    wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    wait.restype = wintypes.DWORD
    unlock = kernel.ReleaseMutex
    unlock.argtypes = (wintypes.HANDLE,)
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    digest = hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()
    handle = create(None, False, "Global\\CurrierForge-installer-" + digest)
    if not handle:
        raise OSError(ctypes.get_last_error(), "cannot open the installer lock")
    result = wait(handle, WAIT_SECONDS * 1000)
    if result not in (_ACQUIRED, _PREVIOUS_HOLDER_DIED):
        close(handle)
        if result == _TIMED_OUT:
            raise TimeoutError("another installer command is running")
        raise OSError("cannot wait for the installer lock")

    def release():
        unlock(handle)
        close(handle)

    return release


def acquire(parent, key):
    """Wait for the lock and return its release function. Nothing is written to disk."""
    return _windows(key) if os.name == "nt" else _posix(parent)
