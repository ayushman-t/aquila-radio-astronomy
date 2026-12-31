# Aquila Radio Astronomy. Ayushman Tripathi, www.radioastronomy.in
"""Windows runs a program without a window as a background job, on the slow cores at a low
clock. A capture then falls behind the receiver. This asks for the normal speed, for this
process only; other systems need nothing."""
import os


def full_speed():
    """True when the request was accepted."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetCurrentProcess.restype = w.HANDLE
        k.SetPriorityClass.argtypes = [w.HANDLE, w.DWORD]
        k.SetProcessInformation.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]

        class Throttling(ctypes.Structure):
            _fields_ = [("version", w.ULONG), ("control", w.ULONG), ("state", w.ULONG)]
        me = k.GetCurrentProcess()
        t = Throttling(1, 1, 0)                 # execution speed: never throttled
        a = k.SetProcessInformation(me, 4, ctypes.byref(t), ctypes.sizeof(t))
        b = k.SetPriorityClass(me, 0x8000)      # above normal
        return bool(a and b)
    except Exception:
        return False
