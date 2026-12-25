"""Building blocks for a user interface in the style of Windows 11 (Tk + Pillow), light and dark.

Tk draws no antialiased round shapes and knows no icons. Round corners, switches and icons are therefore small images
made by Pillow (the icons from the icon font of Windows); surfaces and text come from Tk. Menus and tips are windows of their own
without borders, which Windows 11 gives round corners and a shadow.

Colours are module variables (BG, CARD, TEXT, …). set_theme() swaps them between the light and the dark palette; widgets
read them when they are created or drawn, and the user interface is rebuilt afterwards. Measures in the code are in points at 100 %, px()
converts them to the scaling of the screen.
"""

import collections
import ctypes
import os
import sys
import time
import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageTk

# ---------------------------------------------------------------------------------------- Colours
LIGHT = dict(
    BG="#f3f3f3", CARD="#fbfbfb", BORDER="#e3e3e3", SEPARATOR="#dcdcdc", DOC="#e6e6e6",
    TEXT="#1a1a1a", TEXT2="#5d5d5d", TEXT3="#8a8a8a",
    BTN="#fdfdfd", BTN_HOVER="#f8f8f8", BTN_PRESS="#f0f0f0", BTN_BORDER="#d0d0d0",
    HOVER="#e8e8e8", PRESS="#e2e2e2", SELECT="#dfdfdf",
    FLYOUT="#fafafa", FLYOUT_BORDER="#cccccc", FLYOUT_HOVER="#ececec",
    FIELD="#ffffff", TRACK="#d2d2d2", SWITCH="#868686", THUMB="#9c9c9c", THUMB_HOVER="#707070",
    GREEN="#0f7b0f", RED="#c42b1c", ORANGE="#9d5d00",
)
DARK = dict(
    BG="#202020", CARD="#2b2b2b", BORDER="#373737", SEPARATOR="#343434", DOC="#181818",
    TEXT="#ffffff", TEXT2="#bdbdbd", TEXT3="#8c8c8c",
    BTN="#2d2d2d", BTN_HOVER="#333333", BTN_PRESS="#282828", BTN_BORDER="#434343",
    HOVER="#2e2e2e", PRESS="#292929", SELECT="#383838",
    FLYOUT="#2c2c2c", FLYOUT_BORDER="#474747", FLYOUT_HOVER="#3a3a3a",
    FIELD="#1e1e1e", TRACK="#454545", SWITCH="#9b9b9b", THUMB="#8a8a8a", THUMB_HOVER="#b5b5b5",
    GREEN="#6ccb5f", RED="#ff99a4", ORANGE="#f0b45a",
)
globals().update(LIGHT)
ACCENT, ACCENT_HOVER, ACCENT_PRESS, ON_ACCENT, ACCENT_TEXT = "#0067c0", "#1a76c6", "#3385cc", "#ffffff", "#0067c0"
IS_DARK = False

SS = 4                    # supersampling for antialiasing
S = 1.0                   # scaling of the screen (init, rescale)
FONT = FONT_BOLD = FONT_TITLE = "Segoe UI"
FONT_MONO = "Consolas"


def accent(dark=None):
    """The accent colour of Windows in the shade that Microsoft's own programs use: light on dark, dark on light (without an argument
    for the theme that is active now)"""
    dark = IS_DARK if dark is None else dark
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\Accent") as key:
            p = winreg.QueryValueEx(key, "AccentPalette")[0]
        i = 4 if dark else 16                          # eight shades of four bytes each, from the lightest to the darkest
        return "#{:02x}{:02x}{:02x}".format(*p[i:i + 3])
    except (ImportError, OSError, IndexError, TypeError):
        return "#4cc2ff" if dark else "#0067c0"


def luminance(color):
    """Luminance 0..1 (WCAG)"""
    return sum(f * (v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)
               for f, v in zip((0.2126, 0.7152, 0.0722), (x / 255 for x in _rgba(color)[:3])))


def set_theme(dark):
    """Activate the light or dark palette (rebuild the user interface afterwards)."""
    global IS_DARK, ACCENT, ACCENT_HOVER, ACCENT_PRESS, ON_ACCENT, ACCENT_TEXT
    IS_DARK = bool(dark)
    globals().update(DARK if IS_DARK else LIGHT)
    ACCENT = accent()
    ACCENT_HOVER, ACCENT_PRESS = blend(ACCENT, BG, 0.1), blend(ACCENT, BG, 0.2)
    ON_ACCENT = "#000000" if luminance(ACCENT) > 0.18 else "#ffffff"      # whichever stands out better from it
    ACCENT_TEXT = ACCENT                                                    # accent colour as text: readable on BG
    for _ in range(8):
        a, b = sorted((luminance(ACCENT_TEXT), luminance(BG)))
        if (b + 0.05) / (a + 0.05) >= 4.5:
            break
        ACCENT_TEXT = blend(ACCENT_TEXT, TEXT, 0.15)
    _cache.clear()


def system_dark():
    """True if Windows is set to the dark theme for apps."""
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def px(v):
    return max(1, int(round(v * S)))


def line_width():
    """Thickness of a fine line in pixels"""
    return max(1, int(S))


def init(root, place=None):
    """Set scaling and fonts (call it before building the user interface). place: where the window is going to open"""
    global FONT, FONT_BOLD, FONT_TITLE, FONT_MONO
    rescale(root, place)
    _fonts.clear()
    fams = set(tkfont.families(root))
    if "Segoe UI Semibold" in fams:
        FONT_BOLD = FONT_TITLE = "Segoe UI Semibold"
    if {"Segoe UI Variable Text", "Segoe UI Variable Text Semibold", "Segoe UI Variable Display Semib"} <= fams:
        FONT, FONT_BOLD, FONT_TITLE = "Segoe UI Variable Text", "Segoe UI Variable Text Semibold", "Segoe UI Variable Display Semib"
    if "Cascadia Mono" in fams:
        FONT_MONO = "Cascadia Mono"
    root.configure(bg=BG)
    root.bind_all("<ButtonPress>", _click, add="+")
    for event in ("<<NextWindow>>", "<<PrevWindow>>"):           # this is what Tk calls the Tab key, without and with Shift
        root.bind_all(event, lambda e: _set_keyboard(True), add="+")
    root.bind_all("<MouseWheel>", _wheel)


def rescale(root, place=None):
    """Set S to the screen the window is on (or the point place); True if it has changed"""
    global S
    try:
        if place:
            dpi = ctypes.c_uint()
            ctypes.windll.shcore.GetDpiForMonitor(ctypes.c_void_p(_monitor(*place)), 0, ctypes.byref(dpi), ctypes.byref(ctypes.c_uint()))
            dpi = dpi.value
        else:
            dpi = ctypes.windll.user32.GetDpiForWindow(int(root.wm_frame(), 16))
    except (AttributeError, OSError, ValueError):
        dpi = 0
    new = (dpi or root.winfo_fpixels("1i")) / 96.0
    if abs(new - S) < 0.01:
        return False
    S = new
    root.tk.call("tk", "scaling", S * 96 / 72)
    _cache.clear()
    return True


def dpi_aware():
    """Sharp display on every screen, even if they are scaled differently (before the window is created)."""
    if sys.platform != "win32":
        return
    for level in (lambda: ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)),
                  lambda: ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0,
                  lambda: ctypes.windll.user32.SetProcessDPIAware()):
        try:
            if level():
                return
        except (AttributeError, OSError):
            pass


def titlebar(window):
    """Title bar in the colour of the window (Windows 11), so that the window looks like one piece;
    in the dark theme also with light icons for minimize/maximize/close."""
    if sys.platform != "win32":
        return
    try:
        window.update_idletasks()
        hwnd = int(window.wm_frame(), 16)

        def cref(h):
            h = h.lstrip("#")
            return ctypes.c_int(int(h[4:6] + h[2:4] + h[0:2], 16))
        dwm = ctypes.windll.dwmapi
        for attr, val in ((20, ctypes.c_int(int(IS_DARK))), (35, cref(BG)), (36, cref(TEXT)), (34, cref(BG))):
            dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


def font(size=14, bold=False, title=False, mono=False):
    """Font in points at 100 %; bold: semibold, title: semibold for large headings"""
    return (FONT_MONO if mono else FONT_TITLE if title else FONT_BOLD if bold else FONT, -px(size), "normal")


_fonts = {}


def text_width(text, fnt):
    """Width of text in pixels in the font fnt (tuple from font())."""
    f = _fonts.get(fnt)
    if f is None:
        f = _fonts[fnt] = tkfont.Font(family=fnt[0], size=fnt[1], weight=fnt[2])
    return f.measure(text)


