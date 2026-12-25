"""Drag and drop of files from Explorer onto a Tk window (Windows, without an extra library).

The window is registered for WM_DROPFILES, and its window procedure is extended to pass the dropped
paths (Unicode, umlauts included) to a Python function.
"""

import ctypes
import sys
from ctypes import wintypes

WM_DROPFILES = 0x0233
GWLP_WNDPROC = -4


def enable(window, sink):
    """Calls sink(list_of_paths) when files are dropped onto the window.
    Important: sink is called in the middle of Windows' message handling and must therefore not use ANY
    Tk functions (just queue.put, for example); the window fetches the paths itself.
    Returns False if drag and drop is not available here."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32")
        lresult = ctypes.c_ssize_t
        wndproc_t = ctypes.WINFUNCTYPE(lresult, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.SetWindowLongPtrW.restype = ctypes.c_void_p
        user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        user32.CallWindowProcW.restype = lresult
        user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                                           wintypes.WPARAM, wintypes.LPARAM]
        shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
        shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        shell32.DragQueryFileW.restype = wintypes.UINT
        shell32.DragFinish.argtypes = [ctypes.c_void_p]

        window.update_idletasks()
        hwnd = int(window.wm_frame(), 16)              # outer window (with title bar)
        old = {}

        def proc(h, msg, wp, lp):
            if msg == WM_DROPFILES:
                files = []
                try:
                    n = shell32.DragQueryFileW(wp, 0xFFFFFFFF, None, 0)
                    for i in range(n):
                        length = shell32.DragQueryFileW(wp, i, None, 0)
                        buf = ctypes.create_unicode_buffer(length + 1)
                        shell32.DragQueryFileW(wp, i, buf, length + 1)
                        files.append(buf.value)
                finally:
                    shell32.DragFinish(wp)
                sink(files)
                return 0
            return user32.CallWindowProcW(old["proc"], h, msg, wp, lp)

        new_proc = wndproc_t(proc)
        old["proc"] = user32.SetWindowLongPtrW(hwnd, GWLP_WNDPROC, ctypes.cast(new_proc, ctypes.c_void_p))
        shell32.DragAcceptFiles(hwnd, True)
        window._windrop_keepalive = new_proc          # keep a reference, otherwise Windows crashes
        window._windrop_hwnd = hwnd
        return True
    except Exception:
        return False
