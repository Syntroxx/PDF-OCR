"""Einstellungsseite des Hauptfensters: links die Rubriken, rechts die Einstellungen der gewählten. Jede Änderung gilt sofort."""

import os
import threading
import tkinter as tk
import webbrowser

from PIL import Image, ImageTk

import aktualisieren
import engine
import oberflaeche as ui
import teile
from sprache import T, aktiv

PROJEKT = "https://github.com/Syntroxx/PDF-OCR"
RUBRIKEN = (("erkennung", "Erkennung", "scan"), ("speichern", "Speichern", "save"), ("darstellung", "Darstellung", "color"),
            ("module", "Module", "module"), ("info", "Info", "info"))
STUFEN_WAHL = (("schnell", "Schnell", "Für saubere, digital erzeugte PDFs."),
               ("normal", "Normal", "Gründliche Texterkennung mit Tesseract."),
               ("maximal", "Maximal", "Liest Scans und Bilder zusätzlich mit PaddleOCR. Viel genauer bei Tabellen, Diagrammen und schwierigen Vorlagen, "
                                      "etwa doppelt so langsam."))
FRAKTUR_WAHL = (("auto", "Automatisch", "Erkennt gebrochene Schrift selbst."), ("immer", "Immer", "Liest jede Seite zusätzlich mit dem Fraktur-Modell."),
                ("aus", "Aus", "Ohne Fraktur-Modell."))
DESIGN_WAHL = (("auto", "Wie Windows"), ("hell", "Hell"), ("dunkel", "Dunkel"))
SPRACHE_WAHL = (("auto", "Wie Windows"), ("de", "Deutsch"), ("en", "English"))
MODULE_WAHL = (("folien", "PaddleOCR", "Liest Scans und Bilder bei Genauigkeit „Maximal“."),
               ("formeln", "Formelerkennung", "Schreibt Formeln als lesbaren Text. Braucht PaddleOCR."),
               ("vl", "Handschrifterkennung mit Qwen", "Liest Handschrift auf der NVIDIA-Grafikkarte. Braucht PaddleOCR."),
               ("hs", "Handschrifterkennung mit GLM-OCR", "Liest Handschrift auch ohne NVIDIA-Grafikkarte. Braucht PaddleOCR."))


def genau_wahl(app):
    """Stufen der Genauigkeit für ein Auswahlfeld; „Maximal“ nur, wenn PaddleOCR da ist oder sich laden lässt (dann steht dabei, wie viel).
    Liest auch ein Modell für Handschrift mit, sagt es die Erklärung."""
    hand = "" if not (app.vl_ok and app.var_vl.get()) else " " + (
        T("Handschrift liest dabei Qwen auf der Grafikkarte.") if app.schreiber == "Qwen" else T("Handschrift liest dabei GLM-OCR."))
    laden = " " + T("Lädt zuerst PaddleOCR ({menge}).", menge=teile.menge(teile.fehlend("folien"))) if "folien" in app.fehlt else ""
    return [(w, T(t), T(h) + (hand + laden if w == "maximal" else "")) for w, t, h in STUFEN_WAHL if w != "maximal" or app.folien_ok or laden]


