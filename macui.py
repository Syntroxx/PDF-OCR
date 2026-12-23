"""Kleiner Baukasten für eine Oberfläche im Stil von macOS-Programmen (Tk + Pillow), hell und dunkel.

Tk zeichnet keine kantengeglätteten runden Formen. Deshalb werden Flächen (Schaltflächen, Schalter,
Karten, Fortschrittsbalken, Symbole) mit Pillow in vierfacher Auflösung gezeichnet, verkleinert und
als Bild angezeigt; Schrift kommt weiterhin von Tk (ClearType).

Farben sind Modul-Variablen (BG, CARD, TEXT, …). set_theme() tauscht sie zwischen der hellen und der
dunklen Palette aus; Widgets lesen sie beim Erzeugen bzw. Zeichnen, die Oberfläche wird danach neu aufgebaut.
"""

import ctypes
import math
import sys
import time
import tkinter as tk
import tkinter.font as tkfont

from PIL import Image, ImageDraw, ImageTk

# ---------------------------------------------------------------------------------------- Farben
# angelehnt an die Systemfarben von macOS (hell / dunkel)
LIGHT = dict(
    BG="#f5f5f7", CARD="#ffffff", BORDER="#e3e3e8", SEPARATOR="#ececf0",
    TEXT="#1d1d1f", TEXT2="#6e6e73", TEXT3="#a1a1a6",
    ACCENT="#007aff", ACCENT_HOVER="#0a6ee6", ACCENT_PRESS="#0058c7",
    ACCENT_OFF="#b4d4ff", ACCENT_OFF_TEXT="#ffffff",
    GRAY_BTN="#e8e8ed", GRAY_HOVER="#dcdce1", GRAY_PRESS="#cfcfd5",
    GREEN="#34c759", RED="#ff3b30", ORANGE="#ff9f0a", INDIGO="#5856d6", SELECT="#d6e6ff",
    TRACK="#e3e3e8", KNOB="#ffffff", SEG_TRACK="#e8e8ed", SEG_KNOB="#ffffff",
    DASH="#c7c7cc", ICON="#8e8e93", FIELD="#f2f2f7",
    THUMB="#d1d1d6", THUMB_HOVER="#aeaeb2", THUMB_PRESS="#8e8e93", SHADOW=28,
    TOAST="#2c2c2e", TOAST_RAND="#2c2c2e", TOAST_TEXT="#ffffff", TOAST_LINK="#5eb0ff", TOAST_X="#aeaeb2",
)
DARK = dict(
    BG="#1c1c1e", CARD="#2c2c2e", BORDER="#3a3a3c", SEPARATOR="#3a3a3c",
    TEXT="#f5f5f7", TEXT2="#98989d", TEXT3="#636366",
    ACCENT="#0a84ff", ACCENT_HOVER="#2b95ff", ACCENT_PRESS="#0070e0",
    ACCENT_OFF="#1b3a5c", ACCENT_OFF_TEXT="#7d8ea3",
    GRAY_BTN="#3a3a3c", GRAY_HOVER="#444446", GRAY_PRESS="#4f4f52",
    GREEN="#30d158", RED="#ff453a", ORANGE="#ff9f0a", INDIGO="#5e5ce6", SELECT="#1e3d63",
    TRACK="#48484a", KNOB="#ffffff", SEG_TRACK="#1c1c1e", SEG_KNOB="#5a5a5e",
    DASH="#545458", ICON="#8e8e93", FIELD="#1c1c1e",
    THUMB="#545458", THUMB_HOVER="#636366", THUMB_PRESS="#8e8e93", SHADOW=70,
    TOAST="#3a3a3c", TOAST_RAND="#545458", TOAST_TEXT="#ffffff", TOAST_LINK="#7cc0ff", TOAST_X="#98989d",
)
globals().update(LIGHT)
IS_DARK = False

SS = 4                    # Überabtastung für Kantenglättung
S = 1.0                   # Bildschirmskalierung (wird in init() gesetzt)
FONT = "Segoe UI"
FONT_DISPLAY = "Segoe UI"
FONT_MONO = "Consolas"


def set_theme(dark):
    """Helle oder dunkle Palette aktivieren (danach die Oberfläche neu aufbauen)."""
    global IS_DARK
    IS_DARK = bool(dark)
    globals().update(DARK if IS_DARK else LIGHT)
    _cache.clear()


def system_dark():
    """True, wenn Windows für Apps das dunkle Design eingestellt hat."""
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


def init(root):
    """Skalierung und Schriften festlegen (vor dem Aufbau der Oberfläche aufrufen)."""
    global S, FONT, FONT_DISPLAY, FONT_MONO
    S = root.winfo_fpixels("1i") / 96.0
    fams = set(tkfont.families(root))
    if "Segoe UI Variable Text" in fams:
        FONT, FONT_DISPLAY = "Segoe UI Variable Text", "Segoe UI Variable Display"
    if "Cascadia Mono" in fams:
        FONT_MONO = "Cascadia Mono"
    root.configure(bg=BG)


def dpi_aware():
    """Scharfe Darstellung auf hochauflösenden Bildschirmen (vor dem Erzeugen des Fensters)."""
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def titlebar(window):
    """Titelleiste in Fensterfarbe (Windows 11), damit das Fenster wie aus einem Guss wirkt;
    im dunklen Design auch mit hellen Symbolen für Minimieren/Maximieren/Schließen."""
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


def font(size=10, weight="normal", display=False, mono=False):
    fam = FONT_MONO if mono else (FONT_DISPLAY if display else FONT)
    return (fam, size, weight)


_fonts = {}


def breite(text, fnt):
    """Breite von text in Pixeln in der Schrift fnt (Tupel aus font())."""
    f = _fonts.get(fnt)
    if f is None:
        f = _fonts[fnt] = tkfont.Font(family=fnt[0], size=fnt[1], weight=fnt[2])
    return f.measure(text)


