"""PDF-OCR: legt eine unsichtbare, durchsuchbare Textebene über jedes Wort im PDF.

Die Erkennung übernimmt engine.py (Tesseract mit mehreren abgestimmten Varianten, Wörterbuch-
Korrektur, automatisches Geradestellen). Das Original bleibt unverändert; die Ergebnisse werden
zwischengespeichert, (Einstellung "auto_save") gleich neben dem Original gespeichert – ohne je eine vorhandene Datei
zu überschreiben – und lassen sich über "Exportieren" an einem frei wählbaren Ort speichern. Die Kontrollansicht
zeigt eine Ergebnisseite mit umrandeten Wörtern der unsichtbaren Textebene.
Die Oberfläche ist an macOS-Programme angelehnt (macui.py): Kopfzeile mit den Aktionen, links die Dateiliste
(Aktionen für die Auswahl über der Liste), rechts die Einstellungen in den Gruppen Erkennung, Speichern und
Darstellung (über das Zahnrad ausblendbar), unten Status, Fortschritt (nur während der Erkennung) und Details.
Fehlt ein Teil (PaddleOCR, Formeln, Handschrift mit Grafikkarte), lädt ihn die Einstellung, die ihn braucht (teile.py).
Texte stehen hier auf Deutsch und laufen durch T() (sprache.py, Englisch in texte_en.py).
"""

__version__ = "2.0.0"      # MAJOR.MINOR.PATCH; build_portable.py übernimmt sie in die Anleitung

import atexit
import base64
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
from tkinter import filedialog, messagebox, ttk

import pymupdf

import engine
import folienmodus
import macui as ui
import sprache
import teile
import windrop
from sprache import T, Tn, prozent

