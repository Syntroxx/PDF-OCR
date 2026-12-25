"""PDF-OCR: legt eine unsichtbare, durchsuchbare Textebene über jedes Wort im PDF.

Die Erkennung übernimmt engine.py (Tesseract mit mehreren abgestimmten Varianten, Wörterbuch-
Korrektur, automatisches Geradestellen). Das Original bleibt unverändert; die Ergebnisse werden
zwischengespeichert, (Einstellung "auto_save") gleich neben dem Original gespeichert – ohne je eine vorhandene Datei
zu überschreiben – und lassen sich über "Exportieren" an einem frei wählbaren Ort speichern.
Das Fenster (Bausteine in oberflaeche.py): oben die Befehlsleiste, links die Dateien, rechts das gewählte Dokument (vorschau.py), unten Status,
Fortschritt und auf Wunsch Details. Die Einstellungen sind eine eigene Seite (einstellungen.py).
Fehlt ein Teil (PaddleOCR, Formeln, Handschrift mit Grafikkarte), lädt ihn die Einstellung, die ihn braucht (teile.py).
Texte stehen hier auf Deutsch und laufen durch T() (sprache.py, Englisch in texte_en.py).
"""

__version__ = "2.6.0"      # MAJOR.MINOR.PATCH; build_portable.py übernimmt sie in die Anleitung

import atexit
import ctypes
import gc
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox
from types import SimpleNamespace

import pymupdf

import aktualisieren
import arbeiter
import engine
import folienmodus
import oberflaeche as ui
import sprache
import teile
import windrop
from arbeiter import Arbeiter
from einstellungen import Einstellungen, genau_wahl
from sprache import T, Tn, prozent
from vorschau import Vorschau, lesetext, ocr_woerter, wort_zahl  # noqa: F401 (die Tests lesen auch mit lesetext und ocr_woerter)

SETTINGS_FILE = engine.HERE / "einstellungen.json"     # liegt neben der .exe (portabel)
ERSTSTART = engine.HERE / "erststart.json"             # vom Installer: gewählte Sprache, noch zu ladende Teile
STUFEN = ("schnell", "normal", "maximal")              # Genauigkeit; "maximal" liest zusätzlich mit PaddleOCR (engine: folien)
DEFAULTS = {"suffix": "_OCR", "genauigkeit": "maximal", "auto_rotate": True, "open_folder": True,
            "fraktur": "auto", "formeln": True,                  # Formeln erkennen (nur bei "maximal", PP-FormulaNet)
            "vl": True,                                      # Handschrift mit einem eigenen Modell (Qwen oder GLM-OCR)
            "auto_save": True,                               # Ergebnis gleich neben dem Original speichern
            "last_open_dir": "", "last_export_dir": "",
            "geometry": "", "skala": 0.0, "maximiert": False,  # Fenster: Lage in Pixeln, Skalierung des Bildschirms dabei
            "listenbreite": 300,                             # Dateiliste (Punkte)
            "ansicht": {"zoom": "breite", "woerter": True, "text": False},       # Dokumentansicht (vorschau.py)
            "sprache": "auto",                               # "auto": wie Windows, sonst "de" oder "en"
            "nachladen": [],                                 # Teile, deren Laden beim nächsten Start weitergeht
            "dark": None}                                    # None: Design wie in Windows eingestellt


