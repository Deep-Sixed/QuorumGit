"""ctypes bindings used by the Windows feasibility experiments. Experiment code only."""
import ctypes
import ctypes.wintypes as wt

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
HANDLE = wt.HANDLE
PROCESS_TERMINATE, SYNCHRONIZE, PROCESS_QUERY_LIMITED_INFORMATION = 0x0001, 0x00100000, 0x1000
OBSERVE = PROCESS_TERMINATE | SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x0800
JobObjectExtendedLimitInformation = 9
HANDLE_FLAG_INHERIT = 1
WAIT_OBJECT_0, WAIT_TIMEOUT = 0, 0x102


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


k32.CreateJobObjectW.restype = HANDLE
k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
k32.SetInformationJobObject.restype = wt.BOOL
k32.SetInformationJobObject.argtypes = [HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
k32.AssignProcessToJobObject.restype = wt.BOOL
k32.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
k32.IsProcessInJob.restype = wt.BOOL
k32.IsProcessInJob.argtypes = [HANDLE, HANDLE, ctypes.POINTER(wt.BOOL)]
k32.OpenProcess.restype = HANDLE
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.GetProcessTimes.restype = wt.BOOL
k32.GetProcessTimes.argtypes = [HANDLE] + [ctypes.POINTER(wt.FILETIME)] * 4
k32.TerminateProcess.restype = wt.BOOL
k32.TerminateProcess.argtypes = [HANDLE, wt.UINT]
k32.WaitForSingleObject.restype = wt.DWORD
k32.WaitForSingleObject.argtypes = [HANDLE, wt.DWORD]
k32.GetCurrentProcess.restype = HANDLE
k32.GetCurrentProcess.argtypes = []
k32.CloseHandle.restype = wt.BOOL
k32.CloseHandle.argtypes = [HANDLE]
k32.SetHandleInformation.restype = wt.BOOL
k32.SetHandleInformation.argtypes = [HANDLE, wt.DWORD, wt.DWORD]


def err() -> int:
    return ctypes.get_last_error()


def open_process(pid: int, access: int = OBSERVE):
    return k32.OpenProcess(access, False, pid)


def creation_time(handle) -> int | None:
    c, e, k, u = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
    if not k32.GetProcessTimes(handle, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
        return None
    return (c.dwHighDateTime << 32) | c.dwLowDateTime


def in_job(handle, job=None) -> bool | None:
    flag = wt.BOOL()
    if not k32.IsProcessInJob(handle, job, ctypes.byref(flag)):
        return None
    return bool(flag.value)


def exited(handle, wait_ms: int = 0) -> bool:
    return k32.WaitForSingleObject(handle, wait_ms) == WAIT_OBJECT_0


def kill_on_close_job(allow_breakaway: bool = False):
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None, err()
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | (
        JOB_OBJECT_LIMIT_BREAKAWAY_OK if allow_breakaway else 0)
    if not k32.SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                       ctypes.byref(info), ctypes.sizeof(info)):
        return None, err()
    return job, 0