class Einstellungen(tk.Frame):
    """app: das Hauptfenster; ihm gehören die Werte (var_…) und das Laden fehlender Teile."""

    def __init__(self, parent, app, rubrik="erkennung"):
        super().__init__(parent, bg=ui.BG)
        P, self.app = ui.px, app
        self.zeilen, self.stand_lbl, self.nav, self.seiten = {}, {}, {}, {}      # zeilen: Einstellung -> (Bedienelement, Überschrift)
        self.module = {}                                        # Modul -> (Zeile mit dem Zustand, Knopf)
        links = tk.Frame(self, bg=ui.BG, width=P(230))
        links.pack_propagate(False)
        links.pack(side="left", fill="y", padx=P(6), pady=P(8))
        ui.separator(self, senkrecht=True).pack(side="left", fill="y")
        rechts = tk.Frame(self, bg=ui.BG)
        rechts.pack(side="left", fill="both", expand=True)
        for name, text, symbol in RUBRIKEN:
            self.nav[name] = ui.NavEintrag(links, T(text), symbol, lambda n=name: self.zeige(n))
            self.nav[name].pack(fill="x", pady=(0, P(2)))
            self.seiten[name] = ui.Rollbereich(rechts, hoechstens=860)
            seite = tk.Frame(self.seiten[name].innen, bg=ui.BG)
            seite.pack(fill="x", padx=P(24), pady=P(20))
            getattr(self, "_" + name)(seite)
        self.zusatz_zeigen()
        self.zeige(rubrik)

    def zeige(self, rubrik):
        self.rubrik = rubrik
        if rubrik == "module":
            self._groessen_messen()
        for name, seite in self.seiten.items():
            self.nav[name].waehle(name == rubrik)
            if name == rubrik:
                seite.pack(fill="both", expand=True)
            else:
                seite.pack_forget()

    def _text(self, parent, text, size=12, farbe=None, **kw):
        return tk.Label(parent, text=text, font=ui.font(size, **kw), fg=farbe or ui.TEXT2, bg=parent.cget("bg"), anchor="w", justify="left")

    def _zeile(self, seite, key, titel, text, bedienung, stand=False):
        """Eine Einstellung als Karte: links Überschrift und Erklärung (stand: darunter, wie weit ein Teil geladen ist), rechts das
        Bedienelement, das bedienung(parent) baut"""
        karte = ui.Card(seite)
        karte.pack(fill="x", pady=(0, ui.px(4)))
        element = bedienung(karte.body)
        element.pack(side="right", padx=(ui.px(24), 0))
        links = tk.Frame(karte.body, bg=ui.CARD)
        links.pack(side="left", fill="x", expand=True)
        lbl = [self._text(links, titel, 14, ui.TEXT)] + ([self._text(links, text)] if text else [])
        if stand:
            self.stand_lbl[key] = self._text(links, self.app.teil_stand(key), farbe=ui.ACCENT_TEXT)
            lbl.append(self.stand_lbl[key])
        for x in lbl:
            x.pack(fill="x")
        links.bind("<Configure>", lambda e: [x.config(wraplength=max(1, e.width)) for x in lbl])
        self.zeilen[key] = element, lbl[0]

    # ---------------------------------------------------------------- Rubriken
    def _erkennung(self, s):
        a = self.app
        self._zeile(s, "folien", T("Genauigkeit"),
                    T("„Maximal“ liest Scans, Tabellen und schwierige Vorlagen deutlich genauer, braucht aber etwa doppelt so lange.")
                    if a.folien_ok or "folien" in a.fehlt else T("„Maximal“ ist nicht eingerichtet: {grund}", grund=a.folien_why),
                    lambda p: ui.Auswahl(p, genau_wahl(a), a.var_genau, command=a.genau_gewaehlt, mindest=150), stand="folien" in a.fehlt)
        # Formeln und Handschrift gibt es nur bei „Maximal“; fehlt der Teil, lädt ihn sein Schalter
        for name, var, da, text in (
                ("formeln", a.var_formeln, a.formeln_ok, T("Schreibt Formeln als lesbaren Text, z. B. √(5² + 2²) = √29. Rund 8 Sekunden je Formel, mit "
                                                          "Grafikkarte viel schneller.")),
                ("vl", a.var_vl, a.schreiber == "Qwen", T("Seiten, die nach Handschrift aussehen, liest zusätzlich das Modell Qwen auf der NVIDIA-Grafikkarte, 20 bis 40 "
                                            "Sekunden je Seite. Formeln und PaddleOCR rechnen dann auch dort.")),
                ("hs", a.var_vl, a.schreiber == "GLM-OCR", T("Seiten, die nach Handschrift aussehen, liest zusätzlich das Modell GLM-OCR, je nach Rechner in zehn "
                                                             "Sekunden bis zwei Minuten je Seite."))):
            if da:
                self._zeile(s, name, T(teile.NAMEN[name]), text, lambda p, v=var: ui.Toggle(p, v))
            elif name in a.fehlt:
                if name == "vl":
                    text += " " + T("Braucht möglichst 12 GB Grafikspeicher und 16 GB auf der Festplatte.")
                self._zeile(s, name, T(teile.NAMEN[name]), text, stand=True,
                            bedienung=lambda p, n=name: ui.Toggle(p, a.var_teil[n], command=lambda: a.teil_geschaltet(n)))
        if engine.FRAKTUR_LANG:                                 # nur mit Fraktur-Modell in tessdata
            self._zeile(s, "fraktur", T("Frakturschrift"), T("Alte Drucke in gebrochener Schrift."),
                        lambda p: ui.Auswahl(p, [(w, T(t), T(h)) for w, t, h in FRAKTUR_WAHL], a.var_fraktur, mindest=150))
        self._zeile(s, "rotate", T("Seiten geradestellen"), T("Richtet schiefe, quer liegende und kopfstehende Seiten zum Lesen gerade. Das Aussehen der PDF "
                                                             "ändert sich nicht."), lambda p: ui.Toggle(p, a.var_rotate))

    def _speichern(self, s):
        a = self.app
        self._zeile(s, "auto_save", T("Neben dem Original speichern"), T("Legt jedes Ergebnis gleich in den Ordner des Originals. Vorhandene Dateien werden "
                                                                        "nie überschrieben."), lambda p: ui.Toggle(p, a.var_auto_save))

        def feld(parent):
            f = tk.Frame(parent, bg=ui.CARD)
            ui.Eingabe(f, a.var_suffix, 96).pack(side="left")
            self._text(f, ".pdf", 14).pack(side="left", padx=(ui.px(6), 0))
            return f
        self._zeile(s, "suffix", T("Namenszusatz"), T("Kommt an den Namen des Ergebnisses. Dateien, deren Name schon so endet, gelten als frühere Ergebnisse "
                                                     "und werden beim Hinzufügen übersprungen."), feld)
        self._zeile(s, "open", T("Ordner nach dem Exportieren öffnen"), "", lambda p: ui.Toggle(p, a.var_open))

    def _darstellung(self, s):
        a = self.app
        self._zeile(s, "design", T("Design"), "", lambda p: ui.Auswahl(p, [(w, T(t)) for w, t in DESIGN_WAHL], a.var_design, command=a.set_design, mindest=150))
        self._zeile(s, "sprache", T("Sprache"), T("Sprache des Programms. Die der Dokumente erkennt es selbst."),
                    lambda p: ui.Auswahl(p, [(w, T(t)) for w, t in SPRACHE_WAHL], a.var_sprache, command=a.set_sprache, mindest=150))

    def _module(self, s):
        self._text(s, T("PDF-OCR liest auch ohne diese Module, dann nur mit Tesseract. Entfernte lassen sich jederzeit wieder laden."), 14, ui.TEXT).pack(
            fill="x", pady=(0, ui.px(12)))
        for name, titel, text in MODULE_WAHL:
            if teile.ordner(name) or name in self.app.fehlt:
                karte = ui.Card(s)
                karte.pack(fill="x", pady=(0, ui.px(4)))
                knopf = ui.Button(karte.body, "", lambda n=name: self.app.modul_knopf(n), mindest=110)
                knopf.pack(side="right", padx=(ui.px(24), 0))
                links = tk.Frame(karte.body, bg=ui.CARD)
                links.pack(side="left", fill="x", expand=True)
                self._text(links, T(titel), 14, ui.TEXT).pack(fill="x")
                self._text(links, T(text)).pack(fill="x")
                stand = self._text(links, "", farbe=ui.ACCENT_TEXT)
                stand.pack(fill="x")
                self.module[name] = stand, knopf
                self.modul_schreiben(name)

    def _groessen_messen(self):
        """Größe der geladenen Module im Hintergrund zählen und nachtragen"""
        fehlen = [n for n in self.module if n not in self.app.modul_groesse and teile.ordner(n)]

        def zaehle():
            for n in fehlen:
                self.app.msgs.put(("modul_groesse", n, teile.belegt(n)))
        if fehlen:
            threading.Thread(target=zaehle, daemon=True).start()

    def modul_schreiben(self, name):
        """Zustand eines Moduls und was sein Knopf gerade tut"""
        if name in self.module:
            stand, knopf = self.module[name]
            text, tut = self.app.modul_stand(name)
            stand.config(text=text)
            knopf.config(text=tut or T("Entfernen"), state="normal" if tut else "disabled")

    def _info(self, s):
        P = ui.px
        kopf = tk.Frame(s, bg=ui.BG)
        kopf.pack(fill="x", pady=(0, P(12)))
        try:
            bild = Image.open(engine.HERE / "pdf-ocr.ico")
            self.logo = ImageTk.PhotoImage(bild.convert("RGBA").resize((P(48), P(48)), Image.LANCZOS))
            tk.Label(kopf, image=self.logo, bg=ui.BG).pack(side="left", padx=(0, P(16)))
        except OSError:
            pass
        self._text(kopf, "PDF-OCR", 20, ui.TEXT, titel=True).pack(anchor="w")
        self._text(kopf, T("Version {version}", version=self.app.version), 14).pack(anchor="w")
        self.update_feld = tk.Frame(s, bg=ui.BG)
        self.update_feld.pack(fill="x", pady=(0, P(16)))
        self.update_schreiben()
        self._text(s, T("Macht gescannte PDFs durchsuchbar. Alles läuft auf diesem Rechner, nichts wird hochgeladen."), 14, ui.TEXT).pack(anchor="w", pady=(0, P(12)))
        anleitung = "README.txt" if aktiv() == "en" else "LIESMICH.txt"
        for text, ziel in ((T("Anleitung"), anleitung), (T("Lizenzen"), "LICENSES.txt"), (T("Projektseite auf GitHub"), PROJEKT),
                           (T("Fehler melden"), PROJEKT + "/issues")):
            if not ziel.startswith("https:"):
                ziel = next((p for p in (engine.HERE / ziel, engine.HERE / "docs" / ziel) if p.is_file()), None)
            if ziel:
                ui.Button(s, text, lambda z=ziel: self._oeffne(z), kind="flach", icon_name="extern").pack(anchor="w", pady=P(1))

    def update_schreiben(self):
        """Neue Version: danach suchen, was sie bringt, laden und einspielen (Zustand in app.neuversion)"""
        P, app, u, feld = ui.px, self.app, self.app.neuversion, self.update_feld
        for w in feld.winfo_children():
            w.destroy()
        if not u.fund:
            reihe = tk.Frame(feld, bg=ui.BG)
            reihe.pack(anchor="w")
            knopf = ui.Button(reihe, T("Nach Updates suchen"), app.update_suchen)
            knopf.sperre(u.art == "sucht")
            knopf.pack(side="left")
            self.update_lbl = self._text(reihe, {"sucht": T("Suche …"), "aktuell": T("Das ist die neueste Version.")}.get(u.art, u.text))
            self.update_lbl.pack(side="left", padx=(P(12), 0))
            return
        karte = ui.Card(feld)
        karte.pack(fill="x")
        self._text(karte.body, T("Version {version} ist da", version=u.fund.version), 14, ui.TEXT, titel=True).pack(fill="x")
        for punkt in aktualisieren.neues(u.fund):
            zeile = tk.Frame(karte.body, bg=ui.CARD)
            zeile.pack(fill="x", pady=(P(4), 0))
            self._text(zeile, "•").pack(side="left", anchor="n", padx=(0, P(8)))
            lbl = self._text(zeile, punkt)
            lbl.pack(side="left", fill="x", expand=True)
            lbl.bind("<Configure>", lambda e, w=lbl: w.config(wraplength=max(1, e.width)))
        portabel = not app.update_moeglich()
        self.update_lbl = self._text(karte.body, u.text or (
            T("Diese Fassung ist nicht mit dem Installer eingerichtet. Auf der Projektseite liegen der Installer und die portable ZIP.") if portabel else
            T("Lädt {menge}, schließt PDF-OCR kurz und öffnet es wieder. Einstellungen und Module bleiben.", menge=teile.menge(u.fund.groesse))))
        self.update_lbl.pack(fill="x", pady=(P(12), 0))
        reihe = tk.Frame(karte.body, bg=ui.CARD)
        reihe.pack(anchor="w", pady=(P(10), 0))
        if u.art == "laedt":
            ui.Button(reihe, T("Abbrechen"), app.update_abbrechen).pack(side="left")
        elif not portabel:
            ui.Button(reihe, T("Installieren") if u.art == "bereit" else T("Jetzt aktualisieren"), app.update_einspielen if u.art == "bereit" else app.update_laden,
                      kind="akzent").pack(side="left")
        ui.Button(reihe, T("Zur Projektseite"), lambda: self._oeffne(u.fund.seite), kind="akzent" if portabel else "flach", icon_name="extern").pack(
            side="left", padx=(0 if portabel else P(8), 0))
        karte.body.bind("<Configure>", lambda e: [w.config(wraplength=max(1, e.width)) for w in karte.body.winfo_children() if isinstance(w, tk.Label)])

    @staticmethod
    def _oeffne(ziel):
        try:
            webbrowser.open(ziel) if isinstance(ziel, str) else os.startfile(ziel)
        except OSError:
            pass

    # ---------------------------------------------------------------- Zustand
    def zusatz_zeigen(self):
        """Formeln und Handschrift sind grau, solange die Genauigkeit nicht „Maximal“ ist (fehlende Teile lassen sich trotzdem einschalten)"""
        an = self.app.var_genau.get() == "maximal"
        for name in ("formeln", "vl", "hs"):
            if name in self.zeilen and name not in self.app.fehlt:
                schalter, lbl = self.zeilen[name]
                schalter.sperre(not an)
                lbl.config(fg=ui.TEXT if an else ui.TEXT3)

    def stand_schreiben(self, name):
        if name in self.stand_lbl:
            self.stand_lbl[name].config(text=self.app.teil_stand(name))
        self.modul_schreiben(name)