def kuerzen(text, fnt, platz, mitte=False):
    """text auf platz Pixel kürzen und „…“ anhängen; mitte=True lässt Anfang und Ende stehen (Dateinamen: die
    Endung bleibt immer, eine Nummer am Schluss meist sichtbar). Passt der Text, kommt er unverändert zurück."""
    if platz <= 0 or breite(text, fnt) <= platz:
        return text
    punkt = text.rfind(".")
    endung = len(text) - punkt if mitte and len(text) - 6 <= punkt > 0 else 0      # ".pdf" bleibt ganz

    def teil(k):
        if not mitte:
            return text[:k].rstrip() + "…"
        hinten = min(max(k // 3, endung), k)
        return text[:k - hinten].rstrip() + "…" + (text[len(text) - hinten:].lstrip() if hinten else "")
    lo, hi = 0, len(text)                       # größtes k, bei dem der gekürzte Text noch passt
    while lo < hi:
        k = (lo + hi + 1) // 2
        if breite(teil(k), fnt) <= platz:
            lo = k
        else:
            hi = k - 1
    return teil(lo)


def blend(c1, c2, t):
    """Farbe zwischen c1 (t=0) und c2 (t=1)."""
    a, b = _rgba(c1), _rgba(c2)
    return "#" + "".join(f"{round(a[i] + (b[i] - a[i]) * t):02x}" for i in range(3))


# ---------------------------------------------------------------------------------------- Bewegung
BILD_MS = 15                 # Abstand der Einzelbilder (der Zeitgeber von Windows tickt etwa alle 16 ms)


def weich(t):
    """Langsam los, langsam an – für Wege zwischen zwei Lagen (Schalter, Segment-Knopf)."""
    return t * t * (3 - 2 * t)


def bremsend(t):
    """Schnell los, sanft auslaufend – für Erscheinen und nachlaufende Werte."""
    return 1 - (1 - t) ** 3


def beschleunigend(t):
    """Sanft los, dann zügig – für Verschwinden."""
    return t * t * t


def nach(widget, ms, fn):
    """fn nach ms Millisekunden aufrufen. Geplant über das Hauptfenster: Ist widget bis dahin zerstört (etwa beim
    Designwechsel), bleibt kein „invalid command name“ zurück, und der Tcl-Fehler, den fn dann bekäme, wird
    verschluckt. Rückgabe für abbrechen()."""
    def lauf():
        try:
            fn()
        except tk.TclError:
            pass
    return widget._root().after(ms, lauf)


def abbrechen(widget, job):
    """Mit nach() geplanten Aufruf zurücknehmen (job None: nichts zu tun)."""
    if job:
        try:
            widget._root().after_cancel(job)
        except (tk.TclError, ValueError):
            pass


def animiere(widget, name, von, bis, ms, schritt, kurve=bremsend, fertig=None):
    """Bewegung von „von“ nach „bis“ in ms Millisekunden: schritt(wert) zeichnet jedes Einzelbild, fertig() läuft am
    Ende. Nach der Uhr, nicht nach Einzelbildern – ist die Oberfläche beschäftigt, fallen Bilder aus, die Dauer
    bleibt. Eine neue Bewegung gleichen Namens am selben widget löst die laufende ab (sie beginnt dann sinnvollerweise
    beim gerade gezeigten Wert)."""
    stoppe(widget, name)
    jobs = widget.__dict__.setdefault("_bewegungen", {})
    t0 = time.perf_counter()

    def bild():
        jobs.pop(name, None)
        t = 1.0 if ms <= 0 else min(1.0, (time.perf_counter() - t0) * 1000.0 / ms)
        schritt(von + (bis - von) * kurve(t))
        if t < 1.0:
            jobs[name] = nach(widget, BILD_MS, bild)
        elif fertig:
            fertig()
    try:
        bild()
    except tk.TclError:
        pass


def stoppe(widget, name=None):
    """Laufende Bewegung(en) von widget anhalten (name None: alle); der Wert bleibt, wo er gerade ist."""
    jobs = widget.__dict__.get("_bewegungen", {})
    for k in ([name] if name is not None else list(jobs)):
        abbrechen(widget, jobs.pop(k, None))


# ---------------------------------------------------------------------------------------- Bilder
_cache = {}


def _rgba(color, alpha=255):
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4)) + (alpha,)


def _finish(img, w, h):
    return ImageTk.PhotoImage(img.resize((w, h), Image.LANCZOS))


def rounded(w, h, r, fill, outline=None, width=1, shadow=False, cache=True):
    key = ("r", w, h, r, fill, outline, width, shadow)
    if key in _cache:
        return _cache[key]
    img = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    inset = 0
    if shadow:   # dezenter Schatten (wie beim gewählten Segment)
        d.rounded_rectangle((0, SS, w * SS - 1, h * SS - 1), r * SS, fill=(0, 0, 0, SHADOW))
        inset = SS
    d.rounded_rectangle((0, 0, w * SS - 1, h * SS - 1 - inset), r * SS, fill=_rgba(fill),
                        outline=_rgba(outline) if outline else None, width=width * SS)
    photo = _finish(img, w, h)
    if cache:                # nur feste Größen zwischenspeichern, sonst wächst der Speicher beim Größenändern
        _cache[key] = photo
    return photo


