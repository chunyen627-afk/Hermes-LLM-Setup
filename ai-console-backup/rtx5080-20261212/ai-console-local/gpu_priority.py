"""Give the panel's Basalt worker a larger WDDM scheduling share while it computes."""
import ctypes
from ctypes import wintypes


def prefer_model(pid):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    graphics = ctypes.WinDLL('gdi32')
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    set_priority = graphics.D3DKMTSetProcessSchedulingPriorityClass
    set_priority.argtypes = [wintypes.HANDLE, ctypes.c_int]
    get_priority = graphics.D3DKMTGetProcessSchedulingPriorityClass
    get_priority.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_int)]
    handle = kernel.OpenProcess(0x1FFFFF, False, pid)  # PROCESS_ALL_ACCESS on our own worker
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        above_normal = 3
        status = set_priority(handle, above_normal)
        if status:
            raise OSError(f'GPU 排程設定失敗（0x{status & 0xffffffff:08x}）')
        actual = ctypes.c_int()
        if get_priority(handle, ctypes.byref(actual)) or actual.value != above_normal:
            raise OSError('無法確認模型的 GPU 優先順序')
    finally:
        kernel.CloseHandle(handle)
