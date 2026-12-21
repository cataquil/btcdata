"""Keep Windows (and the screen) awake while a logger runs.

On laptops with Modern Standby, the PC drops its network as soon as the screen turns off,
so the request includes the display. Windows restores normal power settings when the
calling thread (the script) exits. No-op on other OSes.
"""
import sys

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


def keep_awake():
    if sys.platform != "win32":
        return False
    import ctypes
    ok = ctypes.windll.kernel32.SetThreadExecutionState(
        ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
    return bool(ok)