def dashed_box(w, h, r, color, dash=7, width=1.5):
    """Gestrichelter Rahmen mit runden Ecken (w×h Pixel), kantengeglättet – als vier Streifen (oben, unten, links,
    rechts) statt eines Bilds der ganzen Fläche: gerechnet wird nur der Rand. Rückgabe: [(x, y, PhotoImage), …].
    (Ein Bild der ganzen Fläche brauchte bei großem Fenster eine halbe Sekunde; so lange stand die Oberfläche beim
    Maximieren halb umgebaut still.)"""
    W, H, R, lw = w * SS, h * SS, r * SS, width * SS
    m = lw
    pts = []

    def arc(cx, cy, a0):
        for i in range(0, 91, 2):
            a = math.radians(a0 + i)
            pts.append((cx + (R - m) * math.cos(a), cy + (R - m) * math.sin(a)))
    arc(W - R, R, 270)
    arc(W - R, H - R, 0)
    arc(R, H - R, 90)
    arc(R, R, 180)
    pts.append(pts[0])
    striche = []                                  # Strichstücke entlang des ganzen Pfads (vierfache Auflösung)
    on, run, step = True, 0.0, dash * SS
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        seg = math.hypot(x1 - x0, y1 - y0)
        t = 0.0
        while t < seg:
            take = min(step - run, seg - t)
            if on:
                striche.append(((x0 + (x1 - x0) * t / seg, y0 + (y1 - y0) * t / seg),
                                (x0 + (x1 - x0) * (t + take) / seg, y0 + (y1 - y0) * (t + take) / seg)))
            t += take
            run += take
            if run >= step - 1e-6:
                on, run = not on, 0.0
    dick = r + int(math.ceil(width)) + 2          # Streifenbreite: deckt die Ecken ganz ab
    rgba, strich = _rgba(color), int(lw)
    teile = []
    for x, y, tw, th in ((0, 0, w, dick), (0, h - dick, w, dick), (0, dick, dick, h - 2 * dick),
                         (w - dick, dick, dick, h - 2 * dick)):
        if tw <= 0 or th <= 0:
            continue
        x0, y0, x1, y1 = x * SS - lw, y * SS - lw, (x + tw) * SS + lw, (y + th) * SS + lw
        img = Image.new("RGBA", (tw * SS, th * SS), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        for (ax, ay), (bx, by) in striche:
            if max(ax, bx) < x0 or min(ax, bx) > x1 or max(ay, by) < y0 or min(ay, by) > y1:
                continue
            d.line([(ax - x * SS, ay - y * SS), (bx - x * SS, by - y * SS)], fill=rgba, width=strich)
        teile.append((x, y, _finish(img, tw, th)))
    return teile


RING_STEPS = 72              # Fortschrittsring in 5°-Schritten (je Schritt ein Bild im Zwischenspeicher)


def icon(name, size, color=None, fraction=None):
    """Einfache Symbole: Status wait/run/done/fail/cancel, doc (Dokument mit Pfeil), plus, play, stop,
    share, folder, sun, moon, info (ⓘ), sidebar, gear, x (✕), kasten und haken (leeres Kästchen, Kästchen mit Haken). "run" mit
    fraction (0..1): Fortschrittsring,
    gefüllt von 12 Uhr im Uhrzeigersinn."""
    color = color or TEXT2
    if name == "run":
        fraction = round(max(0.0, min(1.0, fraction or 0.0)) * RING_STEPS) / RING_STEPS
    key = ("i", name, size, color, fraction)
    if key in _cache:
        return _cache[key]
    n = size * SS
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = _rgba(color)
    white = (255, 255, 255, 255)
    lw = max(SS, int(n * 0.09))
    if name == "wait":
        d.ellipse((lw, lw, n - lw, n - lw), outline=_rgba(TEXT3), width=lw)
    elif name == "run":
        d.ellipse((lw, lw, n - lw, n - lw), outline=_rgba(SEPARATOR), width=lw * 2)
        sweep = max(8.0, 360.0 * fraction)            # ein kurzes Stück auch bei 0: die Datei ist in Arbeit
        if sweep >= 360:
            d.ellipse((lw, lw, n - lw, n - lw), outline=_rgba(ACCENT), width=lw * 2)
        else:
            d.arc((lw, lw, n - lw, n - lw), 270, 270 + sweep, fill=_rgba(ACCENT), width=lw * 2)
    elif name == "done":
        d.ellipse((0, 0, n - 1, n - 1), fill=_rgba(GREEN))
        d.line([(n * .28, n * .52), (n * .44, n * .68), (n * .73, n * .35)], fill=white, width=int(n * .11),
               joint="curve")
    elif name == "fail":
        d.ellipse((0, 0, n - 1, n - 1), fill=_rgba(RED))
        d.line([(n * .5, n * .24), (n * .5, n * .58)], fill=white, width=int(n * .12))
        d.ellipse((n * .43, n * .68, n * .57, n * .82), fill=white)
    elif name == "cancel":
        d.ellipse((0, 0, n - 1, n - 1), fill=_rgba(TEXT3))
        d.line([(n * .3, n * .5), (n * .7, n * .5)], fill=white, width=int(n * .12))
    elif name == "doc":                       # Dokument mit Eselsohr und Pfeil nach unten
        x0, y0, x1, y1, f = n * .2, n * .06, n * .8, n * .94, n * .2
        d.polygon([(x0, y0), (x1 - f, y0), (x1, y0 + f), (x1, y1), (x0, y1)], fill=_rgba(CARD))
        d.line([(x0, y0), (x1 - f, y0), (x1, y0 + f), (x1, y1), (x0, y1), (x0, y0)], fill=c, width=lw,
               joint="curve")
        d.line([(x1 - f, y0), (x1 - f, y0 + f), (x1, y0 + f)], fill=c, width=lw)
        cx = (x0 + x1) / 2
        d.line([(cx, n * .36), (cx, n * .74)], fill=_rgba(ACCENT), width=lw)
        d.line([(cx - n * .13, n * .61), (cx, n * .75), (cx + n * .13, n * .61)], fill=_rgba(ACCENT), width=lw,
               joint="curve")
    elif name == "plus":
        d.line([(n * .5, n * .18), (n * .5, n * .82)], fill=c, width=lw)
        d.line([(n * .18, n * .5), (n * .82, n * .5)], fill=c, width=lw)
    elif name == "play":
        d.polygon([(n * .26, n * .16), (n * .84, n * .5), (n * .26, n * .84)], fill=c)
    elif name == "stop":
        d.rounded_rectangle((n * .22, n * .22, n * .78, n * .78), n * .08, fill=c)
    elif name == "share":                     # Pfeil aus Kasten (Exportieren)
        d.line([(n * .5, n * .1), (n * .5, n * .6)], fill=c, width=lw)
        d.line([(n * .33, n * .26), (n * .5, n * .1), (n * .67, n * .26)], fill=c, width=lw, joint="curve")
        d.line([(n * .32, n * .42), (n * .18, n * .42), (n * .18, n * .9), (n * .82, n * .9), (n * .82, n * .42),
                (n * .68, n * .42)], fill=c, width=lw, joint="curve")
    elif name == "folder":
        d.rounded_rectangle((n * .08, n * .24, n * .92, n * .84), n * .08, outline=c, width=lw)
        d.line([(n * .08, n * .32), (n * .08, n * .2), (n * .38, n * .2), (n * .46, n * .3)], fill=c, width=lw)
    elif name == "sun":
        r0 = n * .19
        d.ellipse((n / 2 - r0, n / 2 - r0, n / 2 + r0, n / 2 + r0), fill=c)
        for k in range(8):
            a = math.radians(k * 45)
            d.line([(n / 2 + n * .31 * math.cos(a), n / 2 + n * .31 * math.sin(a)),
                    (n / 2 + n * .44 * math.cos(a), n / 2 + n * .44 * math.sin(a))], fill=c, width=lw)
    elif name == "moon":                      # Sichel: Kreis, aus dem ein versetzter Kreis ausgeschnitten wird
        d.ellipse((n * .12, n * .12, n * .88, n * .88), fill=c)
        d.ellipse((n * .36, n * -.04, n * 1.04, n * .64), fill=(0, 0, 0, 0))
    elif name == "info":                      # ⓘ: Kreis mit kleinem i
        w = max(SS, int(n * .07))
        d.ellipse((w, w, n - w, n - w), outline=c, width=w)
        d.ellipse((n * .44, n * .22, n * .56, n * .34), fill=c)
        d.rounded_rectangle((n * .445, n * .42, n * .555, n * .78), n * .04, fill=c)
    elif name == "sidebar":                   # Fenster mit Seitenleiste rechts (Einstellungen ein-/ausblenden)
        d.rounded_rectangle((n * .06, n * .16, n * .94, n * .84), n * .1, outline=c, width=lw)
        d.line([(n * .64, n * .16), (n * .64, n * .84)], fill=c, width=lw)
        for y in (.34, .48):
            d.line([(n * .73, n * y), (n * .85, n * y)], fill=c, width=max(SS, lw // 2))
    elif name == "kasten":
        d.rounded_rectangle((lw / 2, lw / 2, n - lw / 2, n - lw / 2), n * .24, outline=c, width=max(SS, int(n * .07)))
    elif name == "haken":
        d.rounded_rectangle((0, 0, n - 1, n - 1), n * .24, fill=c)
        d.line([(n * .25, n * .53), (n * .43, n * .71), (n * .76, n * .3)], fill=white, width=int(n * .13), joint="curve")
    elif name == "x":                         # ✕ (Schließen)
        w = max(SS, int(n * .13))
        d.line([(n * .2, n * .2), (n * .8, n * .8)], fill=c, width=w)
        d.line([(n * .8, n * .2), (n * .2, n * .8)], fill=c, width=w)
    elif name == "gear":                      # Zahnrad (Einstellungen): acht Zähne, Loch in der Mitte
        m, aussen, innen = n / 2, n * .47, n * .34
        pts = []
        for k in range(8):
            a = 2 * math.pi * k / 8
            for da, r in ((-.25, innen), (-.14, aussen), (.14, aussen), (.25, innen)):
                pts.append((m + r * math.cos(a + da), m + r * math.sin(a + da)))
        d.polygon(pts, fill=c)
        loch = n * .15
        d.ellipse((m - loch, m - loch, m + loch, m + loch), fill=(0, 0, 0, 0))
    _cache[key] = _finish(img, size, size)
    return _cache[key]


# ---------------------------------------------------------------------------------------- Widgets
class Button(tk.Canvas):
    """Abgerundete Schaltfläche. kind: primary (blau gefüllt), secondary (grau), plain (nur blauer Text)."""

    def __init__(self, parent, text, command=None, kind="secondary", icon_name=None, bg=None, size=10):
        super().__init__(parent, highlightthickness=0, bd=0, bg=bg or BG, cursor="hand2")
        self.kind, self.command, self.icon_name = kind, command, icon_name
        self._state, self._hover, self._down = "normal", False, False
        self.size, self.text = size, text
        self.bind("<Enter>", lambda e: self._set(hover=True))
        self.bind("<Leave>", lambda e: self._set(hover=False, down=False))
        self.bind("<ButtonPress-1>", lambda e: self._set(down=True))
        self.bind("<ButtonRelease-1>", self._release)
        self._draw()

    @staticmethod
    def _style(kind):
        return {"primary": (ACCENT, ACCENT_HOVER, ACCENT_PRESS, "#ffffff"),
                "secondary": (GRAY_BTN, GRAY_HOVER, GRAY_PRESS, TEXT),
                "plain": (None, None, None, ACCENT)}[kind]

    def _set(self, hover=None, down=None):
        if hover is not None:
            self._hover = hover
        if down is not None:
            self._down = down
        self._draw()

    def _release(self, e):
        inside = 0 <= e.x <= self.winfo_width() and 0 <= e.y <= self.winfo_height()
        self._set(down=False)
        if inside and self._state == "normal" and self.command:
            self.command()

    def config(self, **kw):
        changed = False
        for k in ("text", "command", "kind", "icon_name"):
            if k in kw:
                setattr(self, k, kw.pop(k))
                changed = True
        if "state" in kw:
            self._state = kw.pop("state")
            changed = True
        if kw:
            super().config(**kw)
        if changed:
            self._draw()

    configure = config

    def _draw(self):
        fnt = font(self.size, "bold" if self.kind == "primary" else "normal")
        tw = tkfont.Font(family=fnt[0], size=fnt[1], weight=fnt[2]).measure(self.text)
        ic = px(14) if self.icon_name else 0
        gap = px(6) if self.icon_name and self.text else 0
        padx = px(14) if self.kind != "plain" else px(4)
        w, h = tw + ic + gap + 2 * padx, px(30)
        super().config(width=w, height=h)
        self.delete("all")
        base, hov, press, fg = self._style(self.kind)
        disabled = self._state != "normal"
        if base:
            fill = press if self._down and not disabled else (hov if self._hover and not disabled else base)
            if disabled and self.kind == "primary":
                fill = ACCENT_OFF
            self.create_image(0, 0, anchor="nw", image=rounded(w, h, px(7), fill))
        color = fg
        if disabled:
            color = ACCENT_OFF_TEXT if self.kind == "primary" else TEXT3
        elif self.kind == "plain" and self._down:
            color = ACCENT_PRESS
        x = padx
        if self.icon_name:
            self.create_image(x, h // 2, anchor="w", image=icon(self.icon_name, ic, color))
            x += ic + gap
        self.create_text(x, h // 2, anchor="w", text=self.text, font=fnt, fill=color)
        super().config(cursor="hand2" if not disabled else "arrow")


class Toggle(tk.Canvas):
    """Kippschalter im iOS-/macOS-Stil; der Knopf gleitet beim Umschalten (nach der Uhr, siehe animiere).
    icons=("sun", "moon") zeigt im Knopf ein Symbol für aus/an (z.B. für hell/dunkel)."""

    MS = 170                 # Dauer des ganzen Wegs; ein unterbrochener Weg braucht anteilig weniger

    def __init__(self, parent, variable, bg=None, command=None, on_color=None, icons=None, width=40, height=24):
        self.w, self.h = px(width), px(height)
        super().__init__(parent, width=self.w, height=self.h, highlightthickness=0, bd=0, bg=bg or CARD,
                         cursor="hand2")
        self.var, self.command, self.on_color, self.icons = variable, command, on_color or GREEN, icons
        self.pos = 1.0 if variable.get() else 0.0
        self._trace = variable.trace_add("write", lambda *a: self._animate())
        self.bind("<Button-1>", self._toggle)
        self.bind("<Destroy>", self._cleanup)
        self._draw()

    def _cleanup(self, e=None):
        if e is not None and e.widget is not self:
            return
        try:
            self.var.trace_remove("write", self._trace)
        except (tk.TclError, ValueError):
            pass
        stoppe(self)

    def _toggle(self, e=None):
        self.var.set(not self.var.get())
        if self.command:
            self.command()

    def _animate(self):
        ziel = 1.0 if self.var.get() else 0.0
        if self.winfo_ismapped():
            animiere(self, "knopf", self.pos, ziel, self.MS * abs(ziel - self.pos), self._setze, kurve=weich)
        else:                                          # nicht zu sehen: gleich ans Ziel
            stoppe(self)
            self._setze(ziel)

    def _setze(self, pos):
        self.pos = pos
        self._draw()

    def _draw(self):
        w, h = self.w, self.h
        t = self.pos
        self.delete("all")
        track = blend(TRACK, self.on_color, round(t * 16) / 16)      # 17 Farbstufen: begrenzt den Bildspeicher
        self.create_image(0, 0, anchor="nw", image=rounded(w, h, h // 2, track))
        k = h - px(4)
        x = round(px(2) + (w - k - px(4)) * t)
        self.create_image(x, px(2), anchor="nw", image=rounded(k, k + px(1), k // 2, KNOB, shadow=True))
        if self.icons:
            name = self.icons[1] if t >= 0.5 else self.icons[0]
            col = self.on_color if t >= 0.5 else ORANGE
            self.create_image(x + k // 2, px(2) + k // 2, image=icon(name, k - px(9), col))


class Haken(tk.Canvas):
    """Kästchen zum Ankreuzen (Klick setzt oder entfernt den Haken)"""

    def __init__(self, parent, variable, command=None, bg=None, size=18):
        self.n = px(size)
        super().__init__(parent, width=self.n, height=self.n, highlightthickness=0, bd=0, bg=bg or CARD, cursor="hand2")
        self.var, self.command = variable, command
        self._trace = variable.trace_add("write", lambda *a: self._draw())
        self.bind("<Button-1>", self.umschalten)
        self.bind("<Destroy>", self._cleanup)
        self._draw()

    def _cleanup(self, e=None):
        try:
            self.var.trace_remove("write", self._trace)
        except (tk.TclError, ValueError):
            pass

    def umschalten(self, e=None):
        self.var.set(not self.var.get())
        if self.command:
            self.command()

    def _draw(self):
        self.delete("all")
        an = self.var.get()
        self.create_image(0, 0, anchor="nw", image=icon("haken" if an else "kasten", self.n, ACCENT if an else TEXT3))


class Segmented(tk.Canvas):
    """Segmentschalter (z.B. "Maximal | Schnell"); der helle Knopf gleitet zur gewählten Stelle."""

    MS = 200                 # Dauer des Wegs zur neuen Wahl (ein unterbrochener Weg: anteilig weniger)

    def __init__(self, parent, options, variable, bg=None, command=None, pad=28):
        super().__init__(parent, highlightthickness=0, bd=0, bg=bg or CARD, cursor="hand2")
        self.options, self.var, self.command = options, variable, command   # options: [(wert, text)]
        self.fnt = font(9)
        f = tkfont.Font(family=self.fnt[0], size=self.fnt[1])
        self.seg_w = max(f.measure(t) for _, t in options) + px(pad)       # pad: Luft je Segment
        self.w, self.h = self.seg_w * len(options) + px(4), px(28)
        super().config(width=self.w, height=self.h)
        self.pos = self._stelle()                                           # Lage des Knopfs (Segmentnummer)
        self.bind("<Button-1>", self._click)
        self._trace = variable.trace_add("write", lambda *a: self._wechsel())
        self.bind("<Destroy>", self._cleanup)
        self._draw()

    def _cleanup(self, e):
        if e.widget is self:
            try:
                self.var.trace_remove("write", self._trace)
            except (tk.TclError, ValueError):
                pass
            stoppe(self)

    def _stelle(self):
        """Nummer des gewählten Segments (None: der Wert passt zu keinem)."""
        return next((float(i) for i, (val, _) in enumerate(self.options) if self.var.get() == val), None)

    def _click(self, e):
        i = min(len(self.options) - 1, max(0, (e.x - px(2)) // self.seg_w))
        self.var.set(self.options[i][0])
        if self.command:
            self.command()

    def _wechsel(self):
        ziel = self._stelle()
        if ziel is None or self.pos is None or not self.winfo_ismapped():
            stoppe(self)
            self._setze(ziel)
        elif ziel != self.pos:
            animiere(self, "knopf", self.pos, ziel, self.MS * min(1.0, abs(ziel - self.pos)), self._setze,
                     kurve=weich)

    def _setze(self, pos):
        self.pos = pos
        self._draw()

    def _draw(self):
        self.delete("all")
        track = SEG_TRACK if self.cget("bg") != SEG_TRACK else GRAY_BTN    # auf gleichem Grund sonst unsichtbar
        self.create_image(0, 0, anchor="nw", image=rounded(self.w, self.h, px(8), track))
        if self.pos is not None:
            self.create_image(px(2) + round(self.pos * self.seg_w), px(2), anchor="nw",
                              image=rounded(self.seg_w, self.h - px(4), px(6), SEG_KNOB, shadow=True))
        for i, (val, text) in enumerate(self.options):
            x = px(2) + i * self.seg_w
            self.create_text(x + self.seg_w // 2, self.h // 2, text=text, font=self.fnt, fill=TEXT)


class Card(tk.Canvas):
    """Karte mit runden Ecken; Inhalt kommt in card.body (tk.Frame).
    Nur die vier Ecken sind Bilder, Flächen und Kanten zeichnet der Canvas – so bleibt das
    Vergrößern/Verkleinern des Fensters flüssig. fit=True: die Höhe richtet sich nach dem Inhalt (fit() nach
    jeder Änderung des Inhalts aufrufen); sonst füllt der Inhalt die Karte, wie groß sie auch ist."""

    def __init__(self, parent, pad=14, bg=None, radius=12, fit=False, pady=None):
        super().__init__(parent, highlightthickness=0, bd=0, bg=bg or BG)
        self.pad, self.pady = px(pad), px(pad if pady is None else pady)     # Rand links/rechts, oben/unten
        self.radius, self.passend = px(radius), fit
        self.body = tk.Frame(self, bg=CARD)
        self._win = self.create_window(self.pad, self.pady, anchor="nw", window=self.body)
        self._corners = _corner_images(self.radius)
        self.bind("<Configure>", self._resize)

    def fit(self):
        """Höhe an den Inhalt anpassen (nur mit fit=True)."""
        self.update_idletasks()
        self.configure(height=self.body.winfo_reqheight() + 2 * self.pady)

    def _resize(self, e):
        r = self.radius
        w, h = max(e.width, 2 * r + 2), max(e.height, 2 * r + 2)
        self.delete("bg")
        self.create_rectangle(r, 0, w - r, h, fill=CARD, outline="", tags="bg")
        self.create_rectangle(0, r, w, h - r, fill=CARD, outline="", tags="bg")
        for x0, y0, x1, y1 in ((r, 0, w - r, 0), (r, h - 1, w - r, h - 1), (0, r, 0, h - r), (w - 1, r, w - 1, h - r)):
            self.create_line(x0, y0, x1, y1, fill=BORDER, tags="bg")
        for img, x, y, anchor in zip(self._corners, (0, w, 0, w), (0, 0, h, h), ("nw", "ne", "sw", "se")):
            self.create_image(x, y, image=img, anchor=anchor, tags="bg")
        self.tag_lower("bg")
        if self.passend:                       # Höhe 0: der Inhalt bekommt die Höhe, die er braucht
            self.itemconfigure(self._win, width=max(1, w - 2 * self.pad))
        else:
            self.itemconfigure(self._win, width=max(1, w - 2 * self.pad), height=max(1, h - 2 * self.pady))


def _corner_images(r):
    key = ("corners", r, CARD, BORDER)
    if key not in _cache:
        n = 2 * r + 2
        img = Image.new("RGBA", (n * SS, n * SS), (0, 0, 0, 0))
        ImageDraw.Draw(img).rounded_rectangle((0, 0, n * SS - 1, n * SS - 1), r * SS, fill=_rgba(CARD),
                                              outline=_rgba(BORDER), width=SS)
        img = img.resize((n, n), Image.LANCZOS)
        boxes = ((0, 0, r, r), (n - r, 0, n, r), (0, n - r, r, n), (n - r, n - r, n, n))
        _cache[key] = [ImageTk.PhotoImage(img.crop(b)) for b in boxes]
    return _cache[key]


def _kappen(h, farbe):
    """Linke und rechte Hälfte eines Kreises mit Durchmesser h (die Enden eines Balkens), kantengeglättet."""
    key = ("kappe", h, farbe)
    if key not in _cache:
        n = h * SS
        img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
        ImageDraw.Draw(img).ellipse((0, 0, n - 1, n - 1), fill=_rgba(farbe))
        img = img.resize((h, h), Image.LANCZOS)
        _cache[key] = (ImageTk.PhotoImage(img.crop((0, 0, h // 2, h))), ImageTk.PhotoImage(img.crop((h // 2, 0, h, h))))
    return _cache[key]


class Progress(tk.Canvas):
    """Schmaler, abgerundeter Fortschrittsbalken. Der gezeigte Stand läuft dem gemeldeten weich nach (vorwärts;
    zurück, etwa beim nächsten Lauf, springt er). show(False) blendet ihn aus, ohne dass sich das Fenster verschiebt
    (der Platz bleibt frei); show(False, verzoegert=ms) erst nach ms – so bleibt der volle Balken kurz stehen."""

    NACHLAUF_MS = 320

    def __init__(self, parent, bg=None):
        super().__init__(parent, height=px(6), highlightthickness=0, bd=0, bg=bg or BG)
        self.value, self.maximum, self.visible = 0, 1, True
        self.anteil = 0.0                     # gezeigter Stand 0..1
        self._aus_job = None
        self.bind("<Configure>", lambda e: self._draw())

    def set(self, value, maximum=None, sofort=False):
        self.value = value
        if maximum:
            self.maximum = maximum
        ziel = max(0.0, min(1.0, value / max(self.maximum, 1)))
        if sofort or ziel < self.anteil or not self.visible or not self.winfo_ismapped():
            stoppe(self)
            self._zeige(ziel)
        elif ziel != self.anteil:
            animiere(self, "stand", self.anteil, ziel, self.NACHLAUF_MS, self._zeige)

    def show(self, visible=True, verzoegert=0):
        abbrechen(self, self._aus_job)
        self._aus_job = None
        if not visible and verzoegert:
            self._aus_job = nach(self, verzoegert, lambda: self.show(False))
            return
        self.visible = bool(visible)
        if not self.visible:
            stoppe(self)
        self._draw()

    def _zeige(self, anteil):
        self.anteil = anteil
        self._draw()

    def _draw(self):
        w, h = self.winfo_width(), px(6)
        self.delete("all")
        if w < 10 or not self.visible:
            return
        self._balken(w, h, TRACK)
        fw = round(w * self.anteil)
        if fw >= h:
            self._balken(fw, h, ACCENT)

    def _balken(self, breit, h, farbe):
        """Balken von 0 bis breit: halbe Kreise als Enden, dazwischen ein Rechteck – beim Nachlaufen wird so kein
        Bild neu gerechnet, nur verschoben."""
        links, rechts = _kappen(h, farbe)
        rx = breit - (h - h // 2)
        self.create_image(0, 0, anchor="nw", image=links)
        self.create_image(rx, 0, anchor="nw", image=rechts)
        if rx > h // 2:
            self.create_rectangle(h // 2, 0, rx, h, fill=farbe, outline="")


class DropZone(tk.Canvas):
    """Ablagefläche mit gestricheltem Rand, Dokument-Symbol und Hinweistext."""

    def __init__(self, parent, title, subtitle, link_text, link_command, bg=None):
        super().__init__(parent, highlightthickness=0, bd=0, bg=bg or CARD)
        self.title, self.subtitle, self.link_text, self.link_command = title, subtitle, link_text, link_command
        self._raender = {}                # Rahmen der letzten Größen (Maximieren und zurück: nichts neu rechnen)
        self.bind("<Configure>", lambda e: self._draw())

    def _draw(self):
        w, h = self.winfo_width(), self.winfo_height()
        if w < 50 or h < 50:
            return
        self.delete("all")
        teile = self._raender.get((w, h))
        if teile is None:
            teile = self._raender[(w, h)] = dashed_box(w, h, px(12), DASH)
            while len(self._raender) > 3:
                self._raender.pop(next(iter(self._raender)))
        for x, y, bild in teile:
            self.create_image(x, y, anchor="nw", image=bild)
        cy = h // 2
        self.create_image(w // 2, cy - px(44), image=icon("doc", px(56), ICON))
        self.create_text(w // 2, cy + px(12), text=self.title, font=font(13, "bold", display=True), fill=TEXT)
        self.create_text(w // 2, cy + px(36), text=self.subtitle, font=font(10), fill=TEXT2)
        self.create_text(w // 2, cy + px(62), text=self.link_text, font=font(10), fill=ACCENT, tags="link")
        self.tag_bind("link", "<Button-1>", lambda e: self.link_command())
        self.tag_bind("link", "<Enter>", lambda e: self.config(cursor="hand2"))
        self.tag_bind("link", "<Leave>", lambda e: self.config(cursor=""))


class Tip:
    """Hinweisfenster, solange die Maus auf einem Widget ruht (nach kurzer Verzögerung; Klick blendet es aus).
    text: Zeichenkette oder Funktion, die sie liefert (z.B. je nach Zustand; leer: kein Hinweis).
    auto=False: kein Hinweis beim bloßen Überfahren – der Aufrufer zeigt ihn mit schedule(at=(x, y)) an einer
    Bildschirmstelle (z.B. bei einer Zeile einer Liste) und blendet ihn mit hide() aus."""

    DELAY = 350                     # ms bis zum Hinweis
    EINBLENDEN_MS = 110             # dann sanft einblenden

    def __init__(self, widget, text, auto=True):
        self.widget, self.text = widget, text
        self.fenster, self._job, self.at = None, None, None
        if auto:
            widget.bind("<Enter>", lambda e: self.schedule(), add="+")
            widget.bind("<Leave>", lambda e: self.hide(), add="+")
            widget.bind("<ButtonPress-1>", lambda e: self.hide(), add="+")
        widget.bind("<Destroy>", lambda e: self.hide() if e.widget is widget else None, add="+")

    def schedule(self, at=None):
        self._cancel()
        self.at = at
        self._job = self.widget.after(self.DELAY, self.show)

    def _cancel(self):
        if self._job:
            self.widget.after_cancel(self._job)
            self._job = None

    def show(self):
        """Hinweisfenster unter dem Widget (bzw. unter der Stelle at) zeigen, am rechten Rand nach links versetzt."""
        self.hide()
        w = self.widget
        text = self.text() if callable(self.text) else self.text
        if not text:
            return
        tip = self.fenster = tk.Toplevel(w, bg=BORDER)
        tip.wm_overrideredirect(True)
        try:
            tip.attributes("-topmost", True)
        except tk.TclError:
            pass
        tk.Label(tip, text=text, font=font(9), fg=TEXT, bg=CARD, justify="left", wraplength=px(300),
                 padx=px(10), pady=px(7)).pack(padx=1, pady=1)
        tip.update_idletasks()
        top = w.winfo_toplevel()                                  # möglichst innerhalb des Fensters bleiben
        right = min(top.winfo_rootx() + top.winfo_width(), w.winfo_screenwidth())
        if self.at:
            x, y = self.at[0] + px(8), self.at[1] + px(20)
        else:
            x, y = w.winfo_rootx() + w.winfo_width() // 2 - px(16), w.winfo_rooty() + w.winfo_height() + px(6)
        x = max(0, min(x, right - tip.winfo_reqwidth() - px(8)))
        tip.geometry(f"+{x}+{y}")
        try:                                                      # sanft einblenden (Deckkraft des Fensters)
            tip.attributes("-alpha", 0.0)
            animiere(tip, "deckkraft", 0.0, 1.0, self.EINBLENDEN_MS, lambda a: tip.attributes("-alpha", a))
        except tk.TclError:
            pass

    def hide(self):
        self._cancel()
        if self.fenster is not None:
            try:
                self.fenster.destroy()
            except tk.TclError:
                pass
            self.fenster = None


class Info(tk.Label):
    """Kleines „ⓘ“ neben einer Einstellung: Überfahren mit der Maus zeigt den Hilfetext als Hinweis (Tip),
    Klicken ruft command auf (z.B. Hilfetext unter der Einstellung auf- und zuklappen)."""

    def __init__(self, parent, text, command=None, bg=None, size=15):
        self.size = px(size)
        super().__init__(parent, image=icon("info", self.size, TEXT3), bg=bg or parent.cget("bg"), bd=0,
                         cursor="hand2", takefocus=0)
        self.command = command
        self.bind("<Enter>", lambda e: self.config(image=icon("info", self.size, ACCENT)))
        self.bind("<Leave>", lambda e: self.config(image=icon("info", self.size, TEXT3)))
        self.bind("<Button-1>", self._click)
        self.tip = Tip(self, text)

    def _click(self, e=None):
        self.tip.hide()
        if self.command:
            self.command()


class Meldung(tk.Canvas):
    """Kurze Meldung, die unten über dem Widget anker auftaucht (z.B. über der Dateiliste): ein Satz, auf Wunsch eine
    oder zwei Aktionen (z.B. „Trotzdem hinzufügen“ oder „Kontrollansicht“ und „Ordner öffnen“) und ✕ zum Schließen. Sie
    gleitet von unten herein, verschwindet nach dauer ms von selbst (nicht, solange die Maus auf ihr ruht) und gleitet
    wieder hinaus.
    Sie ist ein Kind von parent und liegt mit place(in_=anker) über anker: parent muss anker enthalten und unten mit
    ihm abschließen – darunter wird sie abgeschnitten, so taucht sie aus der Unterkante von anker auf. bg: die Farbe
    unter ihr (für die runden Ecken)."""

    HOEHE, ABSTAND, RUNDUNG, BREIT = 40, 14, 10, 720          # Punkte
    REIN_MS, RAUS_MS = 260, 180
    NACH_MAUS_MS = 2500                                         # nach dem Verlassen mit der Maus noch so lange

    def __init__(self, parent, anker, bg=None):
        super().__init__(parent, height=px(self.HOEHE), highlightthickness=0, bd=0, bg=bg or CARD, takefocus=0)
        self.anker = anker
        self.vorlage = self.name = self.gezeigt = ""
        self.aktionen, self.dauer = [], None
        self.sichtbar, self.versatz = False, 0.0
        self._uhr_job = self._ueber = None
        self._bereiche = {}
        self.bind("<Motion>", lambda e: self._hover(self._bereich(e.x)))
        self.bind("<Enter>", lambda e: self._uhr(None))
        self.bind("<Leave>", self._verlassen)
        self.bind("<Button-1>", self._klick)
        anker.bind("<Configure>", lambda e: self._zeichne() if self.sichtbar else None, add="+")

    def zeige(self, text, name="", aktionen=(), dauer=8000, sofort=False):
        """text zeigen; „{name}“ darin steht für einen Dateinamen, der bei Platzmangel in der Mitte gekürzt wird
        (die Endung bleibt). aktionen: [(Beschriftung, befehl), …]; dauer: ms bis zum Ausblenden (None: bleibt, bis
        man sie schließt); sofort=True: ohne Hereingleiten (etwa nach einem Neuaufbau). Eine schon sichtbare Meldung
        wird ersetzt."""
        self.vorlage, self.name, self.aktionen, self.dauer = text, name, list(aktionen), dauer
        self._ueber = None
        self.configure(cursor="")
        self._zeichne()
        tk.Misc.tkraise(self)                  # Canvas.lift wäre tag_raise (Zeichenelemente), nicht das Widget
        if not self.sichtbar:
            self.sichtbar = True
            if sofort:
                stoppe(self)
                self._setze(-px(self.ABSTAND))
            else:
                if not self.winfo_manager():
                    self._setze(self._unten())
                animiere(self, "lage", self.versatz, -px(self.ABSTAND), self.REIN_MS, self._setze)
        self._uhr(dauer)

    def verberge(self, sofort=False):
        """Ausblenden: gleitet nach unten hinaus (sofort=True: ohne Bewegung)."""
        self._uhr(None)
        if not self.sichtbar:
            return
        self.sichtbar = False
        if sofort or not self.winfo_ismapped():
            stoppe(self)
            self.place_forget()
        else:
            animiere(self, "lage", self.versatz, self._unten(), self.RAUS_MS, self._setze, kurve=beschleunigend,
                     fertig=self.place_forget)

    def ausloesen(self, i=0):
        """Aktion i ausführen wie mit einem Klick: erst schließen, dann ihr Befehl – der darf eine neue Meldung
        zeigen."""
        befehl = self.aktionen[i][1] if i < len(self.aktionen) else None
        self.verberge()
        if befehl:
            befehl()

    def zustand(self):
        """Was gerade zu sehen ist, als Argumente für zeige() (etwa nach einem Neuaufbau der Oberfläche), sonst None."""
        return (self.vorlage, self.name, self.aktionen, self.dauer) if self.sichtbar else None

    def _unten(self):
        return px(self.HOEHE) + px(4)                           # ganz unter der Unterkante von anker

    def _setze(self, versatz):
        self.versatz = versatz
        self.place(in_=self.anker, relx=0.5, rely=1.0, y=round(versatz), anchor="s")

    def _uhr(self, ms):
        abbrechen(self, self._uhr_job)
        self._uhr_job = nach(self, ms, self.verberge) if ms and self.sichtbar else None

    def _verlassen(self, e=None):
        self._hover(None)
        if self.sichtbar and self.dauer:
            self._uhr(self.NACH_MAUS_MS)

    def _bereich(self, x):
        return next((teil for teil, (a, b) in self._bereiche.items() if a <= x <= b), None)

    def _farbe(self, teil):
        if teil == "zu":
            return TOAST_TEXT if self._ueber == "zu" else TOAST_X
        return blend(TOAST_LINK, "#ffffff", 0.45) if self._ueber == teil else TOAST_LINK

    def _hover(self, teil):
        if teil == self._ueber:
            return
        self._ueber = teil
        self.configure(cursor="hand2" if teil is not None else "")
        for i in range(len(self.aktionen)):
            self.itemconfigure(f"aktion{i}", fill=self._farbe(i))
        self.itemconfigure("zu", image=icon("x", px(10), self._farbe("zu")))

    def _klick(self, e):
        teil = self._bereich(e.x)
        if teil == "zu":
            self.verberge()
        elif teil is not None:
            self.ausloesen(teil)

    def _zeichne(self):
        P = px
        fnt = font(10)
        h, zu = P(self.HOEHE), P(10)
        links, rechts, luecke, zwischen, vor_zu = P(16), P(14), P(20), P(18), P(16)
        breiten = [breite(t, fnt) for t, _ in self.aktionen]
        aw = luecke + sum(breiten) + zwischen * (len(breiten) - 1) if breiten else 0
        frei = self.anker.winfo_width() - 2 * P(self.ABSTAND)
        breit = min(P(self.BREIT), frei) if frei > P(200) else P(self.BREIT)
        platz = breit - links - aw - vor_zu - zu - rechts
        text = self.vorlage
        if "{name}" in text:
            rest = breite(text.replace("{name}", ""), fnt)
            text = text.replace("{name}", kuerzen(self.name, fnt, max(P(60), platz - rest), mitte=True))
        self.gezeigt = text = kuerzen(text, fnt, platz)
        tw = breite(text, fnt)
        w = links + tw + aw + vor_zu + zu + rechts
        self.configure(width=w)
        self.delete("all")
        self.create_image(0, 0, anchor="nw", image=rounded(w, h, P(self.RUNDUNG), TOAST, shadow=True,
                                                           outline=TOAST_RAND if TOAST_RAND != TOAST else None))
        y = (h - 1) // 2                                         # unten liegt ein Pixel Schatten
        self.create_text(links, y, anchor="w", text=text, font=fnt, fill=TOAST_TEXT)
        self._bereiche = {}
        x = links + tw + luecke
        for i, ((t, _), bw) in enumerate(zip(self.aktionen, breiten)):
            self.create_text(x, y, anchor="w", text=t, font=fnt, fill=self._farbe(i), tags=f"aktion{i}")
            self._bereiche[i] = (x - P(8), x + bw + P(8))
            x += bw + zwischen
        cx = w - rechts - zu // 2
        self.create_image(cx, y, image=icon("x", zu, self._farbe("zu")), tags="zu")
        self._bereiche["zu"] = (cx - P(13), w)


# ---------------------------------------------------------------------------------------- Fenster als Ganzes
class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", ctypes.c_uint16), ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", ctypes.c_uint32), ("biClrImportant", ctypes.c_uint32)]


_win = None


def _winapi():
    """Eigene Funktionszeiger für user32/gdi32 mit festen Typen (die gemeinsamen aus ctypes.windll bleiben unberührt,
    andere Module nutzen sie anders)."""
    global _win
    if _win is None:
        from ctypes import wintypes as wt
        u, g = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
        for f, res, args in ((u.GetWindowRect, wt.BOOL, [wt.HWND, ctypes.POINTER(_RECT)]),
                             (u.GetWindowDC, wt.HDC, [wt.HWND]), (u.ReleaseDC, ctypes.c_int, [wt.HWND, wt.HDC]),
                             (u.PrintWindow, wt.BOOL, [wt.HWND, wt.HDC, wt.UINT]),
                             (g.CreateCompatibleDC, wt.HDC, [wt.HDC]),
                             (g.CreateCompatibleBitmap, wt.HBITMAP, [wt.HDC, ctypes.c_int, ctypes.c_int]),
                             (g.SelectObject, wt.HGDIOBJ, [wt.HDC, wt.HGDIOBJ]),
                             (g.GetDIBits, ctypes.c_int, [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
                                                          ctypes.c_void_p, wt.UINT]),
                             (g.DeleteObject, wt.BOOL, [wt.HGDIOBJ]), (g.DeleteDC, wt.BOOL, [wt.HDC])):
            f.restype, f.argtypes = res, args
        _win = u, g
    return _win


def fensterbild(fenster):
    """Bild des Fensterinhalts ohne Titelleiste (PIL), so wie er gerade aussieht – auch unter anderen Fenstern
    (Windows: PrintWindow mit PW_RENDERFULLCONTENT). None, wenn das nicht geht oder das Bild leer wäre."""
    if sys.platform != "win32":
        return None
    try:
        if not fenster.winfo_viewable() or fenster.state() == "iconic":
            return None
        u, g = _winapi()
        hwnd = int(fenster.wm_frame(), 16)
        r = _RECT()
        u.GetWindowRect(hwnd, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        hdc = u.GetWindowDC(hwnd)
        mdc = g.CreateCompatibleDC(hdc)
        bmp = g.CreateCompatibleBitmap(hdc, w, h)
        alt = g.SelectObject(mdc, bmp)
        ok = u.PrintWindow(hwnd, mdc, 2)                           # PW_RENDERFULLCONTENT
        g.SelectObject(mdc, alt)                                   # GetDIBits will die Bitmap nicht ausgewählt
        kopf = _BITMAPINFOHEADER(ctypes.sizeof(_BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        puffer = ctypes.create_string_buffer(w * h * 4)
        zeilen = g.GetDIBits(mdc, bmp, 0, h, puffer, ctypes.byref(kopf), 0)
        g.DeleteObject(bmp)
        g.DeleteDC(mdc)
        u.ReleaseDC(hwnd, hdc)
        if not ok or zeilen != h:
            return None
        x0, y0 = fenster.winfo_rootx() - r.left, fenster.winfo_rooty() - r.top
        bild = Image.frombuffer("RGB", (w, h), puffer, "raw", "BGRX", 0, 1).crop(
            (x0, y0, x0 + fenster.winfo_width(), y0 + fenster.winfo_height()))
        return bild if bild.getbbox() else None                    # ganz schwarz: lieber ohne Überblendung
    except Exception:                                               # noqa: BLE001 – dann eben ohne Bild
        return None


def ueberblenden(fenster, umbau, ms=280):
    """umbau() hinter einem Bild des jetzigen Fensterinhalts ausführen und das Bild danach in ms ausblenden – ein
    weicher Übergang (z.B. beim Designwechsel) statt sichtbarem Ab- und Aufbau. Das Deckblatt ist ein randloses Fenster
    mit dem Merkmal bleibt=True: umbau() darf es beim Abräumen nicht zerstören. Ohne Bild: umbau() direkt."""
    bild = fensterbild(fenster)
    if bild is None:
        umbau()
        return
    deck = tk.Toplevel(fenster, bg=BG)
    deck.bleibt = True
    deck.overrideredirect(True)
    deck.attributes("-alpha", 0.0)                 # erst zeigen, wenn das Bild gezeichnet ist
    deck.geometry(f"{bild.width}x{bild.height}+{fenster.winfo_rootx()}+{fenster.winfo_rooty()}")
    deck.foto = ImageTk.PhotoImage(bild)
    tk.Label(deck, image=deck.foto, bd=0, highlightthickness=0).pack()
    deck.lift()
    deck.update()
    deck.attributes("-alpha", 1.0)
    deck.update_idletasks()
    try:
        umbau()
    finally:                                       # kurz warten, bis der neue Inhalt darunter gezeichnet ist
        nach(fenster, 60, lambda: animiere(deck, "blende", 1.0, 0.0, ms, lambda a: deck.attributes("-alpha", a),
                                           kurve=weich, fertig=deck.destroy))


def separator(parent):
    return tk.Frame(parent, height=1, bg=SEPARATOR, bd=0)


def menu(parent):
    """Kontext-/Aufklappmenü in den Farben des aktuellen Designs."""
    return tk.Menu(parent, tearoff=0, bg=CARD, fg=TEXT, activebackground=ACCENT, activeforeground="#ffffff",
                   disabledforeground=TEXT3, bd=0, relief="flat", font=font(10))