def lies_json(pfad):
    """Inhalt als dict; leer, wenn die Datei fehlt, beschädigt oder von Hand verändert ist"""
    try:
        d = json.loads(pfad.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _mit_vorgaben(vorgaben, werte):
    """Gespeicherte Werte über die Vorgaben legen; Unbekanntes und Werte anderer Art (von Hand verändert, andere Version) fallen weg"""
    def passt(k, v):
        if k == "zoom":
            return v in ("breite", "fenster", "seite") or type(v) is int and 10 <= v <= 1000
        return v in (None, True, False) if vorgaben[k] is None else type(v) is type(vorgaben[k])
    return {k: werte[k] if k in werte and passt(k, werte[k]) else v for k, v in vorgaben.items()}


def load_settings():
    alt = lies_json(SETTINGS_FILE)
    if "genauigkeit" not in alt and ("fast" in alt or "folien" in alt):      # Einstellungen von vor Version 2.0
        alt["genauigkeit"] = "schnell" if alt.get("fast") else "maximal" if alt.get("folien", True) else "normal"
    s = _mit_vorgaben(DEFAULTS, alt)
    s["ansicht"] = _mit_vorgaben(DEFAULTS["ansicht"], s["ansicht"])
    erst = lies_json(ERSTSTART)
    s.update({k: v for k, v in erst.items() if k in ("sprache", "nachladen")})
    if erst:
        save_settings(s)
        ERSTSTART.unlink(missing_ok=True)
    return s


def save_settings(s):
    try:
        SETTINGS_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass                                            # z.B. schreibgeschützter Stick


def on_screen(geometry):
    """Gespeicherte Fenstergröße und -lage ("1060x680+120+80") für diesen Start: Lag das Fenster auf einem Bildschirm,
    der nicht mehr angeschlossen ist, bliebe es unsichtbar – dann nur die Größe verwenden. "" bei ungültiger Angabe."""
    m = re.fullmatch(r"(\d+x\d+)(?:\+(-?\d+)\+(-?\d+))?", geometry or "")
    if not m:
        return ""
    if m.group(2) is None:
        return geometry
    try:
        import ctypes
        metrics = ctypes.windll.user32.GetSystemMetrics                # Fläche aller Bildschirme zusammen
        left, top, width, height = metrics(76), metrics(77), metrics(78), metrics(79)
    except (AttributeError, OSError):
        return m.group(1)
    x, y = int(m.group(2)), int(m.group(3))
    visible = left - 100 <= x <= left + width - 100 and top <= y <= top + height - 100   # Titelleiste erreichbar
    return geometry if visible else m.group(1)


def remove_stale_workdirs(days=7):
    """Zwischenordner, die ein abgestürztes oder hart beendetes Programm hinterlassen hat, nach einer Woche
    entfernen (ein normal beendetes Programm räumt seinen Ordner selbst auf)."""
    cutoff = time.time() - days * 86400
    for d in Path(tempfile.gettempdir()).glob("pdf-ocr-*"):
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def raeume_weg(ordner, sekunden=15):
    """Zwischenordner löschen; eben beendete Prozesse halten ihre Dateien manchmal noch einen Augenblick fest"""
    ende = time.time() + sekunden
    while ordner.exists():
        shutil.rmtree(ordner, ignore_errors=True)
        if time.time() > ende:
            break
        time.sleep(0.1)


def count_pages(path):
    try:
        with pymupdf.open(path) as doc:
            return len(doc)
    except Exception:
        return 0


def unlesbar(path):
    """Warum sich diese Datei gar nicht erst lesen lässt, in einem verständlichen Satz; "" wenn nichts dagegen spricht"""
    try:
        with open(path, "rb"):
            pass
        with pymupdf.open(path) as doc:
            return "" if doc.is_pdf and (doc.needs_pass or len(doc)) else T("Die Datei ist beschädigt oder keine PDF.")
    except FileNotFoundError:
        return T("Die Datei gibt es nicht mehr.")
    except OSError as e:
        return T("Kein Zugriff auf die Datei: {grund}", grund=e.strerror or e)
    except Exception:                                               # noqa: BLE001 – MuPDF kennt viele Arten, eine Datei abzulehnen
        return T("Die Datei ist beschädigt oder keine PDF.")


def has_text(path):
    try:
        with pymupdf.open(path) as doc:
            return any(page.get_text("words") for page in doc)
    except Exception:
        return False


def ergebnis_stamm(stamm, zusatz):
    """Name des Ergebnisses ohne Endung: <Name><Zusatz>. Endet der Name schon auf den Zusatz (ein früheres Ergebnis,
    das mit „Trotzdem hinzufügen“ noch einmal erkannt wurde), bleibt er – der freie Name wird dann „Name_OCR (2).pdf“
    statt „Name_OCR_OCR.pdf“."""
    return stamm if zusatz and stamm.endswith(zusatz) else stamm + zusatz


def neben_original_speichern(ergebnis, src, suffix):
    """Ergebnis in den Ordner des Originals kopieren, als <Name><Zusatz>.pdf. Eine vorhandene Datei wird nie
    überschrieben: dann "Name_OCR (2).pdf", "Name_OCR (3).pdf", … (wie eindeutig()). Gibt den Zielpfad zurück;
    OSError, wenn der Ordner nicht beschreibbar ist o.ä. (eine halb geschriebene Datei wird entfernt)."""
    src = Path(src)
    ziel = src.with_name(ergebnis_stamm(src.stem, suffix) + ".pdf")
    for _ in range(1000):
        cand = eindeutig([ziel], vorhanden=True)[0]
        try:
            with open(ergebnis, "rb") as f, open(cand, "xb") as g:     # "x": nie überschreiben, auch nicht knapp
                try:
                    shutil.copyfileobj(f, g)
                except BaseException:
                    g.close()
                    cand.unlink(missing_ok=True)
                    raise
            return cand
        except FileExistsError:                       # eben erst entstanden: nächsten Namen nehmen
            continue
    raise OSError(T("Kein freier Dateiname für {name}", name=ziel.name))


def unexported_text(n):
    return Tn(n, "Ein Ergebnis wurde noch nicht exportiert und geht verloren.",
              "{n} Ergebnisse wurden noch nicht exportiert und gehen verloren.")


def natural_key(path):
    """Sortierung wie im Explorer/Finder: "Kapitel 2" vor "Kapitel 10"."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(path))]


def files_text(n):
    return Tn(n, "{n} Datei", "{n} Dateien")


def fmt_duration(sec):
    sec = int(sec)
    if sec < 60:
        return f"{sec} s"
    if sec < 3600:
        return f"{sec // 60} min {sec % 60:02d} s"
    return f"{sec // 3600} h {sec % 3600 // 60:02d} min"


WAITING, RUNNING, DONE, FAILED, CANCELLED = "wartet", "laeuft", "fertig", "fehler", "abgebrochen"
STATUS_TEXT = {WAITING: "wartet", FAILED: "Fehler", CANCELLED: "abgebrochen"}
STATUS_ICON = {WAITING: "wait", RUNNING: "run", DONE: "done", FAILED: "fail", CANCELLED: "cancel"}
# Was an einem fertigen Ergebnis auffällt (item["note"])
SCHON_DURCHSUCHBAR, KEIN_TEXT, ACHTUNG = "durchsuchbar", "leer", "achtung"
LADE_NAMEN = {"folien": "PaddleOCR", "formeln": "Formelerkennung", "vl": "Handschrifterkennung", "hs": "Handschrifterkennung"}        # Module in Statuszeile und Meldungen
RING_MS = 350                   # so lange läuft der Fortschrittsring einem neu gemeldeten Stand nach
DETAILS_HOEHE = 200             # Höhe der aufgeklappten Details (Punkte)


class Arbeitsliste(tk.Canvas):
    """Was die Seiten gerade tun (in den Details): je Seite eine Zeile mit kleinem Balken (wie weit die Seite ist) und
    der Tätigkeit; Seiten, die auf einen Lesedienst warten, stehen grau. Ohne laufende Seiten ein erklärender Satz."""

    def __init__(self, parent, bg, width):
        super().__init__(parent, width=width, height=1, highlightthickness=0, bd=0, bg=bg)
        self.aktiv = []
        self.bind("<Configure>", lambda e: self._zeichne())

    def zeige(self, aktiv):
        self.aktiv = list(aktiv)
        self._zeichne()

    def _zeichne(self):
        self.delete("all")
        w, h, P = self.winfo_width(), self.winfo_height(), ui.px
        if w < 40:
            return
        fnt, zeile = ui.font(12), P(20)
        if not self.aktiv:
            self.create_text(0, P(2), anchor="nw", font=fnt, fill=ui.TEXT3, width=w - P(4),
                             text=T("Hier steht während der Erkennung, was jede Seite gerade tut."))
            return
        platz = max(1, h // zeile)
        zeigen = self.aktiv if len(self.aktiv) <= platz else self.aktiv[:platz - 1]
        spalte, bw, bh = ui.breite(T("Seite {seite}", seite=888), fnt) + P(8), P(46), P(3)
        for k, a in enumerate(zeigen):
            cy, wartet = k * zeile + zeile // 2, a.ort == "warten"
            self.create_text(0, cy, anchor="w", text=T("Seite {seite}", seite=a.seite), font=fnt, fill=ui.TEXT)
            self.create_rectangle(spalte, cy - bh // 2, spalte + bw, cy + bh - bh // 2, fill=ui.TRACK, outline="")
            if round(bw * a.anteil):
                self.create_rectangle(spalte, cy - bh // 2, spalte + round(bw * a.anteil), cy + bh - bh // 2,
                                      fill=ui.blend(ui.TRACK, ui.ACCENT, 0.45) if wartet else ui.ACCENT, outline="")
            x = spalte + bw + P(10)
            self.create_text(x, cy, anchor="w", text=ui.kuerzen(a.text, fnt, w - x - P(4)), font=fnt,
                             fill=ui.TEXT3 if wartet else ui.TEXT2)
        if len(zeigen) < len(self.aktiv):
            rest = len(self.aktiv) - len(zeigen)
            self.create_text(0, len(zeigen) * zeile + zeile // 2, anchor="w", font=fnt, fill=ui.TEXT3,
                             text=Tn(rest, "… und {n} weitere Seite", "… und {n} weitere Seiten"))


class App(tk.Tk):
    AUFRAEUMEN = 3000               # ms zwischen zwei Durchläufen der Speicherbereinigung (_aufraeumen)
    GROESSE, MINDESTENS = (1180, 760), (920, 560)               # Fenster beim ersten Start und kleinstes (Punkte)
    LISTE = (220, 640)                                          # Breite der Dateiliste: mindestens, höchstens
    version = __version__

    def __init__(self):
        ui.dpi_aware()
        super().__init__()
        self.withdraw()                                         # erst zeigen, wenn alles aufgebaut ist
        gc.disable()
        self._aufraeumen()
        self.settings = load_settings()
        sprache.waehle(self.settings["sprache"])
        dark = self.settings.get("dark")
        ui.set_theme(ui.system_dark() if dark is None else dark)      # ohne eigene Wahl: wie Windows
        self.title("PDF-OCR")
        self._fenster_setzen()
        self.items = {}                 # iid -> dict(src, rel, pages, status, result, words, secs, exported, …)
        remove_stale_workdirs()
        self.workdir = Path(tempfile.mkdtemp(prefix="pdf-ocr-"))
        atexit.register(raeume_weg, self.workdir)
        (self.workdir / "tmp").mkdir()
        self.running = False
        self.progress_text, self.activity, self.activity_name = "", [], ""   # für Statuszeile und Details
        self.cancel_event = threading.Event()
        self.msgs = queue.Queue()
        self.arbeiter = Arbeiter(self.workdir / "tmp")                # der Prozess, der erkennt
        self.counter, self.ungezaehlt = 0, []       # ungezaehlt: Dateien, deren Seiten noch zu zählen sind
        self.var_rotate = tk.BooleanVar(value=self.settings["auto_rotate"])
        self.var_open = tk.BooleanVar(value=self.settings["open_folder"])
        self._teile_pruefen()
        g = self.settings["genauigkeit"]
        self.var_genau = tk.StringVar(value="maximal" if g not in STUFEN else g)
        if g == "maximal" and not self.folien_ok:
            self.var_genau.set("normal")
        self.var_formeln = tk.BooleanVar(value=bool(self.settings.get("formeln", True)) and self.formeln_ok)
        self.var_vl = tk.BooleanVar(value=bool(self.settings.get("vl", True)) and self.vl_ok)
        # Fehlende Teile: Schalter (an: wird geladen), Text darunter, Reihenfolge, Thread des laufenden
        self.var_teil = {n: tk.BooleanVar(value=False) for n in teile.NAMEN}
        self.teil_text, self.teil_schlange, self.teil_aktiv, self.teil_anteil = {}, [], None, 0.0
        self.teil_abbruch, self.teil_thread = threading.Event(), None
        self.modul_groesse, self.modul_weg = {}, None          # belegter Platz, soweit gezählt; Modul, das gerade gelöscht wird
        # Neue Version. art: "" (nicht gesucht), sucht, aktuell, fehler, da, laedt oder bereit (geladen); text: Fehler oder wie weit das Laden ist
        self.neuversion = SimpleNamespace(art="", fund=None, text="", anteil=0.0, setup=None, abbruch=threading.Event())
        self.var_vl.trace_add("write", lambda *a: self._stufen_neu())
        if teile.ENTFERNT.is_dir():                            # beim letzten Mal nicht zu Ende gelöscht
            threading.Thread(target=teile.raeume_auf, daemon=True).start()
        fr = self.settings.get("fraktur")
        self.var_fraktur = tk.StringVar(value=fr if fr in ("auto", "immer", "aus") else "auto")
        self.var_suffix = tk.StringVar(value=self.settings["suffix"])
        self.var_auto_save = tk.BooleanVar(value=bool(self.settings["auto_save"]))
        self.var_design = tk.StringVar(value="auto" if dark is None else "dunkel" if dark else "hell")
        self.var_sprache = tk.StringVar(value=self.settings["sprache"] if self.settings["sprache"] in sprache.SPRACHEN else "auto")
        self.ring_stand, self.ring_ziel = {}, {}    # Fortschrittsring der laufenden Datei: gezeigt / gemeldet
        self.zuletzt_uebersprungen = 0  # beim letzten Hinzufügen übersprungene Dateien (s. add_paths)
        self.fertig_text = ""           # Zusatz in der Statuszeile nach einem Lauf („fertig in 21 s“)
        self.in_einstellungen, self._anzeige_job, self._dpi_job = False, None, None

        self._build()
        ui.titlebar(self)
        self.deiconify()
        if self.settings["maximiert"]:
            self.state("zoomed")
        self.taskleiste = ui.Taskleiste(self)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self.drain)
        self.after(2000, self._folge_windows)
        self.bind("<Configure>", self._fenster_bewegt, add="+")
        for seq, fn in (("<Control-o>", self.add_files), ("<Control-O>", self.add_folder), ("<Control-e>", self.export), ("<Control-Return>", self.start),
                        ("<Control-comma>", self.toggle_settings), ("<Escape>", self._zurueck), ("<Delete>", self._entf),
                        ("<Control-k>", lambda: self._ansicht(self.vorschau.schalte_woerter)), ("<Control-t>", lambda: self._ansicht(self.vorschau.schalte_text)),
                        ("<Control-plus>", lambda: self.vorschau.zoomen(1)), ("<Control-KP_Add>", lambda: self.vorschau.zoomen(1)),
                        ("<Control-minus>", lambda: self.vorschau.zoomen(-1)), ("<Control-KP_Subtract>", lambda: self.vorschau.zoomen(-1)),
                        ("<Control-Key-0>", lambda: self.vorschau.setze_zoom("fenster"))):
            self.bind(seq, lambda e, fn=fn: fn())
        windrop.enable(self, lambda files: self.msgs.put(("drop", files)))
        problems = self.check_setup()
        if problems:
            messagebox.showerror(T("Installation unvollständig"), "\n".join(problems))
        elif self.settings["nachladen"]:           # vom Installer gewünscht oder beim letzten Beenden unterbrochen
            self.after(500, lambda: self.teile_laden(self.settings["nachladen"]))

    # ------------------------------------------------------------------ Fenster
    def _fenster_setzen(self):
        """Größe und Lage vom letzten Mal, auf dem Bildschirm von damals und in dessen Skalierung"""
        m = re.match(r"(\d+)x(\d+)(?:\+(-?\d+)\+(-?\d+))?", on_screen(self.settings.get("geometry")))
        ort = (int(m[3]), int(m[4])) if m and m[3] else None
        links, oben, rechts, unten = ui.arbeitsflaeche(*(ort or (0, 0)))
        ui.init(self, ort or (0, 0))
        f = ui.S / (self.settings["skala"] or ui.S)
        w, h = (round(int(m[1]) * f), round(int(m[2]) * f)) if m else map(ui.px, self.GROESSE)
        w, h = min(w, rechts - links), min(h, unten - oben - ui.px(40))
        x, y = ort or ((links + rechts - w) // 2, (oben + unten - h - ui.px(40)) // 2)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(*map(ui.px, self.MINDESTENS))
        self._normal = self.geometry()              # zuletzt, als das Fenster nicht maximiert war
        self._punkte = w / ui.S, h / ui.S           # seine Größe, unabhängig vom Bildschirm

    def _fenster_bewegt(self, e):
        if e.widget is self:
            if ui.Menue.offen:
                ui.Menue.offen.zu()
            ui.abbrechen(self, self._dpi_job)
            self._dpi_job = ui.nach(self, 200, self._bildschirm_pruefen)

    def _bildschirm_pruefen(self):
        """Liegt das Fenster jetzt auf einem anders skalierten Bildschirm, in dessen Größe neu aufbauen – erst, wenn die Maus es loslässt"""
        self._dpi_job = None
        if ctypes.windll.user32.GetAsyncKeyState(1) & 0x8000:
            self._dpi_job = ui.nach(self, 150, self._bildschirm_pruefen)
            return
        if ui.skaliere(self):
            self.minsize(*map(ui.px, self.MINDESTENS))
            if self.state() == "normal":
                self.geometry("x".join(str(ui.px(p)) for p in self._punkte))
            self._umbauen(ui.IS_DARK)
        elif self.state() == "normal":
            self._normal, jetzt = self.geometry(), (self.winfo_width() / ui.S, self.winfo_height() / ui.S)
            if max(abs(a - b) for a, b in zip(jetzt, self._punkte)) > 12:       # kleiner ist es nur der anders dicke Rand des neuen Bildschirms
                self._punkte = jetzt

    # ------------------------------------------------------------------ Aufbau
    def _label(self, parent, text="", size=14, farbe=None, stark=False, **kw):
        return tk.Label(parent, text=text, font=ui.font(size, stark), fg=farbe or ui.TEXT, bg=parent.cget("bg"), **kw)

    def _build(self):
        """Oben die Befehlsleiste, unten die Statuszeile, dazwischen eine von drei Seiten: Dateien und Dokument, die Einladung,
        Dateien hinzuzufügen, oder die Einstellungen (zeige_seite)"""
        self._leiste_bauen()
        self._fuss_bauen()
        self.mitte = tk.Frame(self, bg=ui.BG)
        self.mitte.pack(fill="both", expand=True)
        self._arbeitsplatz_bauen()
        self._einladung_bauen()
        self.sett = Einstellungen(self.mitte, self)
        self.meldung = ui.Meldung(self.mitte, self.mitte, bg=ui.BG)      # „… steht schon in der Liste · Trotzdem hinzufügen“
        self.update_buttons()

    def _leiste_bauen(self):
        P = ui.px
        self.kopf = tk.Frame(self, bg=ui.BG)
        self.kopf.pack(fill="x")
        self.leiste = tk.Frame(self.kopf, bg=ui.BG)
        links, rechts = tk.Frame(self.leiste, bg=ui.BG), tk.Frame(self.leiste, bg=ui.BG)
        rechts.pack(side="right")
        links.pack(side="left")

        def knopf(wo, text, befehl, tip, abstand=2, **kw):
            b = ui.Button(wo, text, befehl, **{"kind": "flach", **kw})
            b.pack(side="left", padx=P(abstand))
            ui.Tip(b, tip)
            return b
        self.add_btn = knopf(links, T("Hinzufügen"), self.show_add_menu, T("PDF-Dateien oder einen ganzen Ordner hinzufügen"), icon_name="plus", pfeil=True)
        self.start_btn = knopf(links, T("Erkennen"), self.start, lambda: T("Erkennung abbrechen") if self.running else T("Texterkennung starten (Strg+Eingabe)"),
                               kind="akzent", icon_name="play", abstand=6, mindest=128)
        self.export_btn = knopf(links, T("Exportieren"), self.export, T("Ergebnisse an einem frei wählbaren Ort speichern (Strg+E)"), icon_name="export")
        self.remove_btn = knopf(links, T("Entfernen"), self.remove_selected, T("Gewählte Dateien aus der Liste nehmen (Entf). Die Dateien selbst bleiben, wo sie sind."),
                                icon_name="delete")
        self.genau_feld = ui.Auswahl(rechts, genau_wahl(self), self.var_genau, command=self.genau_gewaehlt, vorsatz=T("Genauigkeit") + ": ", kind="flach")
        self.genau_feld.pack(side="left", padx=P(2))
        self.sett_btn = knopf(rechts, T("Einstellungen"), self.toggle_settings, T("Einstellungen (Strg+Komma)"), icon_name="gear")
        self.sett_kopf = tk.Frame(self.kopf, bg=ui.BG)
        b = ui.Button(self.sett_kopf, "", self.toggle_settings, kind="flach", icon_name="back")
        b.pack(side="left")
        ui.Tip(b, T("Zurück (Esc)"))
        self._label(self.sett_kopf, T("Einstellungen"), stark=True).pack(side="left", padx=P(8))
        ui.separator(self).pack(fill="x")

    def _fuss_bauen(self):
        P = ui.px
        self.foot = foot = tk.Frame(self, bg=ui.BG)
        foot.pack(side="bottom", fill="x")
        ui.separator(foot).pack(fill="x")
        zeile = tk.Frame(foot, bg=ui.BG)
        zeile.pack(fill="x", padx=(P(14), P(6)), pady=P(3))
        self.log_btn = ui.Button(zeile, T("Details"), self.toggle_log, kind="flach", size=12, hoehe=26)
        self.log_btn.pack(side="right")                         # zuerst einpacken, damit ein langer Status ihn nicht verdrängt
        ui.Tip(self.log_btn, T("Protokoll und was gerade in Arbeit ist"))
        self.lade_btn = ui.Button(zeile, "", lambda: self.zeige_einstellung("module" if self.teil_aktiv or self.modul_weg else "info"), kind="flach", size=12, hoehe=26)
        ui.Tip(self.lade_btn, lambda: T("Zu den Modulen in den Einstellungen") if self.teil_aktiv or self.modul_weg else T("Zum Update in den Einstellungen"))
        self.progress = ui.Progress(zeile)
        self.progress.pack(side="right", padx=P(12))
        self.progress.show(False)                               # nur während der Erkennung zu sehen
        self.status = self._label(zeile, size=12, farbe=ui.TEXT2, anchor="w")
        self.status.pack(side="left", fill="x", expand=True)
        # Details: links, was die Seiten gerade tun – darüber „Grafikkarte liest“, solange sie rechnet –, rechts das Protokoll
        self.details = tk.Frame(self, bg=ui.BG, height=P(DETAILS_HOEHE))
        self.details.pack_propagate(False)
        ui.separator(self.details).pack(fill="x")
        links = tk.Frame(self.details, bg=ui.BG, width=P(420))
        links.pack_propagate(False)
        links.pack(side="left", fill="y", padx=P(14), pady=P(8))
        kopf = tk.Frame(links, bg=ui.BG)
        kopf.pack(fill="x", pady=(0, P(4)))
        self._label(kopf, T("Gerade in Arbeit"), 12, stark=True).pack(side="left")
        self.gpu_lbl = self._label(kopf, T("Grafikkarte liest"), 12, ui.ACCENT_TEXT)        # nur, solange sie rechnet
        self.arbeit = Arbeitsliste(links, bg=ui.BG, width=P(410))
        self.arbeit.pack(fill="both", expand=True)
        ui.separator(self.details, senkrecht=True).pack(side="left", fill="y")
        rechts = tk.Frame(self.details, bg=ui.BG)
        rechts.pack(side="left", fill="both", expand=True, padx=(P(14), 0), pady=P(8))
        self._label(rechts, T("Protokoll"), 12, stark=True, anchor="w").pack(fill="x", pady=(0, P(4)))
        self.text = tk.Text(rechts, wrap="word", font=ui.font(12), relief="flat", spacing1=P(1), bd=0, bg=ui.BG, fg=ui.TEXT2, highlightthickness=0,
                            width=1, height=1, insertbackground=ui.TEXT, selectbackground=ui.ACCENT, selectforeground=ui.ON_ACCENT, state="disabled")
        leiste = ui.Leiste(rechts, self.text.yview)
        self.text.configure(yscrollcommand=leiste.set)
        leiste.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("kopf", foreground=ui.TEXT, font=ui.font(12, stark=True), spacing1=P(6))
        self.text.tag_configure("leise", foreground=ui.TEXT3)
        self.text.tag_configure("gut", foreground=ui.GREEN)
        self.text.tag_configure("hinweis", foreground=ui.ORANGE)
        self.text.tag_configure("fehler", foreground=ui.RED)
        self._details_zeichnen()
        self._laden_zeigen()
        # schreibgeschützt, aber markier- und kopierbar (ein gesperrtes Textfeld bekommt sonst keinen Fokus)
        self.text.bind("<Button-1>", lambda e: self.text.focus_set(), add="+")
        self.text.bind("<Control-a>", lambda e: (self.text.tag_add("sel", "1.0", "end-1c"), "break")[1])

    def _arbeitsplatz_bauen(self):
        """Links die Dateien, rechts das Dokument; der Rand dazwischen lässt sich ziehen"""
        P = ui.px
        self.arbeitsplatz = platz = tk.Frame(self.mitte, bg=ui.BG)
        self.links = tk.Frame(platz, bg=ui.BG, width=P(self.settings["listenbreite"]))
        self.links.pack_propagate(False)
        self.links.pack(side="left", fill="y")
        self.liste = ui.Liste(self.links, self._auswahl_geaendert)
        self.liste.pack(fill="both", expand=True, pady=P(4))
        griff = tk.Frame(platz, bg=ui.BG, cursor="sb_h_double_arrow")
        ui.separator(griff, senkrecht=True).pack(side="left", fill="y", padx=(P(2), 0))
        griff.pack(side="left", fill="y")
        for w in (griff, *griff.winfo_children()):
            w.bind("<B1-Motion>", self._rand_ziehen)
        self.vorschau = Vorschau(platz, self.settings["ansicht"], self.preview)
        self.vorschau.pack(side="left", fill="both", expand=True)
        self.liste.c.bind("<Double-1>", lambda e: self.preview())
        self.liste.c.bind("<ButtonRelease-3>", self.context_menu)       # wie in Windows beim Loslassen

        platz.bind("<Configure>", lambda e: self._listenbreite())

    def _rand_ziehen(self, e):
        self.settings["listenbreite"] = round((e.x_root - self.arbeitsplatz.winfo_rootx()) / ui.S)
        self._listenbreite()

    def _listenbreite(self):
        """Gewählte Breite der Liste, höchstens so viel, dass dem Dokument genug Platz bleibt"""
        mindestens, hoechstens = self.LISTE
        self.settings["listenbreite"] = max(mindestens, min(hoechstens, self.settings["listenbreite"]))
        self.links.configure(width=ui.px(max(mindestens, min(self.settings["listenbreite"], self.arbeitsplatz.winfo_width() / ui.S - 580))))

    def _einladung_bauen(self):
        """Ohne Dateien: wohin man sie zieht und zwei Knöpfe zum Auswählen"""
        P = ui.px
        self.einladung = tk.Frame(self.mitte, bg=ui.BG)
        mitte = tk.Frame(self.einladung, bg=ui.BG)
        mitte.place(relx=0.5, rely=0.46, anchor="center")
        tk.Label(mitte, image=ui.icon("doc", P(56), ui.TEXT3), bg=ui.BG).pack()
        tk.Label(mitte, text=T("PDF-Dateien hierher ziehen"), font=ui.font(20, titel=True), fg=ui.TEXT, bg=ui.BG).pack(pady=(P(16), P(4)))
        self._label(mitte, T("PDF-OCR macht sie durchsuchbar. Das Original bleibt unverändert."), farbe=ui.TEXT2).pack()
        knoepfe = tk.Frame(mitte, bg=ui.BG)
        knoepfe.pack(pady=(P(24), 0))
        ui.Button(knoepfe, T("Dateien auswählen"), self.add_files, kind="akzent").pack(side="left", padx=P(4))
        ui.Button(knoepfe, T("Ordner auswählen"), self.add_folder).pack(side="left", padx=P(4))

    def zeige_seite(self):
        """Die passende Seite in die Mitte holen"""
        seite = self.sett if self.in_einstellungen else self.arbeitsplatz if self.items else self.einladung
        for s in (self.sett, self.arbeitsplatz, self.einladung):
            if s is not seite and s.winfo_manager():
                s.pack_forget()
        if not seite.winfo_manager():
            seite.pack(fill="both", expand=True)
        kopf, weg = (self.sett_kopf, self.leiste) if self.in_einstellungen else (self.leiste, self.sett_kopf)
        weg.pack_forget()
        if not kopf.winfo_manager():
            kopf.pack(fill="x", padx=ui.px(8), pady=ui.px(8))

    def toggle_settings(self):
        """Einstellungen öffnen bzw. zurück zu den Dateien"""
        self.in_einstellungen = not self.in_einstellungen
        self.meldung.verberge()
        self.zeige_seite()
        if not self.in_einstellungen:
            self.store_settings()

    def zeige_einstellung(self, rubrik):
        if not self.in_einstellungen:
            self.toggle_settings()
        self.sett.zeige(rubrik)

    def _zurueck(self):
        if self.in_einstellungen:
            self.toggle_settings()
        else:
            self.meldung.verberge()

    def _entf(self):
        """Entf nimmt die gewählten Dateien aus der Liste – nicht, wenn gerade ein Text bearbeitet wird"""
        if not self.in_einstellungen and not isinstance(self.focus_get(), (tk.Entry, tk.Text)):
            self.remove_selected()

    def _ansicht(self, befehl):
        if not self.in_einstellungen and self.vorschau.ergebnis:
            befehl()

    # ------------------------------------------------------------------ Fehlende Teile laden
    def _teile_pruefen(self):
        """Welche Teile sind da (…_ok), welche lassen sich dazuladen (fehlt)?"""
        self.folien_ok, self.folien_why = folienmodus.verfuegbar()
        self.formeln_ok = self.folien_ok and folienmodus.formeln_verfuegbar()
        qwen = self.folien_ok and folienmodus.vl_verfuegbar() and folienmodus.qwen() is not None
        glm = self.folien_ok and folienmodus.hs_ordner() is not None
        self.schreiber = "Qwen" if qwen else "GLM-OCR" if glm else ""        # wer Handschrift liest: auf der Grafikkarte oder auf dem Prozessor
        self.vl_ok = bool(self.schreiber)
        da, nvidia = {"folien": self.folien_ok, "formeln": self.formeln_ok, "vl": qwen, "hs": glm}, folienmodus.nvidia_da()
        self.fehlt = [n for n in teile.NAMEN if not da[n] and teile.ladbar(n) and n != ("hs" if nvidia else "vl")]

    def teil_stand(self, name):
        """Zeile unter der Einstellung für einen fehlenden Teil: was Einschalten bewirkt oder wie weit das Laden ist"""
        if name in self.teil_schlange:
            stand = self.teil_text.get(name, T("wartet …"))
            return T("PaddleOCR {stand}", stand=stand) if name == "folien" else stand
        rest, alles = teile.fehlend(name), teile.groesse(name)
        neu, weiter = ((T("„Maximal“ lädt zuerst PaddleOCR ({menge})"), T("„Maximal“ lädt PaddleOCR weiter (noch {menge})")) if name == "folien"
                       else (T("fehlt noch, Einschalten lädt {menge}"), T("fehlt noch, Einschalten lädt weiter (noch {menge})")))
        text = T(neu, menge=teile.menge(alles)) if rest >= alles else T(weiter, menge=teile.menge(rest))
        return f"{self.teil_text[name]}\n{text}" if name in self.teil_text else text       # davor der Grund, warum es nicht ging

    def genau_gewaehlt(self):
        """„Maximal“ lädt PaddleOCR, falls es noch fehlt; eine andere Wahl bricht das Laden ab"""
        if "folien" in self.fehlt:
            if self.var_genau.get() == "maximal":
                self.teile_laden(["folien"])
            else:
                self.teile_abbrechen("folien")
        self.sett.zusatz_zeigen()

    def _stufen_neu(self):
        """Erklärung zu „Maximal“ in beiden Auswahlfeldern: Sie nennt das Modell für Handschrift, wenn es mitliest"""
        for feld in (self.genau_feld, self.sett.zeilen["folien"][0]):
            feld.options = genau_wahl(self)

    def modul_stand(self, name):
        """(Zustand eines Moduls in Worten, was sein Knopf tut – leer: gerade nichts)"""
        if name in self.teil_schlange:
            return self.teil_text.get(name, T("wartet …")), T("Abbrechen")
        if name in self.fehlt:
            return self.teil_stand(name) if name in self.teil_text else T("nicht geladen, {menge} Download", menge=teile.menge(teile.fehlend(name))), T("Laden")
        if self.modul_weg:
            return T("wird entfernt …") if name == self.modul_weg or name in teile.abhaengige(self.modul_weg) else T("geladen"), ""
        g = self.modul_groesse.get(name)
        text = T("geladen, belegt {menge}", menge=teile.menge(g)) if g else T("geladen")
        if name == "hs":
            text += " · " + (T("rechnet auf der Grafikeinheit") if folienmodus.hs_geraet() else T("rechnet auf dem Prozessor"))
        return text, T("Entfernen")

    def modul_knopf(self, name):
        if name in self.teil_schlange:
            self.teile_abbrechen(name)
        elif name in self.fehlt:
            self.teile_laden([name])
        else:
            self.modul_entfernen(name)

    def modul_entfernen(self, name):
        """Nach Rückfrage löschen, samt der Module, die es brauchen. Für das Programm ist es sofort weg, der Platz wird im Hintergrund frei."""
        if self._beschaeftigt():
            self.meldung.zeige(T("Das geht erst, wenn nichts mehr erkannt, geladen oder entfernt wird."), dauer=6000)
            return
        betroffen = [name, *teile.abhaengige(name)]
        platz = sum(self.modul_groesse.get(n, 0) for n in betroffen)
        frage = T("{modul} entfernen?", modul=T(LADE_NAMEN[name]))
        if len(betroffen) > 1:
            frage += "\n\n" + T("Diese Module brauchen es und werden mit entfernt: {module}.", module=", ".join(T(LADE_NAMEN[n]) for n in betroffen[1:]))
        if platz:
            frage += "\n\n" + T("Das gibt {menge} frei.", menge=teile.menge(platz))
        laden = sum(teile.groesse(n) for n in betroffen)
        if laden:
            frage += " " + T("Wieder laden geht jederzeit ({menge}).", menge=teile.menge(laden))
        if not messagebox.askyesno(T("Modul entfernen?"), frage, icon="warning", default="no"):
            return
        self.modul_weg = name

        def arbeit():
            try:
                teile.entferne(name)
            except teile.Fehler as e:
                self.msgs.put(("modul_weg", name, str(e)))
                return
            self.msgs.put(("modul_weg", name, ""))
            teile.raeume_auf()
            self.msgs.put(("modul_geloescht", name, platz))
        threading.Thread(target=arbeit, daemon=True).start()
        self._laden_zeigen()
        for n in teile.NAMEN:
            self.sett.modul_schreiben(n)

    def _modul_entfernt(self, name, grund):
        """Das Modul ist beiseitegeschoben (grund ""), gelöscht wird es noch; oder es ging nicht"""
        if grund:
            self.modul_weg = None
            self._laden_zeigen()
            for n in teile.NAMEN:
                self.sett.modul_schreiben(n)
            self.meldung.zeige(T("{modul} ließ sich nicht entfernen: {grund}", modul=T(LADE_NAMEN[name]), grund=grund), dauer=None)
            return
        self.modul_groesse.clear()
        self._teile_pruefen()
        if not self.folien_ok and self.var_genau.get() == "maximal":
            self.var_genau.set("normal")
        for var, da in ((self.var_formeln, self.formeln_ok), (self.var_vl, self.vl_ok)):
            if not da:
                var.set(False)
        ui.ueberblenden(self, lambda: self._umbauen(ui.IS_DARK))

    def teil_geschaltet(self, name):
        if self.var_teil[name].get():
            self.teile_laden([name])
        else:
            self.teile_abbrechen(name)

    def teile_laden(self, namen):
        """Teile laden und was sie brauchen (PaddleOCR zuerst), einer nach dem anderen im Hintergrund"""
        for n in teile.NAMEN:
            if n in self.fehlt and n not in self.teil_schlange and (n in namen or any(n in teile.BRAUCHT[m] for m in namen)):
                self.teil_schlange.append(n)
                self.teil_text.pop(n, None)
                self.var_teil[n].set(True)
                if n == "folien":
                    self.var_genau.set("maximal")
                self._teil_schreiben(n)
        self._teil_naechster()

    def teile_abbrechen(self, name):
        """name nicht mehr laden, auch nichts, was ihn braucht; Geladenes bleibt für das nächste Mal liegen"""
        for n in [n for n in self.teil_schlange if n == name or name in teile.BRAUCHT[n]]:
            self.teil_schlange.remove(n)
            self.teil_text.pop(n, None)
            self.var_teil[n].set(False)
            if n == "folien" and self.var_genau.get() == "maximal":
                self.var_genau.set("normal")
            if n == self.teil_aktiv:
                self.teil_abbruch.set()
            self._teil_schreiben(n)

    def _teil_naechster(self):
        if self.teil_aktiv or not self.teil_schlange:
            return
        self.teil_aktiv = name = self.teil_schlange[0]
        self.teil_abbruch = abbruch = threading.Event()
        zuletzt = [0.0, ""]

        def melde(text, anteil):
            art = re.sub(r"[\d.,]+", "", text)              # Zahlen höchstens fünfmal je Sekunde, neue Schritte sofort
            if art != zuletzt[1] or time.monotonic() - zuletzt[0] > 0.2:
                zuletzt[:] = time.monotonic(), art
                self.msgs.put(("teil", name, text, anteil))

        def arbeit():
            try:
                teile.lade(name, melde, abbruch.is_set)
                grund = ""
            except teile.Abgebrochen:
                grund = None
            except teile.Fehler as e:
                grund = str(e)
            except Exception as e:                          # hier wäre der Schalter sonst für immer an
                self.log(traceback.format_exc())
                grund = T("Unerwarteter Fehler: {fehler}", fehler=e)
            self.msgs.put(("teil_ende", name, grund))
        self.teil_thread, self.teil_anteil = threading.Thread(target=arbeit, daemon=True), 0.0
        self.teil_thread.start()
        self._laden_zeigen()

    def _teil_fertig(self, name, grund):
        """Ein Teil ist da (grund ""), ging nicht (grund) oder wurde abgebrochen (None)"""
        self.teil_aktiv = None
        if grund is not None:
            warten = [n for n in self.teil_schlange if n == name or (grund and name in teile.BRAUCHT[n])]
            for n in warten:
                self.teil_schlange.remove(n)
                self.teil_text.pop(n, None)
                self.var_teil[n].set(False)
                if n == "folien" and grund:
                    self.var_genau.set("normal")
            if grund:
                self.teil_text[name] = grund
                for n in warten:
                    self._teil_schreiben(n)
                if not self.in_einstellungen:               # dort steht der Grund schon
                    self.meldung.zeige(T("{teil} ließ sich nicht laden: {grund}", teil=T(LADE_NAMEN[name]), grund=grund), dauer=None,
                                       aktionen=[(T("Einstellungen"), lambda: self.zeige_einstellung("erkennung"))])
            else:                                           # da: Aus dem Schalter zum Laden wird der richtige
                self.modul_groesse.clear()
                self._teile_pruefen()
                if name != "folien":                        # (bei „folien“ steht die Wahl schon auf „Maximal“)
                    {"formeln": self.var_formeln, "vl": self.var_vl, "hs": self.var_vl}[name].set(True)
                self.store_settings()
                self.meldung.zeige(T("{teil} ist geladen und wird ab jetzt benutzt.", teil=T(LADE_NAMEN[name])))
                ui.ueberblenden(self, lambda: self._umbauen(ui.IS_DARK))
        self._teil_naechster()
        self._laden_zeigen()

    # ------------------------------------------------------------------ Neue Version
    @staticmethod
    def update_moeglich():
        return aktualisieren.eingerichtet()

    def _update_ist(self, art, **werte):
        """Neuer Zustand; zeigt ihn in den Einstellungen und, solange geladen wird, in der Statuszeile"""
        u = self.neuversion
        u.art, u.text = art, werte.pop("text", "")
        u.__dict__.update(werte)
        self.sett.update_schreiben()
        self._laden_zeigen()
        if art == "bereit":
            if self.in_einstellungen and self.sett.rubrik == "info" and not self._beschaeftigt():
                self.update_einspielen()
            else:                                               # inzwischen mit etwas anderem beschäftigt: nicht einfach schließen
                self.meldung.zeige(T("Version {version} ist geladen. PDF-OCR schließt sich dafür kurz.", version=u.fund.version), dauer=None,
                                   aktionen=[(T("Installieren"), self.update_einspielen)])

    def update_suchen(self):
        self._update_ist("sucht")

        def arbeit():
            try:
                fund = aktualisieren.suche(__version__)
                self.msgs.put(("update", "da" if fund else "aktuell", dict(fund=fund)))
            except teile.Fehler as e:
                self.msgs.put(("update", "fehler", dict(text=str(e))))
        threading.Thread(target=arbeit, daemon=True).start()

    def update_laden(self):
        fund, abbruch = self.neuversion.fund, threading.Event()
        self._update_ist("laedt", abbruch=abbruch, anteil=0.0)
        zuletzt = [0.0]

        def melde(text, anteil):
            if time.monotonic() - zuletzt[0] > 0.1 or anteil >= 1:
                zuletzt[0] = time.monotonic()
                self.msgs.put(("update_stand", text, anteil))

        def arbeit():
            try:
                self.msgs.put(("update", "bereit", dict(setup=aktualisieren.lade(fund, melde, abbruch.is_set))))
            except teile.Abgebrochen:
                pass
            except (teile.Fehler, OSError) as e:
                self.msgs.put(("update", "da", dict(text=str(e))))
        threading.Thread(target=arbeit, daemon=True).start()

    def update_abbrechen(self):
        self.neuversion.abbruch.set()
        self._update_ist("da")

    def update_einspielen(self):
        """Den geladenen Installer starten und Platz machen"""
        if self._beschaeftigt():
            self.meldung.zeige(T("Das geht erst, wenn nichts mehr erkannt, geladen oder entfernt wird."), dauer=6000)
        elif self._darf_schliessen():
            try:
                aktualisieren.starte(self.neuversion.setup)
            except OSError as e:                                # etwa vom Virenschutz verhindert
                self._update_ist("da", text=T("Der Installer lässt sich nicht starten: {grund}", grund=e))
                return
            self._schliessen()

    def nach_update(self):
        """Der erste Start nach dem Einspielen"""
        threading.Thread(target=raeume_weg, args=(aktualisieren.ordner(), 60), daemon=True).start()        # der Installer endet gerade erst
        self.meldung.zeige(T("PDF-OCR ist jetzt auf Version {version}.", version=__version__), dauer=12000)

    def _beschaeftigt(self):
        return bool(self.running or self.teil_schlange or self.modul_weg)

    @staticmethod
    def check_setup():
        problems = []
        if not engine.TESSERACT.exists():
            problems.append(T("Tesseract nicht gefunden: {pfad}", pfad=engine.TESSERACT))
        if not (engine.TESSDATA / f"{engine.LANG}.traineddata").exists():
            problems.append(T("Sprachdatei fehlt: {pfad}", pfad=engine.TESSDATA / (engine.LANG + ".traineddata")))
        if not engine.GLYPHLESS_TTF.exists():
            problems.append(T("Datei fehlt: {pfad}", pfad=engine.GLYPHLESS_TTF))
        if not engine.lexicon.hauptliste().is_file():
            problems.append(T("Wortliste fehlt: {pfad}", pfad=engine.lexicon.hauptliste()))
        return problems

    # ------------------------------------------------------------------ Dateiliste
    def show_add_menu(self):
        if not self.running and not ui.Menue.gerade_zu(self.add_btn):
            ui.Menue(self.add_btn, [dict(text=T("Dateien …"), symbol="doc", kuerzel=T("Strg+O"), befehl=self.add_files),
                                    dict(text=T("Ordner …"), symbol="folder", kuerzel=T("Strg+Umschalt+O"), befehl=self.add_folder)]).unter(self.add_btn)

    def add_paths(self, paths, base=None, _uebersprungen=None):
        """PDF-Dateien und ganze Ordner (mit Unterordnern) in die Liste aufnehmen; gibt die Zahl der neuen Zeilen
        zurück. Übersprungen werden frühere Ergebnisse (der Name endet auf den Namenszusatz) und Dateien, die schon
        in der Liste stehen – unten in der Liste erscheint dann eine Meldung mit „Trotzdem hinzufügen“
        (self.zuletzt_uebersprungen: wie viele es diesmal waren)."""
        oben = _uebersprungen is None
        uebersprungen = [] if oben else _uebersprungen
        known = {str(it["src"]).lower() for it in self.items.values()}
        added = 0
        for p in paths:
            p = Path(p)
            if p.is_dir():
                added += self.add_paths(sorted(p.rglob("*.pdf"), key=natural_key), base=p,
                                        _uebersprungen=uebersprungen)
                known = {str(it["src"]).lower() for it in self.items.values()}
                continue
            if p.suffix.lower() != ".pdf" or not p.is_file():
                continue
            if p.stem.endswith(self.var_suffix.get() or "\0"):
                uebersprungen.append((p, base, "ergebnis"))
            elif str(p).lower() in known:
                uebersprungen.append((p, base, "doppelt"))
            else:
                self._neue_zeile(p, base)
                known.add(str(p).lower())
                added += 1
        if oben:
            if added:
                self._zaehle_seiten()
                self.after(50, self.arbeiter.starte)           # schon einmal starten, dann geht es nach dem Klick sofort los
            if added and not self.running:
                self.reset_progress()
            if added and self.in_einstellungen:
                self.toggle_settings()
            self.update_buttons()
            self.zuletzt_uebersprungen = len(uebersprungen)
            if uebersprungen:
                self._melde_uebersprungen(uebersprungen)
        return added

    def _neue_zeile(self, p, base=None):
        """Zeile für die PDF-Datei p anlegen (base: Ordner, zu dem ihr Name relativ gezeigt wird); gibt die iid."""
        rel = p.relative_to(base) if base else Path(p.name)
        self.counter += 1
        iid = f"f{self.counter}"
        self.ungezaehlt.append(iid)
        self.items[iid] = dict(src=p, rel=rel, pages=None, status=WAITING, result=None, words=0,
                               secs=0, exported=False, saved=None, save_failed=False, error="", detail="")
        self.set_item(iid)
        if not self.liste.auswahl():
            self.liste.waehle([iid])
            self.liste.c.focus_set()                            # gleich mit den Pfeiltasten bedienbar
        return iid

    def _zaehle_seiten(self, ms=150):
        """Seiten der neuen Dateien zählen, höchstens ms am Stück: Bei einem Ordner voller großer PDFs steht die Liste sofort da, und die
        Zahlen füllen sich"""
        ende = time.perf_counter() + ms / 1000
        while self.ungezaehlt and time.perf_counter() < ende:
            iid = self.ungezaehlt.pop(0)
            if iid in self.items:
                self.set_item(iid, pages=count_pages(self.items[iid]["src"]))
        if not self.running:
            self._umfang_zeigen()
        if self.ungezaehlt:
            ui.nach(self, 1, lambda: self._zaehle_seiten(30))

    def _melde_uebersprungen(self, liste):
        """Meldung unten in der Liste: was übersprungen wurde und warum, mit „Trotzdem hinzufügen“."""
        zusatz = self.var_suffix.get()
        gruende = {g for _, _, g in liste}
        n = len(liste)
        if n == 1:                          # „{name}“ setzt die Meldung selbst ein (gekürzt, wenn der Platz nicht reicht)
            text = (T("„{name}“ übersprungen: endet auf „{zusatz}“ wie ein Ergebnis", name="{name}", zusatz=zusatz) if "ergebnis" in gruende
                    else T("„{name}“ steht schon in der Liste"))
        else:
            text = Tn(n, "", "{n} Dateien übersprungen: enden auf „{zusatz}“ wie Ergebnisse" if gruende == {"ergebnis"} else
                      "{n} Dateien stehen schon in der Liste" if gruende == {"doppelt"} else
                      "{n} Dateien übersprungen: frühere Ergebnisse oder schon in der Liste", zusatz=zusatz)
        self.meldung.zeige(text, name=liste[0][0].name if n == 1 else "",
                           aktionen=[(T("Trotzdem hinzufügen"), lambda: self._trotzdem(liste))])

    def _trotzdem(self, liste):
        """„Trotzdem hinzufügen“: die übersprungenen Dateien doch aufnehmen – eine doppelte als eigene Zeile. Ihr
        Ergebnis überschreibt nichts; neben dem Original heißt es dann z. B. „Name_OCR (2).pdf“."""
        if self.running:
            self.bell()
            return
        neu = [self._neue_zeile(p, base) for p, base, _ in liste if p.is_file()]
        if neu:
            self._zaehle_seiten()
            self.reset_progress()
            self.liste.waehle(neu)
            self.liste.zeige(neu[-1])
        self.update_buttons()

    def reset_progress(self):
        self.progress.set(0)
        self.progress.show(False)
        self.fertig_text = ""

    def on_drop(self, paths):
        if self.running:
            self.bell()
            return
        if not self.add_paths(paths) and not self.zuletzt_uebersprungen:
            self.meldung.zeige(T("Keine PDF-Dateien gefunden"), dauer=4000)

    def add_files(self):
        if self.running:
            return
        files = filedialog.askopenfilenames(title=T("PDF-Dateien hinzufügen"), filetypes=[("PDF", "*.pdf")],
                                            initialdir=self.settings.get("last_open_dir") or None)
        if files:
            self.settings["last_open_dir"] = str(Path(files[0]).parent)
            self.add_paths(files)

    def add_folder(self):
        if self.running:
            return
        folder = filedialog.askdirectory(title=T("Ordner mit PDF-Dateien hinzufügen"),
                                         initialdir=self.settings.get("last_open_dir") or None)
        if folder:
            self.settings["last_open_dir"] = folder
            if not self.add_paths([folder]) and not self.zuletzt_uebersprungen:
                self.meldung.zeige(T("Keine PDF-Dateien in „{name}“"), name=Path(folder).name or folder, dauer=5000)

    def remove_selected(self):
        if self.running:
            return
        weg = self.liste.auswahl()
        if weg:
            rest = [i for i in self.liste.reihe if i not in weg]
            naechste = next((i for i in rest if self.liste.reihe.index(i) > self.liste.reihe.index(weg[0])), rest[-1] if rest else None)
            for iid in weg:
                self.items.pop(iid, None)
            self.liste.entferne(*weg)
            if naechste:                                        # die nächste Datei wählen, damit man weiter Entf drücken kann
                self.liste.waehle([naechste])
        self.update_buttons()

    def clear_list(self):
        if self.running or not self.items:
            return
        unexported = [it for it in self.items.values() if it["status"] == DONE and not it["exported"]]
        if unexported and not messagebox.askyesno(T("Alle entfernen?"), unexported_text(len(unexported))
                                                  + " " + T("Trotzdem entfernen?")):
            return
        self.items.clear()
        self.liste.entferne(*self.liste.reihe)
        self.reset_progress()
        self.update_buttons()

    def set_item(self, iid, **fields):
        it = self.items.get(iid)
        if not it:
            return
        it.update(fields)
        status = it["status"]
        self.liste.setze(iid, titel=str(it["rel"]), text=self.status_text(it), farbe=ui.RED if status == FAILED else None)
        if status == RUNNING:
            self._ring(iid, it.get("frac", 0.0))
        else:
            ui.stoppe(self, ("ring", iid))
            self.ring_stand.pop(iid, None)
            self.ring_ziel.pop(iid, None)
            self.liste.setze(iid, symbol=ui.icon(STATUS_ICON[status], ui.px(18)))
        if "status" in fields and iid == self.vorschau.schluessel:          # aus dem Original wird das Ergebnis (oder umgekehrt)
            self._anzeigen()

    def _ring(self, iid, ziel):
        """Fortschrittsring der laufenden Datei: läuft dem gemeldeten Anteil weich nach (RING_MS), nie rückwärts."""
        stand = self.ring_stand.get(iid)
        if stand is None or ziel <= stand or not self.liste.winfo_ismapped():
            ui.stoppe(self, ("ring", iid))
            self.ring_ziel[iid] = ziel
            self._ring_zeigen(iid, ziel)
        elif ziel != self.ring_ziel.get(iid):
            self.ring_ziel[iid] = ziel
            ui.animiere(self, ("ring", iid), stand, ziel, RING_MS, lambda f: self._ring_zeigen(iid, f))
        else:                               # gleiches Ziel (andere Felder neu, Neuaufbau): Bild sicher setzen
            self._ring_zeigen(iid, stand)

    def _ring_zeigen(self, iid, anteil):
        self.ring_stand[iid] = anteil
        self.liste.setze(iid, symbol=ui.icon("run", ui.px(18), fraction=anteil))

    def status_text(self, it):
        """Zweite Zeile einer Datei in der Liste. Das Symbol davor sagt schon, ob sie fertig ist; hier steht, was es dazu zu wissen gibt."""
        status = it["status"]
        if status == RUNNING:
            return it.get("detail", "")
        if status == FAILED:
            return it.get("error") or T(STATUS_TEXT[FAILED])
        texte = [Tn(it["pages"], "{n} Seite", "{n} Seiten")] if it["pages"] else []
        if status == DONE:
            woerter = Tn(it["words"], "{n} Wort", "{n} Wörter")
            texte.append({SCHON_DURCHSUCHBAR: T("war schon durchsuchbar"), KEIN_TEXT: T("kein Text gefunden"),
                          ACHTUNG: T("{woerter}, Achtung: siehe Details", woerter=woerter)}.get(it.get("note"), woerter))
            if it.get("save_failed") and not it["exported"]:
                texte.append(T("nicht gespeichert, bitte exportieren"))
            elif it.get("saved") and re.search(r" \(\d+\)\.pdf$", it["saved"].name):      # nur, wenn der Name vom üblichen abweicht
                texte.append(T("gespeichert als {name}", name=it["saved"].name))
            elif not it["exported"]:
                texte.append(T("noch nicht gespeichert"))
        elif status == CANCELLED or self.running:
            texte.append(T(STATUS_TEXT[status]))
        return " · ".join(texte)

    def _auswahl_geaendert(self):
        self.update_buttons()
        ui.abbrechen(self, self._anzeige_job)                   # beim schnellen Durchgehen nur die Datei, bei der man bleibt
        self._anzeige_job = ui.nach(self, 60, self._anzeigen)

    def _anzeigen(self):
        """Die gewählte Datei rechts zeigen: das Ergebnis, wenn es eines gibt, sonst das Original"""
        self._anzeige_job = None
        iid = self._gewaehlt()
        it = self.items.get(iid)
        if not it:
            self.vorschau.leer(T("Datei auswählen, um sie anzusehen."))
            return
        fertig = bool(it["status"] == DONE and it["result"] and Path(it["result"]).exists())
        pdf = Path(it["result"] if fertig else it["src"])
        if (self.vorschau.schluessel, self.vorschau.pdf, self.vorschau.ergebnis) != (iid, pdf, fertig):
            self.vorschau.zeige(iid, pdf, ergebnis=fertig, gesamt=it["words"])

    def _gewaehlt(self):
        """Die Datei, auf die sich Dokumentansicht und Öffnen beziehen: die zuletzt angeklickte der Auswahl, sonst die erste gewählte"""
        wahl = self.liste.auswahl()
        return self.liste.aktiv if self.liste.aktiv in wahl else wahl[0] if wahl else None

    def update_buttons(self):
        busy = self.running
        self.add_btn.config(state="disabled" if busy else "normal")
        self.remove_btn.config(state="normal" if self.liste.auswahl() and not busy else "disabled")
        has_done = any(it["status"] == DONE for it in self.items.values())
        self.export_btn.config(state="normal" if has_done and not busy else "disabled")
        if not busy:
            self.start_btn.config(text=T("Erkennen"), kind="akzent", icon_name="play", command=self.start,
                                  state="normal" if self.items else "disabled")
        else:
            self.start_btn.config(text=T("Abbrechen"), kind="normal", icon_name="stop", command=self.cancel,
                                  state="disabled" if self.cancel_event.is_set() else "normal")
        if not busy:
            self._umfang_zeigen()
        self.zeige_seite()

    def _umfang_zeigen(self):
        """Statuszeile ohne laufende Erkennung: wie viele Dateien und Seiten, nach einem Lauf auch, wie lange er dauerte"""
        n, pages = len(self.items), sum(it["pages"] or 0 for it in self.items.values())
        self.status.config(text=" · ".join(x for x in (files_text(n), Tn(pages, "{n} Seite", "{n} Seiten"), self.fertig_text) if x) if n else "")

    def preview(self, iid=None):
        """Ergebnis im PDF-Programm öffnen"""
        it = self.items.get(iid or self._gewaehlt())
        if it and it["status"] == DONE and it["result"] and it["result"].exists():
            try:
                os.startfile(it["saved"] if it.get("saved") and it["saved"].exists() else it["result"])
            except OSError as e:
                messagebox.showerror(T("Vorschau"), T("Die Datei konnte nicht geöffnet werden:") + f"\n{e}")

    def context_menu(self, event):
        iid = self.liste.zeile_bei(event.y)
        if not iid:
            return
        if iid not in self.liste.auswahl():
            self.liste.waehle([iid], aktiv=iid)
        it = self.items[iid]
        fertig, frei = it["status"] == DONE, not self.running
        eintraege = [dict(text=T("Ergebnis öffnen"), symbol="extern", befehl=lambda: self.preview(iid), aktiv=fertig),
                     dict(text=T("Original im Explorer zeigen"), symbol="folder", befehl=lambda: self._im_explorer(it["src"]))]
        if fertig and it.get("saved"):
            eintraege.append(dict(text=T("Ergebnis im Explorer zeigen"), symbol="folder", befehl=lambda: self._im_explorer(it["saved"])))
        eintraege += [None, dict(text=T("Exportieren …"), symbol="export", kuerzel=T("Strg+E"), befehl=self.export, aktiv=fertig and frei),
                      dict(text=T("Entfernen"), symbol="delete", kuerzel=T("Entf"), befehl=self.remove_selected, aktiv=frei),
                      dict(text=T("Alle entfernen"), befehl=self.clear_list, aktiv=frei)]
        ui.Menue(self.liste.c, eintraege).bei(event.x_root, event.y_root)

    def toggle_log(self):
        """Details auf- und zuklappen"""
        if self.details.winfo_manager():
            self.details.pack_forget()
        else:
            self.details.pack(side="bottom", fill="x", after=self.foot)
            self.update_idletasks()
            self.text.see("end")
        self.log_btn.config(an=bool(self.details.winfo_manager()))

    # ------------------------------------------------------------------ Hell / Dunkel, Sprache, Bildschirm
    def set_design(self):
        """Design gewählt (wie Windows, Hell, Dunkel): merken und, wenn sich das Aussehen dadurch ändert, umbauen."""
        self.settings["dark"] = {"hell": False, "dunkel": True}.get(self.var_design.get())   # wie Windows: None
        self.store_settings()
        self.apply_theme(ui.system_dark() if self.settings["dark"] is None else self.settings["dark"])

    def set_sprache(self):
        """Sprache gewählt: merken und das Fenster in ihr neu aufbauen"""
        self.settings["sprache"] = self.var_sprache.get()
        self.store_settings()
        vorher = sprache.aktiv()
        sprache.waehle(self.settings["sprache"])
        if sprache.aktiv() != vorher:
            self.fertig_text = ""
            ui.ueberblenden(self, lambda: self._umbauen(ui.IS_DARK))

    def apply_theme(self, dark):
        """Design wechseln – hinter einem Bild des alten Fensters, das danach weich ausblendet (ui.ueberblenden), statt
        sichtbar ab- und aufzubauen."""
        dark = bool(dark)
        if dark != ui.IS_DARK:
            ui.ueberblenden(self, lambda: self._umbauen(dark))

    def _umbauen(self, dark):
        """Palette tauschen und die Oberfläche neu aufbauen. Liste, Dokument, Fortschritt, Protokoll, Meldung und eine laufende
        Erkennung bleiben dabei erhalten (der Arbeits-Thread berührt keine Widgets)."""
        if ui.Menue.offen:
            ui.Menue.offen.zu()
        log, details, balken = self.text.get("1.0", "end-1c"), bool(self.details.winfo_manager()), (self.progress.value, self.progress.maximum)
        zeigt, status, meldung, rubrik = self.progress.visible and self.running, self.status.cget("text"), self.meldung.zustand(), self.sett.rubrik
        wahl, aktiv, oben, stelle = self.liste.auswahl(), self.liste.aktiv, self.liste.oben / ui.px(ui.Liste.ZEILE), self.vorschau.stelle()
        ui.set_theme(dark)
        self.configure(bg=ui.BG)
        for w in self.winfo_children():
            if not getattr(w, "bleibt", False):        # Deckblatt der Überblendung
                w.destroy()
        self._build()                                  # (zeichnet auch „Gerade in Arbeit“ wieder)
        self.sett.zeige(rubrik)
        for zeile in log.splitlines(keepends=True):
            self._log_add(zeile)
        if details:
            self.toggle_log()
        self.progress.set(*balken, sofort=True)
        self.progress.show(zeigt)
        for iid in self.items:
            self.set_item(iid)
        self.liste.waehle(wahl, aktiv=aktiv)
        self.update_buttons()
        if self.running:
            self.status.config(text=status)
        self.update_idletasks()
        self.liste._rolle(oben * ui.px(ui.Liste.ZEILE))
        ui.abbrechen(self, self._anzeige_job)
        self._anzeigen()
        self.vorschau._anordnen(stelle)
        if meldung:
            self.meldung.zeige(*meldung, sofort=True)
        ui.nach(self, 200, lambda: ui.titlebar(self))  # Titelleiste mitten in der Überblendung umfärben, nicht davor

    # ------------------------------------------------------------------ Ablauf
    def log(self, msg):
        self.msgs.put(("log", msg))

    @staticmethod
    def _log_art(msg):
        """Aussehen einer Protokollzeile: Dateiname fett, Seiten und Rechenzeiten leise, Hinweise orange, Fehler rot."""
        s = msg.lstrip()
        if not msg.startswith(" "):
            return ("kopf",)
        for art, anfang in (("fehler", ("✘",)), ("hinweis", ("ACHTUNG", "WARNING", "Hinweis", "Note", "!")), ("gut", ("✔",)),
                            ("leise", ("Seite ", "Page ", "Rechenzeit", "Computing time", "PaddleOCR nicht nötig", "PaddleOCR not needed",
                                       "Gespeichert", "Saved"))):
            if s.startswith(anfang):
                return (art,)
        return ()

    def _log_add(self, msg, index="end", tags=None):
        """Text ans (schreibgeschützte) Protokoll der Details anhängen."""
        self.text.config(state="normal")
        self.text.insert(index, msg, self._log_art(msg) if tags is None else tags)
        self.text.config(state="disabled")

    def drain(self):
        while not self.msgs.empty():
            kind, *val = self.msgs.get()
            if kind == "log":
                self._log_add(val[0])
                self.text.see("end")
            elif kind == "aktiv":
                self.show_activity(*val)
            elif kind == "drop":
                self.on_drop(val[0])
            elif kind == "item":
                self.set_item(val[0], **val[1])
            elif kind == "teil":
                if val[0] in self.teil_schlange:            # (nicht mehr, wenn gerade abgebrochen)
                    self.teil_text[val[0]], self.teil_anteil = val[1:]
                    self._teil_schreiben(val[0])
                    self._laden_zeigen()
            elif kind == "teil_ende":
                self._teil_fertig(*val)
            elif kind == "modul_groesse":
                self.modul_groesse[val[0]] = val[1]
                self.sett.modul_schreiben(val[0])
            elif kind == "modul_weg":
                self._modul_entfernt(*val)
            elif kind == "modul_geloescht":
                self.modul_weg = None
                self._laden_zeigen()
                self.meldung.zeige(T("{modul} ist entfernt, {menge} sind wieder frei.", modul=T(LADE_NAMEN[val[0]]), menge=teile.menge(val[1])) if val[1]
                                   else T("{modul} ist entfernt.", modul=T(LADE_NAMEN[val[0]])))
            elif kind == "update":
                self._update_ist(val[0], **val[1])
            elif kind == "update_stand":
                if self.neuversion.art == "laedt":              # (nicht mehr, wenn gerade abgebrochen)
                    self.neuversion.text, self.neuversion.anteil = val
                    self.sett.update_lbl.config(text=T("{stand} geladen", stand=val[0]))
                    self._laden_zeigen()
            elif kind == "progress":
                done, total, eta = val
                self.progress.set(done, max(total, 1))
                self.taskleiste.zeige(done / max(total, 1))
                self.progress_text = Tn(total, "{prozent} von {n} Seite", "{prozent} von {n} Seiten", prozent=prozent(done / max(total, 1)))
                if eta:
                    self.progress_text += " · " + T("noch etwa {zeit}", zeit=fmt_duration(eta))
                self.update_status()
            elif kind == "done":
                self.running, self.fertig_text = False, val[0]
                self.progress.show(False, verzoegert=900)     # erst voll stehen lassen, dann ausblenden
                self.taskleiste.zeige(None)
                self.taskleiste.blinke()
                for iid in self.items:                          # ohne „wartet“
                    self.set_item(iid)
                self.update_buttons()
                self.bell()
                if val[1]:
                    self._melde_fertig(val[1])
        self.after(100, self.drain)

    def _teil_schreiben(self, name):
        self.sett.stand_schreiben(name)

    def _laden_zeigen(self):
        """In der Statuszeile: welches Modul gerade geladen oder gelöscht wird, sonst das Update"""
        if self.teil_aktiv or self.modul_weg or self.neuversion.art == "laedt":
            self.lade_btn.config(text=T("{name} wird geladen · {prozent}", name=T(LADE_NAMEN[self.teil_aktiv]), prozent=prozent(self.teil_anteil)) if self.teil_aktiv
                                 else T("{name} wird entfernt …", name=T(LADE_NAMEN[self.modul_weg])) if self.modul_weg
                                 else T("{name} wird geladen · {prozent}", name=T("Update"), prozent=prozent(self.neuversion.anteil)))
            if not self.lade_btn.winfo_manager():
                self.lade_btn.pack(side="right", after=self.log_btn)
        else:
            self.lade_btn.pack_forget()

    def _melde_fertig(self, r):
        """Zusammenfassung eines Laufs als Meldung statt eines Dialogs, den man wegklicken müsste: mit „Ordner öffnen“ bzw. „Exportieren“.
        Fehler und nicht Gespeichertes bleiben stehen, bis man die Meldung schließt; sonst verschwindet sie nach einer Weile."""
        if r["failed"]:
            text = T("{ok} von {n} erkannt", ok=r["ok"], n=r["n"]) + " · " + T("{dateien} mit Fehler", dateien=files_text(r["failed"]))
            aktionen, dauer = [(T("Details"), self._details_zeigen)], None
        elif r["unsaved"]:
            text = T("{dateien} nicht neben dem Original gespeichert, bitte exportieren", dateien=files_text(len(r["unsaved"])))
            aktionen, dauer = [(T("Exportieren"), self.export)], None
        elif r["gespeichert"]:
            text = Tn(r["ok"], "{n} Datei erkannt und neben dem Original gespeichert", "{n} Dateien erkannt und neben den Originalen gespeichert")
            aktionen, dauer = [(T("Ordner öffnen"), lambda: self._im_explorer(r["gespeichert"][0]))], 12000
        else:
            text = Tn(r["ok"], "{n} Datei erkannt", "{n} Dateien erkannt")
            aktionen, dauer = [(T("Exportieren"), self.export)], 12000
        self.meldung.zeige(text, aktionen=aktionen, dauer=dauer)

    def _details_zeigen(self):
        if not self.details.winfo_manager():
            self.toggle_log()

    @staticmethod
    def _im_explorer(pfad):
        subprocess.Popen(["explorer", "/select,", str(pfad)])

    def show_activity(self, name, aktiv):
        """Was gerade bearbeitet wird, für die Details („Gerade in Arbeit“, „Grafikkarte liest“). aktiv: [engine.Arbeit, …]; leer: nichts"""
        self.activity, self.activity_name = list(aktiv), name
        self._details_zeichnen()

    def _details_zeichnen(self):
        """Details aus self.activity zeichnen (auch nach dem Designwechsel)."""
        self.arbeit.zeige(self.activity)
        gpu = any(a.ort == "gpu" for a in self.activity)
        if gpu and not self.gpu_lbl.winfo_manager():
            self.gpu_lbl.pack(side="right")
        elif not gpu and self.gpu_lbl.winfo_manager():
            self.gpu_lbl.pack_forget()

    def update_status(self):
        if self.running:
            self.status.config(text=self.progress_text)

    def cancel(self):
        self.cancel_event.set()
        self.arbeiter.brich_ab()
        self.start_btn.config(state="disabled")
        self.progress_text = T("Wird abgebrochen …")
        self.activity = []
        self.status.config(text=self.progress_text)

    def start(self):
        if self.running:
            return
        todo = [iid for iid, it in self.items.items() if it["status"] != DONE]
        if not todo:
            if self.items and messagebox.askyesno(T("Erneut erkennen?"), T("Alle Dateien sind bereits fertig. Noch einmal erkennen?")):
                todo = list(self.items)
            if not todo:
                return
        problems = self.check_setup()
        if problems:
            messagebox.showerror(T("Installation unvollständig"), "\n".join(problems))
            return
        if self.in_einstellungen:
            self.toggle_settings()
        self.store_settings()
        self.meldung.verberge()
        self._zaehle_seiten(10 ** 7)                            # der Fortschritt rechnet mit allen Seiten
        self.cancel_event.clear()
        self.arbeiter.beginne()
        self.running = True
        for iid in todo:
            self.set_item(iid, status=WAITING, error="", detail="", exported=False, saved=None, save_failed=False)
        self.progress.set(0, 1)
        self.progress.show(True)
        self.update_buttons()
        genau = self.var_genau.get()
        opts = dict(fast=genau == "schnell", auto_rotate=bool(self.var_rotate.get()),
                    folien=genau == "maximal" and self.folien_ok, fraktur=self.var_fraktur.get(),
                    formeln=bool(self.var_formeln.get()), vl=bool(self.var_vl.get()))
        if genau == "maximal" and not self.folien_ok:
            self.meldung.zeige(T("PaddleOCR ist noch nicht geladen, deshalb wird diesmal mit „Normal“ gelesen."), dauer=None)
        save = (self.var_suffix.get() or "_OCR") if self.var_auto_save.get() else None
        threading.Thread(target=self.worker, args=(todo, opts, save), daemon=True).start()

    def _aufraeumen(self):
        """Pythons Speicherbereinigung läuft nur hier, im Thread des Fensters. Von selbst liefe sie in dem Thread, der gerade etwas
        anlegt – räumt sie in einem Arbeits-Thread alte Tk-Variablen ab (nach einem Designwechsel etwa), fragt sie dafür den
        Thread des Fensters; wartet der gerade auf den Arbeits-Thread (Start der Erkennung, eine gemeinsame Sperre), steht das
        Programm (so gesehen im Fenstertest am 2026-12-23). Kostet etwa 12 ms."""
        gc.collect()
        self.after(self.AUFRAEUMEN, self._aufraeumen)

    def _folge_windows(self):
        """Hat Windows inzwischen zwischen Hell und Dunkel oder die Akzentfarbe gewechselt, folgt das Fenster"""
        dark = ui.system_dark() if self.settings["dark"] is None else ui.IS_DARK
        if (dark, ui.akzent()) != (ui.IS_DARK, ui.ACCENT) and not ui.Menue.offen:
            ui.ueberblenden(self, lambda: self._umbauen(dark))
        self.after(2000, self._folge_windows)

    def worker(self, todo, opts, save=None):
        """Erkennung im Hintergrund. save: Zusatz für das automatische Speichern neben dem Original (None: aus)."""
        total = sum(self.items[i]["pages"] or 1 for i in todo)
        done_before, ok, failed = 0, 0, 0
        unsaved, gespeichert = [], []
        t0 = time.perf_counter()
        self.msgs.put(("progress", 0, total, None))
        for iid in todo:
            it = self.items[iid]
            n = it["pages"] or 1
            if self.cancel_event.is_set():
                self.msgs.put(("item", iid, dict(status=CANCELLED, detail="")))
                continue
            dst = self.workdir / f"{iid}.pdf"
            self.log(f"{it['rel']}  ({Tn(n, '{n} Seite', '{n} Seiten')})\n")
            self.msgs.put(("item", iid, dict(status=RUNNING, frac=0.0, detail=T("Wird erkannt · {prozent}", prozent=prozent(0)))))
            t_file = time.perf_counter()

            def progress(page, pages, base=done_before, iid=iid):
                # page: erledigte Seiten dieser Datei samt Bruchteilen der gerade bearbeiteten (laufend gemeldet)
                done = base + page
                elapsed = time.perf_counter() - t0
                eta = elapsed / done * (total - done) if done > 0.05 * total or (done and elapsed > 20) else None
                self.msgs.put(("progress", done, total, eta))
                frac = page / max(pages, 1)
                self.msgs.put(("item", iid, dict(frac=frac, detail=T("Wird erkannt · {prozent}", prozent=prozent(frac)))))

            handschrift = set()             # Seiten, auf denen das Modell für Handschrift gelesen hat

            def activity(aktiv, name=str(it["rel"]), handschrift=handschrift):
                handschrift.update(a.seite for a in aktiv if a.text.startswith(T("Handschrift lesen")))
                self.msgs.put(("aktiv", name, aktiv))

            try:
                warnings = []

                def file_log(msg, warnings=warnings):
                    if "ACHTUNG" in msg or "WARNING" in msg:
                        warnings.append(msg)
                    self.log(msg)
                if grund := unlesbar(it["src"]):
                    raise engine.OcrError(grund)
                pages, words = self.arbeiter.lies(it["src"], dst, log=file_log, progress=progress, activity=activity, **opts)
                secs = time.perf_counter() - t_file
                note = ""
                if not words:
                    note = SCHON_DURCHSUCHBAR if has_text(dst) else KEIN_TEXT
                if warnings:                    # z.B. alte Textebene ließ sich nicht entfernen
                    note = ACHTUNG
                saved, save_error = None, ""
                if save is not None:            # neben dem Original speichern; scheitert das, bleibt "Exportieren"
                    try:
                        saved = neben_original_speichern(dst, it["src"], save)
                    except OSError as e:
                        save_error = e.strerror or str(e)
                self.msgs.put(("item", iid, dict(status=DONE, detail="", result=dst, words=words, secs=secs,
                                                 pages=pages, note=note, exported=saved is not None, saved=saved,
                                                 save_failed=bool(save_error))))
                if handschrift:
                    self.log("  " + Tn(len(handschrift), "Mit {modell} gelesen: Seite {seiten}", "Mit {modell} gelesen: Seiten {seiten}", modell=self.schreiber,
                                       seiten=", ".join(map(str, sorted(handschrift)))) + "\n")
                text = {SCHON_DURCHSUCHBAR: T("War schon durchsuchbar"), KEIN_TEXT: T("Kein Text gefunden")}.get(note)
                self.log("  " + (T("✔ {text} ({zeit})", text=text, zeit=fmt_duration(secs)) if text else
                                 T("✔ {woerter} erkannt ({zeit})", woerter=wort_zahl(words), zeit=fmt_duration(secs))) + "\n")
                if saved is not None:
                    gespeichert.append(saved)
                    self.log("  " + T("Gespeichert neben dem Original: {pfad}", pfad=saved) + "\n")
                elif save_error:
                    unsaved.append(str(it["rel"]))
                    self.log("  " + T("! Konnte nicht neben dem Original gespeichert werden ({grund}). Mit „Exportieren“ an einem anderen Ort "
                                      "speichern.", grund=save_error) + "\n")
                ok += 1
            except engine.OcrError as e:
                cancelled = self.cancel_event.is_set()
                self.msgs.put(("item", iid, dict(status=CANCELLED if cancelled else FAILED, detail="",
                                                 error="" if cancelled else str(e))))
                self.log(f"  ✘ {e}\n")
                failed += 0 if cancelled else 1
            except Exception as e:                       # unerwartet: Details ins Protokoll
                self.msgs.put(("item", iid, dict(status=FAILED, detail="", error=str(e))))
                self.log("  " + T("✘ Fehler: {fehler}", fehler=e) + f"\n{getattr(e, 'spur', '') or traceback.format_exc()}\n")
                failed += 1
            done_before += n
            self.msgs.put(("aktiv", "", []))
            self.msgs.put(("progress", done_before, total, None))
        self.arbeiter.beende_lauf()
        elapsed = fmt_duration(time.perf_counter() - t0)
        if self.cancel_event.is_set():
            self.msgs.put(("done", T("abgebrochen"), None))
            return
        bericht = dict(ok=ok, n=len(todo), failed=failed, unsaved=unsaved, gespeichert=gespeichert)           # für die Meldung (_melde_fertig)
        self.msgs.put(("done", T("fertig in {zeit}", zeit=elapsed), bericht))

    # ------------------------------------------------------------------ Export
    def export(self):
        if self.running:
            return
        sel = [i for i in self.liste.auswahl() if self.items[i]["status"] == DONE]
        chosen = sel or [i for i, it in self.items.items() if it["status"] == DONE]
        if not chosen:
            return
        suffix = self.var_suffix.get()
        initial = self.settings.get("last_export_dir") or None
        if len(chosen) == 1:
            it = self.items[chosen[0]]
            target = filedialog.asksaveasfilename(
                title=T("OCR-PDF speichern unter"), defaultextension=".pdf", initialdir=initial,
                initialfile=ergebnis_stamm(it["rel"].stem, suffix) + ".pdf", filetypes=[("PDF", "*.pdf")])
            if not target:
                return
            targets = [(chosen[0], Path(target))]       # Überschreiben fragt bereits der Dialog ab
            folder = Path(target).parent
        else:
            folder = filedialog.askdirectory(title=T("Zielordner für {n} OCR-PDFs wählen", n=len(chosen)), initialdir=initial)
            if not folder:
                return
            folder = Path(folder)
            names = eindeutig(folder / self.items[i]["rel"].with_name(ergebnis_stamm(self.items[i]["rel"].stem, suffix)
                                                                     + ".pdf")
                              for i in chosen)     # gleich benannte Dateien aus verschiedenen Ordnern
            targets = list(zip(chosen, names))
            existing = [str(t) for _, t in targets if t.exists()]
            if existing and not messagebox.askyesno(
                    T("Dateien überschreiben?"),
                    T("{dateien} gibt es dort schon, z. B.\n{pfad}\n\nÜberschreiben?", dateien=files_text(len(existing)), pfad=existing[0])):
                return
        try:
            for iid, target in targets:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.items[iid]["result"], target)
                self.set_item(iid, exported=True)
                self.log(T("Exportiert: {pfad}", pfad=target) + "\n")
        except OSError as e:
            messagebox.showerror(T("Export fehlgeschlagen"), str(e))
            return
        self.settings["last_export_dir"] = str(folder)
        self.store_settings()
        if self.var_open.get():
            self._ordner_oeffnen(folder)
        self.meldung.zeige(T("{dateien} gespeichert in „{ordner}“", dateien=files_text(len(targets)), ordner="{name}"), name=folder.name or str(folder),
                           aktionen=[] if self.var_open.get() else [(T("Ordner öffnen"), lambda: self._ordner_oeffnen(folder))])

    @staticmethod
    def _ordner_oeffnen(folder):
        try:
            os.startfile(folder)
        except OSError:
            pass

    # ------------------------------------------------------------------ Beenden
    def store_settings(self):
        genau = self.var_genau.get()
        if self.folien_ok or genau != "normal" or self.settings["genauigkeit"] != "maximal":      # „Maximal“ behalten, solange nur PaddleOCR fehlt
            self.settings["genauigkeit"] = genau
        self.settings.update(nachladen=list(self.teil_schlange), auto_rotate=bool(self.var_rotate.get()),
                             open_folder=bool(self.var_open.get()), suffix=self.var_suffix.get() or "_OCR",
                             auto_save=bool(self.var_auto_save.get()), geometry=self._normal, skala=ui.S, maximiert=self.state() == "zoomed")
        if self.formeln_ok:                 # ohne den Teil die frühere Wahl nicht überschreiben
            self.settings["formeln"] = bool(self.var_formeln.get())
        if self.vl_ok:
            self.settings["vl"] = bool(self.var_vl.get())
        if engine.FRAKTUR_LANG:             # ohne Fraktur-Modell ebenso
            self.settings["fraktur"] = self.var_fraktur.get()
        save_settings(self.settings)

    def on_close(self):
        if self._darf_schliessen():
            self._schliessen()

    def _darf_schliessen(self):
        """Nachfragen, wenn beim Schließen etwas verloren ginge"""
        if self.running and not messagebox.askyesno(T("Beenden?"), T("Die Texterkennung läuft noch. Trotzdem beenden?")):
            return False
        unexported = [it for it in self.items.values() if it["status"] == DONE and not it["exported"]]
        if unexported and not messagebox.askyesno(
                T("Beenden?"), unexported_text(len(unexported)) + " " + T("Trotzdem beenden?")):
            return False
        return not self.teil_aktiv or messagebox.askyesno(
            T("Beenden?"), T("„{name}“ wird noch geladen. Trotzdem beenden?\n\nBeim nächsten Mal geht es dort weiter, wo es aufgehört hat.",
                             name=T(teile.NAMEN[self.teil_aktiv])))

    def _schliessen(self):
        self.neuversion.abbruch.set()
        self.store_settings()                               # merkt sich auch, was noch zu laden ist
        self.withdraw()                                     # sofort weg; der Rest kann einen Augenblick dauern
        self.cancel_event.set()
        self.teil_abbruch.set()
        self.arbeiter.beende()
        if self.teil_thread:
            self.teil_thread.join(3)                        # er beendet auch den Paketinstaller
        self.destroy()


def eindeutig(ziele, vorhanden=False):
    """Doppelte Zielpfade eindeutig machen – gleich benannte Dateien aus verschiedenen Ordnern ergäben sonst
    denselben Namen, und das zweite Ergebnis überschriebe das erste: "Folie_OCR.pdf", "Folie_OCR (2).pdf", …
    (Groß-/Kleinschreibung zählt nicht, wie unter Windows). vorhanden=True: auch schon vorhandene Dateien gelten
    als belegt (automatisches Speichern neben dem Original überschreibt nie)."""
    seen, out = set(), []
    for z in map(Path, ziele):
        cand, k = z, 2
        while str(cand).lower() in seen or (vorhanden and cand.exists()):
            cand, k = z.with_name(f"{z.stem} ({k}){z.suffix}"), k + 1
        seen.add(str(cand).lower())
        out.append(cand)
    return out


# Aufruf ohne Fenster: Schalter -> (Einstellung, Wert); deutsch, englisch und die Namen von vor Version 2.0
SCHALTER = {"--genauigkeit=schnell": ("genau", "schnell"), "--accuracy=fast": ("genau", "schnell"), "--schnell": ("genau", "schnell"),
            "--genauigkeit=normal": ("genau", "normal"), "--accuracy=normal": ("genau", "normal"),
            "--genauigkeit=maximal": ("genau", "maximal"), "--accuracy=best": ("genau", "maximal"), "--folien": ("genau", "maximal"),
            "--formeln": ("formeln", True), "--formulas": ("formeln", True),
            "--handschrift": ("vl", True), "--handwriting": ("vl", True), "--vl": ("vl", True),
            "--fraktur=auto": ("fraktur", "auto"), "--fraktur=immer": ("fraktur", "immer"), "--fraktur=aus": ("fraktur", "aus"),
            "--fraktur=always": ("fraktur", "immer"), "--fraktur=off": ("fraktur", "aus"),
            "--sprache=de": ("sprache", "de"), "--sprache=en": ("sprache", "en"), "--language=de": ("sprache", "de"), "--language=en": ("sprache", "en")}
AUFRUF = {"de": """Aufruf: PDF-OCR.exe --batch [Schalter] ZIELORDNER datei1.pdf …
  --genauigkeit=schnell|normal|maximal   --formeln   --handschrift   --fraktur=auto|immer|aus   --sprache=de|en
        PDF-OCR.exe --laden folien formeln vl      fehlende Teile laden""",
          "en": """Usage: PDF-OCR.exe --batch [options] OUTPUT_FOLDER file1.pdf …
  --accuracy=fast|normal|best   --formulas   --handwriting   --fraktur=auto|always|off   --language=de|en
       PDF-OCR.exe --download folien formeln vl    download missing parts"""}


def batch(ziel, dateien, genau="normal", fraktur="auto", formeln=False, vl=False):
    """Ohne Fenster: Ergebnisse und ein Protokoll in den Ordner ziel. -> 0, wenn alle Dateien gelesen sind"""
    ziel = Path(ziel)
    ziel.mkdir(parents=True, exist_ok=True)
    ok = True
    named = [ziel / (Path(f).stem + "_OCR.pdf") for f in dateien]
    targets = eindeutig(named)
    with open(ziel / T("pdf-ocr-protokoll.txt"), "a", encoding="utf-8") as log, engine.Lesesitzung() as sitzung:
        for f, target, plain in zip(dateien, targets, named):
            log.write(f"{f}\n")
            if target != plain:
                log.write("  " + T("Hinweis: {name} gibt es in diesem Lauf schon, Ergebnis: {neu}", name=plain.name, neu=target.name) + "\n")
            try:
                if grund := unlesbar(f):
                    raise engine.OcrError(grund)
                n, w = engine.process_pdf(f, target, log=log.write, fast=genau == "schnell", folien=genau == "maximal", fraktur=fraktur,
                                          formeln=formeln, vl=vl, sitzung=sitzung)
                log.write("  " + T("✔ {seiten}, {woerter}", seiten=Tn(n, "{n} Seite", "{n} Seiten"), woerter=wort_zahl(w)) + "\n")
            except engine.OcrError as e:
                ok = False
                log.write(f"  ✘ {e}\n")
            except Exception as e:                       # unerwartet: Details ins Protokoll
                ok = False
                log.write("  " + T("✘ Fehler: {fehler}", fehler=e) + f"\n{traceback.format_exc()}\n")
    return 0 if ok else 1


def main():
    args = sys.argv[1:]
    if args[:1] == ["--arbeiter"]:                  # vom Fenster gestartet: erkennt für es (arbeiter.py)
        arbeiter.main()
    if args[:1] in (["--batch"], ["--laden"], ["--download"], ["--hilfe"], ["--help"]):
        sprache.waehle(load_settings()["sprache"])
        if args[0] in ("--laden", "--download"):
            sys.exit(teile.main(args[1:]))
        opts = dict(SCHALTER[a] for a in args[1:] if a in SCHALTER)
        rest = [a for a in args[1:] if a not in SCHALTER]
        sprache.waehle(opts.pop("sprache", sprache.aktiv()))
        if len(rest) < 2 or any(a.startswith("--") for a in rest):      # sonst öffnete sich das Fenster mit dem Zielordner als Eingabe
            sys.exit(AUFRUF[sprache.aktiv()])
        sys.exit(batch(rest[0], rest[1:], **opts))
    app = App()
    icon = engine.HERE / "pdf-ocr.ico"
    if icon.exists():
        try:
            app.iconbitmap(default=str(icon))
        except tk.TclError:
            pass
    dropped = [a for a in args if Path(a).exists()]
    if dropped:                       # Dateien/Ordner auf die .exe gezogen
        app.add_paths(dropped)
    if "--aktualisiert" in args:
        app.nach_update()
    app.mainloop()


if __name__ == "__main__":
    main()