def shorten(text, fnt, space, middle=False):
    """Shorten text to space pixels and append "…"; middle=True keeps the beginning and the end (file names: the
    extension always stays, a number at the end mostly stays visible). If the text fits, it is returned unchanged."""
    if space <= 0 or text_width(text, fnt) <= space:
        return text
    dot = text.rfind(".")
    ending = len(text) - dot if middle and len(text) - 6 <= dot > 0 else 0      # ".pdf" stays whole

    def part(k):
        if not middle:
            return text[:k].rstrip() + "…"
        tail = min(max(k // 3, ending), k)
        return text[:k - tail].rstrip() + "…" + (text[len(text) - tail:].lstrip() if tail else "")
    lo, hi = 0, len(text)                       # largest k for which the shortened text still fits
    while lo < hi:
        k = (lo + hi + 1) // 2
        if text_width(part(k), fnt) <= space:
            lo = k
        else:
            hi = k - 1
    return part(lo)


def blend(c1, c2, t):
    """Colour between c1 (t=0) and c2 (t=1)."""
    a, b = _rgba(c1), _rgba(c2)
    return "#" + "".join(f"{round(a[i] + (b[i] - a[i]) * t):02x}" for i in range(3))


# ---------------------------------------------------------------------------------------- Movement
FRAME_MS = 15                 # distance between the frames (the timer of Windows ticks about every 16 ms)


def soft(t):
    """Starts slowly, ends slowly: for ways between two positions (switch, segment button)."""
    return t * t * (3 - 2 * t)


def slowing(t):
    """Starts fast, runs out softly: for appearing and for values that follow."""
    return 1 - (1 - t) ** 3


def speeding_up(t):
    """Starts softly, then quickly: for disappearing."""
    return t * t * t


def later(widget, ms, fn):
    """Call fn after ms milliseconds. Scheduled via the main window: if widget has been destroyed by then (when changing the
    theme, for example), no "invalid command name" is left behind, and the Tcl error that fn would then get is
    swallowed. Return value for cancel_later()."""
    def run():
        try:
            fn()
        except tk.TclError:
            pass
    return widget._root().after(ms, run)


def cancel_later(widget, job):
    """Take back a call scheduled with later() (job None: nothing to do)."""
    if job:
        try:
            widget._root().after_cancel(job)
        except (tk.TclError, ValueError):
            pass


def next_frame(widget, fn):
    """Call fn for the next frame of the screen, after Tk has painted what has changed. The timer of Windows (later) only manages
    about 30 frames per second; only for short movements, because this one waits."""
    widget.update_idletasks()
    try:
        waited = ctypes.windll.dwmapi.DwmFlush() == 0
    except (AttributeError, OSError):
        waited = False
    return later(widget, 0 if waited else FRAME_MS, fn)


def animate(widget, name, start, end, ms, step, curve=slowing, on_done=None, frames=False):
    """Movement from "start" to "end" in ms milliseconds: step(value) draws every frame, on_done() runs at the
    end. By the clock, not by frames: if the user interface is busy, frames are dropped but the duration
    stays. A new movement with the same name on the same widget replaces the running one (it then best starts
    at the value shown right now). frames: in time with the screen (next_frame)."""
    stop(widget, name)
    jobs = widget.__dict__.setdefault("_movements", {})
    t0 = time.perf_counter()

    def frame():
        jobs.pop(name, None)
        t = 1.0 if ms <= 0 else min(1.0, (time.perf_counter() - t0) * 1000.0 / ms)
        step(start + (end - start) * curve(t))
        if t < 1.0:
            jobs[name] = later(widget, FRAME_MS, frame)
            if frames:
                fallback = jobs[name]
                job = next_frame(widget, frame)
                cancel_later(widget, fallback)
                if jobs.get(name) == fallback:
                    jobs[name] = job
                else:                                           # while painting, something else has ended or replaced this movement
                    cancel_later(widget, job)
        elif on_done:
            on_done()
    try:
        frame()
    except tk.TclError:
        pass


def stop(widget, name=None):
    """Stop the running movement(s) of widget (name None: all); the value stays where it is right now."""
    jobs = widget.__dict__.get("_movements", {})
    for k in ([name] if name is not None else list(jobs)):
        cancel_later(widget, jobs.pop(k, None))


# ---------------------------------------------------------------------------------------- Images
_cache = {}


def _rgba(color, alpha=255):
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4)) + (alpha,)


def _finish(img, w, h):
    return ImageTk.PhotoImage(img.resize((w, h), Image.LANCZOS))


def rounded(w, h, r, fill, outline=None):
    """Small image of a surface with round corners (switches, the knobs in them)"""
    key = ("r", w, h, r, fill, outline)
    if key not in _cache:
        img = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
        ImageDraw.Draw(img).rounded_rectangle((0, 0, w * SS - 1, h * SS - 1), r * SS, fill=_rgba(fill),
                                              outline=_rgba(outline) if outline else None, width=line_width() * SS)
        _cache[key] = _finish(img, w, h)
    return _cache[key]


def _corners(r, color, border):
    key = ("corners", r, color, border)
    if key not in _cache:
        n = 2 * r + 2
        img = Image.new("RGBA", (n * SS, n * SS), (0, 0, 0, 0))
        ImageDraw.Draw(img).rounded_rectangle((0, 0, n * SS - 1, n * SS - 1), r * SS, fill=_rgba(color),
                                              outline=_rgba(border) if border else None, width=line_width() * SS)
        img = img.resize((n, n), Image.LANCZOS)
        _cache[key] = [ImageTk.PhotoImage(img.crop(b)) for b in ((0, 0, r, r), (n - r, 0, n, r), (0, n - r, r, n), (n - r, n - r, n, n))]
    return _cache[key]


