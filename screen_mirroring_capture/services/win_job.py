"""Windows Job Object guard with explicit 64-bit-safe ctypes signatures to prevent orphaned subprocesses."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from ctypes import wintypes

log = logging.getLogger(__name__)

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


if sys.platform == "win32":

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


def _load_kernel32() -> ctypes.WinDLL | None:
    if sys.platform != "win32":
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except OSError:
        return None

    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = wintypes.HANDLE

    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.SetInformationJobObject.restype = wintypes.BOOL

    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL

    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE

    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


class ProcessJobGuard:
    """Assigns child processes to a Windows Job Object with KILL_ON_JOB_CLOSE.

    When the parent process terminates (even via crash or Task Manager), the OS
    kernel automatically terminates all assigned child processes (e.g. ffmpeg).
    Non-Windows platforms operate as a clean no-op.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._k32: ctypes.WinDLL | None = None
        self._job_handle: int | None = None
        if sys.platform == "win32":
            self._init_job_object()

    def _init_job_object(self) -> None:
        k32 = _load_kernel32()
        if k32 is None:
            return
        handle = k32.CreateJobObjectW(None, None)
        if not handle:
            log.debug("ProcessJobGuard: CreateJobObjectW failed (err=%d)", ctypes.get_last_error())
            return
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = k32.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            log.debug("ProcessJobGuard: SetInformationJobObject failed (err=%d)", ctypes.get_last_error())
            k32.CloseHandle(handle)
            return
        self._k32 = k32
        self._job_handle = int(handle)

    @property
    def active(self) -> bool:
        with self._lock:
            return self._job_handle is not None

    def assign_pid(self, pid: int) -> bool:
        """Bind *pid* to the Job Object; returns True on success."""
        if pid <= 0 or sys.platform != "win32":
            return False
        with self._lock:
            k32 = self._k32
            job_handle = self._job_handle
        if k32 is None or not job_handle:
            return False
        proc_handle = k32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid))
        if not proc_handle:
            log.debug("ProcessJobGuard: OpenProcess(%d) failed (err=%d)", pid, ctypes.get_last_error())
            return False
        try:
            ok = bool(k32.AssignProcessToJobObject(job_handle, proc_handle))
            if not ok:
                log.debug(
                    "ProcessJobGuard: AssignProcessToJobObject(%d) failed (err=%d)",
                    pid,
                    ctypes.get_last_error(),
                )
            return ok
        finally:
            k32.CloseHandle(proc_handle)

    def close(self) -> None:
        with self._lock:
            k32 = self._k32
            handle = self._job_handle
            self._job_handle = None
        if k32 is not None and handle:
            try:
                k32.CloseHandle(handle)
            except Exception:
                pass


_DEFAULT_GUARD_LOCK = threading.Lock()
_DEFAULT_GUARD: ProcessJobGuard | None = None


def get_default_job_guard() -> ProcessJobGuard:
    """Return the process-wide ProcessJobGuard singleton."""
    global _DEFAULT_GUARD
    guard = _DEFAULT_GUARD
    if guard is not None:
        return guard
    with _DEFAULT_GUARD_LOCK:
        if _DEFAULT_GUARD is None:
            _DEFAULT_GUARD = ProcessJobGuard()
        return _DEFAULT_GUARD
