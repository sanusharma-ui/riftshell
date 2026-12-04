"""core/job_object.py - Windows Job Objects for deterministic process-tree containment.

A Job Object created with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` guarantees that every
process assigned to it (and every descendant spawned afterwards) is terminated by the
kernel when the job handle is closed or ``TerminateJobObject`` is called, even if
RiftShell crashes. This removes the zombie dev-server / watcher class of bugs that
``taskkill /T`` heuristics cannot fully prevent.

On non-Windows platforms or when the Win32 API is unavailable the class degrades to a
no-op (``available`` is ``False``) so callers can fall back to ``taskkill``.
"""
from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import wintypes

_IS_WINDOWS = sys.platform == "win32"

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION_CLASS = 1
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001


class _BasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _ExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _BasicAccountingInformation(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
    ]
    k32.QueryInformationJobObject.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateJobObject.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


class ProcessJob:
    """Kill-on-close Windows Job Object. Safe no-op when unsupported."""

    def __init__(self) -> None:
        self._handle: int | None = None
        self._k32 = None
        self._lock = threading.Lock()
        self.error: str = ""
        if not _IS_WINDOWS:
            self.error = "Job Objects require Windows."
            return
        try:
            k32 = _kernel32()
            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            info = _ExtendedLimitInformation()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                handle,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                err = ctypes.get_last_error()
                k32.CloseHandle(handle)
                raise ctypes.WinError(err)
            self._k32 = k32
            self._handle = int(handle)
        except Exception as exc:  # pragma: no cover - exercised only on exotic hosts
            self.error = f"{type(exc).__name__}: {exc}"
            self._handle = None
            self._k32 = None

    @property
    def available(self) -> bool:
        return self._handle is not None

    def assign(self, pid: int) -> bool:
        """Place an existing process (and all its future descendants) into the job."""
        with self._lock:
            if self._handle is None or self._k32 is None or not pid:
                return False
            process = self._k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
            if not process:
                self.error = f"OpenProcess failed ({ctypes.get_last_error()})"
                return False
            try:
                if not self._k32.AssignProcessToJobObject(self._handle, process):
                    self.error = f"AssignProcessToJobObject failed ({ctypes.get_last_error()})"
                    return False
                return True
            finally:
                self._k32.CloseHandle(process)

    def active_processes(self) -> int:
        """Number of live processes currently contained in the job (-1 if unknown)."""
        with self._lock:
            if self._handle is None or self._k32 is None:
                return -1
            info = _BasicAccountingInformation()
            ok = self._k32.QueryInformationJobObject(
                self._handle,
                JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
                None,
            )
            return int(info.ActiveProcesses) if ok else -1

    def terminate(self, exit_code: int = 1) -> bool:
        """Immediately kill every process in the job tree."""
        with self._lock:
            if self._handle is None or self._k32 is None:
                return False
            return bool(self._k32.TerminateJobObject(self._handle, exit_code))

    def close(self) -> None:
        """Close the handle; ``KILL_ON_JOB_CLOSE`` reaps any survivors."""
        with self._lock:
            if self._handle is not None and self._k32 is not None:
                self._k32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self) -> ProcessJob:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __del__(self) -> None:  # pragma: no cover - defensive
        try:
            self.close()
        except Exception:
            pass