SETTINGS_FILE = engine.HERE / "einstellungen.json"     # liegt neben der .exe (portabel)
ERSTSTART = engine.HERE / "erststart.json"             # vom Installer: gewählte Sprache, noch zu ladende Teile
STUFEN = ("schnell", "normal", "maximal")              # Genauigkeit; "maximal" liest zusätzlich mit PaddleOCR (engine: folien)
DEFAULTS = {"suffix": "_OCR", "genauigkeit": "maximal", "auto_rotate": True, "open_folder": True,
            "fraktur": "auto", "formeln": True,                  # Formeln erkennen (nur bei "maximal", PP-FormulaNet)
            "vl": True,                                      # Handschrift mit Grafikkarte (Qwen)
            "auto_save": True,                               # Ergebnis gleich neben dem Original speichern
            "settings_open": True,                           # Einstellungen sichtbar (oder eingeklappt)
            "last_open_dir": "", "last_export_dir": "", "geometry": "",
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


def load_settings():
    alt = lies_json(SETTINGS_FILE)
    if "genauigkeit" not in alt and ("fast" in alt or "folien" in alt):      # Einstellungen von vor Version 2.0
        alt["genauigkeit"] = "schnell" if alt.get("fast") else "maximal" if alt.get("folien", True) else "normal"
    s = {**DEFAULTS, **{k: v for k, v in alt.items() if k in DEFAULTS}}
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


def count_pages(path):
    try:
        with pymupdf.open(path) as doc:
            return len(doc)
    except Exception:
        return 0


def has_text(path):
    try:
        with pymupdf.open(path) as doc:
            return any(page.get_text("words") for page in doc)
    except Exception:
        return False


def ocr_woerter(page):
    """Wörter der unsichtbaren OCR-Textebene einer Ergebnisseite: [(Wort, Rect)] in der Reihenfolge der Ebene.
    Nur unsichtbar gesetzter Text (Darstellungsart 3) zählt, Text des PDFs selbst nicht; Wörter werden an
    Leerzeichen und Textabschnitten getrennt. Koordinaten wie page.get_text(), also ohne Seitendrehung."""
    out = []
    for t in page.get_texttrace():
        if t.get("type") != 3:
            continue
        word, box = "", None
        for c in list(t["chars"]) + [(32, 0, 0, (0, 0, 0, 0))]:
            if chr(c[0]).isspace():
                if word:
                    out.append((word, box))
                word, box = "", None
            else:
                word += chr(c[0])
                box = pymupdf.Rect(c[3]) if box is None else box | pymupdf.Rect(c[3])
    return out


def lesetext(woerter):
    """OCR-Wörter (Reihenfolge der Ebene) als Text: eine Zeile je Textzeile – eine neue beginnt, wenn das nächste
    Wort deutlich höher/tiefer oder wieder weiter links steht."""
    zeilen, zeile, vorher = [], [], None
    for w, r in woerter:
        mitte, hoehe = (r.y0 + r.y1) / 2, r.y1 - r.y0
        if vorher and (abs(mitte - vorher[0]) > 0.5 * max(hoehe, vorher[1]) or r.x0 < vorher[2] - 1):
            zeilen.append(" ".join(zeile))
            zeile = []
        zeile.append(w)
        vorher = (mitte, hoehe, r.x1)
    if zeile:
        zeilen.append(" ".join(zeile))
    return "\n".join(zeilen)


def wort_zahl(n):
    """Kurz für Überschriften: „keine Wörter“, „1 Wort“, „1.234 Wörter“."""
    return Tn(n, "{n} Wort", "{n} Wörter") if n else T("keine Wörter")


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
STATUS_TEXT = {WAITING: "Wartet", RUNNING: "Wird erkannt", DONE: "Fertig", FAILED: "Fehler", CANCELLED: "Abgebrochen"}
STATUS_ICON = {WAITING: "wait", RUNNING: "run", DONE: "done", FAILED: "fail", CANCELLED: "cancel"}
# Was an einem fertigen Ergebnis auffällt (item["note"])
SCHON_DURCHSUCHBAR, KEIN_TEXT, ACHTUNG = "durchsuchbar", "leer", "achtung"
# Hilfetexte hinter dem „ⓘ“ der Einstellungen (Hinweis beim Überfahren, Klick klappt sie unter der Einstellung auf); jede Zeile für sich
GENAU_HILFE = ("Schnell: für saubere, digital erzeugte PDFs, zwei- bis dreimal so schnell.",
               "Normal: gründliche Texterkennung mit Tesseract, auch für Scans und Tabellen.",
               "Maximal: liest Scans und Bilder zusätzlich mit PaddleOCR. Deutlich genauer bei Tabellen, Diagrammen und schwierigen "
               "Vorlagen, etwa doppelt so langsam.")
FORMELN_HILFE = ("Schreibt Formeln, auch handgeschriebene, als lesbaren Text, z. B. √(5² + 2²) = √29. Nur bei Genauigkeit „Maximal“; etwa "
                 "8 Sekunden je Formel, mit Grafikkarte viel schneller.",)
VL_HILFE = ("Liest Handschrift mit dem Modell Qwen auf der NVIDIA-Grafikkarte, alles auf diesem Rechner. Formeln und PaddleOCR laufen dann "
            "ebenfalls dort und viel schneller. Nur bei Genauigkeit „Maximal“; Seiten mit Handschrift dauern etwa 20 bis 40 Sekunden.",)
VL_BRAUCHT = "Braucht eine NVIDIA-Grafikkarte mit möglichst 12 GB Speicher und 16 GB freien Platz auf der Festplatte."
FRAKTUR_WAHL = (("auto", "Auto"), ("immer", "Immer"), ("aus", "Aus"))
FRAKTUR_HILFE = ("Auto: erkennt Fraktur selbst und liest sie mit einem eigenen Modell.",
                 "Immer: liest jede Seite zusätzlich mit dem Fraktur-Modell, für alte Schriften, die das Programm nicht selbst erkennt. "
                 "Etwas langsamer.",
                 "Aus: ohne Fraktur-Modell.")
ROTATE_HILFE = ("Richtet schiefe, quer liegende und kopfstehende Seiten vor dem Lesen gerade, das verbessert die Erkennung deutlich. Das "
                "Aussehen der PDF ändert sich nicht.",)
AUTO_SAVE_HILFE = ("Speichert jedes Ergebnis sofort neben dem Original, mit dem Namenszusatz. Vorhandene Dateien werden nie überschrieben; "
                   "dann heißt das Ergebnis z. B. „Vertrag_OCR (2).pdf“.",)
SUFFIX_HILFE = ("Wird an den Namen des Originals angehängt. PDFs, deren Name schon so endet, gelten als frühere Ergebnisse und werden beim "
                "Hinzufügen übersprungen; „Trotzdem hinzufügen“ nimmt sie doch auf.",)
OPEN_HILFE = ("Öffnet nach dem Exportieren den Zielordner.",)
DESIGN_HILFE = ("Auto folgt der Einstellung von Windows.",)
SPRACHE_HILFE = ("Auto folgt der Einstellung von Windows. Gemeint ist die Sprache des Programms; die der Dokumente erkennt es selbst.",)


def hilfe(zeilen):
    return "\n".join(T(z) for z in zeilen)


EINZUG = "   "                  # Abstand der Spalte „Status“ zu den rechtsbündigen Seitenzahlen davor
RING_MS = 350                   # so lange läuft der Fortschrittsring einem neu gemeldeten Stand nach
DETAILS_HOEHE = 200             # Höhe der aufgeklappten Details (px bei 100 %)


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
        fnt, zeile = ui.font(9), P(20)
        if not self.aktiv:
            self.create_text(0, P(2), anchor="nw", font=fnt, fill=ui.TEXT3, width=w - P(4),
                             text=T("Hier steht während der Erkennung, was jede Seite gerade tut."))
            return
        platz = max(1, h // zeile)
        zeigen = self.aktiv if len(self.aktiv) <= platz else self.aktiv[:platz - 1]
        spalte, bw, bh = ui.breite(T("Seite {seite}", seite=888), fnt) + P(8), P(46), P(4)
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

    def __init__(self):
        ui.dpi_aware()
        super().__init__()
        gc.disable()
        self._aufraeumen()
        self.settings = load_settings()
        sprache.waehle(self.settings["sprache"])
        dark = self.settings.get("dark")
        ui.set_theme(ui.system_dark() if dark is None else dark)      # ohne eigene Wahl: wie Windows
        ui.init(self)
        self.title(f"PDF-OCR {__version__}")
        self.geometry(on_screen(self.settings.get("geometry")) or f"{ui.px(1060)}x{ui.px(680)}")
        self.minsize(ui.px(880), ui.px(600))
        self.items = {}                 # iid -> dict(src, rel, pages, status, result, words, secs, exported, …)
        remove_stale_workdirs()
        self.workdir = Path(tempfile.mkdtemp(prefix="pdf-ocr-"))
        atexit.register(shutil.rmtree, self.workdir, True)
        self.running = False
        self.progress_text, self.activity, self.activity_name = "", [], ""   # für die Statuszeile
        self.cancel_event = threading.Event()
        self.msgs = queue.Queue()
        self.counter = 0
        self.ziehen = True              # lassen sich Dateien ins Fenster ziehen?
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
        self.teil_text, self.teil_schlange, self.teil_aktiv = {}, [], None
        self.teil_abbruch, self.teil_thread = threading.Event(), None
        fr = self.settings.get("fraktur")
        self.var_fraktur = tk.StringVar(value=fr if fr in dict(FRAKTUR_WAHL) else "auto")
        self.var_suffix = tk.StringVar(value=self.settings["suffix"])
        self.var_auto_save = tk.BooleanVar(value=bool(self.settings["auto_save"]))
        self.var_design = tk.StringVar(value="auto" if dark is None else "dunkel" if dark else "hell")
        self.var_sprache = tk.StringVar(value=self.settings["sprache"] if self.settings["sprache"] in sprache.SPRACHEN else "auto")
        self.var_suffix.trace_add("write", lambda *a: self.update_help())
        self.help_open = set()          # Einstellungen, deren Hilfetext aufgeklappt ist (bleibt beim Designwechsel)
        self.ring_stand, self.ring_ziel = {}, {}    # Fortschrittsring der laufenden Datei: gezeigt / gemeldet
        self.zuletzt_uebersprungen = 0  # beim letzten Hinzufügen übersprungene Dateien (s. add_paths)
        self.kontrolle = None           # offene Kontrollansicht

        self._style()
        self._build()
        ui.titlebar(self)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self.drain)
        for seq, fn in (("<Control-o>", self.add_files), ("<Control-O>", self.add_folder),
                        ("<Control-e>", self.export), ("<Control-Return>", self.start),
                        ("<Control-k>", self.open_kontrolle), ("<Delete>", self.remove_selected),
                        ("<Escape>", lambda: self.meldung.verberge())):
            self.bind(seq, lambda e, fn=fn: fn())
        if not windrop.enable(self, lambda files: self.msgs.put(("drop", files))):
            self.ziehen, self.drop.title = False, T("Noch keine PDF-Dateien")
        problems = self.check_setup()
        if problems:
            messagebox.showerror(T("Installation unvollständig"), "\n".join(problems))
        elif self.settings["nachladen"]:           # vom Installer gewünscht oder beim letzten Beenden unterbrochen
            self.after(500, lambda: self.teile_laden(self.settings["nachladen"]))

    # ------------------------------------------------------------------ Aussehen
    def _style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure("Mac.Treeview", background=ui.CARD, fieldbackground=ui.CARD, foreground=ui.TEXT,
                     rowheight=ui.px(34), borderwidth=0, relief="flat", font=ui.font(10), indent=0)
        st.map("Mac.Treeview", background=[("selected", ui.SELECT)], foreground=[("selected", ui.TEXT)])
        st.layout("Mac.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        # Zeilen ohne Aufklapp-Pfeil und ohne gepunkteten Fokusrahmen
        st.layout("Mac.Treeview.Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
            ("Treeitem.image", {"side": "left", "sticky": ""}),
            ("Treeitem.text", {"side": "left", "sticky": ""})]})])
        st.configure("Mac.Treeview.Item", padding=(ui.px(6), 0, 0, 0))
        st.configure("Mac.Treeview.Heading", background=ui.CARD, foreground=ui.TEXT2, font=ui.font(9),
                     relief="flat", borderwidth=0, lightcolor=ui.CARD, darkcolor=ui.CARD, bordercolor=ui.CARD,
                     padding=(ui.px(6), ui.px(2), ui.px(6), ui.px(6)))
        st.map("Mac.Treeview.Heading", background=[("active", ui.CARD), ("pressed", ui.CARD)],
               relief=[("pressed", "flat")])
        st.layout("Mac.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        st.configure("Mac.Vertical.TScrollbar", troughcolor=ui.CARD, background=ui.THUMB, bordercolor=ui.CARD,
                     lightcolor=ui.THUMB, darkcolor=ui.THUMB, gripcount=0, arrowsize=ui.px(7),
                     width=ui.px(7), relief="flat")
        st.map("Mac.Vertical.TScrollbar", background=[("pressed", ui.THUMB_PRESS), ("active", ui.THUMB_HOVER)])

    def _label(self, parent, text, size=10, weight="normal", color=None, display=False, **kw):
        return tk.Label(parent, text=text, font=ui.font(size, weight, display), fg=color or ui.TEXT,
                        bg=parent.cget("bg"), **kw)

    def _build(self):
        P = ui.px
        self.voll, self._tip_key, self._tip_text, self._zeilen_job = {}, None, "", None
        self._platz = (10 ** 6, 10 ** 6)       # Platz für Name und Status einer Zeile in Pixeln (s. _fit_columns)
        # Kopfzeile: Titel links, Aktionen rechts ----------------------------------------
        self.head = head = tk.Frame(self, bg=ui.BG)
        head.pack(fill="x", padx=P(24), pady=(P(16), P(14)))
        actions = tk.Frame(head, bg=ui.BG)
        actions.pack(side="right")              # zuerst einpacken: im schmalen Fenster weicht der Untertitel
        titles = tk.Frame(head, bg=ui.BG)
        titles.pack(side="left", fill="x", expand=True)
        self._label(titles, "PDF-OCR", 18, "bold", display=True).pack(anchor="w")
        self._label(titles, T("Macht PDFs durchsuchbar und kopierbar. Das Original bleibt unverändert."), 9, color=ui.TEXT2).pack(anchor="w")
        # Einstellungen ein-/ausblenden: Zahnrad, grau hinterlegt, solange sie zu sehen sind
        self.sett_btn = ui.Button(actions, "", self.toggle_settings, icon_name="gear")
        self.sett_btn.pack(side="left", padx=(0, P(12)))
        ui.Tip(self.sett_btn, lambda: T("Einstellungen ausblenden") if self.settings.get("settings_open", True)
               else T("Einstellungen anzeigen"))
        self.add_btn = ui.Button(actions, T("Hinzufügen"), self.show_add_menu, icon_name="plus")
        self.add_btn.pack(side="left")
        ui.Tip(self.add_btn, T("PDF-Dateien (Strg+O) oder einen ganzen Ordner (Strg+Umschalt+O) hinzufügen"))
        self.export_btn = ui.Button(actions, T("Exportieren"), self.export, icon_name="share")
        self.export_btn.pack(side="left", padx=(P(8), 0))
        ui.Tip(self.export_btn, T("Ergebnisse an einem frei wählbaren Ort speichern (Strg+E)"))
        self.start_btn = ui.Button(actions, T("Erkennen"), self.start, kind="primary", icon_name="play")
        self.start_btn.pack(side="left", padx=(P(8), 0))
        ui.Tip(self.start_btn, lambda: T("Erkennung abbrechen") if self.running
               else T("Texterkennung starten (Strg+Eingabe)"))
        self.add_menu = ui.menu(self)
        self.add_menu.add_command(label=T("Dateien …"), accelerator=T("Strg+O"), command=self.add_files)
        self.add_menu.add_command(label=T("Ordner …"), accelerator=T("Strg+Umschalt+O"), command=self.add_folder)

        # Fußzeile (vor dem Inhalt einpacken, damit sie beim Verkleinern sichtbar bleibt) ----
        self.foot = foot = tk.Frame(self, bg=ui.BG)
        foot.pack(side="bottom", fill="x", padx=P(24), pady=(P(12), P(16)))
        # Details: links, was die Seiten gerade tun – darüber „Grafikkarte liest“, solange sie rechnet –, rechts das Protokoll
        self.logcard = ui.Card(foot, pad=12)
        unten = self.logcard.body
        links = tk.Frame(unten, bg=ui.CARD)
        links.pack(side="left", fill="y")
        kopf = tk.Frame(links, bg=ui.CARD)
        kopf.pack(fill="x", pady=(0, P(4)))
        self._label(kopf, T("Gerade in Arbeit"), 8, "bold", color=ui.TEXT2).pack(side="left")
        self.gpu_lbl = self._label(kopf, T("Grafikkarte liest"), 8, "bold", color=ui.ACCENT)     # nur, solange sie rechnet
        self.arbeit = Arbeitsliste(links, bg=ui.CARD, width=P(410))
        self.arbeit.pack(fill="both", expand=True)
        tk.Frame(unten, bg=ui.SEPARATOR, width=max(1, P(1))).pack(side="left", fill="y", padx=P(12))
        rechts = tk.Frame(unten, bg=ui.CARD)
        rechts.pack(side="left", fill="both", expand=True)
        self._label(rechts, T("Protokoll"), 8, "bold", color=ui.TEXT2, anchor="w").pack(fill="x", pady=(0, P(4)))
        self.log_scroll = ttk.Scrollbar(rechts, orient="vertical", style="Mac.Vertical.TScrollbar")
        self.text = tk.Text(rechts, wrap="word", font=ui.font(9), relief="flat", spacing1=ui.px(1),
                            bd=0, bg=ui.CARD, fg=ui.TEXT2, highlightthickness=0, height=1, insertbackground=ui.TEXT,
                            selectbackground=ui.SELECT, selectforeground=ui.TEXT, inactiveselectbackground=ui.SELECT,
                            state="disabled", yscrollcommand=self._log_scroll)
        self.log_scroll.configure(command=self.text.yview)
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("kopf", foreground=ui.TEXT, font=ui.font(9, "bold"), spacing1=ui.px(6))
        self.text.tag_configure("leise", foreground=ui.TEXT3)
        self.text.tag_configure("gut", foreground=ui.blend(ui.GREEN, ui.TEXT, 0.35))
        self.text.tag_configure("hinweis", foreground=ui.blend(ui.ORANGE, ui.TEXT, 0.3))
        self.text.tag_configure("fehler", foreground=ui.RED)
        self._details_zeichnen()
        # schreibgeschützt, aber markier- und kopierbar (ein gesperrtes Textfeld bekommt sonst keinen Fokus)
        self.text.bind("<Button-1>", lambda e: self.text.focus_set(), add="+")
        self.text.bind("<Control-a>", lambda e: (self.text.tag_add("sel", "1.0", "end-1c"), "break")[1])
        self.progress = ui.Progress(foot)
        self.progress.pack(fill="x")
        self.progress.show(False)                  # nur während der Erkennung zu sehen
        line = tk.Frame(foot, bg=ui.BG)
        line.pack(fill="x", pady=(P(8), 0))
        self.log_btn = ui.Button(line, T("Details anzeigen"), self.toggle_log, kind="plain", size=9)
        self.log_btn.pack(side="right")               # zuerst einpacken, damit langer Status ihn nicht verdrängt
        self.status = self._label(line, T("Bereit"), 9, color=ui.TEXT2, anchor="w")
        self.status.pack(side="left", fill="x", expand=True)

        # Inhalt: Dateien (links) und Einstellungen (rechts) ------------------------------
        body = tk.Frame(self, bg=ui.BG)
        body.pack(fill="both", expand=True, padx=P(24))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)
        files = tk.Frame(body, bg=ui.BG)
        files.grid(row=0, column=0, sticky="nsew")
        # Überschrift der Liste: Titel und Umfang links, Aktionen rechts (nur mit Dateien in der Liste)
        self.files_top = top = tk.Frame(files, bg=ui.BG)
        top.pack(fill="x", pady=(0, P(6)))
        tk.Frame(top, width=1, height=P(30), bg=ui.BG).pack(side="left")     # gleich hoch, mit und ohne Aktionen
        self.list_actions = la = tk.Frame(top, bg=ui.BG)
        for attr, text, command, tip in (
                ("clear_btn", T("Alle entfernen"), self.clear_list,
                 T("Liste leeren. Die Dateien selbst bleiben, wo sie sind.")),
                ("remove_btn", T("Entfernen"), self.remove_selected,
                 T("Gewählte Dateien aus der Liste nehmen (Entf). Die Dateien selbst bleiben, wo sie sind.")),
                (None, None, None, None),
                ("kontrolle_btn", T("Kontrollansicht"), self.open_kontrolle,
                 T("Erkannte Wörter auf den Seiten des Ergebnisses zeigen (Strg+K)")),
                ("open_btn", T("Öffnen"), self.preview, T("Ergebnis im PDF-Programm öffnen (Doppelklick)"))):
            if attr is None:                       # feiner Strich zwischen Aktionen für das Ergebnis und die Liste
                tk.Frame(la, width=1, height=P(14), bg=ui.BORDER).pack(side="right", padx=P(8))
                continue
            b = ui.Button(la, text, command, kind="plain", size=9)
            b.pack(side="right", padx=(P(4), 0))
            ui.Tip(b, tip)
            setattr(self, attr, b)
        self.files_title = self._label(top, T("Dateien"), 11, "bold", display=True)
        self.files_title.pack(side="left", padx=(P(2), 0))
        self.count_lbl = self._label(top, "", 9, color=ui.TEXT2)
        self.count_lbl.pack(side="left", padx=(P(8), 0), pady=(P(2), 0))
        top.bind("<Configure>", lambda e: self._fit_files_top())
        card = ui.Card(files, pad=10)
        card.pack(fill="both", expand=True)
        # Meldungen wie „… steht schon in der Liste · Trotzdem hinzufügen“ tauchen unten in der Liste auf
        self.meldung = ui.Meldung(files, card)
        content = card.body
        self.drop = ui.DropZone(content, T("PDF-Dateien hierher ziehen" if self.ziehen else "Noch keine PDF-Dateien"),
                                T("Einzelne Dateien oder ganze Ordner, auch mehrere auf einmal"),
                                T("oder Dateien auswählen …"), self.add_files)
        self.listbox = tk.Frame(content, bg=ui.CARD)
        self.tree = ttk.Treeview(self.listbox, columns=("seiten", "status"), show="tree headings",
                                 style="Mac.Treeview", selectmode="extended")
        self.tree.heading("#0", text="  " + T("Name"), anchor="w")
        self.tree.heading("seiten", text=T("Seiten"), anchor="e")
        self.tree.heading("status", text=EINZUG + T("Status"), anchor="w")
        self.tree.column("seiten", anchor="e")
        self.tree.column("status", anchor="w")
        for c in ("#0",) + self.tree["columns"]:
            self.tree.column(c, stretch=False, minwidth=P(40))
        self.tree.bind("<Configure>", self._fit_columns)
        self.tree.tag_configure("failed", foreground=ui.RED)
        self.tree.tag_configure("muted", foreground=ui.TEXT2)
        self.scroll = ttk.Scrollbar(self.listbox, orient="vertical", command=self.tree.yview,
                                    style="Mac.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=self._autoscroll)
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self.preview())
        self.tree.bind("<Button-3>", self.context_menu)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.update_buttons())
        # gekürzte Namen und Meldungen stehen ganz in einem Hinweis, sobald die Maus auf ihnen ruht
        self.list_tip = ui.Tip(self.tree, lambda: self._tip_text, auto=False)
        self.tree.bind("<Motion>", self._tree_motion, add="+")
        self.tree.bind("<Leave>", lambda e: self._tip_aus(), add="+")
        self.tree.bind("<ButtonPress>", lambda e: self.list_tip.hide(), add="+")
        self.ctx = ui.menu(self)

        # Einstellungen in drei Gruppen; das Zahnrad blendet sie aus, Hilfetexte stecken hinter „ⓘ“
        self.sett = sett = tk.Frame(body, bg=ui.BG)
        self.help_labels, self.help_infos, self.gruppen, self.teil_lbl, self.zeilen = {}, {}, [], {}, {}
        g = self._gruppe(sett, T("Erkennung"))
        stufen = [("schnell", T("Schnell")), ("normal", T("Normal"))]
        text = GENAU_HILFE
        if self.folien_ok or "folien" in self.fehlt:
            stufen.append(("maximal", T("Maximal")))
        else:                               # nur im Entwicklungsordner ohne Umgebung "paddle"
            text = GENAU_HILFE[:2] + (T("Maximal ist nicht eingerichtet: {grund}", grund=self.folien_why),)
        self._zeile(g, "genau", T("Genauigkeit"), hilfe(text), lambda p: ui.Segmented(p, stufen, self.var_genau, pad=16, command=self._genau_gewaehlt),
                    darunter=self._teil_text("folien") if "folien" in self.fehlt else None)
        # Formeln und Handschrift gibt es nur bei „Maximal“; fehlt der Teil, lädt ihn sein Schalter
        for name, var, da, text in (("formeln", self.var_formeln, self.formeln_ok, FORMELN_HILFE), ("vl", self.var_vl, self.vl_ok, VL_HILFE)):
            if da:
                self._zeile(g, name, T(teile.NAMEN[name]), hilfe(text), lambda p, v=var: ui.Toggle(p, v))
            elif name in self.fehlt:
                self._zeile(g, name, T(teile.NAMEN[name]), hilfe(text + ((VL_BRAUCHT,) if name == "vl" else ())), darunter=self._teil_text(name),
                            control=lambda p, n=name: ui.Toggle(p, self.var_teil[n], command=lambda: self._teil_geschaltet(n)))
        if engine.FRAKTUR_LANG:             # nur mit Fraktur-Modell in tessdata
            self._zeile(g, "fraktur", T("Frakturschrift"), hilfe(FRAKTUR_HILFE), lambda p: ui.Segmented(
                p, [(k, T(name)) for k, name in FRAKTUR_WAHL], self.var_fraktur, pad=22))
        else:
            self._zeile(g, "fraktur", T("Frakturschrift"), T("Kein Fraktur-Modell in tessdata."),
                        lambda p: self._label(p, T("nicht verfügbar"), 9, color=ui.TEXT3), color=ui.TEXT3)
        self._zeile(g, "rotate", T("Seiten geradestellen"), hilfe(ROTATE_HILFE), lambda p: ui.Toggle(p, self.var_rotate))
        g = self._gruppe(sett, T("Speichern"))
        self._zeile(g, "auto_save", T("Neben dem Original speichern"), hilfe(AUTO_SAVE_HILFE), lambda p: ui.Toggle(p, self.var_auto_save))
        self._zeile(g, "suffix", T("Namenszusatz"), hilfe(SUFFIX_HILFE), self._zusatz_feld, darunter=self._beispiel)
        self._zeile(g, "open", T("Ordner nach Export öffnen"), hilfe(OPEN_HILFE), lambda p: ui.Toggle(p, self.var_open))
        g = self._gruppe(sett, T("Darstellung"))
        self._zeile(g, "design", T("Design"), hilfe(DESIGN_HILFE), lambda p: ui.Segmented(
            p, [("auto", T("Auto")), ("hell", T("Hell")), ("dunkel", T("Dunkel"))], self.var_design, pad=22, command=self.set_design))
        self._zeile(g, "sprache", T("Sprache"), hilfe(SPRACHE_HILFE), lambda p: ui.Segmented(
            p, [("auto", T("Auto")), ("de", "Deutsch"), ("en", "English")], self.var_sprache, pad=22, command=self.set_sprache))
        self._zusatz_zeigen()
        self._fit_gruppen()
        self.update_help()
        self.update_buttons()
        self._show_settings()

    def _gruppe(self, parent, titel):
        """Gruppe von Einstellungen: kleine Überschrift, darunter eine Karte für die Zeilen (_zeile). Die erste
        Überschrift ist so hoch wie die der Dateiliste, damit beide Karten auf einer Höhe beginnen."""
        P = ui.px
        kopf = tk.Frame(parent, bg=ui.BG)
        kopf.pack(fill="x", pady=(P(14) if self.gruppen else 0, P(6)))
        tk.Frame(kopf, width=1, height=P(30) if not self.gruppen else P(16), bg=ui.BG).pack(side="left")
        self._label(kopf, titel, 9, "bold", color=ui.TEXT2).pack(side="left", padx=(P(2), 0))
        card = ui.Card(parent, pad=14, pady=4, fit=True)          # die Zeilen bringen ihre Höhe selbst mit
        card.pack(fill="x")
        card.zeilen = 0
        self.gruppen.append(card)
        return card

    def _zeile(self, card, key, text, hilfe, control, color=None, darunter=None):
        """Eine Einstellung in der Gruppe card: Beschriftung mit „ⓘ“ links, Bedienelement (control(parent))
        rechts; feine Linien trennen die Zeilen. darunter(parent) liefert ein Widget, das unter der Zeile steht."""
        P = ui.px
        body = card.body
        if card.zeilen:
            ui.separator(body).pack(fill="x")
        card.zeilen += 1
        row = tk.Frame(body, bg=ui.CARD)
        row.pack(fill="x")
        tk.Frame(row, width=1, height=P(40), bg=ui.CARD).pack(side="left")      # Mindesthöhe jeder Zeile
        bedienung, name = control(row), self._label(row, text, 10, color=color)
        bedienung.pack(side="right", padx=(P(14), 0))                           # Abstand zu „ⓘ“
        name.pack(side="left")
        self.zeilen[key] = bedienung, name
        anchor = row
        if darunter:
            anchor = darunter(body)
            anchor.pack(anchor="w", pady=(0, P(8)), after=row)
        self._info(key, card, row, hilfe, after=anchor)

    # ------------------------------------------------------------------ Fehlende Teile laden
    def _teile_pruefen(self):
        """Welche Teile sind da (…_ok), welche lassen sich dazuladen (fehlt)?"""
        self.folien_ok, self.folien_why = folienmodus.verfuegbar()
        self.formeln_ok = self.folien_ok and folienmodus.formeln_verfuegbar()
        self.vl_ok = self.folien_ok and folienmodus.vl_verfuegbar() and folienmodus.qwen() is not None
        da = {"folien": self.folien_ok, "formeln": self.formeln_ok, "vl": self.vl_ok}
        self.fehlt = [n for n in teile.NAMEN if not da[n] and teile.ladbar(n) and (n != "vl" or folienmodus.nvidia_da())]

    def _teil_text(self, name):
        """Zeile unter der Einstellung für einen fehlenden Teil (für _zeile): was Einschalten bewirkt oder wie weit das Laden ist"""
        def text(parent):
            self.teil_lbl[name] = self._label(parent, justify="left", wraplength=ui.px(272), size=9, **self._teil_stand(name))
            return self.teil_lbl[name]
        return text

    def _teil_stand(self, name):
        if name in self.teil_schlange:
            stand = self.teil_text.get(name, T("wartet …"))
            return {"text": T("PaddleOCR {stand}", stand=stand) if name == "folien" else stand, "color": ui.TEXT2}
        rest, alles = teile.fehlend(name), teile.groesse(name)
        neu, weiter = ((T("„Maximal“ lädt zuerst PaddleOCR ({menge})"), T("„Maximal“ lädt PaddleOCR weiter (noch {menge})")) if name == "folien"
                       else (T("fehlt noch, Einschalten lädt {menge}"), T("fehlt noch, Einschalten lädt weiter (noch {menge})")))
        text = T(neu, menge=teile.menge(alles)) if rest >= alles else T(weiter, menge=teile.menge(rest))
        if name in self.teil_text:                          # der Grund, warum es nicht ging
            return {"text": f"{self.teil_text[name]}\n{text}", "color": ui.TEXT2}
        return {"text": text, "color": ui.TEXT3}

    def _teil_schreiben(self, name):
        lbl = self.teil_lbl.get(name)
        if lbl is not None and lbl.winfo_exists():
            hoehe = lbl.winfo_reqheight()
            stand = self._teil_stand(name)
            lbl.config(text=stand["text"], fg=stand["color"])
            if lbl.winfo_reqheight() != hoehe:              # eine Zeile mehr oder weniger
                self._fit_gruppen()
                self._fit_minsize()

    def _genau_gewaehlt(self):
        """„Maximal“ lädt PaddleOCR, falls es noch fehlt; eine andere Wahl bricht das Laden ab"""
        if "folien" in self.fehlt:
            if self.var_genau.get() == "maximal":
                self.teile_laden(["folien"])
            else:
                self.teile_abbrechen("folien")
        self._zusatz_zeigen()

    def _zusatz_zeigen(self):
        """Formeln und Handschrift sind grau, solange die Genauigkeit nicht „Maximal“ ist (fehlende Teile lassen sich trotzdem einschalten)"""
        for name in ("formeln", "vl"):
            if name in self.zeilen and name not in self.fehlt:
                schalter, lbl = self.zeilen[name]
                an = self.var_genau.get() == "maximal"
                schalter.sperre(not an)
                lbl.config(fg=ui.TEXT if an else ui.TEXT3)

    def _teil_geschaltet(self, name):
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
                self.msgs.put(("teil", name, text))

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
        self.teil_thread = threading.Thread(target=arbeit, daemon=True)
        self.teil_thread.start()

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
            else:                                           # da: Aus dem Schalter zum Laden wird der richtige
                self._teile_pruefen()
                if name != "folien":                        # (bei „folien“ steht die Wahl schon auf „Maximal“)
                    {"formeln": self.var_formeln, "vl": self.var_vl}[name].set(True)
                self.store_settings()
                ui.ueberblenden(self, lambda: self._umbauen(ui.IS_DARK))
        self._teil_naechster()

    def _zusatz_feld(self, parent):
        f = tk.Frame(parent, bg=ui.CARD)
        tk.Entry(f, textvariable=self.var_suffix, width=7, font=ui.font(10), relief="flat", bd=0,
                 bg=ui.FIELD, fg=ui.TEXT, highlightthickness=1, highlightbackground=ui.BORDER,
                 highlightcolor=ui.ACCENT, insertbackground=ui.TEXT, selectbackground=ui.ACCENT,
                 selectforeground="#ffffff").pack(side="left", ipady=ui.px(3))
        self._label(f, ".pdf", 10, color=ui.TEXT2).pack(side="left", padx=(ui.px(3), 0))
        return f

    def _beispiel(self, parent):
        self.example_lbl = self._label(parent, "", 9, color=ui.TEXT3)
        return self.example_lbl

    def _info(self, key, card, row, text, after):
        """„ⓘ“ hinter der Beschriftung in row: Überfahren zeigt den Hilfetext, Klick klappt ihn unter `after` auf
        bzw. wieder zu. Der Zustand bleibt beim Designwechsel erhalten (self.help_open)."""
        P = ui.px
        lbl = self._label(card.body, text, 9, color=ui.TEXT2, justify="left", wraplength=P(250))

        def show(on):
            if on:
                lbl.pack(anchor="w", fill="x", pady=(0, P(10)), after=after)
            else:
                lbl.pack_forget()

        def toggle():
            self.help_open ^= {key}
            show(key in self.help_open)
            card.fit()
            self._fit_minsize()
        info = ui.Info(row, text, command=toggle)
        info.pack(side="left", padx=(P(5), 0))
        self.help_labels[key] = lbl
        self.help_infos[key] = info
        show(key in self.help_open)

    def _fit_gruppen(self):
        """Alle Gruppen so breit wie die breiteste Zeile (mindestens 300 Punkte), Hilfetexte so breit wie die
        Zeilen; die Höhe jeder Karte nach ihrem Inhalt."""
        self.update_idletasks()
        innen = max([ui.px(272)] + [g.body.winfo_reqwidth() for g in self.gruppen])
        for lbl in self.help_labels.values():
            lbl.config(wraplength=innen)
        for g in self.gruppen:
            g.configure(width=innen + 2 * g.pad)
            g.fit()

    def toggle_settings(self):
        """Einstellungen ein- bzw. ausblenden (ausgeblendet nutzt die Dateiliste die ganze Breite); gespeichert."""
        self.settings["settings_open"] = not self.settings.get("settings_open", True)
        self._show_settings()
        self.store_settings()

    def _show_settings(self):
        if self.settings.get("settings_open", True):
            self.sett.grid(row=0, column=1, sticky="n", padx=(ui.px(16), 0))
            self.sett_btn.config(kind="secondary")
        else:
            self.sett.grid_remove()
            self.sett_btn.config(kind="plain")              # ausgeblendet: nur das Symbol, blau
        self._fit_minsize()

    def _fit_minsize(self):
        """Mindestgröße so wählen, dass die Einstellungen (und ggf. die Details) nie abgeschnitten werden."""
        self.update_idletasks()
        P = ui.px
        inner = max(self.sett.winfo_reqheight() if self.settings.get("settings_open", True) else 0, P(260))
        need = self.head.winfo_reqheight() + P(30) + inner + self.foot.winfo_reqheight() + P(28)
        title = max(0, self.winfo_rooty() - self.winfo_y())             # Höhe der Titelleiste
        need = min(need, self.winfo_screenheight() - P(56) - title)    # nie größer als der Bildschirm
        self.minsize(P(880), need)
        return need

    def _fit_files_top(self):
        """Ist die Überschrift der Liste zu schmal für Titel, Umfang und Aktionen, entfällt der Umfang."""
        P = ui.px
        actions = self.list_actions.winfo_reqwidth() if self.list_actions.winfo_manager() else 0
        need = self.files_title.winfo_reqwidth() + self.count_lbl.winfo_reqwidth() + actions + P(20)
        if need > self.files_top.winfo_width() > 1:
            self.count_lbl.pack_forget()
        elif not self.count_lbl.winfo_manager():
            self.count_lbl.pack(side="left", padx=(P(8), 0), pady=(P(2), 0), after=self.files_title)

    def _fit_columns(self, event=None):
        """Spalten an die Breite anpassen: Seiten fest, der Rest teilt sich in Name und Status. Was danach nicht
        ganz in seine Spalte passt, wird mit „…“ gekürzt (der ganze Text erscheint als Hinweis)."""
        P = ui.px
        rest = max(self.tree.winfo_width() - P(64) - P(2), P(240))
        name = int(rest * 0.48)
        for c, w in (("#0", name), ("seiten", P(64)), ("status", rest - name)):
            self.tree.column(c, width=w)
        platz = (name - P(36), rest - name - P(20))
        if platz != self._platz:
            self._platz = platz
            if self._zeilen_job:
                self.after_cancel(self._zeilen_job)
            self._zeilen_job = self.after(50, self._alle_zeilen)

    def _alle_zeilen(self):
        self._zeilen_job = None
        for iid in self.items:
            if self.tree.exists(iid):
                self._zeile_texte(iid)

    def _log_scroll(self, first, last):
        """Bildlaufleiste der Details erst, wenn sie länger als ihr Feld sind. Sie bleibt dann bis zum nächsten
        Aufklappen (toggle_log): verschwände sie gleich wieder, bräche der Text anders um, und sie könnte im
        Wechsel auf- und zugehen."""
        if ((float(first) > 0.0 or float(last) < 1.0) and self.logcard.winfo_ismapped()
                and not self.log_scroll.winfo_manager()):
            self.log_scroll.pack(side="right", fill="y", before=self.text)
        self.log_scroll.set(first, last)

    def _autoscroll(self, first, last):
        """Bildlaufleiste nur zeigen, wenn die Liste länger als das Fenster ist (wie unter macOS)."""
        if float(first) <= 0.0 and float(last) >= 1.0:
            self.scroll.pack_forget()
        elif not self.scroll.winfo_ismapped():
            self.scroll.pack(side="right", fill="y", before=self.tree)
        self.scroll.set(first, last)

    def _tree_motion(self, e):
        """Ruht die Maus auf einem gekürzten Namen oder Status, zeigt ein Hinweis den ganzen Text."""
        key = (self.tree.identify_row(e.y), self.tree.identify_column(e.x))
        if key == self._tip_key:
            return
        self._tip_aus()
        self._tip_key = key
        voll = self.voll.get(key[0], ("", ""))
        self._tip_text = {"#0": voll[0], "#2": voll[1]}.get(key[1], "")
        if self._tip_text:
            self.list_tip.schedule(at=(e.x_root, e.y_root))

    def _tip_aus(self):
        self._tip_key = None
        self.list_tip.hide()

    def update_help(self):
        self.example_lbl.config(text=T("z. B. Vertrag{zusatz}.pdf", zusatz=self.var_suffix.get()))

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
        if self.running:
            return
        b = self.add_btn
        self.add_menu.tk_popup(b.winfo_rootx(), b.winfo_rooty() + b.winfo_height() + ui.px(4))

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
            if added and not self.running:
                self.reset_progress()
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
        self.items[iid] = dict(src=p, rel=rel, pages=count_pages(p), status=WAITING, result=None, words=0,
                               secs=0, exported=False, saved=None, save_failed=False, error="", detail="")
        self.tree.insert("", "end", iid=iid)
        self.set_item(iid)
        return iid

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
            self.reset_progress()
            self.tree.selection_set(neu)
            self.tree.see(neu[-1])
        self.update_buttons()

    def reset_progress(self):
        self.progress.set(0)
        self.progress.show(False)
        self.status.config(text=T("Bereit"))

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
        for iid in self.tree.selection():
            self.tree.delete(iid)
            self.items.pop(iid, None)
            self.voll.pop(iid, None)
            self.close_kontrolle(iid)
        self.update_buttons()

    def clear_list(self):
        if self.running or not self.items:
            return
        unexported = [it for it in self.items.values() if it["status"] == DONE and not it["exported"]]
        if unexported and not messagebox.askyesno(T("Alle entfernen?"), unexported_text(len(unexported))
                                                  + " " + T("Trotzdem entfernen?")):
            return
        self.tree.delete(*self.tree.get_children())
        self.items.clear()
        self.voll.clear()
        self.close_kontrolle()
        self.reset_progress()
        self.update_buttons()

    def set_item(self, iid, **fields):
        it = self.items.get(iid)
        if not it:
            return
        it.update(fields)
        status = it["status"]
        tags = ("failed",) if status == FAILED else ("muted",) if status in (WAITING, CANCELLED) else ()
        if status == RUNNING:
            self.tree.item(iid, tags=tags)
            self._ring(iid, it.get("frac", 0.0))
        else:
            ui.stoppe(self, ("ring", iid))
            self.ring_stand.pop(iid, None)
            self.ring_ziel.pop(iid, None)
            self.tree.item(iid, image=ui.icon(STATUS_ICON[status], ui.px(16)), tags=tags)
        self._zeile_texte(iid)

    def _ring(self, iid, ziel):
        """Fortschrittsring der laufenden Datei: läuft dem gemeldeten Anteil weich nach (RING_MS), nie rückwärts."""
        stand = self.ring_stand.get(iid)
        if stand is None or ziel <= stand or not self.tree.winfo_ismapped():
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
        self.tree.item(iid, image=ui.icon("run", ui.px(16), fraction=anteil))

    @staticmethod
    def status_text(it):
        """Ganzer Text der Spalte „Status“: was mit der Datei ist bzw. was dabei herauskam (das Symbol davor
        sagt schon, ob sie fertig ist). Die Liste kürzt ihn, wenn er nicht hineinpasst."""
        status = it["status"]
        if status == DONE:
            woerter = Tn(it["words"], "{n} Wort", "{n} Wörter")
            teile = [{SCHON_DURCHSUCHBAR: T("War schon durchsuchbar"), KEIN_TEXT: T("Kein Text gefunden"),
                      ACHTUNG: T("{woerter}, Achtung: siehe Details", woerter=woerter)}.get(it.get("note"), woerter)]
            if it.get("saved"):                       # automatisch neben dem Original gespeichert
                # der Name nur, wenn er vom üblichen abweicht ("… (2).pdf"); der ganze Pfad steht in den Details
                # und hinter "Gespeichertes Ergebnis im Explorer zeigen"
                name = it["saved"].name
                teile.append(T("gespeichert als {name}", name=name) if re.search(r" \(\d+\)\.pdf$", name) else T("gespeichert"))
            elif it["exported"]:
                teile.append(T("exportiert"))
            elif it.get("save_failed"):
                teile.append(T("nicht gespeichert, bitte exportieren"))
            teile.append(fmt_duration(it["secs"]))
            return " · ".join(teile)
        if status == FAILED:
            return it.get("error") or T(STATUS_TEXT[FAILED])
        return it.get("detail") or T(STATUS_TEXT[status])      # wird erkannt (mit Anteil), wartet, abgebrochen

    def _zeile_texte(self, iid):
        """Name und Status einer Zeile schreiben – mit „…“ gekürzt, wenn sie nicht ganz in ihre Spalte passen
        (Namen in der Mitte, damit Endung und Nummer sichtbar bleiben); self.voll merkt sich dann den ganzen Text."""
        it = self.items[iid]
        f = ui.font(10)
        name, status = str(it["rel"]), self.status_text(it)
        name_k = ui.kuerzen(name, f, self._platz[0], mitte=True)
        status_k = ui.kuerzen(status, f, self._platz[1])
        self.voll[iid] = (name if name_k != name else "", status if status_k != status else "")
        self.tree.item(iid, text="  " + name_k, values=(it["pages"] or "–", EINZUG + status_k))

    def _gewaehlt(self, nur_auswahl=True):
        """Die Datei, auf die sich Öffnen und Kontrollansicht beziehen: die zuletzt angeklickte der Auswahl, sonst
        die erste gewählte. nur_auswahl=False: ohne Auswahl die mit dem Fokus (Doppelklick, Strg+K)."""
        sel, focus = self.tree.selection(), self.tree.focus()
        if focus in sel:
            return focus
        return sel[0] if sel else (None if nur_auswahl else focus)

    def update_buttons(self):
        busy = self.running
        self.add_btn.config(state="disabled" if busy else "normal")
        it = self.items.get(self._gewaehlt())
        fertig = bool(it and it["status"] == DONE and it["result"])
        self.open_btn.config(state="normal" if fertig else "disabled")
        self.kontrolle_btn.config(state="normal" if fertig else "disabled")
        self.remove_btn.config(state="normal" if self.tree.selection() and not busy else "disabled")
        self.clear_btn.config(state="normal" if self.items and not busy else "disabled")
        has_done = any(it["status"] == DONE for it in self.items.values())
        self.export_btn.config(state="normal" if has_done and not busy else "disabled")
        if not busy:
            self.start_btn.config(text=T("Erkennen"), kind="primary", icon_name="play", command=self.start,
                                  state="normal" if self.items else "disabled")
        else:
            self.start_btn.config(text=T("Abbrechen"), kind="secondary", icon_name="stop", command=self.cancel,
                                  state="disabled" if self.cancel_event.is_set() else "normal")
        n = len(self.items)
        pages = sum(it["pages"] for it in self.items.values())
        self.count_lbl.config(text=f"{files_text(n)} · {Tn(pages, '{n} Seite', '{n} Seiten')}" if n else "")
        if self.items:
            self.drop.pack_forget()
            self.listbox.pack(fill="both", expand=True)
            if not self.list_actions.winfo_manager():
                self.list_actions.pack(side="right", before=self.files_title)
        else:
            self.listbox.pack_forget()
            self.list_actions.pack_forget()
            self.drop.pack(fill="both", expand=True)
        self._fit_files_top()

    def preview(self, iid=None):
        it = self.items.get(iid or self._gewaehlt(nur_auswahl=False))
        if it and it["status"] == DONE and it["result"] and it["result"].exists():
            try:
                os.startfile(it["result"])
            except OSError as e:
                messagebox.showerror(T("Vorschau"), T("Die Datei konnte nicht geöffnet werden:") + f"\n{e}")

    def context_menu(self, event):
        self._tip_aus()
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        if iid not in self.tree.selection():
            self.tree.selection_set(iid)
        self.tree.focus(iid)
        it = self.items[iid]
        m = self.ctx
        m.delete(0, "end")
        m.add_command(label=T("Ergebnis öffnen"), command=lambda: self.preview(iid),
                      state="normal" if it["status"] == DONE else "disabled")
        m.add_command(label=T("Kontrollansicht"), accelerator=T("Strg+K"), command=lambda: self.open_kontrolle(iid),
                      state="normal" if it["status"] == DONE else "disabled")
        m.add_command(label=T("Original im Explorer zeigen"),
                      command=lambda: subprocess.Popen(["explorer", "/select,", str(it["src"])]))
        if it["status"] == DONE and it.get("saved"):
            m.add_command(label=T("Gespeichertes Ergebnis im Explorer zeigen"),
                          command=lambda: subprocess.Popen(["explorer", "/select,", str(it["saved"])]))
        m.add_separator()
        m.add_command(label=T("Exportieren …"), accelerator=T("Strg+E"), command=self.export,
                      state="normal" if it["status"] == DONE and not self.running else "disabled")
        m.add_command(label=T("Entfernen"), accelerator=T("Entf"), command=self.remove_selected,
                      state="disabled" if self.running else "normal")
        m.tk_popup(event.x_root, event.y_root)

    def open_kontrolle(self, iid=None, seite=None, nur_ocr=True):
        """Kontrollansicht der gewählten fertigen Datei öffnen (Strg+K); höchstens eine ist offen."""
        if iid is None:
            iid = self._gewaehlt(nur_auswahl=False)
        it = self.items.get(iid)
        if not (it and it["status"] == DONE and it["result"] and Path(it["result"]).exists()):
            self.bell()
            return None
        self.close_kontrolle()
        self.kontrolle = Kontrollansicht(self, it["result"], str(it["rel"]), seite=seite, nur_ocr=nur_ocr)
        self.kontrolle.iid = iid
        return self.kontrolle

    def close_kontrolle(self, iid=None):
        """Offene Kontrollansicht schließen (nur die von iid, falls angegeben)."""
        k = self.kontrolle
        if k is not None and (iid is None or k.iid == iid):
            try:
                k.destroy()
            except tk.TclError:
                pass
            self.kontrolle = None

    def toggle_log(self, resize=True):
        """Details auf- und zuklappen; das Fenster wächst bzw. schrumpft dabei mit (wie unter macOS)."""
        extra = ui.px(DETAILS_HOEHE) + ui.px(12)
        show = not self.logcard.winfo_manager()
        if show:
            self.logcard.configure(height=ui.px(DETAILS_HOEHE))
            self.logcard.pack(fill="x", pady=(0, ui.px(12)), before=self.progress)
            self.log_btn.config(text=T("Details ausblenden"))
            self.log_scroll.pack_forget()                     # neu entscheiden, ob sie gebraucht wird
            self.update_idletasks()
            self.text.see("end")
            self._log_scroll(*self.text.yview())
        else:
            self.logcard.pack_forget()
            self.log_btn.config(text=T("Details anzeigen"))
        if resize and self.state() == "normal":
            w, h = self.winfo_width(), self.winfo_height()
            h = h + extra if show else h - extra
            bottom = self.winfo_screenheight() - ui.px(56)                 # Platz für die Taskleiste lassen
            title = self.winfo_rooty() - self.winfo_y()                     # Höhe der Titelleiste
            h = min(h, bottom - title)
            y = min(self.winfo_y(), bottom - title - h)                     # nach oben rücken statt abschneiden
            self.minsize(ui.px(880), 1)
            self.geometry(f"{w}x{h}+{self.winfo_x()}+{max(0, y)}")
        self._fit_minsize()

    # ------------------------------------------------------------------ Hell / Dunkel
    def set_design(self):
        """Design gewählt (Auto, Hell, Dunkel): merken und, wenn sich das Aussehen dadurch ändert, umbauen."""
        self.settings["dark"] = {"hell": False, "dunkel": True}.get(self.var_design.get())   # Auto: None
        self.store_settings()
        dark = ui.system_dark() if self.settings["dark"] is None else self.settings["dark"]
        if dark != ui.IS_DARK:              # erst, wenn der Knopf zur Wahl geglitten ist (er verschwindet beim Umbau)
            self.after(ui.Segmented.MS + 30, lambda: self.apply_theme(dark))

    def set_sprache(self):
        """Sprache gewählt (Auto, Deutsch, English): merken und das Fenster in ihr neu aufbauen"""
        self.settings["sprache"] = self.var_sprache.get()
        self.store_settings()
        vorher = sprache.aktiv()
        sprache.waehle(self.settings["sprache"])
        if sprache.aktiv() != vorher:
            if not self.running:
                self.status.config(text=T("Bereit"))
            self.after(ui.Segmented.MS + 30, lambda: ui.ueberblenden(self, lambda: self._umbauen(ui.IS_DARK)))

    def apply_theme(self, dark):
        """Design wechseln – hinter einem Bild des alten Fensters, das danach weich ausblendet (ui.ueberblenden), statt
        sichtbar ab- und aufzubauen."""
        dark = bool(dark)
        if dark != ui.IS_DARK:
            ui.ueberblenden(self, lambda: self._umbauen(dark))

    def _umbauen(self, dark):
        """Palette tauschen und die Oberfläche neu aufbauen. Liste, Fortschritt, Protokoll, Meldung und eine laufende
        Erkennung bleiben dabei erhalten (der Arbeits-Thread berührt keine Widgets)."""
        keep = dict(log=self.text.get("1.0", "end-1c"), log_shown=bool(self.logcard.winfo_manager()),
                    progress=(self.progress.value, self.progress.maximum),
                    progress_shown=self.progress.visible and self.running,      # nach dem Lauf: gleich aus
                    status=self.status.cget("text"),
                    selection=self.tree.selection(), focus=self.tree.focus(), top=self.tree.yview()[0])
        k = self.kontrolle                        # offene Kontrollansicht im neuen Design wieder öffnen
        keep["kontrolle"] = ((k.iid, k.seite, bool(k.var_nur.get()), k.geometry())
                             if k is not None and k.winfo_exists() else None)
        keep["meldung"] = self.meldung.zustand()
        self.close_kontrolle()
        ui.set_theme(dark)
        self.configure(bg=ui.BG)
        for w in self.winfo_children():
            if not getattr(w, "bleibt", False):        # Deckblatt der Überblendung
                w.destroy()
        self._style()
        self._build()                                  # (zeichnet auch „Gerade in Arbeit“ wieder)
        for zeile in keep["log"].splitlines(keepends=True):
            self._log_add(zeile)
        if keep["log_shown"]:
            self.toggle_log(resize=False)
        self.progress.set(*keep["progress"], sofort=True)
        self.progress.show(keep["progress_shown"])
        self.status.config(text=keep["status"])
        for iid in self.items:
            self.tree.insert("", "end", iid=iid)
            self.set_item(iid)
        self.tree.selection_set([i for i in keep["selection"] if i in self.items])
        if keep["focus"] in self.items:
            self.tree.focus(keep["focus"])
        self.update_buttons()
        self.update_idletasks()
        self.tree.yview_moveto(keep["top"])
        if keep["meldung"]:
            self.meldung.zeige(*keep["meldung"], sofort=True)
        ui.nach(self, 200, lambda: ui.titlebar(self))  # Titelleiste mitten in der Überblendung umfärben, nicht davor
        if keep["kontrolle"]:
            iid, seite, nur, geometry = keep["kontrolle"]
            if self.open_kontrolle(iid, seite=seite, nur_ocr=nur):
                self.kontrolle.geometry(geometry)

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
                    self.teil_text[val[0]] = val[1]
                    self._teil_schreiben(val[0])
            elif kind == "teil_ende":
                self._teil_fertig(*val)
            elif kind == "progress":
                done, total, eta = val
                self.progress.set(done, max(total, 1))
                self.progress_text = Tn(total, "{prozent} von {n} Seite", "{prozent} von {n} Seiten", prozent=prozent(done / max(total, 1)))
                if eta:
                    self.progress_text += " · " + T("noch etwa {zeit}", zeit=fmt_duration(eta))
                self.update_status()
            elif kind == "done":
                self.running = False
                self.progress.show(False, verzoegert=900)     # erst voll stehen lassen, dann ausblenden
                self.update_buttons()
                self.status.config(text=val[0])
                self.bell()
                if val[1]:
                    self._melde_fertig(val[1])
        self.after(100, self.drain)

    def _melde_fertig(self, r):
        """Zusammenfassung eines Laufs als Meldung unten in der Liste statt eines Dialogs, den man wegklicken müsste
        (die Statuszeile behält sie): mit „Kontrollansicht“ und „Ordner öffnen“ bzw. „Exportieren“. Fehler und nicht
        Gespeichertes bleiben stehen, bis man die Meldung schließt; sonst verschwindet sie nach einer Weile."""
        erste = r["erste"] if r["erste"] in self.items else None
        kontrolle = [(T("Kontrollansicht"), lambda: self.open_kontrolle(erste))] if erste else []
        if r["failed"]:
            text = T("{ok} von {n} erkannt", ok=r["ok"], n=r["n"]) + " · " + T("{dateien} mit Fehler", dateien=files_text(r["failed"]))
            aktionen, dauer = [(T("Details"), self._details_zeigen)] + kontrolle, None
        elif r["unsaved"]:
            text = T("{dateien} nicht neben dem Original gespeichert, bitte exportieren", dateien=files_text(len(r["unsaved"])))
            aktionen, dauer = [(T("Exportieren"), self.export)] + kontrolle, None
        else:
            text = T("{ok} von {n} erkannt in {zeit}", ok=r["ok"], n=r["n"], zeit=r["elapsed"])
            if r["gespeichert"]:
                text += " · " + T("neben dem Original gespeichert" if r["ok"] == 1 else "neben den Originalen gespeichert")
                aktionen = kontrolle + [(T("Ordner öffnen"), lambda: self._im_explorer(r["gespeichert"][0]))]
            else:
                aktionen = kontrolle + [(T("Exportieren"), self.export)]
            dauer = 12000
        self.meldung.zeige(text, aktionen=aktionen, dauer=dauer)

    def _details_zeigen(self):
        if not self.logcard.winfo_manager():
            self.toggle_log()

    @staticmethod
    def _im_explorer(pfad):
        subprocess.Popen(["explorer", "/select,", str(pfad)])
    def show_activity(self, name, aktiv):
        """Was gerade bearbeitet wird – in den Details („Gerade in Arbeit“, „Grafikkarte liest“) und kurz in der
        Statuszeile. aktiv: [engine.Arbeit, …]; leer: nichts mehr in Arbeit."""
        self.activity, self.activity_name = list(aktiv), name
        self._details_zeichnen()
        self.update_status()

    def _details_zeichnen(self):
        """Details aus self.activity zeichnen (auch nach dem Designwechsel)."""
        self.arbeit.zeige(self.activity)
        gpu = any(a.ort == "gpu" for a in self.activity)
        if gpu and not self.gpu_lbl.winfo_manager():
            self.gpu_lbl.pack(side="right")
        elif not gpu and self.gpu_lbl.winfo_manager():
            self.gpu_lbl.pack_forget()

    def update_status(self):
        if not self.running:
            return
        text = self.progress_text
        if self.activity:
            a = next((x for x in self.activity if x.ort == "gpu"), None) or \
                next((x for x in self.activity if x.ort != "warten"), self.activity[0])
            more = len(self.activity) - 1
            text += " · " + T("Seite {seite}: {tut}", seite=a.seite, tut=a.text) + (" " + T("(+{n} weitere)", n=more) if more else "")
        self.status.config(text=text)

    def cancel(self):
        self.cancel_event.set()
        self.start_btn.config(state="disabled")
        self.progress_text = T("Wird abgebrochen …")
        self.activity = []
        self.status.config(text=self.progress_text)

    def start(self):
        if self.running:
            return
        todo = [iid for iid, it in self.items.items() if it["status"] != DONE]
        if not todo:
            if not self.items:
                messagebox.showwarning(T("Keine Dateien"), T("Bitte zuerst PDF-Dateien hinzufügen."))
            elif messagebox.askyesno(T("Erneut erkennen?"), T("Alle Dateien sind bereits fertig. Noch einmal erkennen?")):
                todo = list(self.items)
            if not todo:
                return
        problems = self.check_setup()
        if problems:
            messagebox.showerror(T("Installation unvollständig"), "\n".join(problems))
            return
        self.store_settings()
        self.meldung.verberge()
        for iid in todo:
            self.close_kontrolle(iid)                    # das Ergebnis wird neu geschrieben
            self.set_item(iid, status=WAITING, error="", detail="", exported=False, saved=None, save_failed=False)
        self.cancel_event.clear()
        self.running = True
        self.progress.set(0, 1)
        self.progress.show(True)
        self.update_buttons()
        genau = self.var_genau.get()
        opts = dict(fast=genau == "schnell", auto_rotate=bool(self.var_rotate.get()),
                    folien=genau == "maximal" and self.folien_ok, fraktur=self.var_fraktur.get(),
                    formeln=bool(self.var_formeln.get()), vl=bool(self.var_vl.get()))
        save = (self.var_suffix.get() or "_OCR") if self.var_auto_save.get() else None
        threading.Thread(target=self.worker, args=(todo, opts, save), daemon=True).start()

    def _aufraeumen(self):
        """Pythons Speicherbereinigung läuft nur hier, im Thread des Fensters. Von selbst liefe sie in dem Thread, der gerade etwas
        anlegt – räumt sie in einem Arbeits-Thread alte Tk-Variablen ab (nach einem Designwechsel etwa), fragt sie dafür den
        Thread des Fensters; wartet der gerade auf den Arbeits-Thread (Start der Erkennung, eine gemeinsame Sperre), steht das
        Programm (so gesehen im Fenstertest am 2026-12-23). Kostet etwa 12 ms."""
        gc.collect()
        self.after(self.AUFRAEUMEN, self._aufraeumen)

    def worker(self, todo, opts, save=None):
        """Erkennung im Hintergrund. save: Zusatz für das automatische Speichern neben dem Original (None: aus)."""
        total = sum(self.items[i]["pages"] or 1 for i in todo)
        done_before, ok, failed = 0, 0, 0
        saved_n, unsaved, gespeichert, fertige = 0, [], [], []
        t0 = time.perf_counter()
        self.msgs.put(("progress", 0, total, None))
        # Die Lesedienste (PaddleOCR, Formeln, PaddleOCR-VL) bleiben für alle Dateien des Laufs geladen
        with engine.Lesesitzung() as sitzung:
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

                def activity(aktiv, name=str(it["rel"])):
                    self.msgs.put(("aktiv", name, aktiv))

                try:
                    warnings = []

                    def file_log(msg, warnings=warnings):
                        if "ACHTUNG" in msg or "WARNING" in msg:
                            warnings.append(msg)
                        self.log(msg)
                    pages, words = engine.process_pdf(it["src"], dst, log=file_log, progress=progress,
                                                      activity=activity, cancel=self.cancel_event.is_set,
                                                      sitzung=sitzung, **opts)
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
                    text = {SCHON_DURCHSUCHBAR: T("War schon durchsuchbar"), KEIN_TEXT: T("Kein Text gefunden")}.get(note)
                    self.log("  " + (T("✔ {text} ({zeit})", text=text, zeit=fmt_duration(secs)) if text else
                                     T("✔ {woerter} erkannt ({zeit})", woerter=wort_zahl(words), zeit=fmt_duration(secs))) + "\n")
                    if saved is not None:
                        saved_n += 1
                        gespeichert.append(saved)
                        self.log("  " + T("Gespeichert neben dem Original: {pfad}", pfad=saved) + "\n")
                    elif save_error:
                        unsaved.append(str(it["rel"]))
                        self.log("  " + T("! Konnte nicht neben dem Original gespeichert werden ({grund}). Mit „Exportieren“ an einem anderen Ort "
                                          "speichern.", grund=save_error) + "\n")
                    ok += 1
                    fertige.append(iid)
                except engine.OcrError as e:
                    cancelled = self.cancel_event.is_set()
                    self.msgs.put(("item", iid, dict(status=CANCELLED if cancelled else FAILED, detail="",
                                                     error="" if cancelled else str(e))))
                    self.log(f"  ✘ {e}\n")
                    failed += 0 if cancelled else 1
                except Exception as e:                       # unerwartet: Details ins Protokoll
                    self.msgs.put(("item", iid, dict(status=FAILED, detail="", error=str(e))))
                    self.log("  " + T("✘ Fehler: {fehler}", fehler=e) + f"\n{traceback.format_exc()}\n")
                    failed += 1
                done_before += n
                self.msgs.put(("aktiv", "", []))
                self.msgs.put(("progress", done_before, total, None))
        elapsed = fmt_duration(time.perf_counter() - t0)
        saved_text = ""
        if saved_n:
            saved_text += " · " + T("{n} neben dem Original gespeichert", n=saved_n)
        if unsaved:
            saved_text += " · " + T("{n} nicht neben dem Original gespeichert, „Exportieren“ ist möglich", n=len(unsaved))
        if self.cancel_event.is_set():
            self.msgs.put(("done", T("Abgebrochen · {ok} fertig", ok=ok) + saved_text, None))
            return
        bericht = dict(ok=ok, n=len(todo), failed=failed, elapsed=elapsed, unsaved=unsaved, gespeichert=gespeichert,
                       erste=fertige[0] if fertige else None)          # für die Meldung (_melde_fertig)
        self.msgs.put(("done", T("Fertig · {ok} von {n} erkannt in {zeit}", ok=ok, n=len(todo), zeit=elapsed) + saved_text, bericht))

    # ------------------------------------------------------------------ Export
    def export(self):
        if self.running:
            return
        sel = [i for i in self.tree.selection() if self.items[i]["status"] == DONE]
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
        self.status.config(text=T("{dateien} gespeichert in „{ordner}“", dateien=files_text(len(targets)), ordner=folder.name or folder))
        if self.var_open.get():
            try:
                os.startfile(folder)
            except OSError:
                pass
        else:                                   # kurze Meldung unten in der Liste statt eines Dialogs
            self.meldung.zeige(T("{dateien} gespeichert in „{ordner}“", dateien=files_text(len(targets)), ordner="{name}"), name=folder.name or str(folder),
                               aktionen=[(T("Ordner öffnen"), lambda: self._ordner_oeffnen(folder))])

    @staticmethod
    def _ordner_oeffnen(folder):
        try:
            os.startfile(folder)
        except OSError:
            pass

    # ------------------------------------------------------------------ Beenden
    def store_settings(self):
        genau = self.var_genau.get()
        if self.folien_ok or genau != "normal":           # solange PaddleOCR fehlt, eine frühere Wahl „Maximal“ behalten
            self.settings["genauigkeit"] = genau
        self.settings.update(nachladen=list(self.teil_schlange), auto_rotate=bool(self.var_rotate.get()),
                             open_folder=bool(self.var_open.get()), suffix=self.var_suffix.get() or "_OCR",
                             auto_save=bool(self.var_auto_save.get()), geometry=self.geometry())
        if self.formeln_ok:                 # ohne den Teil die frühere Wahl nicht überschreiben
            self.settings["formeln"] = bool(self.var_formeln.get())
        if self.vl_ok:
            self.settings["vl"] = bool(self.var_vl.get())
        if engine.FRAKTUR_LANG:             # ohne Fraktur-Modell ebenso
            self.settings["fraktur"] = self.var_fraktur.get()
        save_settings(self.settings)

    def on_close(self):
        if self.running and not messagebox.askyesno(T("Beenden?"), T("Die Texterkennung läuft noch. Trotzdem beenden?")):
            return
        unexported = [it for it in self.items.values() if it["status"] == DONE and not it["exported"]]
        if unexported and not messagebox.askyesno(
                T("Beenden?"), unexported_text(len(unexported)) + " " + T("Trotzdem beenden?")):
            return
        if self.teil_aktiv and not messagebox.askyesno(
                T("Beenden?"), T("„{name}“ wird noch geladen. Trotzdem beenden?\n\nBeim nächsten Mal geht es dort weiter, wo es aufgehört hat.",
                                 name=T(teile.NAMEN[self.teil_aktiv]))):
            return
        self.cancel_event.set()
        self.teil_abbruch.set()
        if self.teil_thread:
            self.teil_thread.join(3)                        # er beendet auch den Paketinstaller
        self.store_settings()                               # merkt sich auch, was noch zu laden ist
        self.destroy()