def surface(c, x, y, w, h, r, color, border=None, tag="surface"):
    """Draw a rectangle with round corners on the canvas c. Only the corners are images (in the cache), so every
    size costs equally little and enlarging the window stays smooth."""
    r = max(1, min(r, w // 2, h // 2))
    x1, y1, n = x + w, y + h, line_width()
    c.create_rectangle(x + r, y, x1 - r, y1, fill=color, outline="", tags=tag)
    c.create_rectangle(x, y + r, x1, y1 - r, fill=color, outline="", tags=tag)
    if border:
        for a in ((x + r, y, x1 - r, y + n), (x + r, y1 - n, x1 - r, y1), (x, y + r, x + n, y1 - r), (x1 - n, y + r, x1, y1 - r)):
            c.create_rectangle(*a, fill=border, outline="", tags=tag)
    for img, px_, py_, anchor in zip(_corners(r, color, border), (x, x1, x, x1), (y, y, y1, y1), ("nw", "ne", "sw", "se")):
        c.create_image(px_, py_, image=img, anchor=anchor, tags=tag)


# Icons from "Segoe Fluent Icons" (Windows 11) or "Segoe MDL2 Assets" (Windows 10), with the same character codes
SYMBOLS = dict(plus="\ue710", play="\ue768", stop="\ue71a", export="\uede1", delete="\ue74d", gear="\ue713", down="\ue70d", up="\ue70e",
               back="\ue72b", folder="\ue8b7", doc="\ue8a5", save="\ue74e", color="\ue790", info="\ue946", scan="\ue8fe",
               copy="\ue8c8", words="\ue7e6", text="\ue736", x="\ue711", minus="\ue738", extern="\ue8a7", check="\ue73e",
               modules="\uea86")
RING_STEPS = 72              # progress ring in steps of 5° (one image in the cache per step)
_icon_fonts = {}


def _icon_font(size):
    if size not in _icon_fonts:
        folder = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts"
        file = next((p for p in (folder / "SegoeIcons.ttf", folder / "segmdl2.ttf") if p.is_file()), None)
        _icon_fonts[size] = ImageFont.truetype(str(file), size) if file else None
    return _icon_fonts[size]


def icon(name, size, color=None, fraction=None):
    """Icon as an image: one from SYMBOLS or the state of a file (wait, run, done, fail, cancel). run with fraction (0..1): a
    ring that fills clockwise from 12 o'clock."""
    color = color or TEXT
    if name == "run":
        fraction = round(max(0.0, min(1.0, fraction or 0.0)) * RING_STEPS) / RING_STEPS
    key = ("i", name, size, color, fraction)
    if key in _cache:
        return _cache[key]
    if name in SYMBOLS:
        mask, f = Image.new("L", (size, size), 0), _icon_font(size)
        if f:                                                   # without the font (never seen) the icon stays empty
            ImageDraw.Draw(mask).text((0, size), SYMBOLS[name], font=f, fill=255, anchor="ls")      # the characters fill exactly their square
        img = Image.new("RGBA", (size, size), _rgba(color))
        img.putalpha(mask)
        _cache[key] = ImageTk.PhotoImage(img)
        return _cache[key]
    n = size * SS
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    lw, inner = max(SS, int(n * 0.08)), _rgba(BG)
    if name == "width":                                        # ↔ between two borders; the icon font has nothing suitable
        for line in ([(1, 3), (1, 13)], [(15, 3), (15, 13)], [(3.6, 8), (12.4, 8)], [(6, 5.4), (3.4, 8), (6, 10.6)], [(10, 5.4), (12.6, 8), (10, 10.6)]):
            d.line([(x * n / 16, y * n / 16) for x, y in line], fill=_rgba(color), width=round(n / 15), joint="curve")
    elif name == "wait":
        d.ellipse((lw, lw, n - lw, n - lw), outline=_rgba(TEXT3), width=lw)
    elif name == "run":
        circle = (lw, lw, n - lw, n - lw)
        d.ellipse(circle, outline=_rgba(TRACK), width=int(lw * 1.8))
        d.arc(circle, 270, 270 + max(8.0, 360.0 * fraction), fill=_rgba(ACCENT), width=int(lw * 1.8))     # a piece even at 0
    elif name == "done":
        d.ellipse((0, 0, n - 1, n - 1), fill=_rgba(GREEN))
        d.line([(n * .28, n * .52), (n * .44, n * .67), (n * .72, n * .36)], fill=inner, width=int(n * .09), joint="curve")
    elif name == "fail":
        d.ellipse((0, 0, n - 1, n - 1), fill=_rgba(RED))
        d.line([(n * .5, n * .24), (n * .5, n * .57)], fill=inner, width=int(n * .1))
        d.ellipse((n * .43, n * .67, n * .57, n * .81), fill=inner)
    elif name == "cancel":
        d.ellipse((0, 0, n - 1, n - 1), fill=_rgba(TEXT3))
        d.line([(n * .3, n * .5), (n * .7, n * .5)], fill=inner, width=int(n * .1))
    _cache[key] = _finish(img, size, size)
    return _cache[key]


# ---------------------------------------------------------------------------------------- Keyboard use
_keyboard = False         # last moved with the Tab key: only then does the element with the focus get a frame


def _set_keyboard(on):
    global _keyboard
    _keyboard = on


def _click(e):
    """Every mouse click in the program: no frame around the element with the focus, and an open menu closes"""
    _set_keyboard(False)
    if Menu.current and not str(e.widget).startswith(str(Menu.current.window)):
        Menu.clicked_away = (time.monotonic(), Menu.current.parent)
        Menu.current.close()


class _Element(tk.Canvas):
    """What all drawn controls have in common: mouse over it and pressed, disabled, focus frame, space bar and Enter"""

    def __init__(self, parent, w, h, bg=None):
        super().__init__(parent, width=w, height=h, highlightthickness=0, bd=0, bg=bg or parent.cget("bg"), takefocus=1)
        self.w, self.h = w, h
        self.over = self.pressed = self.disabled = self.focused = False
        self.pressed_here = False                                  # the button went down here; pressed: and the pointer is still or again on it
        self.bind("<Enter>", lambda e: self._update(over=True, pressed=self.pressed_here))
        self.bind("<Leave>", lambda e: self._update(over=False, pressed=False))
        self.bind("<ButtonPress-1>", lambda e: self._update(pressed=True, pressed_here=True))
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<FocusIn>", lambda e: self._update(focused=_keyboard))
        self.bind("<FocusOut>", lambda e: self._update(focused=False))
        for key in ("<space>", "<Return>"):
            self.bind(key, lambda e: self._trigger() if not self.disabled else None)

    def _update(self, **new):
        self.__dict__.update(new)
        self._draw()

    def _release(self, e):
        hit = self.pressed_here and 0 <= e.x <= self.winfo_width() and 0 <= e.y <= self.winfo_height()
        self._update(pressed=False, pressed_here=False)
        if hit and not self.disabled:
            self._trigger()

    def _trigger(self):
        pass

    def set_disabled(self, disabled):
        """Disabled: grey, without effect and without focus; the value behind it stays"""
        if bool(disabled) != self.disabled:
            self.configure(takefocus=0 if disabled else 1)
            self._update(disabled=bool(disabled))

    def _focus_frame(self, r):
        if self.focused and not self.disabled:
            n = px(2)
            for a in range(n):                                  # frame of fine lines on the inside of the border
                self.create_rectangle(a, a, self.w - 1 - a, self.h - 1 - a, outline=TEXT)


class Button(_Element):
    """Button. kind: "accent" (filled, at most one per window), "normal" (with a border) or "flat" (only has a background
    under the mouse). arrow: small arrow behind it if it opens a menu; on: toggle button, has a background while True."""

    def __init__(self, parent, text="", command=None, kind="normal", icon_name=None, bg=None, arrow=False, on=False, size=14, tall=32, min_width=0):
        self.text, self.command, self.kind, self.icon_name = text, command, kind, icon_name
        self.arrow, self.on, self.size, self.min_width = arrow, on, size, min_width
        super().__init__(parent, 1, px(tall), bg)
        self._measure()

    def _measure(self):
        self.fnt = font(self.size)
        self.sym = px(16) if self.icon_name else 0
        self.border = px(11 if self.text else 8)
        content = self.sym + (px(8) if self.sym and self.text else 0) + (text_width(self.text, self.fnt) if self.text else 0)
        self.content = content + (px(18) if self.arrow else 0)
        self.w = max(px(self.min_width), self.content + 2 * self.border)
        super().config(width=self.w)
        self._draw()

    def config(self, **kw):
        own = {k: kw.pop(k) for k in ("text", "command", "kind", "icon_name", "on") if k in kw}
        if "state" in kw:
            self.set_disabled(kw.pop("state") != "normal")
        if kw:
            super().config(**kw)
        if any(getattr(self, k) != v for k, v in own.items()):
            new = any(k in own and getattr(self, k) != own[k] for k in ("text", "icon_name"))
            self.__dict__.update(own)
            self._measure() if new else self._draw()

    configure = config

    def _trigger(self):
        if self.command:
            self.command()

    def _draw(self):
        self.delete("all")
        w, h, r = self.w, self.h, px(4)
        down, over = self.pressed and self.over, self.over
        color = TEXT
        if self.kind == "accent":
            color = TEXT3 if self.disabled else ON_ACCENT
            surface(self, 0, 0, w, h, r, blend(BG, TEXT, 0.1) if self.disabled else ACCENT_PRESS if down else ACCENT_HOVER if over else ACCENT)
        elif self.kind == "normal":
            surface(self, 0, 0, w, h, r, BTN if self.disabled or not over else BTN_PRESS if down else BTN_HOVER, BTN_BORDER)
        elif not self.disabled and (over or self.on):
            surface(self, 0, 0, w, h, r, PRESS if down else SELECT if self.on else HOVER)
        if self.disabled:
            color = TEXT3 if self.kind != "flat" else blend(BG, TEXT3, 0.75)
        elif down and self.kind != "accent":
            color = TEXT2
        x = (w - self.content) // 2
        if self.sym:
            self.create_image(x, h // 2 + (px(1) if self.text else 0), anchor="w", image=icon(self.icon_name, self.sym, color))
            x += self.sym + px(8)
        if self.text:
            self.create_text(x, h // 2, anchor="w", text=self.text, font=self.fnt, fill=color)
        if self.arrow:
            self.create_image(w - self.border + px(1), h // 2, anchor="e", image=icon("down", px(10), TEXT3 if self.disabled else TEXT2))
        self._focus_frame(r)


class Toggle(_Element):
    """On-off switch; the knob glides when it is switched (by the clock, see animate)."""

    MS = 150                 # duration of the whole way; an interrupted way needs proportionally less

    def __init__(self, parent, variable, bg=None, command=None):
        self.var, self.command = variable, command
        self.pos = 1.0 if variable.get() else 0.0
        super().__init__(parent, px(40), px(20), bg)
        self._trace = variable.trace_add("write", lambda *a: self._animate())
        self.bind("<Destroy>", self._cleanup)
        self._draw()

    def _cleanup(self, e=None):
        if e is not None and e.widget is not self:
            return
        try:
            self.var.trace_remove("write", self._trace)
        except (tk.TclError, ValueError):
            pass
        stop(self)

    def _trigger(self):
        self.var.set(not self.var.get())
        if self.command:
            self.command()

    def _animate(self):
        target = 1.0 if self.var.get() else 0.0
        if self.winfo_ismapped():
            animate(self, "knob", self.pos, target, self.MS * abs(target - self.pos), self._set, curve=soft)
        else:                                          # not visible: straight to the target
            stop(self)
            self._set(target)

    def _set(self, pos):
        self.pos = pos
        self._draw()

    def _draw(self):
        self.delete("all")
        w, h, ground = self.w, self.h, self.cget("bg")
        t = 0.0 if self.disabled else round(self.pos * 16) / 16          # 17 shades: limits the image cache
        border = blend(ground, SWITCH, 0.4) if self.disabled else SWITCH
        self.create_image(0, 0, anchor="nw", image=rounded(w, h, h // 2, blend(ground, ACCENT, t), blend(border, ACCENT, t)))
        k = px(14 if self.over and not self.disabled else 12)
        x = px(10) + (w - 2 * px(10)) * (0.0 if self.disabled else self.pos)
        self.create_image(round(x), h // 2, image=rounded(k, k, k // 2, blend(border, ON_ACCENT, t)))
        self._focus_frame(px(4))


class Dropdown(_Element):
    """Dropdown: shows the choice, a click opens the list below. options: [(value, text) or (value, text, explanation)];
    prefix is put before the choice ("Accuracy: ")."""

    def __init__(self, parent, options, variable, bg=None, command=None, prefix="", min_width=0, kind="normal"):
        self.options, self.var, self.command, self.prefix, self.kind = options, variable, command, prefix, kind
        self.fnt = font(14)
        w = max(px(min_width), max(text_width(prefix + o[1], self.fnt) for o in options) + px(11 + 34))
        super().__init__(parent, w, px(32), bg)
        self._trace = variable.trace_add("write", lambda *a: self._draw())
        self.bind("<Destroy>", self._destroyed)
        self.bind("<Down>", lambda e: self._move(1))
        self.bind("<Up>", lambda e: self._move(-1))
        self._draw()

    def _destroyed(self, e):
        if e.widget is self:
            try:
                self.var.trace_remove("write", self._trace)
            except (tk.TclError, ValueError):
                pass

    def _index(self):
        return next((i for i, o in enumerate(self.options) if o[0] == self.var.get()), None)

    def _move(self, step):
        i = self._index()
        target = max(0, min(len(self.options) - 1, (0 if i is None else i) + step))
        if not self.disabled and target != i:
            self.select(self.options[target][0])

    def select(self, value):
        self.var.set(value)
        if self.command:
            self.command()

    def _trigger(self):
        if Menu.just_closed(self):                               # the same click has closed the open list
            return
        Menu(self, [dict(text=o[1], text2=o[2] if len(o) > 2 else "", command=lambda w=o[0]: self.select(w)) for o in self.options],
              chosen=self._index(), min_width=0 if any(len(o) > 2 for o in self.options) else round(self.w / S)).below(self)

    def _draw(self):
        self.delete("all")
        w, h = self.w, self.h
        if self.kind == "normal":
            surface(self, 0, 0, w, h, px(4), BTN_HOVER if self.over and not self.disabled else BTN, BTN_BORDER)
        elif self.over and not self.disabled:
            surface(self, 0, 0, w, h, px(4), HOVER)
        i = self._index()
        self.create_text(px(11), h // 2, anchor="w", font=self.fnt, fill=TEXT3 if self.disabled else TEXT,
                         text=self.prefix + (self.options[i][1] if i is not None else ""))
        self.create_image(w - px(11), h // 2, anchor="e", image=icon("down", px(10), TEXT3 if self.disabled else TEXT2))
        self._focus_frame(px(4))


class NavItem(_Element):
    """Item of a navigation bar: icon and text aligned to the left, the chosen one with a background and a stroke in the accent colour"""

    def __init__(self, parent, text, symbol, command):
        self.text, self.symbol, self.command, self.chosen = text, symbol, command, False
        super().__init__(parent, 1, px(38))
        self.bind("<Configure>", lambda e: (setattr(self, "w", e.width), self._draw()))

    def select(self, chosen):
        self._update(chosen=chosen)

    def _trigger(self):
        self.command()

    def _draw(self):
        self.delete("all")
        w, h = self.w, self.h
        if self.chosen or self.over:
            surface(self, 0, 0, w, h, px(4), SELECT if self.chosen else HOVER)
        if self.chosen:
            surface(self, 0, h // 2 - px(8), px(3), px(16), px(1), ACCENT)
        self.create_image(px(14), h // 2 + px(1), anchor="w", image=icon(self.symbol, px(16), TEXT))
        self.create_text(px(42), h // 2, anchor="w", text=self.text, font=font(14), fill=TEXT)
        self._focus_frame(px(4))


class TextField(tk.Canvas):
    """Text field with one line and a border; with the focus it gets a line in the accent colour at the bottom"""

    def __init__(self, parent, variable, wide=90, bg=None):
        self.w, self.h = px(wide), px(32)
        super().__init__(parent, width=self.w, height=self.h, highlightthickness=0, bd=0, bg=bg or parent.cget("bg"))
        self.entry = tk.Entry(self, textvariable=variable, font=font(14), relief="flat", bd=0, bg=FIELD, fg=TEXT, highlightthickness=0,
                             insertbackground=TEXT, selectbackground=ACCENT, selectforeground=ON_ACCENT)
        self.create_window(px(10), self.h // 2, anchor="w", window=self.entry, width=self.w - px(20))
        self.entry.bind("<FocusIn>", lambda e: self._draw(True))
        self.entry.bind("<FocusOut>", lambda e: self._draw(False))
        self._draw(False)

    def _draw(self, focused):
        self.delete("surface")
        surface(self, 0, 0, self.w, self.h, px(4), FIELD, BTN_BORDER)
        if focused:
            self.create_rectangle(px(2), self.h - px(2), self.w - px(2), self.h, fill=ACCENT, outline="", tags="surface")
        self.tag_lower("surface")


class Card(tk.Canvas):
    """Card with round corners; the content goes into card.body, the height follows it."""

    def __init__(self, parent, padx=16, pady=12, bg=None):
        super().__init__(parent, highlightthickness=0, bd=0, height=1, bg=bg or parent.cget("bg"))
        self.body = tk.Frame(self, bg=CARD)
        self.body.pack(fill="both", expand=True, padx=px(padx), pady=px(pady))
        self.bind("<Configure>", self._resize)

    def _resize(self, e):
        self.delete("all")
        surface(self, 0, 0, e.width, e.height, px(5), CARD, BORDER)


class Progress(tk.Canvas):
    """Fine progress bar. The shown value follows the reported one softly (forwards; backwards, for example at the next run,
    it jumps). show(False) hides it, its space stays free; show(False, delayed=ms) only after ms, so the full
    bar stays visible for a moment."""

    FOLLOW_MS = 320

    def __init__(self, parent, bg=None, wide=160):
        super().__init__(parent, width=px(wide), height=px(3), highlightthickness=0, bd=0, bg=bg or parent.cget("bg"))
        self.value, self.maximum, self.visible = 0, 1, True
        self.share = 0.0                     # shown value 0..1
        self._hide_job = None
        self.bind("<Configure>", lambda e: self._draw())

    def set(self, value, maximum=None, at_once=False):
        self.value = value
        if maximum:
            self.maximum = maximum
        target = max(0.0, min(1.0, value / max(self.maximum, 1)))
        if at_once or target < self.share or not self.visible or not self.winfo_ismapped():
            stop(self)
            self._show(target)
        elif target != self.share:
            animate(self, "value", self.share, target, self.FOLLOW_MS, self._show)

    def show(self, visible=True, delayed=0):
        cancel_later(self, self._hide_job)
        self._hide_job = None
        if not visible and delayed:
            self._hide_job = later(self, delayed, lambda: self.show(False))
            return
        self.visible = bool(visible)
        if not self.visible:
            stop(self)
        self._draw()

    def _show(self, share):
        self.share = share
        self._draw()

    def _draw(self):
        w, h = self.winfo_width(), px(3)
        self.delete("all")
        if w > 9 and self.visible:
            self.create_rectangle(0, 0, w, h, fill=TRACK, outline="")
            if round(w * self.share):
                self.create_rectangle(0, 0, round(w * self.share), h, fill=ACCENT, outline="")


# ---------------------------------------------------------------------------------------- Scrolling
OWN_WHEEL = 120 * 271                   # no wheel turns this far at once: this is how _wheel recognizes the messages of fine_wheel


def fine_wheel(widget):
    """Wheel and touchpad unabridged: Tk 8.6 collects small movements into whole notches (with a touchpad it then jerks) and overlooks the Ctrl
    with which Windows reports two fingers moving apart or together. That is why widget.wheel_way remembers every movement here; Tk only
    gets a wake-up call for it, on which _wheel fetches them."""
    from ctypes import wintypes as wt
    widget.wheel_way = way = collections.deque()

    def remember(message, wp, lp):
        delta, across = _short(wp >> 16), message == 0x020E
        way.append((-delta if across else delta, (4 if wp & 8 else 0) | (1 if across or wp & 4 else 0), _short(lp), _short(lp >> 16)))      # keys as in event.state

    def moved(h, message, wp, lp):
        u, m = _winapi()[0], wt.MSG()
        if u.WindowFromPoint(wt.POINT(_short(lp), _short(lp >> 16))) != h:
            return message, wp                                  # belongs to another element (Tk passes it on)
        remember(message, wp, lp)
        for kind in (0x020A, 0x020E):                            # everything that is still waiting right away: a touchpad reports more often than is painted
            while u.PeekMessageW(ctypes.byref(m), h, kind, kind, 1):
                remember(kind, m.wParam, m.lParam)
        return 0x020A, (OWN_WHEEL & 0xFFFF) << 16
    intercept(widget.winfo_id(), {0x020A: moved, 0x020E: moved})                                                                     # WM_MOUSEWHEEL, WM_MOUSEHWHEEL


def _wheel(e):
    """Wheel: to the next element under the mouse that can be scrolled (method wheel); text fields scroll by themselves"""
    w, ways = e.widget, [(e.delta, e.state, e.x, e.y)]
    if e.delta == OWN_WHEEL:                                    # only woken up: fetch what has come since the last time, the same kind added up
        ways = []
        while w.wheel_way:
            delta, keys, x, y = w.wheel_way.popleft()
            if ways and ways[-1][1] == keys:
                delta += ways.pop()[0]
            ways.append((delta, keys, x - w.winfo_rootx(), y - w.winfo_rooty()))
    while isinstance(w, tk.Misc) and w.winfo_class() != "Text":
        if hasattr(w, "wheel"):
            for e.delta, e.state, e.x, e.y in ways:
                if e.delta:
                    w.wheel(e)
            return
        w = w.master


def paint_directly(widget, frame):
    """Paint an image (height × width × BGR, width divisible by 4) onto a widget without the detour through Tk, for movements with ever new images: 3 instead
    of 40 ms for a large window. Tk knows nothing about it; if something changes on the widget, it paints its own content over it."""
    u, g = _winapi()
    h, b = frame.shape[:2]
    dc = u.GetDC(widget.winfo_id())
    g.SetDIBitsToDevice(dc, 0, 0, b, h, 0, 0, 0, h, frame.ctypes.data, (ctypes.c_int32 * 10)(40, b, -h, 1 | 24 << 16), 0)
    u.ReleaseDC(widget.winfo_id(), dc)


class ScrollBar(tk.Canvas):
    """Narrow scroll bar: a fine line that gets wider under the mouse. If everything fits, it is invisible; its space
    stays free so that nothing jumps."""

    THICK = 12

    def __init__(self, parent, command, bg=None, across=False):
        super().__init__(parent, highlightthickness=0, bd=0, bg=bg or parent.cget("bg"), **{"height" if across else "width": px(self.THICK)})
        self.command, self.across, self.a, self.b = command, across, 0.0, 1.0
        self.over, self.grip = False, None                    # grip: distance of the mouse from the start of the knob while dragging
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Enter>", lambda e: self._mouse(True))
        self.bind("<Leave>", lambda e: self._mouse(False))
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", self._release)

    def set(self, a, b):
        a, b = float(a), float(b)
        if (a, b) != (self.a, self.b):
            self.a, self.b = a, b
            self._draw()

    def _knob(self):
        """Start and length of the knob, length of the bar"""
        length = self.winfo_width() if self.across else self.winfo_height()
        part = min(1.0, self.b - self.a)
        knob = min(length, max(px(28), round(length * part)))
        return (round((length - knob) * min(1.0, self.a / (1 - part))) if part < 1 else 0), knob, length

    def _mouse(self, over):
        self.over = over
        self._draw()

    def _release(self, e):
        self.grip = None
        self._draw()

    def _press(self, e):
        place, (start, knob, _) = (e.x if self.across else e.y), self._knob()
        self.grip = place - start if start <= place <= start + knob else knob // 2
        self._drag(e)

    def _drag(self, e):
        start, knob, length = self._knob()
        if self.grip is not None and length > knob:
            f = max(0.0, min(1.0, ((e.x if self.across else e.y) - self.grip) / (length - knob)))
            self.command("moveto", f * (1 - (self.b - self.a)))

    def _draw(self):
        self.delete("all")
        if self.b - self.a >= 0.9999:
            return
        start, knob, _ = self._knob()
        wide = self.over or self.grip is not None
        d = px(6) if wide else max(2, px(2))
        q = (px(self.THICK) - d) // 2 + (0 if wide else px(1))
        a, r, color = start + px(2), max(1, d // 2), THUMB_HOVER if self.grip is not None else THUMB
        if self.across:
            surface(self, a, q, knob - px(4), d, r, color)
        else:
            surface(self, q, a, d, knob - px(4), r, color)


class ScrollArea(tk.Frame):
    """Frame whose content (inner) can be scrolled vertically if it is higher than the space. at_most: it gets at most this wide"""

    def __init__(self, parent, bg=None, at_most=10000):
        super().__init__(parent, bg=bg or parent.cget("bg"))
        self.c = tk.Canvas(self, highlightthickness=0, bd=0, bg=self.cget("bg"), yscrollincrement=1)
        self.bar = ScrollBar(self, self.c.yview)
        self.bar.pack(side="right", fill="y")
        self.c.pack(side="left", fill="both", expand=True)
        self.c.configure(yscrollcommand=self.bar.set)
        self.inner = tk.Frame(self.c, bg=self.cget("bg"))
        self._win = self.c.create_window(0, 0, anchor="nw", window=self.inner)
        self._target = None                                       # where it is scrolling to right now
        self.c.bind("<Configure>", lambda e: self.c.itemconfigure(self._win, width=min(e.width, px(at_most))))
        self.inner.bind("<Configure>", lambda e: self.c.configure(scrollregion=(0, 0, e.width, e.height)))

    def wheel(self, e):
        height, now = self.inner.winfo_height(), self.c.canvasy(0)
        if height > self.c.winfo_height():
            self._target = max(0, min(height - self.c.winfo_height(), (now if self._target is None else self._target) - e.delta / 120 * px(60)))
            animate(self, "scroll", now, self._target, 130, lambda y: self.c.yview_moveto(round(y) / height), on_done=lambda: setattr(self, "_target", None), frames=True)


class RowList(tk.Frame):
    """List with two lines of text per entry (icon, title, description) as in mail programs. Only the visible rows are
    drawn, so a thousand files cost no more than twenty. Selection with mouse, Ctrl, Shift and keyboard; if it changes,
    on_change() is called. A tip shows shortened texts in full."""

    ROW = 52

    def __init__(self, parent, on_change, bg=None):
        super().__init__(parent, bg=bg or parent.cget("bg"))
        self.on_change = on_change
        self.c = tk.Canvas(self, highlightthickness=0, bd=0, bg=self.cget("bg"), takefocus=1, width=1, height=1)
        fine_wheel(self.c)
        self.bar = ScrollBar(self, self._yview)
        self.bar.pack(side="right", fill="y")
        self.c.pack(side="left", fill="both", expand=True)
        self.order, self.data, self._chosen = [], {}, set()
        self.active = self._anchor = self._over = self._job = None
        self.top = 0                                       # this many pixels have been scrolled out at the top
        self.shortened, self._tip_row = {}, None           # row -> whole text if it does not fit
        self._short = {}                                     # texts already shortened
        self.tip = Tip(self.c, lambda: self.shortened.get(self._tip_row, ""), auto=False)
        c = self.c
        c.bind("<Configure>", lambda e: self._scroll(self.top))
        c.bind("<Button-1>", self._click)
        c.bind("<Button-3>", lambda e: self.tip.hide(), add="+")
        c.bind("<Motion>", lambda e: self._mouse(self.row_at(e.y), e))
        c.bind("<Leave>", lambda e: self._mouse(None, e))
        c.bind("<FocusIn>", lambda e: self._refresh())
        c.bind("<FocusOut>", lambda e: self._refresh())
        for key, target in (("Up", lambda i, n: i - 1), ("Down", lambda i, n: i + 1), ("Home", lambda i, n: 0), ("End", lambda i, n: n - 1),
                            ("Prior", lambda i, n: i - self._page_size()), ("Next", lambda i, n: i + self._page_size())):
            c.bind(f"<{key}>", lambda e, z=target: self._key(z, False))
            c.bind(f"<Shift-{key}>", lambda e, z=target: self._key(z, True))
        c.bind("<Control-a>", lambda e: self.select(self.order))

    # Content ------------------------------------------------------------------------------
    def set_row(self, iid, **fields):
        """Create an entry (at the end) or change it: title, text, symbol (image), color (of the description)"""
        if iid not in self.data:
            self.order.append(iid)
            self.data[iid] = dict(title="", text="", symbol=None, color=None)
        self.data[iid].update(fields)
        if list(fields) == ["symbol"] and self._job is None and self.c.find_withtag(f"symbol {iid}"):
            self.c.itemconfigure(f"symbol {iid}", image=fields["symbol"])       # the progress ring, many times per second
        else:
            self._refresh()

    def remove(self, *iids):
        way, before = set(iids), set(self._chosen)
        self.order = [i for i in self.order if i not in way]
        for i in way:
            self.data.pop(i, None)
        self._chosen -= way
        self.active = self.active if self.active in self.data else None
        self._anchor = self._anchor if self._anchor in self.data else None
        self._scroll(self.top)
        if self._chosen != before:
            self.on_change()

    # Selection -----------------------------------------------------------------------------
    def selection(self):
        """Chosen entries in the order of the list"""
        return [i for i in self.order if i in self._chosen]

    def select(self, iids, active=None):
        new = {i for i in iids if i in self.data}
        active = active if active in self.data else next((i for i in self.order if i in new), self.active)
        different = new != self._chosen or active != self.active
        self._chosen, self.active = new, active
        self._refresh()
        if different:
            self.on_change()

    def show(self, iid):
        """Scroll so far that iid is completely visible"""
        if iid in self.data:
            y, h, z = self.order.index(iid) * px(self.ROW), self.c.winfo_height(), px(self.ROW)
            self._scroll(y if y < self.top else y + z - h if y + z > self.top + h else self.top)

    def row_at(self, y):
        i = (y + self.top) // px(self.ROW)
        return self.order[i] if 0 <= i < len(self.order) else None

    def _span(self, end):
        a, b = sorted((self.order.index(self._anchor if self._anchor in self.data else end), self.order.index(end)))
        return self.order[a:b + 1]

    def _click(self, e):
        self.c.focus_set()
        self.tip.hide()
        iid = self.row_at(e.y)
        if iid is None:
            self.select([])
        elif e.state & 0x0001:                              # Shift: everything from the start of the selection up to here
            self.select(self._span(iid), active=iid)
        else:
            self._anchor = iid
            self.select(self._chosen ^ {iid} if e.state & 0x0004 else [iid], active=iid)

    def _key(self, target, extend):
        if self.order:
            i = self.order.index(self.active) if self.active in self.data else -1
            iid = self.order[max(0, min(len(self.order) - 1, target(i, len(self.order))))]
            if not extend:
                self._anchor = iid
            self.select(self._span(iid) if extend else [iid], active=iid)
            self.show(iid)
        return "break"

    # Scrolling ------------------------------------------------------------------------------
    def _page_size(self):
        return max(1, self.c.winfo_height() // px(self.ROW))

    def _scroll(self, top):
        self.top = max(0, min(round(top), len(self.order) * px(self.ROW) - self.c.winfo_height()))
        self._refresh()

    def _yview(self, kind, value, unit=None):
        if kind == "moveto":
            self._scroll(float(value) * len(self.order) * px(self.ROW))

    def wheel(self, e):
        self.tip.hide()
        self._scroll(self.top - e.delta / 120 * 2 * px(self.ROW))

    # Drawing ----------------------------------------------------------------------------
    def _mouse(self, iid, e):
        if iid != self._over:
            self._over = iid
            self.tip.hide()
            self._tip_row = iid
            if self.shortened.get(iid):
                self.tip.schedule(at=(e.x_root, e.y_root))
            self._refresh()

    def _fitted(self, text, fnt, space):
        if (text, fnt, space) not in self._short:
            if len(self._short) > 1000:
                self._short.clear()
            self._short[text, fnt, space] = shorten(text, fnt, space, middle=fnt == font(14))
        return self._short[text, fnt, space]

    def _refresh(self):
        if self._job is None:                               # several changes: draw once
            self._job = self.after_idle(self._draw)

    def _draw(self):
        self._job = None
        c, z = self.c, px(self.ROW)
        w, h = c.winfo_width(), c.winfo_height()
        c.delete("all")
        height = max(1, len(self.order) * z)
        self.bar.set(self.top / height, min(1.0, (self.top + h) / height))
        if w < px(60):
            return
        large, small, x, self.shortened = font(14), font(12), px(46), {}
        for i in range(self.top // z, min(len(self.order), (self.top + h) // z + 1)):
            iid, y = self.order[i], i * z - self.top
            d, chosen = self.data[iid], iid in self._chosen
            if chosen or iid == self._over:
                surface(c, px(6), y + px(1), w - px(6), z - px(2), px(4), SELECT if chosen else HOVER)
            if chosen:
                surface(c, px(6), y + z // 2 - px(9), px(3), px(18), px(1), ACCENT)
            if d["symbol"]:
                c.create_image(px(28), y + z // 2, image=d["symbol"], tags=f"symbol {iid}")
            title, text = (self._fitted(d[k], f, w - x - px(8)) for k, f in (("title", large), ("text", small)))
            c.create_text(x, y + px(17), anchor="w", text=title, font=large, fill=TEXT)
            c.create_text(x, y + px(36), anchor="w", text=text, font=small, fill=d["color"] or TEXT2)
            if title != d["title"] or text != d["text"]:
                self.shortened[iid] = f"{d["title"]}\n{d['text']}"
            if _keyboard and iid == self.active and self.focus_get() is c:
                c.create_rectangle(px(6), y + px(1), w - 1, y + z - px(2), outline=TEXT, width=px(2))


# ---------------------------------------------------------------------------------------- Small windows
def _dwm(window, **values):
    """Properties known to the window manager of Windows 11; True if it has accepted them"""
    numbers = dict(corners=33, border=34)
    try:
        hwnd, ok = int(window.wm_frame(), 16), True
        for k, v in values.items():
            if isinstance(v, str):
                r, g, b, _ = _rgba(v)
                v = b << 16 | g << 8 | r
            w = ctypes.c_int(v)
            ok = ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, numbers[k], ctypes.byref(w), ctypes.sizeof(w)) == 0 and ok
        return ok
    except (AttributeError, OSError, ValueError):
        return False


def _short(n):
    """The lower 16 bits as a signed number"""
    return (n & 0x7FFF) - (n & 0x8000)


_intercepted, _procedure = {}, None       # window -> (its procedure, {message: function}); the one procedure before it has to exist forever


def intercept(hwnd, messages):
    """See messages from Windows before Tk gets them (not for Label: Tk secretly rebuilds it). messages: {number:
    fn(hwnd, number, wParam, lParam)}; fn returns (number, wParam) to pass on, or the answer right away. The functions run in the middle of Tk and
    must not use anything of Tk themselves."""
    global _procedure
    from ctypes import wintypes as wt
    u = _winapi()[0]
    previous = u.GetWindowLongPtrW(hwnd, -4)                      # GWLP_WNDPROC
    if _procedure is not None and previous == ctypes.cast(_procedure, ctypes.c_void_p).value:        # already before it: not again, it would call itself
        _intercepted[hwnd][1].update(messages)
        return
    if _procedure is None:
        def before_it(h, number, wp, lp):
            previous, mine = _intercepted.get(h) or (None, {})
            if previous is None:                                  # does not happen; but without an answer Windows would get stuck here
                return u.DefWindowProcW(h, number, wp, lp)
            if number in mine:
                result = mine[number](h, number, wp, lp)
                if type(result) is int:
                    return result
                number, wp = result
            if number == 0x0082:                                # WM_NCDESTROY: the last message of a window
                del _intercepted[h]
            return u.CallWindowProcW(previous, h, number, wp, lp)
        _procedure = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t)(before_it)
    _intercepted[hwnd] = previous, messages
    u.SetWindowLongPtrW(hwnd, -4, ctypes.cast(_procedure, ctypes.c_void_p).value)


def _never_active(window):
    """A click into this window leaves the main window active. Otherwise it would lose the focus, and a menu would be closed again before the mouse
    button is released (on a touchpad, a press easily takes 100 ms)."""
    u, hwnd = _winapi()[0], int(window.wm_frame(), 16)
    u.SetWindowLongPtrW(hwnd, -20, u.GetWindowLongPtrW(hwnd, -20) | 0x08000000)      # GWL_EXSTYLE, WS_EX_NOACTIVATE
    for w in (window, *window.winfo_children()):
        intercept(w.winfo_id(), {0x0021: lambda *a: 3})          # WM_MOUSEACTIVATE: MA_NOACTIVATE


def _borderless(parent):
    """Empty window without a border, still invisible"""
    f = tk.Toplevel(parent._root(), bg=FLYOUT)
    f.withdraw()
    f.overrideredirect(True)
    f.attributes("-topmost", True)
    return f


def _fade_in(f, x, y, w, h, ms, corners):
    """Show a window without a border, with the corners (2: normal, 3: small) and the shadow of Windows 11; older versions get a fine border"""
    f.attributes("-alpha", 0.0)
    f.geometry(f"{w}x{h}+{x}+{y}")
    f.deiconify()
    f.update_idletasks()
    _never_active(f)
    if not _dwm(f, corners=corners, border=FLYOUT_BORDER):
        f.configure(highlightthickness=1, highlightbackground=FLYOUT_BORDER)
    animate(f, "opacity", 0.0, 1.0, ms, lambda a: f.attributes("-alpha", a))


class Menu:
    """Popup menu with icons, shortcuts and, if wanted, a second line of explanation. entries: dict(text, command, symbol,
    shortcut, text2, active) or None for a dividing line; chosen: number of the entry that applies right now. At most one is
    open; it closes with a click next to it, Esc or when the window loses the focus."""

    current = None
    clicked_away = (0.0, None)               # when a click next to it last closed one, and which element it belonged to

    def __init__(self, parent, entries, chosen=None, min_width=0):
        self.parent, self.entries, self.chosen = parent, entries, chosen
        self.over = chosen
        if Menu.current:
            Menu.current.close()
        self.window = _borderless(parent)
        self.c = tk.Canvas(self.window, bg=FLYOUT, highlightthickness=0, bd=0)
        self.c.pack(fill="both", expand=True)
        self._measure(px(min_width))
        self.c.bind("<Motion>", lambda e: self._hover(self._index_at(e.y)))
        self.c.bind("<Leave>", lambda e: self._hover(None))
        self.c.bind("<ButtonRelease-1>", lambda e: self._take(self._index_at(e.y)))

    @classmethod
    def just_closed(cls, parent):
        """Has the current click closed the menu of parent? Then it should not open it again right away."""
        return cls.clicked_away[1] is parent and time.monotonic() - cls.clicked_away[0] < 0.3

    def _measure(self, min_width):
        large, small, real = font(14), font(12), [e for e in self.entries if e]
        self.left = px(12) + (px(28) if any(e.get("symbol") for e in real) else 0)
        shortcut = max((text_width(e.get("shortcut") or "", small) for e in real), default=0)
        line2 = min(px(300), max((text_width(e.get("text2") or "", small) for e in real), default=0))
        self.w = max(min_width, self.left + max(max(text_width(e["text"], large) for e in real) + (shortcut + px(28) if shortcut else 0), line2) + px(20))
        self.places, y = [], px(4)
        for e in self.entries:
            if e is None:
                self.places.append((y, px(9)))
            elif e.get("text2"):
                t = self.c.create_text(0, 0, anchor="nw", text=e["text2"], font=small, width=self.w - self.left - px(16))
                x0, y0, x1, y1 = self.c.bbox(t)
                self.places.append((y, px(35) + y1 - y0))
            else:
                self.places.append((y, px(34)))
            y += self.places[-1][1]
        self.h = y + px(4)

    def below(self, widget):
        """Show it below widget, aligned to the left, or to the right if it would stick out of the window; above it if there is not enough space"""
        x, top = widget.winfo_rootx(), widget.winfo_toplevel()
        if x + self.w > top.winfo_rootx() + top.winfo_width():
            x += widget.winfo_width() - self.w
        self.at(x, widget.winfo_rooty() + widget.winfo_height() + px(4), above=widget.winfo_rooty() - px(4))

    def at(self, x, y, above=None):
        l, o, r, u = work_area(x, y)
        if y + self.h > u:
            y = max(o, (y if above is None else above) - self.h)
        Menu.current = self
        self.before = self.parent.focus_get()
        self.keys = tk.Frame(self.parent.winfo_toplevel(), width=1, height=1)      # takes the keys: if the menu itself got
        self.keys.place(x=-9, y=-9)                                                # the focus, the title bar would turn grey
        self.keys.focus_set()
        for w in (self.keys, self.window):
            w.bind("<Key>", self._key)
        self.keys.bind("<FocusOut>", lambda e: later(self.parent, 60, self._focus_gone))
        self._draw()
        _fade_in(self.window, max(l, min(x, r - self.w)), y, self.w, self.h, 90, corners=2)

    def close(self):
        if Menu.current is not self:
            return
        Menu.current = None
        try:
            if self.before is not None and self.before.winfo_exists() and self._my_focus():
                self.before.focus_set()
        except (tk.TclError, KeyError):
            pass
        for w in (self.keys, self.window):
            w.destroy()

    def _my_focus(self):
        w = self.parent.focus_displayof()
        return w is self.keys or w is not None and str(w).startswith(str(self.window))

    def _focus_gone(self):
        if Menu.current is self and not self._my_focus():
            self.close()

    def _index_at(self, y):
        return next((i for i, (o, h) in enumerate(self.places) if o <= y < o + h and self._usable(i)), None)

    def _usable(self, i):
        e = self.entries[i]
        return bool(e) and e.get("active", True)

    def _hover(self, i):
        if i != self.over:
            self.over = i
            self._draw()

    def _take(self, i):
        if i is not None and self._usable(i):
            command = self.entries[i].get("command")
            self.close()
            if command:
                command()

    def _key(self, e):
        ways = [i for i in range(len(self.entries)) if self._usable(i)]
        if e.keysym in ("Up", "Down", "Home", "End") and ways:
            j = ways.index(self.over) if self.over in ways else (-1 if e.keysym == "Down" else 0)
            self._hover(ways[{"Up": (j - 1) % len(ways), "Down": (j + 1) % len(ways), "Home": 0, "End": -1}[e.keysym]])
        elif e.keysym in ("Return", "space"):
            self._take(self.over)
        elif e.keysym in ("Escape", "Tab", "Alt_L", "Alt_R"):
            self.close()
        return "break"

    def _draw(self):
        c = self.c
        c.delete("all")
        for i, (e, (y, h)) in enumerate(zip(self.entries, self.places)):
            if e is None:
                c.create_rectangle(0, y + h // 2, self.w, y + h // 2 + line_width(), fill=FLYOUT_BORDER, outline="")
                continue
            usable, applies = self._usable(i), i == self.chosen
            if i == self.over or applies:
                surface(c, px(4), y + px(1), self.w - px(8), h - px(2), px(4), FLYOUT_HOVER)
            if applies:
                surface(c, px(4), y + h // 2 - px(8), px(3), px(16), px(1), ACCENT)
            color, middle = TEXT if usable else TEXT3, y + (px(17) if e.get("text2") else h // 2)
            if e.get("symbol"):
                c.create_image(px(14), middle, anchor="w", image=icon(e["symbol"], px(16), color))
            c.create_text(self.left, middle, anchor="w", text=e["text"], font=font(14), fill=color)
            if e.get("shortcut"):
                c.create_text(self.w - px(14), middle, anchor="e", text=e["shortcut"], font=font(12), fill=TEXT2 if usable else TEXT3)
            if e.get("text2"):
                c.create_text(self.left, y + px(28), anchor="nw", text=e["text2"], font=font(12), fill=TEXT2, width=self.w - self.left - px(16))


class Tip:
    """Tip while the mouse rests on an element (after a short delay; a click hides it). text: string or
    function that returns it (empty: no tip). auto=False: only on request with schedule(at=(x, y)), for example for a row
    of a list; hide() hides it."""

    DELAY = 500

    def __init__(self, widget, text, auto=True):
        self.widget, self.text = widget, text
        self.window, self._job, self.at = None, None, None
        if auto:
            widget.bind("<Enter>", lambda e: self.schedule(), add="+")
            widget.bind("<Leave>", lambda e: self.hide(), add="+")
            widget.bind("<ButtonPress-1>", lambda e: self.hide(), add="+")
        widget.bind("<Destroy>", lambda e: self.hide() if e.widget is widget else None, add="+")

    def schedule(self, at=None, at_once=False):
        self._cancel()
        self.at = at
        self._job = self.widget.after(1 if at_once else self.DELAY, self.show)

    def _cancel(self):
        if self._job:
            self.widget.after_cancel(self._job)
            self._job = None

    def show(self):
        self._cancel()
        w, text = self.widget, self.text() if callable(self.text) else self.text
        if not text or Menu.current:
            self.hide()
            return
        new = self.window is None                              # already visible: only change text and position
        if new:
            self.window = _borderless(w)
            self.lbl = tk.Label(self.window, font=font(12), fg=TEXT, bg=FLYOUT, justify="left", wraplength=px(320), padx=px(9), pady=px(6))
            self.lbl.pack()
        f = self.window
        self.lbl.config(text=text)
        f.update_idletasks()
        b, h = f.winfo_reqwidth(), f.winfo_reqheight()
        x, y = (self.at[0] + px(10), self.at[1] + px(18)) if self.at else (w.winfo_rootx() + (w.winfo_width() - b) // 2, w.winfo_rooty() + w.winfo_height() + px(6))
        left, _, right, bottom = work_area(x + b // 2, y)
        if y + h > bottom:
            y = (self.at[1] if self.at else w.winfo_rooty()) - h - px(6)
        x = max(left, min(x, right - b))
        _fade_in(f, x, y, b, h, 90, corners=3) if new else f.geometry(f"{b}x{h}+{x}+{y}")

    def hide(self):
        self._cancel()
        if self.window is not None:
            try:
                self.window.destroy()
            except tk.TclError:
                pass
            self.window = None


class Notice(tk.Canvas):
    """Short notice that appears at the bottom above the element anchor: a sentence, one or two actions if wanted, and a cross to
    close it. It glides in, disappears by itself after duration ms (not while the mouse rests on it) and glides out
    again. It is a child of parent and lies above anchor with place(in_=anchor): parent has to contain anchor and end with it at the
    bottom, so that the notice emerges from its lower edge. bg: the colour below it (for the round corners)."""

    HEIGHT, GAP, WIDTH = 44, 16, 720                         # points
    IN_MS, OUT_MS = 240, 160
    AFTER_MOUSE_MS = 2500                                         # this much longer after the mouse has left it

    def __init__(self, parent, anchor, bg=None):
        super().__init__(parent, height=px(self.HEIGHT), highlightthickness=0, bd=0, bg=bg or CARD, takefocus=0)
        self.above = anchor
        self.template = self.name = self.shown = ""
        self.actions, self.duration = [], None
        self.visible, self.offset = False, 0.0
        self._timer_job = self._over = None
        self._areas = {}
        self.bind("<Motion>", lambda e: self._hover(self._area(e.x)))
        self.bind("<Enter>", lambda e: self._timer(None))
        self.bind("<Leave>", self._left)
        self.bind("<Button-1>", self._click)
        anchor.bind("<Configure>", lambda e: self._draw() if self.visible else None, add="+")

    def show(self, text, name="", actions=(), duration=8000, at_once=False):
        """Show text; "{name}" in it stands for a file name that is shortened in the middle if there is not enough space
        (the extension stays). actions: [(label, command), …]; duration: ms until it is hidden (None: stays until
        it is closed); at_once=True: without gliding in (after a rebuild, for example). A notice that is already visible
        is replaced."""
        self.template, self.name, self.actions, self.duration = text, name, list(actions), duration
        self._over = None
        self.configure(cursor="")
        self._draw()
        tk.Misc.tkraise(self)                  # Canvas.lift would be tag_raise (drawing elements), not the widget
        if not self.visible:
            self.visible = True
            if at_once:
                stop(self)
                self._set(-px(self.GAP))
            else:
                if not self.winfo_manager():
                    self._set(self._below())
                animate(self, "position", self.offset, -px(self.GAP), self.IN_MS, self._set)
        self._timer(duration)

    def hide(self, at_once=False):
        """Hide it: glides out at the bottom (at_once=True: without movement)."""
        self._timer(None)
        if not self.visible:
            return
        self.visible = False
        if at_once or not self.winfo_ismapped():
            stop(self)
            self.place_forget()
        else:
            animate(self, "position", self.offset, self._below(), self.OUT_MS, self._set, curve=speeding_up,
                     on_done=self.place_forget)

    def trigger(self, i=0):
        """Run action i as with a click: first close, then its command, which may show a new
        notice."""
        command = self.actions[i][1] if i < len(self.actions) else None
        self.hide()
        if command:
            command()

    def snapshot(self):
        """What can be seen right now, as arguments for show() (after a rebuild of the user interface, for example), otherwise None."""
        return (self.template, self.name, self.actions, self.duration) if self.visible else None

    def _below(self):
        return px(self.HEIGHT) + px(4)                           # completely below the lower edge of anchor

    def _set(self, offset):
        self.offset = offset
        self.place(in_=self.above, relx=0.5, rely=1.0, y=round(offset), anchor="s")

    def _timer(self, ms):
        cancel_later(self, self._timer_job)
        self._timer_job = later(self, ms, self.hide) if ms and self.visible else None

    def _left(self, e=None):
        self._hover(None)
        if self.visible and self.duration:
            self._timer(self.AFTER_MOUSE_MS)

    def _area(self, x):
        return next((part for part, (a, b) in self._areas.items() if a <= x <= b), None)

    def _color(self, part):
        if part == "cross":
            return TEXT if self._over == "cross" else TEXT2
        return blend(ACCENT_TEXT, TEXT, 0.4) if self._over == part else ACCENT_TEXT

    def _hover(self, part):
        if part == self._over:
            return
        self._over = part
        self.configure(cursor="hand2" if part is not None else "")
        for i in range(len(self.actions)):
            self.itemconfigure(f"action{i}", fill=self._color(i))
        self.itemconfigure("cross", image=icon("x", px(10), self._color("cross")))

    def _click(self, e):
        part = self._area(e.x)
        if part == "cross":
            self.hide()
        elif part is not None:
            self.trigger(part)

    def _draw(self):
        P, fnt = px, font(14)
        h, cross = P(self.HEIGHT), P(12)
        left, right, gap, between, before_cross = P(16), P(16), P(24), P(20), P(18)
        widths = [text_width(t, fnt) for t, _ in self.actions]
        aw = gap + sum(widths) + between * (len(widths) - 1) if widths else 0
        free = self.above.winfo_width() - 2 * P(self.GAP)
        wide = min(P(self.WIDTH), free) if free > P(200) else P(self.WIDTH)
        space = wide - left - aw - before_cross - cross - right
        text = self.template
        if "{name}" in text:
            rest = text_width(text.replace("{name}", ""), fnt)
            text = text.replace("{name}", shorten(self.name, fnt, max(P(60), space - rest), middle=True))
        self.shown = text = shorten(text, fnt, space)
        w = left + text_width(text, fnt) + aw + before_cross + cross + right
        self.configure(width=w)
        self.delete("all")
        surface(self, 0, 0, w, h, P(6), FLYOUT, FLYOUT_BORDER)
        self.create_text(left, h // 2, anchor="w", text=text, font=fnt, fill=TEXT)
        self._areas = {}
        x = left + text_width(text, fnt) + gap
        for i, ((t, _), bw) in enumerate(zip(self.actions, widths)):
            self.create_text(x, h // 2, anchor="w", text=t, font=fnt, fill=self._color(i), tags=f"action{i}")
            self._areas[i] = (x - P(8), x + bw + P(8))
            x += bw + between
        cx = w - right - cross // 2
        self.create_image(cx, h // 2, image=icon("x", cross, self._color("cross")), tags="cross")
        self._areas["cross"] = (cx - P(14), w)


# ---------------------------------------------------------------------------------------- Windows as a whole
class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", ctypes.c_uint16), ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", ctypes.c_uint32), ("biClrImportant", ctypes.c_uint32)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("rcMonitor", _RECT), ("rcWork", _RECT), ("dwFlags", ctypes.c_uint32)]


_win = None


def _winapi():
    """Own function pointers for user32/gdi32 with fixed types (the shared ones from ctypes.windll stay untouched,
    other modules use them differently)."""
    global _win
    if _win is None:
        from ctypes import wintypes as wt
        u, g = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
        for f, res, args in ((u.GetWindowRect, wt.BOOL, [wt.HWND, ctypes.POINTER(_RECT)]),
                             (u.GetWindowDC, wt.HDC, [wt.HWND]), (u.GetDC, wt.HDC, [wt.HWND]), (u.ReleaseDC, ctypes.c_int, [wt.HWND, wt.HDC]),
                             (u.GetWindowLongPtrW, ctypes.c_ssize_t, [wt.HWND, ctypes.c_int]),
                             (u.SetWindowLongPtrW, ctypes.c_ssize_t, [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]),
                             (u.DefWindowProcW, ctypes.c_ssize_t, [wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t]),
                             (u.CallWindowProcW, ctypes.c_ssize_t, [ctypes.c_ssize_t, wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t]),
                             (u.WindowFromPoint, wt.HWND, [wt.POINT]),
                             (u.PeekMessageW, wt.BOOL, [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]),
                             (g.SetDIBitsToDevice, ctypes.c_int, [wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                                                  wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]),
                             (u.PrintWindow, wt.BOOL, [wt.HWND, wt.HDC, wt.UINT]),
                             (u.MonitorFromPoint, wt.HMONITOR, [wt.POINT, wt.DWORD]),
                             (u.GetMonitorInfoW, wt.BOOL, [wt.HMONITOR, ctypes.c_void_p]),
                             (g.CreateCompatibleDC, wt.HDC, [wt.HDC]),
                             (g.CreateCompatibleBitmap, wt.HBITMAP, [wt.HDC, ctypes.c_int, ctypes.c_int]),
                             (g.SelectObject, wt.HGDIOBJ, [wt.HDC, wt.HGDIOBJ]),
                             (g.GetDIBits, ctypes.c_int, [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
                                                          ctypes.c_void_p, wt.UINT]),
                             (g.DeleteObject, wt.BOOL, [wt.HGDIOBJ]), (g.DeleteDC, wt.BOOL, [wt.HDC])):
            f.restype, f.argtypes = res, args
        _win = u, g
    return _win


def _monitor(x, y):
    from ctypes import wintypes as wt
    return _winapi()[0].MonitorFromPoint(wt.POINT(int(x), int(y)), 2)       # 2: otherwise the nearest one


def work_area(x, y):
    """Screen at the point (x, y) without the taskbar: left, top, right, bottom"""
    info = _MONITORINFO(ctypes.sizeof(_MONITORINFO))
    _winapi()[0].GetMonitorInfoW(_monitor(x, y), ctypes.byref(info))
    r = info.rcWork
    return r.left, r.top, r.right, r.bottom


def window_image(window):
    """Image of the window content without the title bar (PIL), exactly as it looks right now, even below other windows
    (Windows: PrintWindow with PW_RENDERFULLCONTENT). None if that is not possible or the image would be empty."""
    if sys.platform != "win32":
        return None
    try:
        if not window.winfo_viewable() or window.state() == "iconic":
            return None
        u, g = _winapi()
        hwnd = int(window.wm_frame(), 16)
        r = _RECT()
        u.GetWindowRect(hwnd, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        hdc = u.GetWindowDC(hwnd)
        mdc = g.CreateCompatibleDC(hdc)
        bmp = g.CreateCompatibleBitmap(hdc, w, h)
        old = g.SelectObject(mdc, bmp)
        ok = u.PrintWindow(hwnd, mdc, 2)                           # PW_RENDERFULLCONTENT
        g.SelectObject(mdc, old)                                   # GetDIBits does not want the bitmap to be selected
        head = _BITMAPINFOHEADER(ctypes.sizeof(_BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        buffer = ctypes.create_string_buffer(w * h * 4)
        rows = g.GetDIBits(mdc, bmp, 0, h, buffer, ctypes.byref(head), 0)
        g.DeleteObject(bmp)
        g.DeleteDC(mdc)
        u.ReleaseDC(hwnd, hdc)
        if not ok or rows != h:
            return None
        x0, y0 = window.winfo_rootx() - r.left, window.winfo_rooty() - r.top
        frame = Image.frombuffer("RGB", (w, h), buffer, "raw", "BGRX", 0, 1).crop(
            (x0, y0, x0 + window.winfo_width(), y0 + window.winfo_height()))
        return frame if frame.getbbox() else None                    # completely black: rather without a crossfade
    except Exception:                                               # noqa: BLE001 – without an image then
        return None


def crossfade(window, rebuild, ms=280):
    """Run rebuild() behind an image of the current window content and then fade the image out in ms: a
    soft transition (when changing the theme, for example) instead of visibly taking down and building up. The cover sheet is a window without
    a border with the attribute stays=True: rebuild() must not destroy it when clearing up. Without an image: rebuild() directly."""
    frame = window_image(window)
    if frame is None:
        rebuild()
        return
    cover = tk.Toplevel(window, bg=BG)
    cover.stays = True
    cover.overrideredirect(True)
    cover.attributes("-alpha", 0.0)                 # only show it when the image has been drawn
    cover.geometry(f"{frame.width}x{frame.height}+{window.winfo_rootx()}+{window.winfo_rooty()}")
    cover.photo = ImageTk.PhotoImage(frame)
    tk.Label(cover, image=cover.photo, bd=0, highlightthickness=0).pack()
    cover.lift()
    cover.update()
    cover.attributes("-alpha", 1.0)
    cover.update_idletasks()
    try:
        rebuild()
    finally:                                       # wait briefly until the new content below it has been drawn
        later(window, 60, lambda: animate(cover, "fade", 1.0, 0.0, ms, lambda a: cover.attributes("-alpha", a),
                                           curve=soft, on_done=cover.destroy))


def separator(parent, vertical=False):
    return tk.Frame(parent, bg=SEPARATOR, bd=0, **{"width" if vertical else "height": line_width()})


class Taskbar:
    """Progress in the taskbar icon (ITaskbarList3), and flashing when a run ends while another window is in front.
    If that is not possible, nothing happens."""

    def __init__(self, window):
        self.window, self.interface = window, None
        try:
            def guid(text):
                g = (ctypes.c_byte * 16)()
                ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), g)
                return g
            pointer = ctypes.c_void_p()
            ctypes.oledll.ole32.CoInitialize(None)
            ctypes.oledll.ole32.CoCreateInstance(guid("{56FDF344-FD6D-11d0-958A-006097C9A090}"), None, 1,
                                                 guid("{ea1afb91-9e28-4b86-90e9-9e9f8a5eefaf}"), ctypes.byref(pointer))
            self.interface = pointer
            self._call(3)                                        # HrInit
        except (AttributeError, OSError):
            self.interface = None

    def _call(self, number, *values):
        """Call a method of the interface by its number"""
        table = ctypes.cast(self.interface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        kind = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *(type(w) for w in values))
        return kind(table[number])(self.interface, *values)

    def show(self, share):
        """share 0..1; None: no more progress"""
        if self.interface:
            hwnd = ctypes.c_void_p(int(self.window.wm_frame(), 16))
            self._call(10, hwnd, ctypes.c_int(0 if share is None else 2))                                      # SetProgressState
            if share is not None:
                self._call(9, hwnd, ctypes.c_uint64(round(share * 1000)), ctypes.c_uint64(1000))               # SetProgressValue

    def flash(self):
        class Info(ctypes.Structure):
            _fields_ = [("size", ctypes.c_uint), ("hwnd", ctypes.c_void_p), ("kind", ctypes.c_uint), ("times", ctypes.c_uint), ("timeout", ctypes.c_uint)]
        try:
            hwnd = int(self.window.wm_frame(), 16)
            if ctypes.windll.user32.GetForegroundWindow() != hwnd:
                ctypes.windll.user32.FlashWindowEx(ctypes.byref(Info(ctypes.sizeof(Info), hwnd, 3 | 12, 0, 0)))     # until one looks at it
        except (AttributeError, OSError):
            pass
