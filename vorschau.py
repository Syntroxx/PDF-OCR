"""Dokumentansicht im Hauptfenster: die gewählte PDF zum Durchrollen, bei einem Ergebnis mit den erkannten Wörtern."""

import bisect
import contextlib
import math
import time
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pymupdf
from PIL import Image, ImageTk

import oberflaeche as ui
from sprache import T, Tn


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
    """„keine Wörter“, „1 Wort“, „1.234 Wörter“"""
    return Tn(n, "{n} Wort", "{n} Wörter") if n else T("keine Wörter")


BLAU = "#4a90d9"                        # Rahmen um die Wörter: liegen auf weißem Papier, deshalb in beiden Designs gleich


def _bgr(farbe):
    return tuple(int(farbe[i:i + 2], 16) for i in (5, 3, 1))


def _als_bgr(pix):
    zeilen = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.stride)[:, :pix.width * 3]
    return cv2.cvtColor(zeilen.reshape(pix.height, pix.width, 3), cv2.COLOR_RGB2BGR)


def _kleiner(vorlage, pixel):
    """Eine Vorlage zum Strecken ((Bereich der Seite, Pixel je Punkt, [Bild, halb so groß, …])) auf höchstens so viele Pixel bringen"""
    bereich, f, stufen = vorlage
    zuviel = stufen[0].shape[0] * stufen[0].shape[1] / pixel
    if zuviel <= 1:
        return vorlage
    return bereich, f, [cv2.resize(stufen[0], None, fx=zuviel ** -0.5, fy=zuviel ** -0.5, interpolation=cv2.INTER_AREA)]


