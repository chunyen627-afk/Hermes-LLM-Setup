import ctypes as C
from ctypes import wintypes as W
import msvcrt
import os
from pathlib import Path
import subprocess
import psutil
ROOT = Path(__file__).resolve().parent

K = C.WinDLL('kernel32', use_last_error=True)
SIZE = C.c_size_t

class Limits(C.Structure):
    _fields_ = [('process_time', C.c_longlong), ('job_time', C.c_longlong),
                ('flags', W.DWORD), ('min_ws', SIZE), ('max_ws', SIZE),
                ('active_limit', W.DWORD), ('affinity', SIZE),
                ('priority', W.DWORD), ('scheduling', W.DWORD)]

class IO(C.Structure):
    _fields_ = [(n, C.c_ulonglong) for n in ('read_ops','write_ops','other_ops','read_bytes','write_bytes','other_bytes')]

class Extended(C.Structure):
    _fields_ = [('limits', Limits), ('io', IO), ('process_memory', SIZE),
                ('job_memory', SIZE), ('peak_process_memory', SIZE), ('peak_job_memory', SIZE)]

class Startup(C.Structure):
    _fields_ = [('cb', W.DWORD), ('reserved', W.LPWSTR), ('desktop', W.LPWSTR),
                ('title', W.LPWSTR), ('x', W.DWORD), ('y', W.DWORD),
                ('width', W.DWORD), ('height', W.DWORD), ('chars_x', W.DWORD),
                ('chars_y', W.DWORD), ('fill', W.DWORD), ('flags', W.DWORD),
                ('show', W.WORD), ('reserved_size', W.WORD), ('reserved_ptr', C.c_void_p),
                ('stdin', W.HANDLE), ('stdout', W.HANDLE), ('stderr', W.HANDLE)]

class ProcessInfo(C.Structure):
    _fields_ = [('process', W.HANDLE), ('thread', W.HANDLE), ('pid', W.DWORD), ('tid', W.DWORD)]

for name, restype, argtypes in [
    ('CreateMutexW', W.HANDLE, [C.c_void_p, W.BOOL, W.LPCWSTR]),
    ('CreateJobObjectW', W.HANDLE, [C.c_void_p, W.LPCWSTR]),
    ('SetInformationJobObject', W.BOOL, [W.HANDLE, C.c_int, C.c_void_p, W.DWORD]),
    ('QueryInformationJobObject', W.BOOL, [W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p]),
    ('CreateProcessW', W.BOOL, [W.LPCWSTR, W.LPWSTR, C.c_void_p, C.c_void_p, W.BOOL, W.DWORD, C.c_void_p, W.LPCWSTR, C.POINTER(Startup), C.POINTER(ProcessInfo)]),
    ('AssignProcessToJobObject', W.BOOL, [W.HANDLE, W.HANDLE]),
    ('ResumeThread', W.DWORD, [W.HANDLE]),
    ('TerminateProcess', W.BOOL, [W.HANDLE, W.UINT]),
    ('GetExitCodeProcess', W.BOOL, [W.HANDLE, C.POINTER(W.DWORD)]),
    ('CloseHandle', W.BOOL, [W.HANDLE]),
]:
    fn = getattr(K, name)
    fn.restype, fn.argtypes = restype, argtypes

def checked(value):
    if not value: raise C.WinError(C.get_last_error())
    return value

def save_json(path, value):
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)

class ServiceJob:
    def __init__(self):
        self.handle = checked(K.CreateJobObjectW(None, None))
        self.process = None
        limits = Extended()
        limits.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        try: checked(K.SetInformationJobObject(self.handle, 9, C.byref(limits), C.sizeof(limits)))
        except Exception:
            self.close()
            raise

    def launch(self, command):
        info, start = ProcessInfo(), Startup()
        start.cb = C.sizeof(start)
        start.flags = 0x100  # STARTF_USESTDHANDLES
        with open(ROOT/'model-startup.log', 'ab', buffering=0) as log, open(os.devnull, 'rb') as stdin:
            for f in (log, stdin): os.set_inheritable(f.fileno(), True)
            start.stdin = msvcrt.get_osfhandle(stdin.fileno())
            start.stdout = start.stderr = msvcrt.get_osfhandle(log.fileno())
            checked(K.CreateProcessW(None, C.create_unicode_buffer(subprocess.list2cmdline(command)),
                    None, None, True, 0x08000004, None, str(ROOT), C.byref(start), C.byref(info)))
        try:
            # Suspended until assigned: even very fast children cannot escape ownership.
            checked(K.AssignProcessToJobObject(self.handle, info.process))
            self.root_process = psutil.Process(info.pid)
            if K.ResumeThread(info.thread) == 0xFFFFFFFF: raise C.WinError(C.get_last_error())
            self.process = info.process
        except Exception:
            K.TerminateProcess(info.process, 1)
            K.CloseHandle(info.process)
            raise
        finally: K.CloseHandle(info.thread)

    def pids(self):
        if not self.handle: return []
        buf = C.create_string_buffer(16384)
        checked(K.QueryInformationJobObject(self.handle, 3, buf, len(buf), None))
        count = W.DWORD.from_buffer(buf, 4).value
        return list((SIZE * count).from_buffer(buf, 8))

    def processes(self):
        """Include subjobs used by the Windows Store Python launcher."""
        owned = set()
        for pid in self.pids():
            try:
                owned.add(psutil.Process(pid))
            except psutil.NoSuchProcess:
                pass
        root = getattr(self, 'root_process', None)
        if root and root.is_running():
            try:
                owned.update(root.children(recursive=True))
            except psutil.NoSuchProcess:
                pass
        return owned

    def exit_code(self):
        result = W.DWORD(259)
        if self.process: checked(K.GetExitCodeProcess(self.process, C.byref(result)))
        return result.value

    def close(self):
        if self.handle: K.CloseHandle(self.handle); self.handle = None
        if self.process: K.CloseHandle(self.process); self.process = None
