"""Drag & Drop von Dateien aus dem Explorer in ein Tk-Fenster (Windows, ohne Zusatzbibliothek).

Das Fenster wird für WM_DROPFILES registriert; die Fensterprozedur wird so ergänzt, dass abgelegte
Pfade (Unicode, auch mit Umlauten) an eine Python-Funktion übergeben werden.
"""

import ctypes
import sys
from ctypes import wintypes

WM_DROPFILES = 0x0233
GWLP_WNDPROC = -4


def enable(window, sink):
    """Übergibt sink(liste_von_pfaden), wenn Dateien auf das Fenster gezogen werden.
    Wichtig: sink wird mitten in der Windows-Nachrichtenverarbeitung aufgerufen und darf daher KEINE
    Tk-Funktionen benutzen (z.B. nur queue.put) – das Fenster holt die Pfade selbst ab.
    Gibt False zurück, wenn Drag & Drop hier nicht verfügbar ist."""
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
        hwnd = int(window.wm_frame(), 16)              # äußeres Fenster (mit Titelleiste)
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
        window._windrop_keepalive = new_proc          # Referenz halten, sonst stürzt Windows ab
        window._windrop_hwnd = hwnd
        return True
    except Exception:
        return False
