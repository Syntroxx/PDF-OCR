"""Erkennung in einem eigenen Prozess: Das Fenster bleibt flüssig, während Seiten gerechnet und Dateien geschrieben werden, und
ein Absturz dabei nimmt es nicht mit.

Das Programm startet sich dafür selbst noch einmal mit --arbeiter (main). Aufträge und Meldungen gehen als JSON-Zeilen über Standard-Ein-
und -Ausgabe:
  hin      {"lies": [Quelle, Ziel], "opts": {…}, "sprache": "de"}, {"abbrechen": true}, {"ende": true} (Lesedienste beenden)
  zurück   {"bereit": true}, dann je Auftrag beliebig viele {"log": …}, {"fortschritt": [erledigt, seiten]}, {"aktiv": [[…], …]} und zum
           Schluss {"fertig": [seiten, wörter]} oder {"fehler": Text, "spur": Traceback oder ""}
Endet das Fenster, bricht die Eingabe ab, und der Prozess beendet sich samt seinen Lesediensten."""

import json
import os
import queue
import subprocess
import sys
import threading
import traceback
from pathlib import Path

import engine
import sprache
from sprache import T

BEFEHL = [sys.executable, "--arbeiter"] if getattr(sys, "frozen", False) else [sys.executable, "-X", "utf8", str(Path(__file__).with_name("pdf_ocr.py")), "--arbeiter"]


class Unerwartet(Exception):
    """Fehler, mit dem niemand gerechnet hat; spur: sein Traceback aus dem anderen Prozess"""

    def __init__(self, text, spur):
        super().__init__(text)
        self.spur = spur


class Arbeiter:
    """Der Prozess, aus Sicht des Fensters. Er startet bei Bedarf (oder im Voraus mit starte), bleibt für weitere Läufe und wird
    ersetzt, wenn er ausfällt. Lässt er sich gar nicht starten, wird hier im Prozess erkannt.
    tmp: Ordner für seine Zwischendateien (Bilder der Seiten). Wird er hart beendet, räumt er sie nicht selbst weg; dann löscht sie, wer den
    Ordner angelegt hat."""

    def __init__(self, tmp=None):
        self.umgebung = dict(os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(tmp))) if tmp else None
        self.proc, self.hier, self.sitzung = None, False, None
        self.abbruch, self.sperre = threading.Event(), threading.Lock()

    def starte(self):
        with self.sperre:
            if self.hier or self.proc is not None and self.proc.poll() is None:
                return
            try:
                self.proc = subprocess.Popen(BEFEHL, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                             creationflags=engine.NO_WINDOW, env=self.umgebung)
                self.proc.bereit = False
            except OSError:
                self.proc, self.hier = None, True

    def _sende(self, **was):
        with self.sperre:                                       # Abbrechen kommt aus einem anderen Thread
            self.proc.stdin.write((json.dumps(was) + "\n").encode("ascii"))
            self.proc.stdin.flush()

    def lies(self, src, dst, log, progress, activity, **opts):
        """Wie engine.process_pdf; blockiert, bis die Datei fertig ist. OcrError und Unerwartet wie dort, auch wenn der Prozess ausfällt."""
        self.starte()
        if not self.hier:
            try:
                self._sende(lies=[str(src), str(dst)], opts=opts, sprache=sprache.aktiv())
                if self.abbruch.is_set():                       # gerade eben gekommen; der Auftrag hätte es sonst aufgehoben
                    self._sende(abbrechen=True)
                for zeile in self.proc.stdout:
                    m = json.loads(zeile)
                    if "log" in m:
                        log(m["log"])
                    elif "fortschritt" in m:
                        progress(*m["fortschritt"])
                    elif "aktiv" in m:
                        activity([engine.Arbeit(*a) for a in m["aktiv"]])
                    elif "bereit" in m:
                        self.proc.bereit = True
                    elif "fertig" in m:
                        return tuple(m["fertig"])
                    elif "fehler" in m:
                        raise Unerwartet(m["fehler"], m["spur"]) if m["spur"] else engine.OcrError(m["fehler"])
            except (OSError, ValueError):                       # Leitung abgerissen
                pass
            kam_hoch, self.proc = self.proc.bereit, None
            if kam_hoch or self.abbruch.is_set():
                raise engine.OcrError(T("Abgebrochen") if self.abbruch.is_set() else T("Die Erkennung wurde unerwartet beendet."))
            self.hier = True                                    # startet hier nicht (etwa von einem Virenschutz verhindert)
        self.sitzung = self.sitzung or engine.Lesesitzung()
        return engine.process_pdf(src, dst, log=log, progress=progress, activity=activity, cancel=self.abbruch.is_set, sitzung=self.sitzung, **opts)

    def beginne(self):
        """Vor dem ersten lies() eines Laufs"""
        self.abbruch.clear()

    def beende_lauf(self):
        """Nach dem letzten lies(): Die Lesedienste geben ihren Speicher frei, der Prozess bleibt für den nächsten Lauf"""
        if self.sitzung:
            self.sitzung.close()
            self.sitzung = None
        self._versuche(ende=True)

    def brich_ab(self):
        self.abbruch.set()
        self._versuche(abbrechen=True)

    def _versuche(self, **was):
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                self._sende(**was)
            except (OSError, ValueError, AttributeError):
                pass

    def beende(self, warte=3):
        """Mit dem Programm beenden; notfalls hart"""
        self.brich_ab()
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                proc.stdin.close()
                proc.wait(warte)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                proc.kill()