class Vorschau(tk.Frame):
    """Alle Seiten der gewählten PDF untereinander; gezeichnet ist nur, was gerade zu sehen ist, und ein wenig darüber und darunter.
    Bei einem Ergebnis umrandet „Wörter“ jedes erkannte Wort, und die Maus darüber zeigt, was gelesen wurde. „Text“ zeigt daneben den
    erkannten Text der Seite, zum Markieren und Kopieren. einst: Wörterbuch mit „zoom“ („breite“: so breit wie das Fenster, kleine Seiten aber
    nicht riesig; „fenster“: genau so breit; „seite“: ganze Seite; oder Prozent), „woerter“ und „text“; es gehört dem Aufrufer, der es
    speichert. oeffnen(): das Ergebnis im PDF-Programm öffnen.

    Zoomen: Solange sich die Größe ändert, wird gestreckt, was schon gezeichnet ist (_bild_aus, wenige Millisekunden je Bild), und direkt auf das
    Fenster gemalt. Erst wenn sie steht, werden die Seiten angeordnet und wieder scharf gezeichnet; bis dahin deckt sie das gestreckte Bild ab."""

    ABSTAND = 16                            # Rand um die Seiten und Lücke dazwischen (Punkte)
    STUFEN = (25, 33, 50, 67, 75, 90, 100, 125, 150, 175, 200, 250, 300, 400)              # Zoom in Prozent
    RASTE = 1.2                             # Faktor je Raste des Mausrads
    TRAEGE = 0.05                           # So träge folgt der Zoom seinem Ziel (Zeitkonstante in Sekunden)
    RUHE_MS = 140                           # So lange nach der letzten Zoombewegung wird scharf gezeichnet
    BREITE_HOECHSTENS = 160                 # „breite“ vergrößert kleine Seiten höchstens auf so viel Prozent
    GROSS = 12e6                            # Seiten mit mehr Pixeln (starker Zoom, Pläne) sind nur im sichtbaren Ausschnitt gezeichnet
    VORLAGE, KLEIN = 5e6, 4e5               # Größtes Bild einer Seite, das zum Strecken aufgehoben wird, und das von entfernten Seiten (Pixel)
    VORRAT = 8                              # So viele Seiten davor und danach gibt es klein im Voraus, damit beim Herauszoomen keine leer ist
    IM_SPEICHER = 300e6                     # Bis zu dieser Größe bleibt die PDF im Arbeitsspeicher offen (Bytes)
    TEXT_BREIT = 320

    def __init__(self, parent, einst, oeffnen):
        super().__init__(parent, bg=ui.BG)
        self.einst, self.oeffnen = einst, oeffnen
        self.schluessel, self.pdf, self.ergebnis, self.gesamt = None, None, False, 0
        self._mal_job = self._groesse_job = self._text_job = self._kopiert_job = None
        self._z = self._doc = self._puffer = self._vorrat_job = None
        self._leeren()
        self._build()
        self.leer("")

    def _leeren(self):
        for job in (self._mal_job, self._text_job, self._vorrat_job, self._z and self._z.job):
            ui.abbrechen(self, job)
        ui.stoppe(self, "rollen")
        if self._doc:
            self._doc.close()
            pymupdf.TOOLS.store_shrink(100)
        self._z = self._doc = self._deckbild = None             # _z: laufender Zoom; _deckbild: das gestreckte Bild, bis alles scharf gezeichnet ist
        self.vorlagen, self.rahmen = {}, {}                     # Seite -> Bilder zum Strecken; Seite -> Kästen der Wörter in Punkten
        self._mal_job = self._text_job = self._vorrat_job = self._zeiger = self._wunsch = self._ziel = self._genau = None
        self.n, self.masse, self.oben, self.f, self.seite = 0, [], [], 1.0, 0
        self.lagen, self.bilder, self.ausschnitt, self.woerter, self.boxen = [], {}, {}, {}, {}

    def _build(self):
        P = ui.px
        self.kopf = kopf = tk.Frame(self, bg=ui.BG)
        kopf.pack(fill="x", padx=P(8), pady=P(6))
        for spalte, gewicht in ((0, 1), (1, 0), (2, 1)):
            kopf.grid_columnconfigure(spalte, weight=gewicht)
        links, mitte, rechts = (tk.Frame(kopf, bg=ui.BG) for _ in range(3))
        links.grid(row=0, column=0, sticky="w")
        mitte.grid(row=0, column=1)
        rechts.grid(row=0, column=2, sticky="e")

        def knopf(wo, tip, befehl, **kw):
            b = ui.Button(wo, command=befehl, kind="flach", **kw)
            b.pack(side="left", padx=P(1))
            ui.Tip(b, tip)
            return b
        self.zurueck_btn = knopf(links, T("Vorige Seite (Pfeil links)"), lambda: self.blaettern(-1), icon_name="up")
        self.weiter_btn = knopf(links, T("Nächste Seite (Pfeil rechts)"), lambda: self.blaettern(1), icon_name="down")
        self.seite_lbl = tk.Label(links, font=ui.font(14), fg=ui.TEXT, bg=ui.BG)
        self.seite_lbl.pack(side="left", padx=(P(6), 0))
        self.kleiner_btn = knopf(mitte, T("Verkleinern (Strg+Minus)"), lambda: self.zoomen(-1), icon_name="minus")
        self.zoom_btn = knopf(mitte, T("Größe der Seite"), self._zoom_menue, mindest=76)
        self.groesser_btn = knopf(mitte, T("Vergrößern (Strg+Plus)"), lambda: self.zoomen(1), icon_name="plus")
        self.breite_btn = knopf(mitte, T("An die Fensterbreite anpassen (Strg+0)"), lambda: self.setze_zoom("fenster"), icon_name="breite")
        self.woerter_btn = knopf(rechts, T("Erkannte Wörter auf der Seite umranden (Strg+K)"), self.schalte_woerter, text=T("Wörter"),
                                 icon_name="woerter", an=self.einst["woerter"])
        self.text_btn = knopf(rechts, T("Erkannten Text neben der Seite zeigen (Strg+T)"), self.schalte_text, text=T("Text"),
                              icon_name="text", an=self.einst["text"])
        self.oeffnen_btn = knopf(rechts, T("Ergebnis im PDF-Programm öffnen (Doppelklick in der Liste)"), self.oeffnen, icon_name="extern")
        self.strich = ui.separator(self)
        self.strich.pack(fill="x")

        self.koerper = tk.Frame(self, bg=ui.DOC)
        self.koerper.pack(fill="both", expand=True)
        self._textfeld_bauen()
        blatt = self.blatt = tk.Frame(self.koerper, bg=ui.DOC)
        blatt.pack(side="left", fill="both", expand=True)
        blatt.grid_rowconfigure(0, weight=1)
        blatt.grid_columnconfigure(0, weight=1)
        self.c = c = tk.Canvas(blatt, bg=ui.DOC, highlightthickness=0, bd=0, width=1, height=1, xscrollincrement=1, yscrollincrement=1, takefocus=1)
        c.grid(row=0, column=0, sticky="nsew")
        self.hoch, self.quer = ui.Leiste(blatt, self._roll_y), ui.Leiste(blatt, self._roll_x, quer=True)
        self.hoch.grid(row=0, column=1, sticky="ns")
        self.quer.grid(row=1, column=0, sticky="ew")
        ui.feines_rad(c)
        c.configure(yscrollcommand=self.hoch.set, xscrollcommand=self.quer.set)
        self.meldung = tk.Label(blatt, font=ui.font(14), fg=ui.TEXT2, bg=ui.DOC, justify="center", wraplength=P(420))
        c.bind("<Configure>", self._groesse)
        c.bind("<Expose>", lambda e: self._z and ui.nach(self, 1, self._zoom_malen))
        c.bind("<Motion>", self._maus)
        c.bind("<Leave>", lambda e: self._zeige_wort(None))
        c.bind("<Button-1>", self._greifen)
        c.bind("<B1-Motion>", lambda e: (self._zoom_fertig(), c.scan_dragto(e.x, e.y, gain=1), self._gerollt()))
        c.bind("<ButtonRelease-1>", lambda e: c.configure(cursor=""))
        self.tip = ui.Tip(c, lambda: self._wort, auto=False)
        self._wort = ""
        for taste, fn in (("Left", lambda: self.blaettern(-1)), ("Right", lambda: self.blaettern(1)), ("Home", lambda: self.springe(0)),
                          ("End", lambda: self.springe(self.n - 1)), ("Up", lambda: self._rolle(-P(60))), ("Down", lambda: self._rolle(P(60))),
                          ("Prior", lambda: self._rolle(-0.9 * c.winfo_height())), ("Next", lambda: self._rolle(0.9 * c.winfo_height()))):
            c.bind(f"<{taste}>", lambda e, fn=fn: (fn(), "break")[1])

    def _textfeld_bauen(self):
        """Rechts neben der Seite: ihr erkannter Text"""
        P = ui.px
        self.textfeld = feld = tk.Frame(self.koerper, bg=ui.BG, width=P(self.TEXT_BREIT))
        feld.pack_propagate(False)
        ui.separator(feld, senkrecht=True).pack(side="left", fill="y")
        kopf = tk.Frame(feld, bg=ui.BG)
        kopf.pack(fill="x", padx=(P(16), P(8)), pady=(P(8), P(4)))
        self.kopieren_btn = ui.Button(kopf, T("Kopieren"), self.kopieren, kind="flach", icon_name="copy")
        self.kopieren_btn.pack(side="right")
        ui.Tip(self.kopieren_btn, T("Den ganzen erkannten Text dieser Seite kopieren. Einzelne Stellen markieren und mit Strg+C kopieren."))
        self.wort_lbl = tk.Label(kopf, font=ui.font(14, stark=True), fg=ui.TEXT, bg=ui.BG)
        self.wort_lbl.pack(side="left")
        self.suche_btn = ui.Button(feld, T("Nächste Seite mit erkanntem Text"), self._naechste_mit_text)
        unten = tk.Frame(feld, bg=ui.BG)
        unten.pack(fill="both", expand=True, padx=(P(16), 0), pady=(0, P(8)))
        self.text = tk.Text(unten, wrap="word", font=ui.font(14), relief="flat", bd=0, bg=ui.BG, fg=ui.TEXT, highlightthickness=0, width=1, height=1,
                            spacing1=P(2), insertbackground=ui.TEXT, selectbackground=ui.ACCENT, selectforeground=ui.ON_ACCENT)
        leiste = ui.Leiste(unten, self.text.yview)
        self.text.configure(yscrollcommand=leiste.set)
        leiste.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        # schreibgeschützt, aber markier- und kopierbar (ein gesperrtes Textfeld bekommt sonst keinen Fokus)
        self.text.bind("<Button-1>", lambda e: self.text.focus_set(), add="+")
        self.text.bind("<Control-a>", lambda e: (self.text.tag_add("sel", "1.0", "end-1c"), "break")[1])

    # ---------------------------------------------------------------- Inhalt
    def leer(self, text):
        """Statt eines Dokuments nur einen Satz zeigen (oder nichts)"""
        self._leeren()
        self.schluessel = self.pdf = None
        self.c.delete("all")
        self.c.configure(scrollregion=(0, 0, 1, 1))
        self.kopf.pack_forget()
        self.strich.pack_forget()
        self.textfeld.pack_forget()
        self._zeige_wort(None)
        self.meldung.config(text=text)
        self.meldung.place(relx=0.5, rely=0.45, anchor="center")

    def zeige(self, schluessel, pdf, ergebnis=False, gesamt=0, stelle=None):
        """pdf anzeigen; schluessel sagt, zu welchem Dokument sie gehört: Bleibt es dasselbe (das Original wird zum Ergebnis), bleibt
        auch die Stelle, sonst geht es oben los (oder bei stelle, siehe stelle()). gesamt: Zahl der erkannten Wörter im Ergebnis."""
        gleiches, vorlagen, vorher = schluessel == self.schluessel and self.n, self.vorlagen, self.masse
        if stelle is None and gleiches:
            stelle = self.stelle()
        try:
            with pymupdf.open(pdf) as doc:
                masse = None if doc.needs_pass else [(s.rect.width, s.rect.height) for s in doc]
        except Exception:                                       # noqa: BLE001 – beschädigt, gelöscht, gesperrt, keine PDF
            masse = []
        if not masse:
            self.leer(T("Keine Vorschau: Die Datei ist mit einem Passwort geschützt.") if masse is None else T("Keine Vorschau: Die Datei lässt sich nicht öffnen."))
            self.schluessel = schluessel
            return
        self._leeren()
        self._zeige_wort(None)
        self.meldung.place_forget()
        self.schluessel, self.pdf, self.ergebnis, self.gesamt = schluessel, Path(pdf), ergebnis, gesamt
        self.masse, self.n = [(max(1.0, w), max(1.0, h)) for w, h in masse], len(masse)
        if gleiches and vorher == self.masse:                   # das Original wird zum Ergebnis: sieht genauso aus, bis es gezeichnet ist
            self.vorlagen = vorlagen
        if not self.kopf.winfo_manager():
            self.kopf.pack(fill="x", padx=ui.px(8), pady=ui.px(6), before=self.koerper)
            self.strich.pack(fill="x", before=self.koerper)
        self._textfeld_zeigen()
        self._anordnen(stelle or (0, 0.0))

    def stelle(self, y=0):
        """Was y Pixel unter dem oberen Rand zu sehen ist: (Seite, Anteil ihrer Höhe)"""
        self._zoom_fertig()
        if not self.oben:                                       # noch nicht angeordnet, weil das Fenster gerade anderes zeigt
            return self._wunsch or (0, 0.0)
        y = self.c.canvasy(y)
        i = self._seite_bei(y)
        return i, (y - self.oben[i]) / max(1, self.lagen[i][3])

    def _seite_bei(self, y):
        return max(0, min(self.n - 1, bisect.bisect_right(self.oben, y) - 1))

    # ---------------------------------------------------------------- Größe und Lage
    def _groesse(self, e=None):
        self.textfeld.configure(width=min(ui.px(self.TEXT_BREIT), round(self.koerper.winfo_width() * 0.42)))       # die Seite behält Platz
        self._zoom_fertig()
        ui.abbrechen(self, self._groesse_job)                   # erst neu zeichnen, wenn die Größe eine Weile steht
        self._groesse_job = ui.nach(self, 120, self._anordnen)
        self._gerollt()

    def _faktor(self, zoom=None):
        """Pixel je Punkt der PDF für die gewählte Größe"""
        rand, z, jetzt = 2 * ui.px(self.ABSTAND), zoom or self.einst["zoom"], min(self.seite, self.n - 1)
        w, h = max(50, self.c.winfo_width() - rand), max(50, self.c.winfo_height() - rand)
        breit = w / max(b for b, _ in self.masse)
        f = dict(breite=min(breit, self._eins() * self.BREITE_HOECHSTENS / 100), fenster=min(w / self.masse[jetzt][0], self._eins() * self.STUFEN[-1] / 100),
                 seite=min(breit, h / self.masse[jetzt][1])).get(z) or self._eins() * z / 100
        return max(0.05, f)

    @staticmethod
    def _eins():
        """Pixel je Punkt bei 100 %"""
        return ui.S * 96 / 72

    def _lage(self, f):
        """Seiten untereinander bei f Pixeln je Punkt: [(x, y, Breite, Höhe)], Breite und Höhe des Ganzen"""
        d = ui.px(self.ABSTAND)
        masse = [(max(1, int(b * f)), max(1, int(h * f))) for b, h in self.masse]
        breit, lagen, oben = max(self.c.winfo_width(), max(b for b, _ in masse) + 2 * d), [], d
        for b, h in masse:
            lagen.append(((breit - b) // 2, oben, b, h))
            oben += h + d
        return lagen, breit, max(oben, self.c.winfo_height())

    def _anordnen(self, stelle=None, y=0, ecke=None):
        """Seiten untereinander legen und Zeichnen anstoßen; stelle (Seite, Anteil) kommt y Pixel unter den oberen Rand, ohne Angabe
        bleibt stehen, was dort steht. ecke: stattdessen gleich, was links oben im Fenster liegt"""
        self._groesse_job = None
        if not self.n or self.c.winfo_width() < 40:
            self._wunsch = stelle or self._wunsch
            return
        if ecke is None:
            stelle = stelle or self.stelle(y)
        ui.stoppe(self, "rollen")
        self._ziel = None
        vorher, alt, c, d = self.f, self.lagen, self.c, ui.px(self.ABSTAND)
        self.f = self._faktor()
        self.lagen, breit, ganz = self._lage(self.f)
        self.oben = [y_ for _, y_, _, _ in self.lagen]
        c.delete("all")
        self._zeiger = None
        if self.f != vorher or len(alt) != self.n:
            self.bilder, self.ausschnitt, self.boxen = {}, {}, {}
        for x, o, b, h in self.lagen:
            c.create_rectangle(x - 1, o - 1, x + b, o + h, fill="#ffffff", outline=ui.SEPARATOR)
        for i in self.bilder:                                   # dieselbe Größe, nur anders gelegt: nichts neu zeichnen
            dx, dy = self.lagen[i][0] - alt[i][0], self.lagen[i][1] - alt[i][1]
            self.boxen[i] = [(x0 + dx, y0 + dy, x1 + dx, y1 + dy, w) for x0, y0, x1, y1, w in self.boxen.get(i, ())]
            self._lege(i)
        c.configure(scrollregion=(0, 0, breit, ganz))
        if ecke is None:
            i, anteil = min(stelle[0], self.n - 1), stelle[1]
            ecke = (breit - c.winfo_width()) / 2, self.oben[i] + anteil * self.lagen[i][3] - (d if not anteil else 0) - y
        ecke = round(max(0, min(ecke[0], breit - c.winfo_width()))), round(max(0, min(ecke[1], ganz - c.winfo_height())))
        c.xview_moveto(ecke[0] / breit)
        c.yview_moveto(ecke[1] / ganz)
        self._abdecken(ecke)
        self._zoom_zahl(self.f)
        self._gerollt()

    # ---------------------------------------------------------------- Zoom
    def zoomen(self, richtung):
        """Eine Stufe größer oder kleiner; was in der Mitte steht, bleibt dort"""
        if self.n:
            jetzt = (self._z.ziel if self._z else self.f) / self._eins() * 100
            weiter = [s for s in self.STUFEN if (s > jetzt + 1 if richtung > 0 else s < jetzt - 1)]
            if weiter:
                self.setze_zoom(weiter[0 if richtung > 0 else -1])

    def setze_zoom(self, zoom):
        """Zoom in Prozent (um die Mitte), „fenster“ oder „breite“ (was oben steht, bleibt oben) oder „seite“ (die Seite ganz)"""
        if not self.oben or self.c.winfo_width() < 40:
            self.einst["zoom"] = zoom
            return
        w, h, d = self.c.winfo_width(), self.c.winfo_height(), ui.px(self.ABSTAND)
        self._zoom_auf(self._faktor(zoom), zoom, (w / 2, h / 2 if type(zoom) is int else 0),
                       anker=(self.seite, self.masse[self.seite][0] / 2, 0, 0, (w / 2, d)) if zoom == "seite" else None)

    def _zoom_rad(self, delta, ort):
        """Rad mit Strg oder zwei Finger: stufenlos, und was unter der Maus liegt, bleibt dort"""
        if self.oben:
            roh = (self._z.roh if self._z and self._z.roh else (self._z.ziel if self._z else self.f) / self._eins() * 100) * self.RASTE ** (delta / 120)
            unten = min(self.STUFEN[0], self._faktor("seite") / self._eins() * 100)
            roh = max(unten, min(self.STUFEN[-1], roh))
            self._zoom_auf(self._eins() * round(roh) / 100, max(10, round(roh)), ort, roh)

    def _zoom_auf(self, f, modus, ort, roh=None, anker=None):
        """Weich auf f Pixel je Punkt; was im Fenster am Punkt ort liegt, bleibt dort. Läuft schon ein Zoom, bekommt er nur ein neues Ziel."""
        z = self._z
        if z is None:
            self._rolle(0)                                      # eine laufende Bewegung beenden
            self._zeige_wort(None)
            ui.abbrechen(self, self._mal_job)
            self._mal_job = None
            self.c.update_idletasks()                           # was Tk noch zu malen hat, jetzt; danach gehört ihm das Fenster eine Weile nicht
            z = self._z = SimpleNamespace(f=self.f, lagen=self.lagen, ecke=(self.c.canvasx(0), self.c.canvasy(0)), job=None, laeuft=False, ort=None)
        if anker or z.ort != ort:
            z.ort, z.anker = ort, anker or self._anker(ort)
        z.ziel, z.modus, z.roh = f, modus, roh
        if not z.laeuft:
            ui.abbrechen(self, z.job)
            z.laeuft, z.zeit = True, time.perf_counter() - 0.015
            self._zoom_schritt(z)

    def _anker(self, ort):
        """Stelle des Dokuments am Punkt ort des Fensters: (Seite, Punkte von links, Punkte von oben, Pixel über oder unter der Seite, ort)"""
        z = self._z
        x, y = z.ecke[0] + ort[0], z.ecke[1] + ort[1]
        i = max(0, min(self.n - 1, bisect.bisect_right([o for _, o, _, _ in z.lagen], y) - 1))
        links, oben, _, h = z.lagen[i]
        v = max(0, min(h, y - oben))
        return i, (x - links) / z.f, v / z.f, y - oben - v, ort

    def _zoom_schritt(self, z):
        """Ein Bild auf dem Weg zum Ziel: Es nähert sich in jedem um denselben Anteil, der von der vergangenen Zeit abhängt"""
        if self._z is not z:                                    # inzwischen zu Ende gebracht, etwa weil sich das Fenster geändert hat
            return
        jetzt = time.perf_counter()
        z.f *= (z.ziel / z.f) ** (1 - math.exp((z.zeit - jetzt) / self.TRAEGE))
        z.zeit = jetzt
        da = abs(math.log(z.ziel / z.f)) < 0.001
        if da:
            z.f = z.ziel
        z.lagen, breit, ganz = self._lage(z.f)
        (i, u, v, rest, ort), w, h = z.anker, self.c.winfo_width(), self.c.winfo_height()
        z.ecke = max(0, min(breit - w, z.lagen[i][0] + u * z.f - ort[0])), max(0, min(ganz - h, z.lagen[i][1] + v * z.f + rest - ort[1]))
        self._zoom_malen()
        self.hoch.set(z.ecke[1] / ganz, (z.ecke[1] + h) / ganz)
        self.quer.set(z.ecke[0] / breit, (z.ecke[0] + w) / breit)
        self._zoom_zahl(z.f)
        z.laeuft = not da
        z.job = ui.nach(self, self.RUHE_MS, self._zoom_fertig) if da else ui.im_takt(self, lambda: self._zoom_schritt(z))

    def _zoom_malen(self):
        if self._z:
            ui.male_direkt(self.c, self._bild_aus(self._z.f, self._z.lagen, self._z.ecke))

    def _zoom_fertig(self):
        """Einen Zoom zu Ende bringen, auch mitten in der Bewegung: Seiten anordnen und scharf zeichnen"""
        z, self._z = self._z, None
        if z:
            ui.abbrechen(self, z.job)
            self.einst["zoom"] = z.modus
            self._anordnen(ecke=z.ecke)

    def _zoom_zahl(self, f):
        self.zoom_btn.config(text=T("{n} %", n=round(f / self._eins() * 100)))
        self.breite_btn.config(an=abs(f / self._faktor("fenster") - 1) < 0.004)

    def _bild_aus(self, f, lagen, ecke):
        """Der Inhalt des Fensters bei f Pixeln je Punkt, gestreckt aus dem, was schon gezeichnet ist (BGR)"""
        w, h = self.c.winfo_width(), self.c.winfo_height()
        if self._puffer is None or self._puffer.shape[:2] != (h, w + 3 & ~3):
            self._puffer = np.empty((h, w + 3 & ~3, 3), np.uint8)
        bild = self._puffer
        cv2.rectangle(bild, (0, 0), (w + 3, h), _bgr(ui.DOC), -1)
        for i in range(max(0, bisect.bisect_right([y for _, y, _, _ in lagen], ecke[1]) - 1), self.n):
            x, y, b, hoch = lagen[i][0] - ecke[0], lagen[i][1] - ecke[1], *lagen[i][2:]
            if y >= h:
                break
            l, o = round(x), round(y)
            cv2.rectangle(bild, (l - 1, o - 1), (l + b, o + hoch), _bgr(ui.SEPARATOR))
            cv2.rectangle(bild, (l, o), (l + b - 1, o + hoch - 1), (255, 255, 255), -1)
            for (x0, y0, bv, hv), fv, stufen in self.vorlagen.get(i, ()):
                s, k = f / fv, 0
                while s * 2 ** k < 0.6 and min(stufen[k].shape[:2]) > 8:         # stark verkleinert flimmerte es: halbe, viertel … Größe nehmen
                    k += 1
                    if k == len(stufen):
                        stufen.append(cv2.resize(stufen[-1], None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA))
                a = stufen[k]
                sx, sy, links, oben = bv * s / a.shape[1], hv * s / a.shape[0], x + x0 * s, y + y0 * s
                l1, r1 = max(0, l, round(links)), min(w, l + b, round(links + bv * s))
                o1, u1 = max(0, o, round(oben)), min(h, o + hoch, round(oben + hv * s))
                if l1 < r1 and o1 < u1:                         # (die Mitte eines Pixels liegt bei + 0,5)
                    lage = np.float32([[sx, 0, links - l1 + 0.5 * (sx - 1)], [0, sy, oben - o1 + 0.5 * (sy - 1)]])
                    cv2.warpAffine(a, lage, (r1 - l1, u1 - o1), dst=bild[o1:u1, l1:r1], flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            if self.einst["woerter"] and f * 12 >= ui.px(5) and len(self.rahmen.get(i, ())):
                p = self.rahmen[i] * f + (x, y, x, y)
                p = np.rint(p[(p[:, 3] > 0) & (p[:, 1] < h)][:, [0, 1, 2, 1, 2, 3, 0, 3]]).astype(np.int32)
                cv2.polylines(bild, list(p.reshape(-1, 4, 2)), True, _bgr(BLAU))
        return bild

    def _abdecken(self, ecke):
        """Was noch nicht scharf gezeichnet ist, solange gestreckt zeigen"""
        a, b = self._sichtbare()
        self._deckbild = None
        if any(self._fehlt(i) and i in self.vorlagen for i in range(a, b + 1)):
            bild = self._bild_aus(self.f, self.lagen, ecke)
            self._deckbild = ImageTk.PhotoImage(Image.frombuffer("RGB", bild.shape[1::-1], bild, "raw", "BGR", 0, 1))
            self.c.create_image(*ecke, anchor="nw", image=self._deckbild, tags="deck")

    def _zoom_menue(self):
        if ui.Menue.gerade_zu(self.zoom_btn):
            return
        wahl, jetzt = ["fenster", "seite", None, 50, 75, 100, 150, 200], "fenster" if self.breite_btn.an else self.einst["zoom"]
        texte = {"fenster": T("Fensterbreite"), "seite": T("Ganze Seite")}
        ui.Menue(self.zoom_btn, [w and dict(text=texte.get(w) or T("{n} %", n=w), kuerzel=T("Strg+0") if w == "fenster" else "", befehl=lambda w=w: self.setze_zoom(w))
                                 for w in wahl], gewaehlt=wahl.index(jetzt) if jetzt in wahl else None).unter(self.zoom_btn)

    # ---------------------------------------------------------------- Rollen
    def _roll_y(self, *was):
        self._zoom_fertig()
        self.c.yview(*was)
        self._gerollt()

    def _roll_x(self, *was):
        self._zoom_fertig()
        self.c.xview(*was)
        self._gerollt()

    def _rolle(self, pixel, weich=False):
        """Um so viele Pixel rollen; weich: gleitend, und was währenddessen dazukommt, verlängert den Weg"""
        self._zoom_fertig()
        c, jetzt = self.c, self.c.canvasy(0)
        ganz = float((c.cget("scrollregion").split() or [0, 0, 0, 1])[3])
        if self._genau is not None and round(self._genau) == jetzt:                 # Bruchteile eines Pixels nicht verlieren (Touchpad)
            jetzt = self._genau
        ziel = max(0.0, min(ganz - c.winfo_height(), (jetzt if self._ziel is None else self._ziel) + pixel))
        ui.stoppe(self, "rollen")
        self._ziel, self._genau = ziel if weich else None, ziel

        def schritt(y):
            c.yview_moveto(round(y) / ganz)
            self._gerollt()
        if weich:
            ui.animiere(self, "rollen", jetzt, ziel, 140, schritt, fertig=lambda: setattr(self, "_ziel", None), takt=True)
        else:
            schritt(ziel)

    def rad(self, e):
        self._zeige_wort(None)
        if e.state & 0x0004:
            self._zoom_rad(e.delta, (e.x, e.y))
        elif e.state & 0x0001:                                  # Umschalt: seitwärts
            self._roll_x("scroll", round(-e.delta / 120 * ui.px(90)), "units")
        else:
            self._rolle(-e.delta / 120 * ui.px(90), weich=abs(e.delta) >= 120)      # ein Touchpad rollt schon selbst weich

    def _greifen(self, e):
        self._zoom_fertig()
        self.c.focus_set()
        self._zeige_wort(None)
        self.c.scan_mark(e.x, e.y)
        self.c.configure(cursor="fleur")

    def springe(self, i):
        """Seite i an den oberen Rand holen"""
        if self.oben:
            i = max(0, min(self.n - 1, i))
            self._rolle(0)                                      # eine laufende Bewegung beenden
            self.c.yview_moveto(max(0, self.oben[i] - ui.px(self.ABSTAND)) / float(self.c.cget("scrollregion").split()[3]))
            self._gerollt(ziel=i)

    def blaettern(self, richtung):
        self.springe(self.seite + richtung)

    def _gerollt(self, ziel=None):
        """Nach jeder Bewegung: Seitenzahl, Text daneben und fehlende Seiten nachziehen. ziel: Seite, zu der gesprungen wurde; am Ende
        des Dokuments kann sie nicht bis nach oben rücken und zählt trotzdem als die gezeigte"""
        if not self.n or not self.oben or self._z:
            return
        s = self._seite_bei(self.c.canvasy(self.c.winfo_height() // 3)) if ziel is None else ziel
        if s != self.seite or self.seite_lbl.cget("text") == "":
            self.seite = s
            self._text_bald()
        self.seite_lbl.config(text=T("Seite {seite} von {n}", seite=s + 1, n=self.n))
        self.zurueck_btn.config(state="normal" if s > 0 else "disabled")
        self.weiter_btn.config(state="normal" if s < self.n - 1 else "disabled")
        for b in (self.woerter_btn, self.text_btn, self.oeffnen_btn):
            b.config(state="normal" if self.ergebnis else "disabled")
        if self._mal_job is None:
            self._mal_job = ui.nach(self, 1, self._male)

    # ---------------------------------------------------------------- Zeichnen
    def _sichtbar(self, i, rand=0.0):
        """Teil der Seite i im Fenster, in Pixeln der Seite: (x0, y0, x1, y1), rund herum um rand Fensterbreiten bzw. -höhen erweitert;
        None: nichts"""
        x, y, b, h = self.lagen[i]
        w, hoch = self.c.winfo_width(), self.c.winfo_height()
        x0, y0 = self.c.canvasx(0) - x, self.c.canvasy(0) - y
        if y0 + hoch <= 0 or y0 >= h:
            return None
        return max(0, int(x0 - rand * w)), max(0, int(y0 - rand * hoch)), min(b, int(x0 + (1 + rand) * w)), min(h, int(y0 + (1 + rand) * hoch))

    def _fehlt(self, i):
        """Ist Seite i noch zu zeichnen – oder bei einer großen ein neuer Ausschnitt?"""
        teil = self._sichtbar(i) if self.lagen[i][2] * self.lagen[i][3] > self.GROSS else ()
        if teil == ():
            return i not in self.bilder
        da = self.ausschnitt.get(i)
        return teil is not None and (da is None or teil[0] < da[0] or teil[1] < da[1] or teil[2] > da[2] or teil[3] > da[3])

    def _sichtbare(self):
        """Erste und letzte Seite im Fenster"""
        oben = self.c.canvasy(0)
        return self._seite_bei(oben), self._seite_bei(oben + self.c.winfo_height())

    def _male(self):
        """Eine fehlende Seite zeichnen, dann die nächste; dazwischen bleibt das Programm bedienbar. Weit entfernte Seiten vergessen; zum Strecken
        bleibt von ihnen ein kleines Bild."""
        self._mal_job = None
        if not self.oben or self._z:
            return
        a, b = self._sichtbare()
        for i in [i for i in self.bilder if not a - 2 <= i <= b + 2]:
            for d in (self.bilder, self.ausschnitt, self.boxen):
                d.pop(i, None)
            self.c.delete(f"s{i}")
            self.vorlagen[i] = [_kleiner(v, self.KLEIN) for v in self.vorlagen.get(i, ())[:1]]
        for i in sorted(self.vorlagen, key=lambda i: abs(i - a))[60:]:
            del self.vorlagen[i]
        fehlt = [i for i in (*range(a, b + 1), b + 1, a - 1) if 0 <= i < self.n and self._fehlt(i)]
        if fehlt:
            self._zeichne_seite(fehlt[0])
        if not any(a <= i <= b for i in fehlt[1:]) and self._deckbild:
            self.c.delete("deck")
            self._deckbild = None
        if len(fehlt) > 1:
            self._mal_job = ui.nach(self, 1, self._male)
        elif self._doc and not self._vorrat_job:
            self._vorrat_job = ui.nach(self, 150, self._vorrat)

    def _vorrat(self):
        """Kleine Bilder der Seiten ringsum, eines nach dem anderen, solange sonst nichts zu tun ist"""
        self._vorrat_job = None
        if self._z or self._mal_job or not self.oben:           # _male stößt es danach wieder an
            return
        a, b = self._sichtbare()
        for i in sorted(range(max(0, a - self.VORRAT), min(self.n, b + self.VORRAT + 1)), key=lambda i: max(a - i, i - b)):
            if i not in self.vorlagen:
                t, self.vorlagen[i] = time.perf_counter(), []
                f = (self.KLEIN / (self.masse[i][0] * self.masse[i][1])) ** 0.5
                with contextlib.suppress(Exception), self._offen() as doc:
                    pix = doc[i].get_pixmap(matrix=pymupdf.Matrix(f, f), alpha=False)
                    self.vorlagen[i] = [((0, 0, pix.width, pix.height), f, [_als_bgr(pix)])]
                if time.perf_counter() - t < 0.1:               # sonst ist es für nebenbei zu viel
                    self._vorrat_job = ui.nach(self, 25, self._vorrat)
                return

    @contextlib.contextmanager
    def _offen(self):
        """Die PDF zum Lesen. Sie wird einmal in den Arbeitsspeicher geholt: Die Datei bleibt frei, und ein Scan, der einmal entpackt ist, muss es
        beim nächsten Zoom nicht noch einmal werden. Riesige werden stattdessen jedes Mal kurz geöffnet."""
        if self._doc is None and self.pdf.stat().st_size <= self.IM_SPEICHER:
            self._doc = pymupdf.open(stream=self.pdf.read_bytes(), filetype=self.pdf.suffix[1:] or "pdf")
        if self._doc is not None:
            yield self._doc
        else:
            with pymupdf.open(self.pdf) as doc:
                yield doc

    def _zeichne_seite(self, i):
        x, y, b, h = self.lagen[i]
        teil = self._sichtbar(i, rand=0.5) if b * h > self.GROSS else None
        self.bilder[i], self.ausschnitt[i] = None, teil
        try:
            with self._offen() as doc:
                page = doc[i]
                # auf ganze Pixel: eine nur zum Teil bedeckte letzte Zeile wäre unter dunklen Seiten ein heller Strich
                mat = pymupdf.Matrix((b - 0.01) / page.rect.width, (h - 0.01) / page.rect.height)
                pix = page.get_pixmap(matrix=mat, alpha=False, clip=pymupdf.Rect(teil) * ~mat if teil else None)
                dreh = page.rotation_matrix * mat               # Wortboxen ohne Drehung -> gedrehte, skalierte Seite
                if self.ergebnis and i not in self.woerter:
                    self.woerter[i] = ocr_woerter(page)
        except Exception:                                       # noqa: BLE001 – die Seite bleibt leer, die übrigen gehen weiter
            return
        self.bilder[i] = ImageTk.PhotoImage(Image.frombuffer("RGB", (pix.width, pix.height), pix.samples, "raw", "RGB", pix.stride, 1)), pix.x, pix.y
        neu = _kleiner(((pix.x, pix.y, pix.width, pix.height), self.f, [_als_bgr(pix)]), self.VORLAGE)
        self.vorlagen[i] = self.vorlagen.get(i, [])[:1] + [neu] if teil else [neu]                # unter dem Ausschnitt bleibt die ganze Seite von vorher
        if i not in self.boxen:
            self.boxen[i] = []
            for wort, rect in self.woerter.get(i, ()):
                r = pymupdf.Rect(rect) * dreh
                r.normalize()
                self.boxen[i].append((x + r.x0, y + r.y0, x + r.x1, y + r.y1, wort))
            self.rahmen[i] = (np.array([k[:4] for k in self.boxen[i]], np.float32).reshape(-1, 4) - (x, y, x, y)) / self.f
            if i == self.seite:
                self._text_bald()
        self._lege(i)

    def _lege(self, i):
        """Das fertige Bild der Seite i an seinen Platz, die Rahmen der Wörter darüber"""
        self.c.delete(f"b{i}")                                  # der vorige Ausschnitt
        if self.bilder[i]:
            bild, dx, dy = self.bilder[i]
            self.c.create_image(self.lagen[i][0] + dx, self.lagen[i][1] + dy, anchor="nw", image=bild, tags=(f"s{i}", f"b{i}"))
        self._umrande(i)

    def _umrande(self, i):
        self.c.delete(f"w{i}")
        if self.einst["woerter"] and self.f * 12 >= ui.px(5):       # kleiner wären es nur noch Striche
            for x0, y0, x1, y1, _ in self.boxen.get(i, ()):
                self.c.create_rectangle(x0, y0, x1, y1, outline=BLAU, tags=(f"w{i}", f"s{i}", "wort"))

    def _maus(self, e):
        if self._z:
            return
        x, y = self.c.canvasx(e.x), self.c.canvasy(e.y)
        treffer = [b for b in self.boxen.get(self._seite_bei(y), ()) if b[0] - 1 <= x <= b[2] + 1 and b[1] - 1 <= y <= b[3] + 1] if self.n else []
        self._zeige_wort(min(treffer, key=lambda b: (b[2] - b[0]) * (b[3] - b[1])) if treffer else None)         # von mehreren das kleinste

    def _zeige_wort(self, box):
        """Wort unter der Maus hervorheben und zeigen, was gelesen wurde"""
        if box == self._zeiger:
            return
        self._zeiger = box
        self.c.delete("zeiger")
        if box is None:
            self.tip.hide()
            return
        x0, y0, x1, y1, self._wort = box
        self.c.create_rectangle(x0 - 1, y0 - 1, x1 + 1, y1 + 1, outline="#d06a00", width=ui.px(2), tags="zeiger")
        self.tip.schedule(at=(self.c.winfo_rootx() + round(x0 - self.c.canvasx(0)) - ui.px(10), self.c.winfo_rooty() + round(y1 - self.c.canvasy(0)) - ui.px(12)), sofort=True)

    # ---------------------------------------------------------------- Wörter und Text
    def schalte_woerter(self):
        self.einst["woerter"] = not self.einst["woerter"]
        self.woerter_btn.config(an=self.einst["woerter"])
        for i in self.boxen:
            self._umrande(i)

    def schalte_text(self):
        self.einst["text"] = not self.einst["text"]
        self.text_btn.config(an=self.einst["text"])
        self._textfeld_zeigen()

    def _textfeld_zeigen(self):
        soll = bool(self.einst["text"] and self.ergebnis and self.n)
        if soll and not self.textfeld.winfo_manager():
            self.textfeld.pack(side="right", fill="y", before=self.blatt)
        elif not soll:
            self.textfeld.pack_forget()
        if soll:
            self._text_bald()

    def _text_bald(self):
        ui.abbrechen(self, self._text_job)                      # beim schnellen Rollen nur die Seite, auf der es endet
        self._text_job = ui.nach(self, 80, self._text_fuellen)

    def seitentext(self, i):
        """Erkannte Wörter der Seite i (gelesen, falls noch nicht geschehen)"""
        if i not in self.woerter:
            try:
                with self._offen() as doc:
                    self.woerter[i] = ocr_woerter(doc[i])
            except Exception:                                   # noqa: BLE001
                self.woerter[i] = []
        return self.woerter[i]

    def _text_fuellen(self):
        self._text_job = None
        if not (self.n and self.ergebnis and self.einst["text"]):
            return
        w = self.seitentext(self.seite)
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", lesetext(w) if w else T("Auf dieser Seite gibt es keinen erkannten Text.") if self.gesamt else
                         T("Diese Datei enthält keinen erkannten Text. Ihr Text stammt aus dem PDF selbst."))
        self.text.config(state="disabled", fg=ui.TEXT if w else ui.TEXT2)
        self.wort_lbl.config(text=wort_zahl(len(w)) if w else T("Erkannter Text"))
        self.kopieren_btn.config(state="normal" if w else "disabled")
        if not w and self.gesamt:
            self.suche_btn.pack(side="bottom", padx=ui.px(16), pady=ui.px(12), anchor="w")
        else:
            self.suche_btn.pack_forget()

    def _naechste_mit_text(self):
        """Zur nächsten Seite mit erkanntem Text, nach der letzten wieder von vorn"""
        for k in range(1, self.n + 1):
            i = (self.seite + k) % self.n
            if self.seitentext(i):
                self.springe(i)
                return

    def kopieren(self):
        """Den ganzen erkannten Text der Seite (in Lesereihenfolge) in die Zwischenablage legen"""
        w = self.seitentext(self.seite) if self.n and self.ergebnis else []
        if not w:
            self.bell()
            return
        self.clipboard_clear()
        self.clipboard_append(lesetext(w))
        self.kopieren_btn.config(text=T("Kopiert"), icon_name="haken")
        ui.abbrechen(self, self._kopiert_job)
        self._kopiert_job = ui.nach(self, 1800, lambda: self.kopieren_btn.config(text=T("Kopieren"), icon_name="copy"))
