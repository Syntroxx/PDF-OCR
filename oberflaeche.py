"""Baukasten für eine Oberfläche im Stil von Windows 11 (Tk + Pillow), hell und dunkel.

Tk zeichnet keine kantengeglätteten runden Formen und kennt keine Symbole. Runde Ecken, Schalter und Symbole sind deshalb kleine
Bilder von Pillow (die Symbole aus der Symbolschrift von Windows); Flächen und Schrift kommen von Tk. Menüs und Hinweise sind eigene
randlose Fenster, denen Windows 11 runde Ecken und Schatten gibt.

Farben sind Modul-Variablen (BG, CARD, TEXT, …). set_theme() tauscht sie zwischen der hellen und der dunklen Palette aus; Widgets
lesen sie beim Erzeugen bzw. Zeichnen, die Oberfläche wird danach neu aufgebaut. Maße stehen im Code in Punkten bei 100 %, px()
rechnet sie auf die Skalierung des Bildschirms um.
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

# ---------------------------------------------------------------------------------------- Farben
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

SS = 4                    # Überabtastung für Kantenglättung
S = 1.0                   # Skalierung des Bildschirms (init, skaliere)
FONT = FONT_STARK = FONT_TITEL = "Segoe UI"
FONT_MONO = "Consolas"


def akzent(dunkel=None):
    """Die Akzentfarbe von Windows in dem Ton, den auch Programme von Microsoft nehmen: hell auf dunkel, dunkel auf hell (ohne Angabe
    für das Design, das gerade gilt)"""
    dunkel = IS_DARK if dunkel is None else dunkel
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\Accent") as key:
            p = winreg.QueryValueEx(key, "AccentPalette")[0]
        i = 4 if dunkel else 16                          # acht Töne zu vier Bytes, vom hellsten zum dunkelsten
        return "#{:02x}{:02x}{:02x}".format(*p[i:i + 3])
    except (ImportError, OSError, IndexError, TypeError):
        return "#4cc2ff" if dunkel else "#0067c0"


def helligkeit(farbe):
    """Leuchtdichte 0..1 (WCAG)"""
    return sum(f * (v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)
               for f, v in zip((0.2126, 0.7152, 0.0722), (x / 255 for x in _rgba(farbe)[:3])))


def set_theme(dark):
    """Helle oder dunkle Palette aktivieren (danach die Oberfläche neu aufbauen)."""
    global IS_DARK, ACCENT, ACCENT_HOVER, ACCENT_PRESS, ON_ACCENT, ACCENT_TEXT
    IS_DARK = bool(dark)
    globals().update(DARK if IS_DARK else LIGHT)
    ACCENT = akzent()
    ACCENT_HOVER, ACCENT_PRESS = blend(ACCENT, BG, 0.1), blend(ACCENT, BG, 0.2)
    ON_ACCENT = "#000000" if helligkeit(ACCENT) > 0.18 else "#ffffff"      # was sich davon besser abhebt
    ACCENT_TEXT = ACCENT                                                    # Akzentfarbe als Schrift: lesbar auf BG
    for _ in range(8):
        a, b = sorted((helligkeit(ACCENT_TEXT), helligkeit(BG)))
        if (b + 0.05) / (a + 0.05) >= 4.5:
            break
        ACCENT_TEXT = blend(ACCENT_TEXT, TEXT, 0.15)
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


def linie():
    """Dicke einer feinen Linie in Pixeln"""
    return max(1, int(S))


def init(root, ort=None):
    """Skalierung und Schriften festlegen (vor dem Aufbau der Oberfläche aufrufen). ort: Stelle, an der das Fenster aufgehen wird"""
    global FONT, FONT_STARK, FONT_TITEL, FONT_MONO
    skaliere(root, ort)
    _fonts.clear()
    fams = set(tkfont.families(root))
    if "Segoe UI Semibold" in fams:
        FONT_STARK = FONT_TITEL = "Segoe UI Semibold"
    if {"Segoe UI Variable Text", "Segoe UI Variable Text Semibold", "Segoe UI Variable Display Semib"} <= fams:
        FONT, FONT_STARK, FONT_TITEL = "Segoe UI Variable Text", "Segoe UI Variable Text Semibold", "Segoe UI Variable Display Semib"
    if "Cascadia Mono" in fams:
        FONT_MONO = "Cascadia Mono"
    root.configure(bg=BG)
    root.bind_all("<ButtonPress>", _klick, add="+")
    for ereignis in ("<<NextWindow>>", "<<PrevWindow>>"):           # so heißt in Tk die Tabulatortaste, ohne und mit Umschalt
        root.bind_all(ereignis, lambda e: _tasten(True), add="+")
    root.bind_all("<MouseWheel>", _rad)


def skaliere(root, ort=None):
    """S nach dem Bildschirm setzen, auf dem das Fenster liegt (oder die Stelle ort); True, wenn sie sich geändert hat"""
    global S
    try:
        if ort:
            dpi = ctypes.c_uint()
            ctypes.windll.shcore.GetDpiForMonitor(ctypes.c_void_p(_monitor(*ort)), 0, ctypes.byref(dpi), ctypes.byref(ctypes.c_uint()))
            dpi = dpi.value
        else:
            dpi = ctypes.windll.user32.GetDpiForWindow(int(root.wm_frame(), 16))
    except (AttributeError, OSError, ValueError):
        dpi = 0
    neu = (dpi or root.winfo_fpixels("1i")) / 96.0
    if abs(neu - S) < 0.01:
        return False
    S = neu
    root.tk.call("tk", "scaling", S * 96 / 72)
    _cache.clear()
    return True


def dpi_aware():
    """Scharfe Darstellung auf jedem Bildschirm, auch wenn sie verschieden skaliert sind (vor dem Erzeugen des Fensters)."""
    if sys.platform != "win32":
        return
    for stufe in (lambda: ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)),
                  lambda: ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0,
                  lambda: ctypes.windll.user32.SetProcessDPIAware()):
        try:
            if stufe():
                return
        except (AttributeError, OSError):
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


def font(size=14, stark=False, titel=False, mono=False):
    """Schrift in Punkten bei 100 %; stark: halbfett, titel: halbfett für große Überschriften"""
    return (FONT_MONO if mono else FONT_TITEL if titel else FONT_STARK if stark else FONT, -px(size), "normal")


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


def im_takt(widget, fn):
    """fn zum nächsten Bild des Bildschirms aufrufen, nachdem Tk gemalt hat, was sich geändert hat. Der Zeitgeber von Windows (nach) schafft nur
    rund 30 Bilder je Sekunde; nur für kurze Bewegungen, denn gewartet wird hier."""
    widget.update_idletasks()
    try:
        gewartet = ctypes.windll.dwmapi.DwmFlush() == 0
    except (AttributeError, OSError):
        gewartet = False
    return nach(widget, 0 if gewartet else BILD_MS, fn)


def animiere(widget, name, von, bis, ms, schritt, kurve=bremsend, fertig=None, takt=False):
    """Bewegung von „von“ nach „bis“ in ms Millisekunden: schritt(wert) zeichnet jedes Einzelbild, fertig() läuft am
    Ende. Nach der Uhr, nicht nach Einzelbildern – ist die Oberfläche beschäftigt, fallen Bilder aus, die Dauer
    bleibt. Eine neue Bewegung gleichen Namens am selben widget löst die laufende ab (sie beginnt dann sinnvollerweise
    beim gerade gezeigten Wert). takt: im Takt des Bildschirms (im_takt)."""
    stoppe(widget, name)
    jobs = widget.__dict__.setdefault("_bewegungen", {})
    t0 = time.perf_counter()

    def bild():
        jobs.pop(name, None)
        t = 1.0 if ms <= 0 else min(1.0, (time.perf_counter() - t0) * 1000.0 / ms)
        schritt(von + (bis - von) * kurve(t))
        if t < 1.0:
            jobs[name] = nach(widget, BILD_MS, bild)
            if takt:
                notfalls = jobs[name]
                job = im_takt(widget, bild)
                abbrechen(widget, notfalls)
                if jobs.get(name) == notfalls:
                    jobs[name] = job
                else:                                           # beim Malen hat etwas anderes diese Bewegung beendet oder abgelöst
                    abbrechen(widget, job)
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


def rounded(w, h, r, fill, outline=None):
    """Kleines Bild einer Fläche mit runden Ecken (Schalter, Knöpfe darin)"""
    key = ("r", w, h, r, fill, outline)
    if key not in _cache:
        img = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
        ImageDraw.Draw(img).rounded_rectangle((0, 0, w * SS - 1, h * SS - 1), r * SS, fill=_rgba(fill),
                                              outline=_rgba(outline) if outline else None, width=linie() * SS)
        _cache[key] = _finish(img, w, h)
    return _cache[key]


def _ecken(r, farbe, rand):
    key = ("ecken", r, farbe, rand)
    if key not in _cache:
        n = 2 * r + 2
        img = Image.new("RGBA", (n * SS, n * SS), (0, 0, 0, 0))
        ImageDraw.Draw(img).rounded_rectangle((0, 0, n * SS - 1, n * SS - 1), r * SS, fill=_rgba(farbe),
                                              outline=_rgba(rand) if rand else None, width=linie() * SS)
        img = img.resize((n, n), Image.LANCZOS)
        _cache[key] = [ImageTk.PhotoImage(img.crop(b)) for b in ((0, 0, r, r), (n - r, 0, n, r), (0, n - r, r, n), (n - r, n - r, n, n))]
    return _cache[key]


def flaeche(c, x, y, w, h, r, farbe, rand=None, tag="flaeche"):
    """Rechteck mit runden Ecken auf das Canvas c zeichnen. Nur die Ecken sind Bilder (im Zwischenspeicher), deshalb kostet jede
    Größe gleich wenig und das Vergrößern des Fensters bleibt flüssig."""
    r = max(1, min(r, w // 2, h // 2))
    x1, y1, n = x + w, y + h, linie()
    c.create_rectangle(x + r, y, x1 - r, y1, fill=farbe, outline="", tags=tag)
    c.create_rectangle(x, y + r, x1, y1 - r, fill=farbe, outline="", tags=tag)
    if rand:
        for a in ((x + r, y, x1 - r, y + n), (x + r, y1 - n, x1 - r, y1), (x, y + r, x + n, y1 - r), (x1 - n, y + r, x1, y1 - r)):
            c.create_rectangle(*a, fill=rand, outline="", tags=tag)
    for img, px_, py_, anker in zip(_ecken(r, farbe, rand), (x, x1, x, x1), (y, y, y1, y1), ("nw", "ne", "sw", "se")):
        c.create_image(px_, py_, image=img, anchor=anker, tags=tag)


# Symbole aus „Segoe Fluent Icons“ (Windows 11) bzw. „Segoe MDL2 Assets“ (Windows 10), gleiche Zeichennummern
SYMBOLE = dict(plus="\ue710", play="\ue768", stop="\ue71a", export="\uede1", delete="\ue74d", gear="\ue713", down="\ue70d", up="\ue70e",
               back="\ue72b", folder="\ue8b7", doc="\ue8a5", save="\ue74e", color="\ue790", info="\ue946", scan="\ue8fe",
               copy="\ue8c8", woerter="\ue7e6", text="\ue736", x="\ue711", minus="\ue738", extern="\ue8a7", haken="\ue73e",
               module="\uea86")
RING_STEPS = 72              # Fortschrittsring in 5°-Schritten (je Schritt ein Bild im Zwischenspeicher)
_schriften = {}


def _symbolschrift(size):
    if size not in _schriften:
        ordner = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts"
        datei = next((p for p in (ordner / "SegoeIcons.ttf", ordner / "segmdl2.ttf") if p.is_file()), None)
        _schriften[size] = ImageFont.truetype(str(datei), size) if datei else None
    return _schriften[size]


def icon(name, size, color=None, fraction=None):
    """Symbol als Bild: eines aus SYMBOLE oder der Zustand einer Datei (wait, run, done, fail, cancel). run mit fraction (0..1): ein
    Ring, der sich von 12 Uhr im Uhrzeigersinn füllt."""
    color = color or TEXT
    if name == "run":
        fraction = round(max(0.0, min(1.0, fraction or 0.0)) * RING_STEPS) / RING_STEPS
    key = ("i", name, size, color, fraction)
    if key in _cache:
        return _cache[key]
    if name in SYMBOLE:
        maske, f = Image.new("L", (size, size), 0), _symbolschrift(size)
        if f:                                                   # ohne die Schrift (nie gesehen) bleibt das Symbol leer
            ImageDraw.Draw(maske).text((0, size), SYMBOLE[name], font=f, fill=255, anchor="ls")      # Zeichen füllen genau ihr Quadrat
        img = Image.new("RGBA", (size, size), _rgba(color))
        img.putalpha(maske)
        _cache[key] = ImageTk.PhotoImage(img)
        return _cache[key]
    n = size * SS
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    lw, innen = max(SS, int(n * 0.08)), _rgba(BG)
    if name == "breite":                                        # ↔ zwischen zwei Rändern; die Symbolschrift hat nichts Passendes
        for linie_ in ([(1, 3), (1, 13)], [(15, 3), (15, 13)], [(3.6, 8), (12.4, 8)], [(6, 5.4), (3.4, 8), (6, 10.6)], [(10, 5.4), (12.6, 8), (10, 10.6)]):
            d.line([(x * n / 16, y * n / 16) for x, y in linie_], fill=_rgba(color), width=round(n / 15), joint="curve")
    elif name == "wait":
        d.ellipse((lw, lw, n - lw, n - lw), outline=_rgba(TEXT3), width=lw)
    elif name == "run":
        kreis = (lw, lw, n - lw, n - lw)
        d.ellipse(kreis, outline=_rgba(TRACK), width=int(lw * 1.8))
        d.arc(kreis, 270, 270 + max(8.0, 360.0 * fraction), fill=_rgba(ACCENT), width=int(lw * 1.8))     # auch bei 0 ein Stück
    elif name == "done":
        d.ellipse((0, 0, n - 1, n - 1), fill=_rgba(GREEN))
        d.line([(n * .28, n * .52), (n * .44, n * .67), (n * .72, n * .36)], fill=innen, width=int(n * .09), joint="curve")
    elif name == "fail":
        d.ellipse((0, 0, n - 1, n - 1), fill=_rgba(RED))
        d.line([(n * .5, n * .24), (n * .5, n * .57)], fill=innen, width=int(n * .1))
        d.ellipse((n * .43, n * .67, n * .57, n * .81), fill=innen)
    elif name == "cancel":
        d.ellipse((0, 0, n - 1, n - 1), fill=_rgba(TEXT3))
        d.line([(n * .3, n * .5), (n * .7, n * .5)], fill=innen, width=int(n * .1))
    _cache[key] = _finish(img, size, size)
    return _cache[key]


# ---------------------------------------------------------------------------------------- Bedienung mit der Tastatur
_tastatur = False         # zuletzt mit der Tabulatortaste bewegt: Nur dann bekommt das Element mit dem Fokus einen Rahmen


def _tasten(an):
    global _tastatur
    _tastatur = an


def _klick(e):
    """Jeder Mausklick im Programm: kein Rahmen um das Element mit dem Fokus, und ein offenes Menü geht zu"""
    _tasten(False)
    if Menue.offen and not str(e.widget).startswith(str(Menue.offen.fenster)):
        Menue.weggeklickt = (time.monotonic(), Menue.offen.parent)
        Menue.offen.zu()


class _Element(tk.Canvas):
    """Gemeinsames aller gezeichneten Bedienelemente: Maus darüber und gedrückt, gesperrt, Fokusrahmen, Leertaste und Eingabe"""

    def __init__(self, parent, w, h, bg=None):
        super().__init__(parent, width=w, height=h, highlightthickness=0, bd=0, bg=bg or parent.cget("bg"), takefocus=1)
        self.w, self.h = w, h
        self.ueber = self.gedrueckt = self.gesperrt = self.fokus = False
        self.angesetzt = False                                  # die Taste ging hier hinunter; gedrueckt: und der Zeiger ist noch oder wieder darauf
        self.bind("<Enter>", lambda e: self._zustand(ueber=True, gedrueckt=self.angesetzt))
        self.bind("<Leave>", lambda e: self._zustand(ueber=False, gedrueckt=False))
        self.bind("<ButtonPress-1>", lambda e: self._zustand(gedrueckt=True, angesetzt=True))
        self.bind("<ButtonRelease-1>", self._los)
        self.bind("<FocusIn>", lambda e: self._zustand(fokus=_tastatur))
        self.bind("<FocusOut>", lambda e: self._zustand(fokus=False))
        for taste in ("<space>", "<Return>"):
            self.bind(taste, lambda e: self._ausloesen() if not self.gesperrt else None)

    def _zustand(self, **neu):
        self.__dict__.update(neu)
        self._draw()

    def _los(self, e):
        getroffen = self.angesetzt and 0 <= e.x <= self.winfo_width() and 0 <= e.y <= self.winfo_height()
        self._zustand(gedrueckt=False, angesetzt=False)
        if getroffen and not self.gesperrt:
            self._ausloesen()

    def _ausloesen(self):
        pass

    def sperre(self, gesperrt):
        """Gesperrt: grau, ohne Wirkung und ohne Fokus; der Wert dahinter bleibt"""
        if bool(gesperrt) != self.gesperrt:
            self.configure(takefocus=0 if gesperrt else 1)
            self._zustand(gesperrt=bool(gesperrt))

    def _rahmen(self, r):
        if self.fokus and not self.gesperrt:
            n = px(2)
            for a in range(n):                                  # Rahmen aus feinen Linien innen am Rand
                self.create_rectangle(a, a, self.w - 1 - a, self.h - 1 - a, outline=TEXT)


class Button(_Element):
    """Schaltfläche. kind: „akzent“ (gefüllt, höchstens eine im Fenster), „normal“ (mit Rand) oder „flach“ (nur beim Überfahren
    hinterlegt). pfeil: kleiner Pfeil dahinter, wenn sie ein Menü öffnet; an: Umschalter, hinterlegt solange True."""

    def __init__(self, parent, text="", command=None, kind="normal", icon_name=None, bg=None, pfeil=False, an=False, size=14, hoehe=32, mindest=0):
        self.text, self.command, self.kind, self.icon_name = text, command, kind, icon_name
        self.pfeil, self.an, self.size, self.mindest = pfeil, an, size, mindest
        super().__init__(parent, 1, px(hoehe), bg)
        self._masse()

    def _masse(self):
        self.fnt = font(self.size)
        self.sym = px(16) if self.icon_name else 0
        self.rand = px(11 if self.text else 8)
        inhalt = self.sym + (px(8) if self.sym and self.text else 0) + (breite(self.text, self.fnt) if self.text else 0)
        self.inhalt = inhalt + (px(18) if self.pfeil else 0)
        self.w = max(px(self.mindest), self.inhalt + 2 * self.rand)
        super().config(width=self.w)
        self._draw()

    def config(self, **kw):
        eigene = {k: kw.pop(k) for k in ("text", "command", "kind", "icon_name", "an") if k in kw}
        if "state" in kw:
            self.sperre(kw.pop("state") != "normal")
        if kw:
            super().config(**kw)
        if any(getattr(self, k) != v for k, v in eigene.items()):
            neu = any(k in eigene and getattr(self, k) != eigene[k] for k in ("text", "icon_name"))
            self.__dict__.update(eigene)
            self._masse() if neu else self._draw()

    configure = config

    def _ausloesen(self):
        if self.command:
            self.command()

    def _draw(self):
        self.delete("all")
        w, h, r = self.w, self.h, px(4)
        druck, ueber = self.gedrueckt and self.ueber, self.ueber
        farbe = TEXT
        if self.kind == "akzent":
            farbe = TEXT3 if self.gesperrt else ON_ACCENT
            flaeche(self, 0, 0, w, h, r, blend(BG, TEXT, 0.1) if self.gesperrt else ACCENT_PRESS if druck else ACCENT_HOVER if ueber else ACCENT)
        elif self.kind == "normal":
            flaeche(self, 0, 0, w, h, r, BTN if self.gesperrt or not ueber else BTN_PRESS if druck else BTN_HOVER, BTN_BORDER)
        elif not self.gesperrt and (ueber or self.an):
            flaeche(self, 0, 0, w, h, r, PRESS if druck else SELECT if self.an else HOVER)
        if self.gesperrt:
            farbe = TEXT3 if self.kind != "flach" else blend(BG, TEXT3, 0.75)
        elif druck and self.kind != "akzent":
            farbe = TEXT2
        x = (w - self.inhalt) // 2
        if self.sym:
            self.create_image(x, h // 2 + (px(1) if self.text else 0), anchor="w", image=icon(self.icon_name, self.sym, farbe))
            x += self.sym + px(8)
        if self.text:
            self.create_text(x, h // 2, anchor="w", text=self.text, font=self.fnt, fill=farbe)
        if self.pfeil:
            self.create_image(w - self.rand + px(1), h // 2, anchor="e", image=icon("down", px(10), TEXT3 if self.gesperrt else TEXT2))
        self._rahmen(r)


class Toggle(_Element):
    """Ein-Aus-Schalter; der Knopf gleitet beim Umschalten (nach der Uhr, siehe animiere)."""

    MS = 150                 # Dauer des ganzen Wegs; ein unterbrochener Weg braucht anteilig weniger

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
        stoppe(self)

    def _ausloesen(self):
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
        self.delete("all")
        w, h, grund = self.w, self.h, self.cget("bg")
        t = 0.0 if self.gesperrt else round(self.pos * 16) / 16          # 17 Farbstufen: begrenzt den Bildspeicher
        rand = blend(grund, SWITCH, 0.4) if self.gesperrt else SWITCH
        self.create_image(0, 0, anchor="nw", image=rounded(w, h, h // 2, blend(grund, ACCENT, t), blend(rand, ACCENT, t)))
        k = px(14 if self.ueber and not self.gesperrt else 12)
        x = px(10) + (w - 2 * px(10)) * (0.0 if self.gesperrt else self.pos)
        self.create_image(round(x), h // 2, image=rounded(k, k, k // 2, blend(rand, ON_ACCENT, t)))
        self._rahmen(px(4))


class Auswahl(_Element):
    """Auswahlfeld: zeigt die Wahl, ein Klick öffnet die Liste darunter. options: [(wert, text) oder (wert, text, erklärung)];
    vorsatz steht vor der Wahl („Genauigkeit: “)."""

    def __init__(self, parent, options, variable, bg=None, command=None, vorsatz="", mindest=0, kind="normal"):
        self.options, self.var, self.command, self.vorsatz, self.kind = options, variable, command, vorsatz, kind
        self.fnt = font(14)
        w = max(px(mindest), max(breite(vorsatz + o[1], self.fnt) for o in options) + px(11 + 34))
        super().__init__(parent, w, px(32), bg)
        self._trace = variable.trace_add("write", lambda *a: self._draw())
        self.bind("<Destroy>", self._weg)
        self.bind("<Down>", lambda e: self._weiter(1))
        self.bind("<Up>", lambda e: self._weiter(-1))
        self._draw()

    def _weg(self, e):
        if e.widget is self:
            try:
                self.var.trace_remove("write", self._trace)
            except (tk.TclError, ValueError):
                pass

    def _nummer(self):
        return next((i for i, o in enumerate(self.options) if o[0] == self.var.get()), None)

    def _weiter(self, schritt):
        i = self._nummer()
        ziel = max(0, min(len(self.options) - 1, (0 if i is None else i) + schritt))
        if not self.gesperrt and ziel != i:
            self.waehle(self.options[ziel][0])

    def waehle(self, wert):
        self.var.set(wert)
        if self.command:
            self.command()

    def _ausloesen(self):
        if Menue.gerade_zu(self):                               # derselbe Klick hat die offene Liste geschlossen
            return
        Menue(self, [dict(text=o[1], text2=o[2] if len(o) > 2 else "", befehl=lambda w=o[0]: self.waehle(w)) for o in self.options],
              gewaehlt=self._nummer(), mindest=0 if any(len(o) > 2 for o in self.options) else round(self.w / S)).unter(self)

    def _draw(self):
        self.delete("all")
        w, h = self.w, self.h
        if self.kind == "normal":
            flaeche(self, 0, 0, w, h, px(4), BTN_HOVER if self.ueber and not self.gesperrt else BTN, BTN_BORDER)
        elif self.ueber and not self.gesperrt:
            flaeche(self, 0, 0, w, h, px(4), HOVER)
        i = self._nummer()
        self.create_text(px(11), h // 2, anchor="w", font=self.fnt, fill=TEXT3 if self.gesperrt else TEXT,
                         text=self.vorsatz + (self.options[i][1] if i is not None else ""))
        self.create_image(w - px(11), h // 2, anchor="e", image=icon("down", px(10), TEXT3 if self.gesperrt else TEXT2))
        self._rahmen(px(4))


class NavEintrag(_Element):
    """Eintrag einer Navigationsleiste: Symbol und Text linksbündig, der gewählte hinterlegt und mit Strich in der Akzentfarbe"""

    def __init__(self, parent, text, symbol, command):
        self.text, self.symbol, self.command, self.gewaehlt = text, symbol, command, False
        super().__init__(parent, 1, px(38))
        self.bind("<Configure>", lambda e: (setattr(self, "w", e.width), self._draw()))

    def waehle(self, gewaehlt):
        self._zustand(gewaehlt=gewaehlt)

    def _ausloesen(self):
        self.command()

    def _draw(self):
        self.delete("all")
        w, h = self.w, self.h
        if self.gewaehlt or self.ueber:
            flaeche(self, 0, 0, w, h, px(4), SELECT if self.gewaehlt else HOVER)
        if self.gewaehlt:
            flaeche(self, 0, h // 2 - px(8), px(3), px(16), px(1), ACCENT)
        self.create_image(px(14), h // 2 + px(1), anchor="w", image=icon(self.symbol, px(16), TEXT))
        self.create_text(px(42), h // 2, anchor="w", text=self.text, font=font(14), fill=TEXT)
        self._rahmen(px(4))


class Eingabe(tk.Canvas):
    """Einzeiliges Textfeld mit Rand; mit dem Fokus bekommt es unten eine Linie in der Akzentfarbe"""

    def __init__(self, parent, variable, weite=90, bg=None):
        self.w, self.h = px(weite), px(32)
        super().__init__(parent, width=self.w, height=self.h, highlightthickness=0, bd=0, bg=bg or parent.cget("bg"))
        self.feld = tk.Entry(self, textvariable=variable, font=font(14), relief="flat", bd=0, bg=FIELD, fg=TEXT, highlightthickness=0,
                             insertbackground=TEXT, selectbackground=ACCENT, selectforeground=ON_ACCENT)
        self.create_window(px(10), self.h // 2, anchor="w", window=self.feld, width=self.w - px(20))
        self.feld.bind("<FocusIn>", lambda e: self._draw(True))
        self.feld.bind("<FocusOut>", lambda e: self._draw(False))
        self._draw(False)

    def _draw(self, fokus):
        self.delete("flaeche")
        flaeche(self, 0, 0, self.w, self.h, px(4), FIELD, BTN_BORDER)
        if fokus:
            self.create_rectangle(px(2), self.h - px(2), self.w - px(2), self.h, fill=ACCENT, outline="", tags="flaeche")
        self.tag_lower("flaeche")


class Card(tk.Canvas):
    """Karte mit runden Ecken; der Inhalt kommt in card.body, die Höhe richtet sich nach ihm."""

    def __init__(self, parent, padx=16, pady=12, bg=None):
        super().__init__(parent, highlightthickness=0, bd=0, height=1, bg=bg or parent.cget("bg"))
        self.body = tk.Frame(self, bg=CARD)
        self.body.pack(fill="both", expand=True, padx=px(padx), pady=px(pady))
        self.bind("<Configure>", self._resize)

    def _resize(self, e):
        self.delete("all")
        flaeche(self, 0, 0, e.width, e.height, px(5), CARD, BORDER)


class Progress(tk.Canvas):
    """Feiner Fortschrittsbalken. Der gezeigte Stand läuft dem gemeldeten weich nach (vorwärts; zurück, etwa beim nächsten Lauf,
    springt er). show(False) blendet ihn aus, der Platz bleibt frei; show(False, verzoegert=ms) erst nach ms, so bleibt der volle
    Balken kurz stehen."""

    NACHLAUF_MS = 320

    def __init__(self, parent, bg=None, breit=160):
        super().__init__(parent, width=px(breit), height=px(3), highlightthickness=0, bd=0, bg=bg or parent.cget("bg"))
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
        w, h = self.winfo_width(), px(3)
        self.delete("all")
        if w > 9 and self.visible:
            self.create_rectangle(0, 0, w, h, fill=TRACK, outline="")
            if round(w * self.anteil):
                self.create_rectangle(0, 0, round(w * self.anteil), h, fill=ACCENT, outline="")


# ---------------------------------------------------------------------------------------- Rollen
RAD_EIGEN = 120 * 271                   # so weit dreht kein Rad auf einmal: Daran erkennt _rad die Meldungen von feines_rad


def feines_rad(widget):
    """Rad und Touchpad ungekürzt: Tk 8.6 sammelt kleine Bewegungen zu ganzen Rasten (mit dem Touchpad ruckelt es dann) und übersieht das Strg,
    mit dem Windows zwei Finger meldet, die sich spreizen oder zusammenziehen. Deshalb merkt sich widget.radweg hier jede Bewegung; Tk bekommt
    dafür nur einen Weckruf, auf den _rad sie abholt."""
    from ctypes import wintypes as wt
    widget.radweg = weg = collections.deque()

    def merke(meldung, wp, lp):
        delta, quer = _kurz(wp >> 16), meldung == 0x020E
        weg.append((-delta if quer else delta, (4 if wp & 8 else 0) | (1 if quer or wp & 4 else 0), _kurz(lp), _kurz(lp >> 16)))      # Tasten wie in event.state

    def bewegt(h, meldung, wp, lp):
        u, m = _winapi()[0], wt.MSG()
        if u.WindowFromPoint(wt.POINT(_kurz(lp), _kurz(lp >> 16))) != h:
            return meldung, wp                                  # gehört einem anderen Element (Tk reicht es weiter)
        merke(meldung, wp, lp)
        for art in (0x020A, 0x020E):                            # gleich alles, was noch wartet: Ein Touchpad meldet öfter, als gemalt wird
            while u.PeekMessageW(ctypes.byref(m), h, art, art, 1):
                merke(art, m.wParam, m.lParam)
        return 0x020A, (RAD_EIGEN & 0xFFFF) << 16
    abfangen(widget.winfo_id(), {0x020A: bewegt, 0x020E: bewegt})                                                                     # WM_MOUSEWHEEL, WM_MOUSEHWHEEL


def _rad(e):
    """Rad: an das nächste Element unter der Maus, das sich rollen lässt (Methode rad); Textfelder rollen selbst"""
    w, wege = e.widget, [(e.delta, e.state, e.x, e.y)]
    if e.delta == RAD_EIGEN:                                    # nur geweckt: abholen, was seit dem letzten Mal kam, Gleiches zusammengezählt
        wege = []
        while w.radweg:
            delta, tasten, x, y = w.radweg.popleft()
            if wege and wege[-1][1] == tasten:
                delta += wege.pop()[0]
            wege.append((delta, tasten, x - w.winfo_rootx(), y - w.winfo_rooty()))
    while isinstance(w, tk.Misc) and w.winfo_class() != "Text":
        if hasattr(w, "rad"):
            for e.delta, e.state, e.x, e.y in wege:
                if e.delta:
                    w.rad(e)
            return
        w = w.master


def male_direkt(widget, bild):
    """Ein Bild (Höhe × Breite × BGR, Breite durch 4 teilbar) ohne Umweg über Tk auf ein Widget malen, für Bewegungen mit immer neuen Bildern: 3 statt
    40 ms bei einem großen Fenster. Tk weiß davon nichts; ändert sich am Widget etwas, malt es seinen eigenen Inhalt darüber."""
    u, g = _winapi()
    h, b = bild.shape[:2]
    dc = u.GetDC(widget.winfo_id())
    g.SetDIBitsToDevice(dc, 0, 0, b, h, 0, 0, 0, h, bild.ctypes.data, (ctypes.c_int32 * 10)(40, b, -h, 1 | 24 << 16), 0)
    u.ReleaseDC(widget.winfo_id(), dc)


class Leiste(tk.Canvas):
    """Schmale Bildlaufleiste: eine feine Linie, die unter der Maus breiter wird. Passt alles hinein, ist sie unsichtbar; ihr Platz
    bleibt frei, damit nichts springt."""

    DICK = 12

    def __init__(self, parent, command, bg=None, quer=False):
        super().__init__(parent, highlightthickness=0, bd=0, bg=bg or parent.cget("bg"), **{"height" if quer else "width": px(self.DICK)})
        self.command, self.quer, self.a, self.b = command, quer, 0.0, 1.0
        self.ueber, self.griff = False, None                    # griff: Abstand der Maus vom Anfang des Knopfs beim Ziehen
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Enter>", lambda e: self._maus(True))
        self.bind("<Leave>", lambda e: self._maus(False))
        self.bind("<Button-1>", self._druck)
        self.bind("<B1-Motion>", self._zieh)
        self.bind("<ButtonRelease-1>", self._los)

    def set(self, a, b):
        a, b = float(a), float(b)
        if (a, b) != (self.a, self.b):
            self.a, self.b = a, b
            self._draw()

    def _lage(self):
        """Anfang und Länge des Knopfs, Länge der Leiste"""
        lang = self.winfo_width() if self.quer else self.winfo_height()
        teil = min(1.0, self.b - self.a)
        knopf = min(lang, max(px(28), round(lang * teil)))
        return (round((lang - knopf) * min(1.0, self.a / (1 - teil))) if teil < 1 else 0), knopf, lang

    def _maus(self, ueber):
        self.ueber = ueber
        self._draw()

    def _los(self, e):
        self.griff = None
        self._draw()

    def _druck(self, e):
        ort, (start, knopf, _) = (e.x if self.quer else e.y), self._lage()
        self.griff = ort - start if start <= ort <= start + knopf else knopf // 2
        self._zieh(e)

    def _zieh(self, e):
        start, knopf, lang = self._lage()
        if self.griff is not None and lang > knopf:
            f = max(0.0, min(1.0, ((e.x if self.quer else e.y) - self.griff) / (lang - knopf)))
            self.command("moveto", f * (1 - (self.b - self.a)))

    def _draw(self):
        self.delete("all")
        if self.b - self.a >= 0.9999:
            return
        start, knopf, _ = self._lage()
        breit = self.ueber or self.griff is not None
        d = px(6) if breit else max(2, px(2))
        q = (px(self.DICK) - d) // 2 + (0 if breit else px(1))
        a, r, farbe = start + px(2), max(1, d // 2), THUMB_HOVER if self.griff is not None else THUMB
        if self.quer:
            flaeche(self, a, q, knopf - px(4), d, r, farbe)
        else:
            flaeche(self, q, a, d, knopf - px(4), r, farbe)


class Rollbereich(tk.Frame):
    """Rahmen, dessen Inhalt (innen) sich senkrecht rollen lässt, wenn er höher ist als der Platz. hoechstens: so breit wird er höchstens"""

    def __init__(self, parent, bg=None, hoechstens=10000):
        super().__init__(parent, bg=bg or parent.cget("bg"))
        self.c = tk.Canvas(self, highlightthickness=0, bd=0, bg=self.cget("bg"), yscrollincrement=1)
        self.leiste = Leiste(self, self.c.yview)
        self.leiste.pack(side="right", fill="y")
        self.c.pack(side="left", fill="both", expand=True)
        self.c.configure(yscrollcommand=self.leiste.set)
        self.innen = tk.Frame(self.c, bg=self.cget("bg"))
        self._win = self.c.create_window(0, 0, anchor="nw", window=self.innen)
        self._ziel = None                                       # wohin es gerade rollt
        self.c.bind("<Configure>", lambda e: self.c.itemconfigure(self._win, width=min(e.width, px(hoechstens))))
        self.innen.bind("<Configure>", lambda e: self.c.configure(scrollregion=(0, 0, e.width, e.height)))

    def rad(self, e):
        ganz, jetzt = self.innen.winfo_height(), self.c.canvasy(0)
        if ganz > self.c.winfo_height():
            self._ziel = max(0, min(ganz - self.c.winfo_height(), (jetzt if self._ziel is None else self._ziel) - e.delta / 120 * px(60)))
            animiere(self, "rollen", jetzt, self._ziel, 130, lambda y: self.c.yview_moveto(round(y) / ganz), fertig=lambda: setattr(self, "_ziel", None), takt=True)


class Liste(tk.Frame):
    """Liste mit zwei Textzeilen je Eintrag (Symbol, Titel, Beschreibung) wie in Mail-Programmen. Gezeichnet werden nur die sichtbaren
    Zeilen, tausend Dateien kosten also nicht mehr als zwanzig. Auswahl mit Maus, Strg, Umschalt und Tastatur; ändert sie sich, wird
    geaendert() gerufen. Gekürzte Texte zeigt ein Hinweis ganz."""

    ZEILE = 52

    def __init__(self, parent, geaendert, bg=None):
        super().__init__(parent, bg=bg or parent.cget("bg"))
        self.geaendert = geaendert
        self.c = tk.Canvas(self, highlightthickness=0, bd=0, bg=self.cget("bg"), takefocus=1, width=1, height=1)
        feines_rad(self.c)
        self.leiste = Leiste(self, self._yview)
        self.leiste.pack(side="right", fill="y")
        self.c.pack(side="left", fill="both", expand=True)
        self.reihe, self.daten, self._wahl = [], {}, set()
        self.aktiv = self._anker = self._ueber = self._job = None
        self.oben = 0                                       # so viele Pixel sind nach oben hinausgerollt
        self.gekuerzt, self._tip_zeile = {}, None           # Zeile -> ganzer Text, wenn er nicht hineinpasst
        self._kurz = {}                                     # schon gekürzte Texte
        self.tip = Tip(self.c, lambda: self.gekuerzt.get(self._tip_zeile, ""), auto=False)
        c = self.c
        c.bind("<Configure>", lambda e: self._rolle(self.oben))
        c.bind("<Button-1>", self._klick)
        c.bind("<Button-3>", lambda e: self.tip.hide(), add="+")
        c.bind("<Motion>", lambda e: self._maus(self.zeile_bei(e.y), e))
        c.bind("<Leave>", lambda e: self._maus(None, e))
        c.bind("<FocusIn>", lambda e: self._neu())
        c.bind("<FocusOut>", lambda e: self._neu())
        for taste, ziel in (("Up", lambda i, n: i - 1), ("Down", lambda i, n: i + 1), ("Home", lambda i, n: 0), ("End", lambda i, n: n - 1),
                            ("Prior", lambda i, n: i - self._passen()), ("Next", lambda i, n: i + self._passen())):
            c.bind(f"<{taste}>", lambda e, z=ziel: self._taste(z, False))
            c.bind(f"<Shift-{taste}>", lambda e, z=ziel: self._taste(z, True))
        c.bind("<Control-a>", lambda e: self.waehle(self.reihe))

    # Inhalt ------------------------------------------------------------------------------
    def setze(self, iid, **felder):
        """Eintrag anlegen (ans Ende) oder ändern: titel, text, symbol (Bild), farbe (der Beschreibung)"""
        if iid not in self.daten:
            self.reihe.append(iid)
            self.daten[iid] = dict(titel="", text="", symbol=None, farbe=None)
        self.daten[iid].update(felder)
        if list(felder) == ["symbol"] and self._job is None and self.c.find_withtag(f"symbol {iid}"):
            self.c.itemconfigure(f"symbol {iid}", image=felder["symbol"])       # der Fortschrittsring, viele Male je Sekunde
        else:
            self._neu()

    def entferne(self, *iids):
        weg, vorher = set(iids), set(self._wahl)
        self.reihe = [i for i in self.reihe if i not in weg]
        for i in weg:
            self.daten.pop(i, None)
        self._wahl -= weg
        self.aktiv = self.aktiv if self.aktiv in self.daten else None
        self._anker = self._anker if self._anker in self.daten else None
        self._rolle(self.oben)
        if self._wahl != vorher:
            self.geaendert()

    # Auswahl -----------------------------------------------------------------------------
    def auswahl(self):
        """Gewählte Einträge in der Reihenfolge der Liste"""
        return [i for i in self.reihe if i in self._wahl]

    def waehle(self, iids, aktiv=None):
        neu = {i for i in iids if i in self.daten}
        aktiv = aktiv if aktiv in self.daten else next((i for i in self.reihe if i in neu), self.aktiv)
        anders = neu != self._wahl or aktiv != self.aktiv
        self._wahl, self.aktiv = neu, aktiv
        self._neu()
        if anders:
            self.geaendert()

    def zeige(self, iid):
        """So weit rollen, dass iid ganz zu sehen ist"""
        if iid in self.daten:
            y, h, z = self.reihe.index(iid) * px(self.ZEILE), self.c.winfo_height(), px(self.ZEILE)
            self._rolle(y if y < self.oben else y + z - h if y + z > self.oben + h else self.oben)

    def zeile_bei(self, y):
        i = (y + self.oben) // px(self.ZEILE)
        return self.reihe[i] if 0 <= i < len(self.reihe) else None

    def _von_bis(self, bis):
        a, b = sorted((self.reihe.index(self._anker if self._anker in self.daten else bis), self.reihe.index(bis)))
        return self.reihe[a:b + 1]

    def _klick(self, e):
        self.c.focus_set()
        self.tip.hide()
        iid = self.zeile_bei(e.y)
        if iid is None:
            self.waehle([])
        elif e.state & 0x0001:                              # Umschalt: alles vom Anfang der Auswahl bis hier
            self.waehle(self._von_bis(iid), aktiv=iid)
        else:
            self._anker = iid
            self.waehle(self._wahl ^ {iid} if e.state & 0x0004 else [iid], aktiv=iid)

    def _taste(self, ziel, erweitern):
        if self.reihe:
            i = self.reihe.index(self.aktiv) if self.aktiv in self.daten else -1
            iid = self.reihe[max(0, min(len(self.reihe) - 1, ziel(i, len(self.reihe))))]
            if not erweitern:
                self._anker = iid
            self.waehle(self._von_bis(iid) if erweitern else [iid], aktiv=iid)
            self.zeige(iid)
        return "break"

    # Rollen ------------------------------------------------------------------------------
    def _passen(self):
        return max(1, self.c.winfo_height() // px(self.ZEILE))

    def _rolle(self, oben):
        self.oben = max(0, min(round(oben), len(self.reihe) * px(self.ZEILE) - self.c.winfo_height()))
        self._neu()

    def _yview(self, art, wert, einheit=None):
        if art == "moveto":
            self._rolle(float(wert) * len(self.reihe) * px(self.ZEILE))

    def rad(self, e):
        self.tip.hide()
        self._rolle(self.oben - e.delta / 120 * 2 * px(self.ZEILE))

    # Zeichnen ----------------------------------------------------------------------------
    def _maus(self, iid, e):
        if iid != self._ueber:
            self._ueber = iid
            self.tip.hide()
            self._tip_zeile = iid
            if self.gekuerzt.get(iid):
                self.tip.schedule(at=(e.x_root, e.y_root))
            self._neu()

    def _passend(self, text, fnt, platz):
        if (text, fnt, platz) not in self._kurz:
            if len(self._kurz) > 1000:
                self._kurz.clear()
            self._kurz[text, fnt, platz] = kuerzen(text, fnt, platz, mitte=fnt == font(14))
        return self._kurz[text, fnt, platz]

    def _neu(self):
        if self._job is None:                               # mehrere Änderungen: einmal zeichnen
            self._job = self.after_idle(self._zeichne)

    def _zeichne(self):
        self._job = None
        c, z = self.c, px(self.ZEILE)
        w, h = c.winfo_width(), c.winfo_height()
        c.delete("all")
        ganz = max(1, len(self.reihe) * z)
        self.leiste.set(self.oben / ganz, min(1.0, (self.oben + h) / ganz))
        if w < px(60):
            return
        gross, klein, x, self.gekuerzt = font(14), font(12), px(46), {}
        for i in range(self.oben // z, min(len(self.reihe), (self.oben + h) // z + 1)):
            iid, y = self.reihe[i], i * z - self.oben
            d, gewaehlt = self.daten[iid], iid in self._wahl
            if gewaehlt or iid == self._ueber:
                flaeche(c, px(6), y + px(1), w - px(6), z - px(2), px(4), SELECT if gewaehlt else HOVER)
            if gewaehlt:
                flaeche(c, px(6), y + z // 2 - px(9), px(3), px(18), px(1), ACCENT)
            if d["symbol"]:
                c.create_image(px(28), y + z // 2, image=d["symbol"], tags=f"symbol {iid}")
            titel, text = (self._passend(d[k], f, w - x - px(8)) for k, f in (("titel", gross), ("text", klein)))
            c.create_text(x, y + px(17), anchor="w", text=titel, font=gross, fill=TEXT)
            c.create_text(x, y + px(36), anchor="w", text=text, font=klein, fill=d["farbe"] or TEXT2)
            if titel != d["titel"] or text != d["text"]:
                self.gekuerzt[iid] = f"{d['titel']}\n{d['text']}"
            if _tastatur and iid == self.aktiv and self.focus_get() is c:
                c.create_rectangle(px(6), y + px(1), w - 1, y + z - px(2), outline=TEXT, width=px(2))


# ---------------------------------------------------------------------------------------- Kleine Fenster
def _dwm(fenster, **werte):
    """Eigenschaften, die der Fenstermanager von Windows 11 kennt; True, wenn er sie angenommen hat"""
    nummern = dict(ecken=33, rand=34)
    try:
        hwnd, ok = int(fenster.wm_frame(), 16), True
        for k, v in werte.items():
            if isinstance(v, str):
                r, g, b, _ = _rgba(v)
                v = b << 16 | g << 8 | r
            w = ctypes.c_int(v)
            ok = ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, nummern[k], ctypes.byref(w), ctypes.sizeof(w)) == 0 and ok
        return ok
    except (AttributeError, OSError, ValueError):
        return False


def _kurz(n):
    """Die unteren 16 Bit als Zahl mit Vorzeichen"""
    return (n & 0x7FFF) - (n & 0x8000)


_abgefangen, _prozedur = {}, None       # Fenster -> (seine Prozedur, {Nachricht: Funktion}); die eine Prozedur davor muss immer bestehen bleiben


def abfangen(hwnd, nachrichten):
    """Nachrichten von Windows sehen, bevor Tk sie bekommt (nicht für Label: Das baut Tk unter der Hand neu). nachrichten: {Nummer:
    fn(hwnd, Nummer, wParam, lParam)}; fn liefert (Nummer, wParam) zum Weitergeben oder gleich die Antwort. Die Funktionen laufen mitten in Tk und
    dürfen selbst nichts von Tk benutzen."""
    global _prozedur
    from ctypes import wintypes as wt
    u = _winapi()[0]
    vorige = u.GetWindowLongPtrW(hwnd, -4)                      # GWLP_WNDPROC
    if _prozedur is not None and vorige == ctypes.cast(_prozedur, ctypes.c_void_p).value:        # schon davor: nicht noch einmal, sie riefe sich selbst auf
        _abgefangen[hwnd][1].update(nachrichten)
        return
    if _prozedur is None:
        def davor(h, nummer, wp, lp):
            vorige, meine = _abgefangen.get(h) or (None, {})
            if vorige is None:                                  # kommt nicht vor; ohne Antwort bliebe Windows hier aber stehen
                return u.DefWindowProcW(h, nummer, wp, lp)
            if nummer in meine:
                was = meine[nummer](h, nummer, wp, lp)
                if type(was) is int:
                    return was
                nummer, wp = was
            if nummer == 0x0082:                                # WM_NCDESTROY: die letzte Nachricht eines Fensters
                del _abgefangen[h]
            return u.CallWindowProcW(vorige, h, nummer, wp, lp)
        _prozedur = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t)(davor)
    _abgefangen[hwnd] = vorige, nachrichten
    u.SetWindowLongPtrW(hwnd, -4, ctypes.cast(_prozedur, ctypes.c_void_p).value)


def _nie_aktiv(fenster):
    """Ein Klick in dieses Fenster lässt das Hauptfenster aktiv. Sonst verlöre es den Fokus, und ein Menü wäre wieder zu, bevor die Maustaste
    losgelassen ist (am Touchpad dauert ein Druck leicht 100 ms)."""
    u, hwnd = _winapi()[0], int(fenster.wm_frame(), 16)
    u.SetWindowLongPtrW(hwnd, -20, u.GetWindowLongPtrW(hwnd, -20) | 0x08000000)      # GWL_EXSTYLE, WS_EX_NOACTIVATE
    for w in (fenster, *fenster.winfo_children()):
        abfangen(w.winfo_id(), {0x0021: lambda *a: 3})          # WM_MOUSEACTIVATE: MA_NOACTIVATE


def _randlos(parent):
    """Leeres randloses Fenster, noch unsichtbar"""
    f = tk.Toplevel(parent._root(), bg=FLYOUT)
    f.withdraw()
    f.overrideredirect(True)
    f.attributes("-topmost", True)
    return f


def _einblenden(f, x, y, w, h, ms, ecken):
    """Randloses Fenster zeigen, mit den Ecken (2: normal, 3: klein) und dem Schatten von Windows 11; ältere bekommen einen feinen Rand"""
    f.attributes("-alpha", 0.0)
    f.geometry(f"{w}x{h}+{x}+{y}")
    f.deiconify()
    f.update_idletasks()
    _nie_aktiv(f)
    if not _dwm(f, ecken=ecken, rand=FLYOUT_BORDER):
        f.configure(highlightthickness=1, highlightbackground=FLYOUT_BORDER)
    animiere(f, "deckkraft", 0.0, 1.0, ms, lambda a: f.attributes("-alpha", a))


class Menue:
    """Aufklappmenü mit Symbolen, Tastenkürzeln und auf Wunsch einer erklärenden zweiten Zeile. eintraege: dict(text, befehl, symbol,
    kuerzel, text2, aktiv) oder None für eine Trennlinie; gewaehlt: Nummer des Eintrags, der gerade gilt. Es ist höchstens eines
    offen; zu geht es mit einem Klick daneben, Esc oder wenn das Fenster den Fokus verliert."""

    offen = None
    weggeklickt = (0.0, None)               # wann zuletzt ein Klick daneben eines schloss und zu welchem Element es gehörte

    def __init__(self, parent, eintraege, gewaehlt=None, mindest=0):
        self.parent, self.eintraege, self.gewaehlt = parent, eintraege, gewaehlt
        self.ueber = gewaehlt
        if Menue.offen:
            Menue.offen.zu()
        self.fenster = _randlos(parent)
        self.c = tk.Canvas(self.fenster, bg=FLYOUT, highlightthickness=0, bd=0)
        self.c.pack(fill="both", expand=True)
        self._vermessen(px(mindest))
        self.c.bind("<Motion>", lambda e: self._auf(self._bei(e.y)))
        self.c.bind("<Leave>", lambda e: self._auf(None))
        self.c.bind("<ButtonRelease-1>", lambda e: self._nimm(self._bei(e.y)))

    @classmethod
    def gerade_zu(cls, parent):
        """Hat der Klick, der gerade läuft, das Menü von parent geschlossen? Dann soll er es nicht gleich wieder öffnen."""
        return cls.weggeklickt[1] is parent and time.monotonic() - cls.weggeklickt[0] < 0.3

    def _vermessen(self, mindest):
        gross, klein, echte = font(14), font(12), [e for e in self.eintraege if e]
        self.links = px(12) + (px(28) if any(e.get("symbol") for e in echte) else 0)
        kuerzel = max((breite(e.get("kuerzel") or "", klein) for e in echte), default=0)
        zeile2 = min(px(300), max((breite(e.get("text2") or "", klein) for e in echte), default=0))
        self.w = max(mindest, self.links + max(max(breite(e["text"], gross) for e in echte) + (kuerzel + px(28) if kuerzel else 0), zeile2) + px(20))
        self.lagen, y = [], px(4)
        for e in self.eintraege:
            if e is None:
                self.lagen.append((y, px(9)))
            elif e.get("text2"):
                t = self.c.create_text(0, 0, anchor="nw", text=e["text2"], font=klein, width=self.w - self.links - px(16))
                x0, y0, x1, y1 = self.c.bbox(t)
                self.lagen.append((y, px(35) + y1 - y0))
            else:
                self.lagen.append((y, px(34)))
            y += self.lagen[-1][1]
        self.h = y + px(4)

    def unter(self, widget):
        """Unter widget zeigen, linksbündig – oder rechtsbündig, wenn es sonst aus dem Fenster ragte; bei zu wenig Platz darüber"""
        x, top = widget.winfo_rootx(), widget.winfo_toplevel()
        if x + self.w > top.winfo_rootx() + top.winfo_width():
            x += widget.winfo_width() - self.w
        self.bei(x, widget.winfo_rooty() + widget.winfo_height() + px(4), darueber=widget.winfo_rooty() - px(4))

    def bei(self, x, y, darueber=None):
        l, o, r, u = arbeitsflaeche(x, y)
        if y + self.h > u:
            y = max(o, (y if darueber is None else darueber) - self.h)
        Menue.offen = self
        self.vorher = self.parent.focus_get()
        self.tasten = tk.Frame(self.parent.winfo_toplevel(), width=1, height=1)      # nimmt die Tasten entgegen: Bekäme das Menü selbst
        self.tasten.place(x=-9, y=-9)                                                # den Fokus, würde die Titelleiste grau
        self.tasten.focus_set()
        for w in (self.tasten, self.fenster):
            w.bind("<Key>", self._taste)
        self.tasten.bind("<FocusOut>", lambda e: nach(self.parent, 60, self._fokus_weg))
        self._zeichne()
        _einblenden(self.fenster, max(l, min(x, r - self.w)), y, self.w, self.h, 90, ecken=2)

    def zu(self):
        if Menue.offen is not self:
            return
        Menue.offen = None
        try:
            if self.vorher is not None and self.vorher.winfo_exists() and self._mein_fokus():
                self.vorher.focus_set()
        except (tk.TclError, KeyError):
            pass
        for w in (self.tasten, self.fenster):
            w.destroy()

    def _mein_fokus(self):
        w = self.parent.focus_displayof()
        return w is self.tasten or w is not None and str(w).startswith(str(self.fenster))

    def _fokus_weg(self):
        if Menue.offen is self and not self._mein_fokus():
            self.zu()

    def _bei(self, y):
        return next((i for i, (o, h) in enumerate(self.lagen) if o <= y < o + h and self._geht(i)), None)

    def _geht(self, i):
        e = self.eintraege[i]
        return bool(e) and e.get("aktiv", True)

    def _auf(self, i):
        if i != self.ueber:
            self.ueber = i
            self._zeichne()

    def _nimm(self, i):
        if i is not None and self._geht(i):
            befehl = self.eintraege[i].get("befehl")
            self.zu()
            if befehl:
                befehl()

    def _taste(self, e):
        wege = [i for i in range(len(self.eintraege)) if self._geht(i)]
        if e.keysym in ("Up", "Down", "Home", "End") and wege:
            j = wege.index(self.ueber) if self.ueber in wege else (-1 if e.keysym == "Down" else 0)
            self._auf(wege[{"Up": (j - 1) % len(wege), "Down": (j + 1) % len(wege), "Home": 0, "End": -1}[e.keysym]])
        elif e.keysym in ("Return", "space"):
            self._nimm(self.ueber)
        elif e.keysym in ("Escape", "Tab", "Alt_L", "Alt_R"):
            self.zu()
        return "break"

    def _zeichne(self):
        c = self.c
        c.delete("all")
        for i, (e, (y, h)) in enumerate(zip(self.eintraege, self.lagen)):
            if e is None:
                c.create_rectangle(0, y + h // 2, self.w, y + h // 2 + linie(), fill=FLYOUT_BORDER, outline="")
                continue
            geht, gilt = self._geht(i), i == self.gewaehlt
            if i == self.ueber or gilt:
                flaeche(c, px(4), y + px(1), self.w - px(8), h - px(2), px(4), FLYOUT_HOVER)
            if gilt:
                flaeche(c, px(4), y + h // 2 - px(8), px(3), px(16), px(1), ACCENT)
            farbe, mitte = TEXT if geht else TEXT3, y + (px(17) if e.get("text2") else h // 2)
            if e.get("symbol"):
                c.create_image(px(14), mitte, anchor="w", image=icon(e["symbol"], px(16), farbe))
            c.create_text(self.links, mitte, anchor="w", text=e["text"], font=font(14), fill=farbe)
            if e.get("kuerzel"):
                c.create_text(self.w - px(14), mitte, anchor="e", text=e["kuerzel"], font=font(12), fill=TEXT2 if geht else TEXT3)
            if e.get("text2"):
                c.create_text(self.links, y + px(28), anchor="nw", text=e["text2"], font=font(12), fill=TEXT2, width=self.w - self.links - px(16))


class Tip:
    """Hinweis, solange die Maus auf einem Element ruht (nach kurzer Verzögerung; ein Klick blendet ihn aus). text: Zeichenkette oder
    Funktion, die sie liefert (leer: kein Hinweis). auto=False: nur auf Anforderung mit schedule(at=(x, y)), etwa für eine Zeile
    einer Liste; hide() blendet ihn aus."""

    DELAY = 500

    def __init__(self, widget, text, auto=True):
        self.widget, self.text = widget, text
        self.fenster, self._job, self.at = None, None, None
        if auto:
            widget.bind("<Enter>", lambda e: self.schedule(), add="+")
            widget.bind("<Leave>", lambda e: self.hide(), add="+")
            widget.bind("<ButtonPress-1>", lambda e: self.hide(), add="+")
        widget.bind("<Destroy>", lambda e: self.hide() if e.widget is widget else None, add="+")

    def schedule(self, at=None, sofort=False):
        self._cancel()
        self.at = at
        self._job = self.widget.after(1 if sofort else self.DELAY, self.show)

    def _cancel(self):
        if self._job:
            self.widget.after_cancel(self._job)
            self._job = None

    def show(self):
        self._cancel()
        w, text = self.widget, self.text() if callable(self.text) else self.text
        if not text or Menue.offen:
            self.hide()
            return
        neu = self.fenster is None                              # schon zu sehen: nur Text und Lage ändern
        if neu:
            self.fenster = _randlos(w)
            self.lbl = tk.Label(self.fenster, font=font(12), fg=TEXT, bg=FLYOUT, justify="left", wraplength=px(320), padx=px(9), pady=px(6))
            self.lbl.pack()
        f = self.fenster
        self.lbl.config(text=text)
        f.update_idletasks()
        b, h = f.winfo_reqwidth(), f.winfo_reqheight()
        x, y = (self.at[0] + px(10), self.at[1] + px(18)) if self.at else (w.winfo_rootx() + (w.winfo_width() - b) // 2, w.winfo_rooty() + w.winfo_height() + px(6))
        links, _, rechts, unten = arbeitsflaeche(x + b // 2, y)
        if y + h > unten:
            y = (self.at[1] if self.at else w.winfo_rooty()) - h - px(6)
        x = max(links, min(x, rechts - b))
        _einblenden(f, x, y, b, h, 90, ecken=3) if neu else f.geometry(f"{b}x{h}+{x}+{y}")

    def hide(self):
        self._cancel()
        if self.fenster is not None:
            try:
                self.fenster.destroy()
            except tk.TclError:
                pass
            self.fenster = None


class Meldung(tk.Canvas):
    """Kurze Meldung, die unten über dem Element anker auftaucht: ein Satz, auf Wunsch ein oder zwei Aktionen und ein Kreuz zum
    Schließen. Sie gleitet herein, verschwindet nach dauer ms von selbst (nicht, solange die Maus auf ihr ruht) und gleitet wieder
    hinaus. Sie ist ein Kind von parent und liegt mit place(in_=anker) über anker: parent muss anker enthalten und unten mit ihm
    abschließen, so taucht sie aus dessen Unterkante auf. bg: die Farbe unter ihr (für die runden Ecken)."""

    HOEHE, ABSTAND, BREIT = 44, 16, 720                         # Punkte
    REIN_MS, RAUS_MS = 240, 160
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
            return TEXT if self._ueber == "zu" else TEXT2
        return blend(ACCENT_TEXT, TEXT, 0.4) if self._ueber == teil else ACCENT_TEXT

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
        P, fnt = px, font(14)
        h, zu = P(self.HOEHE), P(12)
        links, rechts, luecke, zwischen, vor_zu = P(16), P(16), P(24), P(20), P(18)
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
        w = links + breite(text, fnt) + aw + vor_zu + zu + rechts
        self.configure(width=w)
        self.delete("all")
        flaeche(self, 0, 0, w, h, P(6), FLYOUT, FLYOUT_BORDER)
        self.create_text(links, h // 2, anchor="w", text=text, font=fnt, fill=TEXT)
        self._bereiche = {}
        x = links + breite(text, fnt) + luecke
        for i, ((t, _), bw) in enumerate(zip(self.aktionen, breiten)):
            self.create_text(x, h // 2, anchor="w", text=t, font=fnt, fill=self._farbe(i), tags=f"aktion{i}")
            self._bereiche[i] = (x - P(8), x + bw + P(8))
            x += bw + zwischen
        cx = w - rechts - zu // 2
        self.create_image(cx, h // 2, image=icon("x", zu, self._farbe("zu")), tags="zu")
        self._bereiche["zu"] = (cx - P(14), w)


# ---------------------------------------------------------------------------------------- Fenster als Ganzes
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
    """Eigene Funktionszeiger für user32/gdi32 mit festen Typen (die gemeinsamen aus ctypes.windll bleiben unberührt,
    andere Module nutzen sie anders)."""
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
    return _winapi()[0].MonitorFromPoint(wt.POINT(int(x), int(y)), 2)       # 2: sonst der nächstgelegene


def arbeitsflaeche(x, y):
    """Bildschirm an der Stelle (x, y) ohne Taskleiste: links, oben, rechts, unten"""
    info = _MONITORINFO(ctypes.sizeof(_MONITORINFO))
    _winapi()[0].GetMonitorInfoW(_monitor(x, y), ctypes.byref(info))
    r = info.rcWork
    return r.left, r.top, r.right, r.bottom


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


def separator(parent, senkrecht=False):
    return tk.Frame(parent, bg=SEPARATOR, bd=0, **{"width" if senkrecht else "height": linie()})


class Taskleiste:
    """Fortschritt im Symbol der Taskleiste (ITaskbarList3) und Blinken, wenn ein Lauf endet, während ein anderes Fenster vorn ist.
    Geht das nicht, passiert nichts."""

    def __init__(self, fenster):
        self.fenster, self.liste = fenster, None
        try:
            def guid(text):
                g = (ctypes.c_byte * 16)()
                ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), g)
                return g
            zeiger = ctypes.c_void_p()
            ctypes.oledll.ole32.CoInitialize(None)
            ctypes.oledll.ole32.CoCreateInstance(guid("{56FDF344-FD6D-11d0-958A-006097C9A090}"), None, 1,
                                                 guid("{ea1afb91-9e28-4b86-90e9-9e9f8a5eefaf}"), ctypes.byref(zeiger))
            self.liste = zeiger
            self._ruf(3)                                        # HrInit
        except (AttributeError, OSError):
            self.liste = None

    def _ruf(self, nummer, *werte):
        """Methode der Schnittstelle nach ihrer Nummer aufrufen"""
        tabelle = ctypes.cast(self.liste, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        art = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *(type(w) for w in werte))
        return art(tabelle[nummer])(self.liste, *werte)

    def zeige(self, anteil):
        """anteil 0..1; None: kein Fortschritt mehr"""
        if self.liste:
            hwnd = ctypes.c_void_p(int(self.fenster.wm_frame(), 16))
            self._ruf(10, hwnd, ctypes.c_int(0 if anteil is None else 2))                                      # SetProgressState
            if anteil is not None:
                self._ruf(9, hwnd, ctypes.c_uint64(round(anteil * 1000)), ctypes.c_uint64(1000))               # SetProgressValue

    def blinke(self):
        class Info(ctypes.Structure):
            _fields_ = [("groesse", ctypes.c_uint), ("hwnd", ctypes.c_void_p), ("art", ctypes.c_uint), ("mal", ctypes.c_uint), ("takt", ctypes.c_uint)]
        try:
            hwnd = int(self.fenster.wm_frame(), 16)
            if ctypes.windll.user32.GetForegroundWindow() != hwnd:
                ctypes.windll.user32.FlashWindowEx(ctypes.byref(Info(ctypes.sizeof(Info), hwnd, 3 | 12, 0, 0)))     # bis man hinsieht
        except (AttributeError, OSError):
            pass