# ---------------------------------------------------------------------------------------- im anderen Prozess
def _kanal(nummer, art):
    """Standard-Ein- oder -Ausgabe als Binärdatei, auch in einer .exe ohne Konsole (dort sind sys.stdin und sys.stdout None)"""
    import ctypes
    import msvcrt
    k = ctypes.windll.kernel32
    k.GetStdHandle.restype = ctypes.c_void_p
    return os.fdopen(msvcrt.open_osfhandle(k.GetStdHandle(nummer), os.O_BINARY | (os.O_RDONLY if art == "rb" else 0)), art, buffering=-1 if art == "rb" else 0)


def main():
    rein, raus = _kanal(-10, "rb"), _kanal(-11, "wb")
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")        # nichts anderes darf in den Kanal geraten
    abbruch, auftraege, sperre = threading.Event(), queue.Queue(), threading.Lock()

    def melde(**was):
        with sperre:
            raus.write((json.dumps(was, default=float) + "\n").encode("ascii"))      # float: Zahlen aus numpy

    def lausche():
        for zeile in rein:
            m = json.loads(zeile)
            if "abbrechen" in m:
                abbruch.set()
            else:
                if "lies" in m:                                 # hier, nicht erst beim Abarbeiten: Ein Abbruch danach soll gelten
                    abbruch.clear()
                auftraege.put(m)
        abbruch.set()                                           # das Fenster ist weg
        auftraege.put(None)
        threading.Timer(20, os._exit, (1,)).start()             # falls etwas hängt
    threading.Thread(target=lausche, daemon=True).start()
    melde(bereit=True)
    sitzung = engine.Lesesitzung()
    while (m := auftraege.get()) is not None:
        if "ende" in m:
            sitzung.close()
            continue
        sprache.waehle(m["sprache"])
        try:
            melde(fertig=engine.process_pdf(*map(Path, m["lies"]), log=lambda t: melde(log=t), progress=lambda *a: melde(fortschritt=a),
                                            activity=lambda a: melde(aktiv=a), cancel=abbruch.is_set, sitzung=sitzung, **m["opts"]))
        except engine.OcrError as e:
            melde(fehler=str(e), spur="")
        except Exception as e:                                  # noqa: BLE001 – das Fenster zeigt es
            melde(fehler=str(e) or type(e).__name__, spur=traceback.format_exc())
    sitzung.close()
    os._exit(0)