class Kontrollansicht(tk.Toplevel):
    """Kontrollansicht einer fertigen Datei: eine Seite der Ergebnis-PDF, jedes Wort der unsichtbaren OCR-Ebene
    dünn umrandet (Text des PDFs selbst nicht). Aufbau wie das Hauptfenster: oben Titel und Dateiname, rechts die
    Wahl „Seiten mit Text | Alle Seiten“; darunter links die Seite (Seitenzahl und Blättern darüber), rechts der
    erkannte Text der Seite in Lesereihenfolge (markier- und kopierbar, „Kopieren“ nimmt ihn ganz); unten die
    Statuszeile, in der die Maus über einem Wort seinen Text zeigt. Blättern mit den Knöpfen, den Pfeiltasten,
    Bild↑/Bild↓, Pos1/Ende; „Seiten mit Text“ überspringt die übrigen Seiten.
    Im Speicher liegt immer nur die gerade gezeigte Seite (die PDF wird für jeden Zugriff kurz geöffnet, damit
    sie nicht gesperrt bleibt, falls das Ergebnis neu geschrieben wird)."""

    HINWEIS = "Maus über ein umrandetes Wort zeigt seinen Text, die Pfeiltasten blättern."
    OHNE_TEXT = "Diese Datei enthält keinen erkannten Text. Ihr Text stammt aus dem PDF selbst."

    def __init__(self, app, pdf, name, seite=None, nur_ocr=True):
        super().__init__(app, bg=ui.BG)
        P = ui.px
        self.app, self.pdf, self.iid, self.name = app, Path(pdf), None, name
        self.title(T("Kontrollansicht: {name}", name=name))
        self.geometry(f"{P(1040)}x{P(760)}")
        self.minsize(P(860), P(480))
        self.var_nur = tk.BooleanVar(value=nur_ocr)
        with pymupdf.open(self.pdf) as doc:
            self.n = len(doc)
        self.zahl = {}                  # Seite -> Anzahl OCR-Wörter (nur Zahlen, keine Seiteninhalte)
        self.seite, self.woerter, self.boxen = 0, [], []
        self.bild, self._job, self._hover, self.hinweis = None, None, None, T(self.HINWEIS)
        self._name_tip = ""             # der ganze Dateiname, solange er gekürzt angezeigt wird
        self._build(name)
        if seite is None or not 0 <= seite < self.n:
            seite = self._nachbar(1, von=-1) if nur_ocr else 0
            if seite is None:           # nirgends erkannter Text: alle Seiten zeigen
                self.var_nur.set(False)
                seite = 0
                self.hinweis = T(self.OHNE_TEXT)
        elif nur_ocr and not self._anzahl_seite(seite):
            self.var_nur.set(False)
        for seq, richtung in (("<Left>", -1), ("<Up>", -1), ("<Prior>", -1),
                              ("<Right>", 1), ("<Down>", 1), ("<Next>", 1)):
            self.bind(seq, lambda e, r=richtung: self._taste(e, lambda: self.blaettern(r)))
        self.bind("<Home>", lambda e: self._taste(e, lambda: self._springe(self._nachbar(1, von=-1))))
        self.bind("<End>", lambda e: self._taste(e, lambda: self._springe(self._nachbar(-1, von=self.n))))
        self.bind("<Escape>", lambda e: self.close())
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.zeige(seite)
        ui.titlebar(self)
        self.focus_set()

    def _build(self, name):
        P = ui.px
        # Kopfzeile: Titel und Dateiname links, welche Seiten gezeigt werden rechts -------------------------
        head = tk.Frame(self, bg=ui.BG)
        head.pack(fill="x", padx=P(24), pady=(P(16), P(14)))
        actions = tk.Frame(head, bg=ui.BG)
        actions.pack(side="right")              # zuerst einpacken: ein langer Dateiname wird gekürzt, statt sie
        filt = ui.Segmented(actions, [(True, T("Seiten mit Text")), (False, T("Alle Seiten"))], self.var_nur,
                            bg=ui.BG, command=self._filter_geaendert, pad=22)     # zu verdrängen
        filt.pack(side="left")
        ui.Tip(filt, T("„Seiten mit Text“ überspringt beim Blättern die Seiten ohne erkannten Text"))
        titles = tk.Frame(head, bg=ui.BG)
        titles.pack(side="left", fill="x", expand=True)
        tk.Label(titles, text=T("Kontrollansicht"), font=ui.font(18, "bold", True), fg=ui.TEXT,
                 bg=ui.BG).pack(anchor="w")
        self.name_lbl = tk.Label(titles, text=name, font=ui.font(9), fg=ui.TEXT2, bg=ui.BG, anchor="w")
        self.name_lbl.pack(fill="x")
        ui.Tip(self.name_lbl, lambda: self._name_tip)
        titles.bind("<Configure>", lambda e: self._name_kuerzen(e.width))

        # Statuszeile (vor dem Inhalt einpacken, damit sie beim Verkleinern sichtbar bleibt) -----------------
        self.status = tk.Label(self, text=self.hinweis, font=ui.font(9), fg=ui.TEXT2, bg=ui.BG, anchor="w")
        self.status.pack(side="bottom", fill="x", padx=P(24), pady=(P(10), P(16)))

        # Inhalt: die Seite (links) und ihr erkannter Text (rechts), je eine Karte mit Überschrift ------------
        body = tk.Frame(self, bg=ui.BG)
        body.pack(fill="both", expand=True, padx=P(24))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(1, weight=1)
        top = self._kopf(body, 0)
        self.next_btn = ui.Button(top, T("Weiter ›"), lambda: self.blaettern(1))
        self.next_btn.pack(side="right")
        ui.Tip(self.next_btn, T("Nächste Seite (→ oder Bild↓; Ende: letzte)"))
        self.prev_btn = ui.Button(top, T("‹ Zurück"), lambda: self.blaettern(-1))
        self.prev_btn.pack(side="right", padx=(0, P(8)))
        ui.Tip(self.prev_btn, T("Vorige Seite (← oder Bild↑; Pos1: erste)"))
        self.seite_lbl = tk.Label(top, text="", font=ui.font(11, "bold", True), fg=ui.TEXT, bg=ui.BG)
        self.seite_lbl.pack(side="left", padx=(P(2), 0))
        blatt = ui.Card(body, pad=10)
        blatt.grid(row=1, column=0, sticky="nsew")
        self.canvas = tk.Canvas(blatt.body, bg=ui.CARD, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self._groesse)
        self.canvas.bind("<Motion>", self._maus)
        self.canvas.bind("<Leave>", lambda e: self._markiere(None))
        self.canvas.bind("<Button-1>", lambda e: self.focus_set())

        top = self._kopf(body, 1)
        self.copy_btn = ui.Button(top, T("Kopieren"), self.kopieren, kind="plain", size=9)
        self.copy_btn.pack(side="right")
        ui.Tip(self.copy_btn, T("Den ganzen erkannten Text dieser Seite kopieren. Einzelne Stellen markieren und mit Strg+C kopieren."))
        tk.Label(top, text=T("Erkannter Text"), font=ui.font(11, "bold", True), fg=ui.TEXT,
                 bg=ui.BG).pack(side="left", padx=(P(2), 0))
        self.wort_lbl = tk.Label(top, text="", font=ui.font(9), fg=ui.TEXT2, bg=ui.BG)
        self.wort_lbl.pack(side="left", padx=(P(8), 0), pady=(P(2), 0))
        card = ui.Card(body, pad=14)
        card.configure(width=P(310))
        card.grid(row=1, column=1, sticky="nsew", padx=(P(16), 0))
        self.scroll = ttk.Scrollbar(card.body, orient="vertical", style="Mac.Vertical.TScrollbar")
        self.text = tk.Text(card.body, wrap="word", font=ui.font(10), relief="flat", bd=0, bg=ui.CARD, fg=ui.TEXT,
                            highlightthickness=0, width=1, height=1, spacing1=ui.px(1), insertbackground=ui.TEXT,
                            selectbackground=ui.SELECT, selectforeground=ui.TEXT, inactiveselectbackground=ui.SELECT,
                            yscrollcommand=self._text_scroll)
        self.scroll.configure(command=self.text.yview)
        self.text.pack(side="left", fill="both", expand=True)
        # schreibgeschützt, aber markier- und kopierbar (ein gesperrtes Textfeld bekommt sonst keinen Fokus)
        self.text.bind("<Button-1>", lambda e: self.text.focus_set(), add="+")
        self.text.bind("<Control-a>", lambda e: (self.text.tag_add("sel", "1.0", "end-1c"), "break")[1])

    def _kopf(self, body, spalte):
        """Überschriftzeile über einer der beiden Karten; beide gleich hoch, damit die Karten bündig beginnen."""
        P = ui.px
        top = tk.Frame(body, bg=ui.BG)
        top.grid(row=0, column=spalte, sticky="ew", padx=(P(16) if spalte else 0, 0), pady=(0, P(6)))
        tk.Frame(top, width=1, height=P(30), bg=ui.BG).pack(side="left")
        return top

    def _name_kuerzen(self, platz):
        """Zu langen Dateinamen in der Mitte mit „…“ kürzen (die Endung bleibt); der ganze steht im Hinweis."""
        text = ui.kuerzen(self.name, ui.font(9), platz - ui.px(4), mitte=True)
        self._name_tip = self.name if text != self.name else ""
        if self.name_lbl.cget("text") != text:
            self.name_lbl.config(text=text)

    def _text_scroll(self, first, last):
        """Bildlaufleiste des Textes erst, wenn er länger als sein Feld ist. Ob sie wieder gehen kann, entscheidet
        _scroll_neu bei jeder Seite und Größenänderung – nicht mitten im Umbruch, sonst ginge sie womöglich im
        Wechsel auf und zu."""
        if ((float(first) > 0.0 or float(last) < 1.0) and self.text.winfo_ismapped()
                and not self.scroll.winfo_manager()):
            self.scroll.pack(side="right", fill="y", before=self.text)
        self.scroll.set(first, last)

    def _scroll_neu(self):
        if self.scroll.winfo_manager():
            self.scroll.pack_forget()
            self.update_idletasks()
        self._text_scroll(*self.text.yview())

    def kopieren(self):
        """Den ganzen erkannten Text der Seite (in Lesereihenfolge) in die Zwischenablage legen."""
        if not self.woerter:
            self.bell()
            return
        self.clipboard_clear()
        self.clipboard_append(lesetext(self.woerter))
        self.status.config(text=T("Erkannter Text von Seite {seite} kopiert.", seite=self.seite + 1), fg=ui.TEXT2)

    # ---------------------------------------------------------------- Seiten
    def _anzahl(self, doc, s):
        if s not in self.zahl:
            self.zahl[s] = len(ocr_woerter(doc[s]))
        return self.zahl[s]

    def _anzahl_seite(self, s):
        with pymupdf.open(self.pdf) as doc:
            return self._anzahl(doc, s)

    def _nachbar(self, richtung, von=None):
        """Nächste zu zeigende Seite in richtung (±1) ab von (Vorgabe: aktuelle Seite); None: keine mehr."""
        s = (self.seite if von is None else von) + richtung
        with pymupdf.open(self.pdf) as doc:
            while 0 <= s < self.n:
                if not self.var_nur.get() or self._anzahl(doc, s):
                    return s
                s += richtung
        return None

    def _taste(self, e, fn):
        if e.widget is not self.text:                 # im Textfeld bewegen die Tasten die Einfügemarke
            fn()

    def _springe(self, s):
        if s is None:
            self.bell()
        elif s != self.seite:
            self.zeige(s)

    def blaettern(self, richtung):
        self._springe(self._nachbar(richtung))

    def _filter_geaendert(self):
        if self.var_nur.get() and not self._anzahl_seite(self.seite):
            s = self._nachbar(1)
            s = s if s is not None else self._nachbar(-1)
            if s is None:
                self.var_nur.set(False)
                self.hinweis = T(self.OHNE_TEXT)
                self.status.config(text=self.hinweis, fg=ui.TEXT2)
            else:
                self.zeige(s)
                return
        self._knoepfe()

    def _knoepfe(self):
        self.prev_btn.config(state="normal" if self._nachbar(-1) is not None else "disabled")
        self.next_btn.config(state="normal" if self._nachbar(1) is not None else "disabled")

    def zeige(self, s):
        """Seite s (ab 0) zeigen: Wörter der OCR-Ebene lesen, Text rechts füllen, Seite zeichnen."""
        self.seite = s
        with pymupdf.open(self.pdf) as doc:
            self.woerter = ocr_woerter(doc[s])
        self.zahl[s] = len(self.woerter)
        self.seite_lbl.config(text=T("Seite {seite} von {n}", seite=s + 1, n=self.n))
        self.wort_lbl.config(text=wort_zahl(len(self.woerter)))
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", lesetext(self.woerter) if self.woerter else
                         T("Auf dieser Seite gibt es keinen erkannten Text."))
        self.text.config(state="disabled", fg=ui.TEXT if self.woerter else ui.TEXT3)
        self.copy_btn.config(state="normal" if self.woerter else "disabled")
        self.status.config(text=self.hinweis, fg=ui.TEXT2)
        self._knoepfe()
        self._render()
        self._scroll_neu()

    # ---------------------------------------------------------------- Zeichnen
    def _groesse(self, e=None):
        if self._job:                                 # erst neu zeichnen, wenn die Größe eine Weile steht
            self.after_cancel(self._job)
        self._job = self.after(150, self._neu_zeichnen)

    def _neu_zeichnen(self):
        self._render()
        self._scroll_neu()                            # das Textfeld ist mit dem Fenster höher oder flacher

    def _render(self):
        self._job = None
        c = self.canvas
        cw, ch = c.winfo_width(), c.winfo_height()
        if cw < 40 or ch < 40:
            return
        m = ui.px(4)                                  # die Karte bringt ihren Rand schon mit
        with pymupdf.open(self.pdf) as doc:
            page = doc[self.seite]
            zoom = max(0.05, min((cw - 2 * m) / page.rect.width, (ch - 2 * m) / page.rect.height))
            # auf ganze Pixel: eine nur zum Teil bedeckte letzte Zeile wäre unter dunklen Folien ein heller Strich
            bw, bh = max(1, int(page.rect.width * zoom)), max(1, int(page.rect.height * zoom))
            mat = pymupdf.Matrix((bw - 0.01) / page.rect.width, (bh - 0.01) / page.rect.height)
            png = page.get_pixmap(matrix=mat, alpha=False).tobytes("png")
            dreh = page.rotation_matrix * mat         # Wortboxen ohne Drehung -> gedrehte, skalierte Seite
        self.bild = tk.PhotoImage(data=base64.b64encode(png).decode("ascii"))   # ersetzt die vorige Seite
        w, h = self.bild.width(), self.bild.height()
        x0, y0 = (cw - w) // 2, (ch - h) // 2
        c.delete("all")
        c.create_rectangle(x0 - 1, y0 - 1, x0 + w, y0 + h, outline=ui.BORDER)
        c.create_image(x0, y0, anchor="nw", image=self.bild)
        self.boxen, self._hover = [], None
        for wort, rect in self.woerter:
            b = pymupdf.Rect(rect) * dreh
            b.normalize()
            box = (x0 + b.x0, y0 + b.y0, x0 + b.x1, y0 + b.y1)
            item = c.create_rectangle(*box, outline=ui.ACCENT, width=1, tags=("wort",))
            self.boxen.append((box, wort, item))

    def _maus(self, e):
        treffer, flaeche = None, None
        for i, ((x0, y0, x1, y1), _, _) in enumerate(self.boxen):
            if x0 - 1 <= e.x <= x1 + 1 and y0 - 1 <= e.y <= y1 + 1:
                f = (x1 - x0) * (y1 - y0)
                if flaeche is None or f < flaeche:  # bei überlappenden Boxen die kleinste
                    treffer, flaeche = i, f
        self._markiere(treffer)

    def _markiere(self, i):
        if i == self._hover:
            return
        if self._hover is not None and self._hover < len(self.boxen):
            self.canvas.itemconfigure(self.boxen[self._hover][2], outline=ui.ACCENT, width=1)
        self._hover = i
        if i is None:
            self.status.config(text=self.hinweis, fg=ui.TEXT2)
            return
        _, wort, item = self.boxen[i]
        self.canvas.itemconfigure(item, outline=ui.ORANGE, width=2)
        self.canvas.tag_raise(item)
        self.status.config(text=T("Wort {i} von {n}: „{wort}“", i=i + 1, n=len(self.boxen), wort=wort), fg=ui.TEXT)

    def close(self):
        if self.app.kontrolle is self:
            self.app.kontrolle = None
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
    app.mainloop()


if __name__ == "__main__":
    main()
