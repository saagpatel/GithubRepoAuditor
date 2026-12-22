"""Coordinate cooperating archive writers in one history directory.

This does not make multiple files atomic or protect against nonparticipating
writers. Directory identity is checked after acquiring the lock and on exit.
"""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def history_directory_lock(directory: Path):
    if os.name == "nt":
        with _windows_history_lock(directory):
            yield
        return

    import fcntl

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:

            def check_directory():
                named = directory.stat(follow_symlinks=False)
                if not stat.S_ISDIR(named.st_mode) or not os.path.samestat(
                    opened, named
                ):
                    raise ValueError(f"History directory changed: {directory}")

            check_directory()
            yield
            check_directory()
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def _windows_history_lock(directory: Path):
    # Pin the directory without delete sharing and use its file identity for
    # the mutex name. Aliases of the same directory therefore share a lock.
    import ctypes
    from ctypes import wintypes

    class FileInfo(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("creation", wintypes.FILETIME),
            ("access", wintypes.FILETIME),
            ("write", wintypes.FILETIME),
            ("volume", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    get_info = kernel.GetFileInformationByHandle
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileInfo)]
    get_info.restype = wintypes.BOOL
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    create_mutex = kernel.CreateMutexW
    create_mutex.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    create_mutex.restype = wintypes.HANDLE
    wait = kernel.WaitForSingleObject
    wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    wait.restype = wintypes.DWORD
    release = kernel.ReleaseMutex
    release.argtypes = [wintypes.HANDLE]
    release.restype = wintypes.BOOL

    handle = create_file(str(directory.absolute()), 0x80, 3, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = FileInfo()
        if not get_info(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if (
            not info.attributes & 0x10
            or info.attributes & 0x400
            or not (info.index_high or info.index_low)
        ):
            raise ValueError(f"History directory identity unavailable: {directory}")
        name = f"Global\\GithubRepoAuditorHistory-{info.volume:08x}-{info.index_high:08x}-{info.index_low:08x}"
        mutex = create_mutex(None, False, name)
        if not mutex:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            result = wait(mutex, 0xFFFFFFFF)
            if result not in (0, 0x80):  # acquired or abandoned by a dead writer
                raise OSError(f"Unable to acquire history mutex: {result}")
            try:
                yield
            finally:
                if not release(mutex):
                    raise ctypes.WinError(ctypes.get_last_error())
        finally:
            close(mutex)
    finally:
        close(handle)
