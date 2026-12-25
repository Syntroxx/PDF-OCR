"""Folienmodus (optional): Folien (Querformat) und unsicher gelesene Dokumentseiten (lohnt) liest zusätzlich
PaddleOCR – deutlich besser bei Diagrammbeschriftungen, Tabellen- und Zahlenbildern –, und beide Lesungen werden
Wort für Wort abgeglichen. PaddleOCR läuft in einer eigenen Python-Umgebung (gut 900 MB, nicht Teil des Programms): gesucht
wird sie im Ordner "paddle" neben dem Programm (paddle\\Scripts\\python.exe oder paddle\\python.exe) oder über
die Umgebungsvariable PDF_OCR_PADDLE (Pfad zu deren python.exe). Liegt neben diesem python.exe ein Ordner "modelle"
(portable Fassung: build_portable.py legt Umgebung und Modelle fertig bei), nimmt PaddleOCR die Modelle von dort statt
aus dem Benutzerprofil (_modelle). Das Programm startet in der Umgebung einmal je Lauf den
Lesedienst paddle_leser.py, auf langen Foliensätzen zwei davon (Lesedienste). Er liest nicht die ganze Seite, sondern den
Zuschnitt auf die Tinte, die nicht zur Folienvorlage gehört (tinten_rahmen). Auf Querformat-Seiten genügt dem Programm neben
PaddleOCR die verkürzte Lesung (engine.run_stage1); fällt PaddleOCR aus, liest es solche Seiten wieder voll.

Abgleich (abgleich): Lesung = Text, Box in pt, Quelle "P" (PaddleOCR) oder "T" (Tesseract-Ergebnis des
Programms), Wert (PaddleOCR: Zeilenwert 0..1, Programm: Konfidenz 0..100), Stütze (Zahl der Programm-Varianten
mit dieser Lesart). Wörter, die sich überdecken, bilden Gruppen (über beide Quellen verbunden). Gruppen nur einer
Quelle werden übernommen; auf Folien gilt das für Programm-Wörter nur, wenn sie für sich glaubhaft sind (_glaubhaft):
Wo PaddleOCR nichts gefunden hat, liest Tesseract meist Striche, Pfeile und Schraffuren. Haben beide etwas gelesen,
entscheidet der Vergleich des Inhalts (ohne Satzzeichen und Leerzeichen, entscheide):
  1. gleicher Inhalt, andere Zerlegung -> die feinere Zerlegung, wenn die gröbere ein ungültiges Wort enthält
     ("Koordinaten:0.9628" -> "Koordinaten:" "0.9628", "50my" -> "50" "m" "y"); Zahlen, wenn PaddleOCR selbst ein
     Leerzeichen liest (Datum "2. 1. 1756": gedruckt so breit wie ein Wortabstand, die aus Teilwörtern geschätzten Boxen
     zeigen die Lücke aber mal über, mal unter jeder Schwelle) oder die Teile des Programms wirklich Abstand haben
     ("216,43" bleibt gegen "21" "6,43"); die Zerlegung des Programms auch bei Wörtern,
     wenn seine Teile so getrennt stehen (PaddleOCR klebt Wörter über Lücken und Spalten zusammen:
     "Vorher/Nachher", "Gesamt-wirtschaftlicher") und dabei kein gültiges Wort in ungültige Stücke
     zerfällt (_luecke); gleiche Zerlegung -> die Lesung mit öffnendem Anführungszeichen (PaddleOCR lässt "„" oft aus),
     (Reste einer anderen Programm-Variante im selben Wort, "on" in "[gon]", zählen dabei nicht: _geist)
  2. eine Lesung enthält die andere -> die vollständigere, wenn sie zusätzliche Wörter hat ("= 4,24" statt
     "4,24") oder von sehr sicherem PaddleOCR stammt ("AttributeTable" statt "Attribute"); ein Zeichen mehr im
     selben Wort reicht nicht ("Im]" gegen "[m]"). Klebt PaddleOCR Zahlen zusammen ("0-1-2-1", "1)(3.23b)"),
     die das Programm getrennt liest, wird dessen Zerlegung übernommen und der Rest als eigene Zahl ergänzt;
     Bezeichner mit tiefgestellter Ziffer ("X1" gegen "X,", "YN1," gegen "Y") und Hochzahlen ("10-4") bleiben ganz,
  3. beide Lesungen fast gleich -> die gültige Programm-Lesung, wenn die ungültige von PaddleOCR einen typischen
     Lesefehler zeigt (Buchstabe statt Ziffer "8o.97o,82", ausgelassene Buchstaben "Krnkenversicherung",
     "Pficht", fremde Akzente "Laşerscanner" – auch sehr sicheres PaddleOCR liest auf Scans so); dann ein Wort,
     das selbst im Wörterbuch steht, gegen eine bloße Zusammensetzung; sonst bei sehr sicherem PaddleOCR dieses
     (das Wörterbuch allein ist kein guter Schiedsrichter: es kennt "Quadranten" nicht, nimmt aber
     "Quadronten" als Zusammensetzung an),
  4. sonst die Lesung mit deutlich mehr gültigen Wörtern (Wörterbuch, Zahl, Zahl mit Einheit, Formelzeichen);
     bei höchstens drei Zeichen sagt das Wörterbuch nichts ("OF", "Or") und zählt nur gegen unsicheres PaddleOCR,
  5. sonst PaddleOCR – außer PaddleOCR ist unsicher und das Programm sicher.
So blockiert eine falsche Lesung der einen Engine die richtige der anderen nicht."""
import collections
import contextlib
import copy
import hashlib
import html
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
import pymupdf

import lexicon
from sprache import T

HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
PADDLE_DPI = 200          # Auflösung des Seitenbilds für PaddleOCR (wie im Versuch gemessen)
PADDLE_MPIXELS = 4.5      # Obergrenze des Seitenbilds für PaddleOCR: Folie 16:9 und A4 in 200 dpi (4,0 bzw.
                          # 3,9 MP) bleiben unverändert, Großformate (A3 7,8 MP, A0 62 MP) werden kleiner gelesen
# Speicherspitze des Lesedienstes, gemessen über ein Windows-Job-Objekt (2026-10-27): Modellstart 0,87 GB,
# Folie 4,0 MP 3,78 GB, A4-Text 3,9 MP 3,78 GB, 10,9 MP 8,86 GB – also etwa 0,9 GB + 0,73 GB je Megapixel
# des größten Bilds; die Spitze bleibt belegt, solange der Dienst läuft (mit oneDNN, 2026-10-30, über 15 Seiten
# verschiedener Formate: 3,68 GB). Mit Reserve:
PADDLE_RESERVE = (0.9 + 0.75 * PADDLE_MPIXELS) * 2 ** 30
ZWEI_AB_SEITEN = 6        # zweiter Lesedienst ab so vielen Seiten mit Bildinhalt (dichte Scans brauchen je Seite über 20 s)
ZWEI_AB_KERNEN = 8        # ... und so vielen logischen Kernen
ZWEI_SPEICHER = 4 * 2 ** 30   # ... und wenn neben beiden Diensten so viel Arbeitsspeicher frei bleibt
START_TIMEOUT = 300       # s bis der Lesedienst bereit ist (Modelle laden; beim ersten Mal länger)
PAGE_TIMEOUT = 300        # s je Seite; danach wird der Dienst beendet und die Seite ohne PaddleOCR übernommen
VL_START_TIMEOUT = 600    # s bis Qwen (~10 s) oder PaddleOCR-VL bereit ist (Modell von 1,8 GB laden, beim ersten Mal übersetzen: ~70 s)
VL_TIMEOUT = 600          # s je Seite für Qwen oder PaddleOCR-VL (gemessen 2-45 s auf einer RTX 4060 Ti; passt das Modell nicht
                          # ganz auf die Grafikkarte, rechnet llama.cpp einen Teil auf dem Prozessor: mit 4,6 GB frei halb so schnell)
GPU_NACHEINANDER = True   # PaddleOCR-VL und die Formeln auf der Grafikkarte rechnen nacheinander, nicht gleichzeitig
MAX_FAILURES = 2          # danach liest der Lauf ohne PaddleOCR weiter
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PUNCT = ".,;:!?()[]{}\"'„“”‚‘’«»-–—|/\\*·"
_FIX = str.maketrans({"­": "-", "ꞏ": "·", "‐": "-", "‑": "-", "−": "-", "﴾": "(", "﴿": ")"})
UNIT = r"(m|mm|cm|dm|km|m²|m³|cm²|cm³|dm²|dm³|km²|ha|gon|mgon|cgon|grad|°|%|s|h)"
_NUMBER = re.compile(rf"^[+\-~±]?\d+([.,]\d+)*{UNIT}?$")
_UNIT_ONLY = re.compile(rf"^{UNIT}$")
_GLUED_NUMBERS = re.compile(r"^[+-]?\d[\d.,]*([+-]\d[\d.,]*)+$")   # "0-1-2-1": Zahlen ohne Abstand
_NUMERIC = re.compile(r"^[+-]?\d[\d.,]*$")
_GRIECHISCH = "αβγδεζηθλμξπσφψΓΔΘΛΞΠΣΦΨΩ"          # ohne die, die wie lateinische Buchstaben aussehen (ν, ο, ρ, χ, Α, Β …):
_POTENZ = re.compile(r"^10-\d{1,2}$")               # Hochzahl auf der Zeile: "10-4" für 10⁻⁴
# P1, YN1, F3, λ2: tiefgestellte Ziffern liest das Programm als "," oder ";"
_BEZEICHNER = re.compile(rf"^[A-Za-z{_GRIECHISCH}]{{1,3}}\d{{1,2}}$")
_JUNCTION = re.compile(r"[()\[\]+\-/]")           # Trennstelle zwischen angeklebter Zahl und Rest: "1)(3.23b)"
_MATH = re.compile(r"^[=+\-<>≤≥~±·×/]{1,2}$")
_SHORT = re.compile(rf"^[A-Za-zÄÖÜäöü{_GRIECHISCH}0-9]{{1,2}}[)']?$")     # Bezeichner: a, b), P, x', S2, λM
_ACRONYM = re.compile(r"^[A-ZÄÖÜ]{2,6}$")                  # MS, DDR, ASMW
_AUFZAEHLUNG = re.compile(r"^\(?(?:[a-zA-Z]|[ivx]{2,4})\)[.:,]?$")   # a) d) (c) iii): so gedruckt, kein Lesefehler
# Ostasiatische Schriftzeichen (nach NFKC; "㎡" wird dabei zu "m2"): Das Modell von PaddleOCR kennt sie und liest
# damit auf deutschen Folien Linien, Ecken und Symbole ("厂", "一", "二", "网") – Tesseract kann sie nicht ausgeben
_FREMDSCHRIFT = re.compile("[⺀-鿿가-힯豈-﫿︰-﹏･-ﾟ\U00020000-\U0003ffff]")
# LaTeX-Reste des Erkennungsmodells, siehe _ohne_latex
_LATEX_AUF = re.compile(r"(?<=\w)[_^]?\{|(?<=\w)\^(?=[-+\d])")
_LATEX_TIEF = re.compile(r"^(\W*[^\W_]{1,2})_([^\W_]{1,3}\W*)$")
# Stand der Abgleich-Regeln (entscheide, gueltig, lohnt, paddle_woerter und ihre Schwellen). Eingefroren für den
# unabhängigen Nachweis an einer neuen Vorlesung (test/LIESMICH.txt): wer die Regeln ändert, ändert auch diesen
# Stand – und eine schon damit gemessene Vorlesung gilt danach nicht mehr als unabhängig.
# 2026-10-29: Wörter mit ostasiatischen Schriftzeichen verworfen (gefunden am Entwicklungssatz).
# 2026-10-29b: "§"/"§§" gültig (gefunden am Prüfsatz nach dessen unabhängiger Messung).
# 2026-10-29c: in Fraktur-Bereichen keine Lesungen von PaddleOCR (engine.FRAKTUR_OHNE_PADDLE; Entwicklungssatz
#              eine Fraktur-Folie: 73,4 % mit, 92,6 % ohne PaddleOCR); gestreckte Bilder liest das Programm entzerrt.
# 2026-10-29d: PaddleOCR nur auf Seiten mit eigenem Bildinhalt (Bildinventar) – an keiner Seite mit
#              Wahrheit ändert das etwas (alle haben eigene Bilder), reine Textfolien sparen die Lesung.
# 2026-10-30: zusammengefügte Wörter ("C elsius" -> "Celsius") behalten die Stütze ihres schwächeren Teils statt 1
#             (wirkt nur auf lohnt bei Hochformatseiten; auf 17 solchen Seiten – Zeitschriften- und Übungsscans, Faxe –
#             ändert sich die Auswahl nicht).
# 2026-10-30b: gleicher Inhalt: öffnende Anführungszeichen des Programms bleiben (PaddleOCR lässt "„" oft aus); gestreckte
#              Bilder liest PaddleOCR zusätzlich entzerrt (eine Folie: 173 -> 183 von 197 Wörtern).
# 2026-11-02b: PaddleOCR folgt der Lage, in der das Programm den Text gefunden hat (falsches /Rotate auf Scans), Wortboxen sehr langer
#              Zeilen bleiben in der Zeile.
# 2026-11-02: LaTeX-Reste des Erkennungsmodells entfernt (P_{1} -> P1; drei Vorlesungen: etwa 40 Wörter); PaddleOCR liest
#             den Zuschnitt auf die Tinte ohne Folienvorlage (tinten_rahmen) und bei Wiederholungen nicht erneut; Zeilen
#             unter MIN_SCORE entfallen; auf Folien fallen Programm-Wörter ohne Gegenstück weg, die für sich nicht
#             glaubhaft sind (_glaubhaft), und unsichere Symbole stören den Vergleich nicht mehr.
# 2026-11-02c: Querformat-Seiten, die PaddleOCR mitliest, kommen mit der verkürzten Programm-Lesung in den Abgleich (engine.run_stage1):
#              nur 400 dpi, ohne Ganzseiten-Nachlese "norm"; die Regeln selbst sind unverändert.
# 2026-11-09: gleicher Inhalt, andere Zerlegung: die Zerlegung des Programms auch bei Wörtern, wenn seine Teile wirklich getrennt
#             stehen (_luecke; Entwicklungssatz: 5 Gruppen, +10 Treffer, keine falsch; Regression +2, Normalmodus unberührt).
# 2026-11-09b: Zahlen wie gedruckt getrennt, wenn PaddleOCR ein Leerzeichen liest (Entscheidung des Nutzers: Leerzeichen wie im
#              Druckbild; gemessen im Buchscan gb: Lücke nach dem Datumspunkt 0,53 Ziffernhöhen, Wortabstand 0,43, Ziffern 0,10).
# 2026-11-23: PaddleOCR auch auf Hochformat-Scans unter LOWRES_DPI (lohnt); Aufzählungszeichen "d)" gültig (gueltig);
#             Komposita beginnen nicht mehr mit kurzen kleingeschriebenen Listeneinträgen (lexicon._kopf: "ausw"+"Erle").
ABGLEICH_STAND = "2026-11-23"
OVERLAP = 0.3          # Anteil der kleineren Box, ab dem sich zwei Wörter überdecken
SURE_CONF = 90         # Programm sicher
UNSURE_SCORE = 0.85    # PaddleOCR unsicher
CERTAIN_SCORE = 0.97   # PaddleOCR sehr sicher
MIN_SCORE = 0.7        # Zeilen von PaddleOCR darunter entfallen (19 Folien: unter 0,5 0 richtige gegen 5 falsche Wörter; seit der
                       # Erkennungsschwelle 0,5 in paddle_leser kommen dazwischen v.a. Kästen über mehrere gebogene Zeilen)
ZEILE_ZU_BREIT = 1.02  # Teilwörter breiter als die Zeile um diesen Faktor werden auf sie zurückgeholt
LAGE_ANTEIL = 0.7      # so viel des gelesenen Texts muss in einer Lage stehen, damit PaddleOCR ihr folgt
LAGE_ZEICHEN = 40      # ... und mindestens so viele Zeichen
MIN_CONF = 60          # darunter verdrängt das Programm keine Lesung von PaddleOCR (gleicher Inhalt)
SYMBOL_CONF = 90       # Folien: Programm-Wörter nur aus Zeichen (=, +, |) gelten darunter nichts
KURZ = 3               # bis zu so vielen Zeichen sagt das Wörterbuch nichts ("OF", "Or" gegen "F3")
SUPERSET_CONF = 70     # Programm-Lesung, die mehr enthält oder gültiger ist als PaddleOCR, erst ab hier
MARGIN = 0.25          # so viel mehr gültige Wörter muss eine Lesung haben, um die andere zu schlagen
UNSURE_SHARE = 0.05    # Hochformat: PaddleOCR erst, wenn so viele Wörter des Programms unsicher sind
LOWRES_DPI = 150       # ... oder wenn die Seite ein Scan mit geringerer Auflösung ist
VORLAGE_ANTEIL = 0.3  # ein Bild auf so vielen Seiten (mindestens 3) gehört zur Folienvorlage (Logo, Hintergrund)
BILD_MIN = 0.002      # kleinere Bilder (Anteil der Seitenfläche) sind Schmuck: Aufzählungszeichen, Symbole
VORLAGE_MAX = 0.5     # Bilder ab diesem Anteil der Seite gehören nie zur Vorlage (Scans)
RAHMEN_DPI = 36       # Auflösung, in der Folienvorlage und Tinte der Seite verglichen werden
RAHMEN_SEITEN = 15    # so viele Seiten bestimmen die Vorlage, gleichmäßig verteilt
RAHMEN_ABWEICHUNG = 8 # Grauwerte: so weit dürfen gleiche Stellen voneinander abweichen
RAHMEN_WEISS = 250    # heller gilt ein Feld dieser Auflösung als leer
RAHMEN_RAND = 4.0     # pt Abstand um die Tinte beim Zuschnitt
RAHMEN_NUTZEN = 0.85  # ab diesem Anteil der Seite lohnt der Zuschnitt nicht
VORLAGE_MEHRHEIT = 0.75  # Schrift der Vorlage: Felder, die auf so vielen der Musterseiten gleich aussehen (folienvorlagen)
VORLAGE_WORT = 0.3    # ein Wort einer Folie liegt auf der Schrift der Vorlage, wenn so viel seines Rechtecks ihre Tinte ist …
VORLAGE_ANDERS = 0.2  # … und die Seite dort höchstens auf so viel davon anders aussieht als sie (Vorlagenschrift)
VORLAGE_STETIG = 0.5  # eine Stelle wird vereinheitlicht, wenn sie auf so vielen der passenden Folien gelesen wurde


@dataclass
class Lesung:
    text: str
    rect: pymupdf.Rect
    quelle: str               # "P" = PaddleOCR, "T" = Programm (Tesseract)
    wert: float
    stuetze: int = 1
    wort: object = None       # Programm: das Wort der Engine (bleibt unverändert, wenn es gewählt wird)
    zeile: tuple = None       # PaddleOCR: Box der ganzen Zeile (pt) -> gemeinsame Grundlinie in der Textebene
    rot: int = 0              # PaddleOCR: Leserichtung (senkrechte Zeilen 90)
    ersetzt: list = field(default_factory=list)   # PaddleOCR: Programm-Lesungen, an deren Stelle sie tritt


# --------------------------------------------------------------------------------------------
# Seitenbild und Speicher
# --------------------------------------------------------------------------------------------

def paddle_dpi(width, height):
    """Auflösung des Seitenbilds für PaddleOCR (Seitengröße in pt): PADDLE_DPI, bei Großformaten so weit
    weniger, dass das Bild höchstens PADDLE_MPIXELS hat (Speicher und Zeit des Lesedienstes wachsen mit)."""
    area = width * height / 72 ** 2                    # Quadratzoll
    return min(PADDLE_DPI, (PADDLE_MPIXELS * 1e6 / max(area, 1e-6)) ** 0.5)


def bild_speicher(width, height):
    """Zusätzlicher Speicher einer Seite im Folienmodus im Programm selbst (Byte): das eigene Seitenbild für
    PaddleOCR (RGB), seine gedrehte Fassung, Graustufen für die Tintenprüfung und das PNG für den Lesedienst."""
    px = width * height / 72 ** 2 * paddle_dpi(width, height) ** 2
    return 12 * px


# --------------------------------------------------------------------------------------------
# Seitenart
# --------------------------------------------------------------------------------------------

class Bildinventar:
    """Die Bilder eines Dokuments, einmal erfasst: welche gehören zur Folienvorlage (Logo, Schmuck), und welche
    Seite hat eigenen Bildinhalt, auf dem PaddleOCR etwas finden kann.
    Ein Vorlagenbild erkennt man am Inhalt (Prüfsumme der gespeicherten Bilddaten und Pixelgröße), nicht an der
    Objektnummer – zusammengefügte PDFs und Auszüge legen das Logo je Seite neu ab – und nicht an Größe und Lage
    allein: verschieden beschriftete Diagramme im selben Platzhalter sind Inhalt. Vorlage ist ein Bild, das auf
    mindestens VORLAGE_ANTEIL der Seiten (und mindestens 3) wiederkehrt; große Bilder (ab VORLAGE_MAX der Seite)
    zählen nie dazu."""

    def __init__(self, doc):
        self._inhalt = {}                            # xref -> Prüfsumme der Bilddaten
        self.seiten = []                             # je Seite [(Kennung, Anteil an der Seitenfläche)]
        for page in doc:
            area = page.rect.get_area()
            self.seiten.append([(self._kennung(doc, page, b), (pymupdf.Rect(b["bbox"]) & page.rect).get_area() / area)
                                for b in page.get_image_info(xrefs=True)])
        count = collections.Counter(k for bilder in self.seiten for k in {k for k, f in bilder if f < VORLAGE_MAX})
        self.vorlage = {k for k, n in count.items() if n >= max(3, VORLAGE_ANTEIL * len(doc))}

    def _kennung(self, doc, page, b):
        x = b.get("xref") or 0
        if not x:                                    # eingebettetes Bild ohne Objekt: nie Vorlage
            return ("inline", page.number, tuple(b["bbox"]))
        if x not in self._inhalt:
            try:
                self._inhalt[x] = hashlib.md5(doc.xref_stream_raw(x) or b"").hexdigest()
            except Exception:                        # noqa: BLE001 – unlesbar: als eigenes Bild behandeln
                self._inhalt[x] = f"xref{x}"
        return self._inhalt[x], b["width"], b["height"]

    def eigener_bildinhalt(self, page):
        """Kann PaddleOCR auf dieser Seite Bildtext finden? Nur bei einem eigenen Bild (nicht aus der Vorlage, nicht
        winzig) oder ganz ohne echten Text (Scan, Zeichnung). Auf reinen Textfolien ist das Logo der Vorlage das
        einzige Bild – PaddleOCR fände dort nichts (zwei Foliensätze: 29 von 56 und 46 von 60 Folien)."""
        if any(k not in self.vorlage and f >= BILD_MIN for k, f in self.seiten[page.number]):
            return True
        return not page.get_text("words")


ZEICHNUNG_MIN = 40        # Pfade: Handschrift als Vektorzeichnung (Notiz-Apps) hat auf einer Seite weit mehr Striche


def viel_zeichnung(page):
    """Viele gezeichnete Pfade (Handschrift aus einer Notiz-App, Formeln als Zeichnung)?"""
    try:
        return len(page.get_drawings()) >= ZEICHNUNG_MIN
    except Exception:                                   # noqa: BLE001  (fehlerhafte Zeichenbefehle: dann eben nicht)
        return False


def graubild(page):
    """Seite als Graubild in RAHMEN_DPI, wie das Seitenbild flächig verkleinert (gerendert in doppelter Auflösung)."""
    pix = page.get_pixmap(dpi=2 * RAHMEN_DPI, colorspace=pymupdf.csGRAY, alpha=False)
    return cv2.resize(np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width),
                      (pix.width // 2, pix.height // 2), interpolation=cv2.INTER_AREA)


Vorlagen = collections.namedtuple("Vorlagen", "rahmen schrift")
KEINE_VORLAGE = Vorlagen(None, None)


def folienvorlagen(doc):
    """Was auf den Musterseiten (bis RAHMEN_SEITEN, gleichmäßig verteilt) gleich aussieht (Logo, Fußzeile, Zierlinien), als
    Graubilder in RAHMEN_DPI, sonst weiß -> Vorlagen(rahmen, schrift); KEINE_VORLAGE bei zu wenigen Seiten, gedrehten Seiten oder
    verschiedenen Formaten im Muster. Verglichen wird der Grauwert, nicht bloß "hier ist Tinte": Bildtext auf einem farbigen Band
    der Vorlage bleibt Inhalt.
      rahmen (Zuschnitt für PaddleOCR, tinten_rahmen): gleich auf fast allen Musterseiten (10. bis 90. Perzentil).
      schrift (ohne_vorlagenschrift): gleich auf VORLAGE_MEHRHEIT der Musterseiten. Titel- und Abschnittsfolien zeigen das Logo
      oft anders; nach "fast allen" blieben davon 108 von 340 Logo-Wörtern stehen (ein Foliensatz mit 62 Folien)."""
    n = len(doc)
    if n < 5:
        return KEINE_VORLAGE
    seiten = [doc[k * n // min(n, RAHMEN_SEITEN)] for k in range(min(n, RAHMEN_SEITEN))]
    if any(p.rotation for p in seiten) or len({(round(p.rect.width), round(p.rect.height)) for p in seiten}) > 1:
        return KEINE_VORLAGE
    bilder = [graubild(p) for p in seiten]
    if len({b.shape for b in bilder}) > 1:             # Formate gerundet gleich, im Raster aber nicht (z.B. 719,6 und 720,4 pt)
        return KEINE_VORLAGE
    stapel = np.stack(bilder)
    unten, mitte, oben = np.percentile(stapel, [10, 50, 90], axis=0)
    gleich = (np.abs(stapel - mitte) <= RAHMEN_ABWEICHUNG).mean(axis=0)
    return Vorlagen(np.where(oben - unten <= RAHMEN_ABWEICHUNG, mitte, 255).astype(np.uint8),
                    np.where(gleich >= VORLAGE_MEHRHEIT, mitte, 255).astype(np.uint8))


def folienvorlage(doc):
    """Nur die Vorlage für den Zuschnitt (folienvorlagen(doc).rahmen) oder None."""
    return folienvorlagen(doc).rahmen


def _flaeche(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _schnitt(a, b):
    return _flaeche((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))


def _box(w):
    return (w.x0, w.y0, w.x1, w.y1)


class Vorlagenschrift:
    """Schrift der Folienvorlage (Logo, Fußzeile als Bild) einheitlich auf allen Folien. Die Erkennung liest sie auf jeder Folie
    neu – meist richtig, manchmal verstümmelt oder gar nicht (ein Foliensatz mit 62 Folien: 340 Wörter im Logo;
    ein kurzes Wort nur auf 51 Folien gelesen). Sie bleibt in der Textebene – alles Sichtbare soll kopierbar sein –, aber je
    Stelle mit derselben Lesung: der häufigsten, in der mittleren Box dieser Lesungen (vorrangig der zeichengenauen, genau), auf
    jeder Folie, die dort wie die Vorlage
    aussieht, auch wo die Erkennung auf dieser Folie nichts las.
    Ein Wort liegt auf der Vorlagenschrift, wenn mindestens VORLAGE_WORT seines Rechtecks ihre Tinte ist und die Seite dort
    höchstens auf VORLAGE_ANDERS davon um mehr als RAHMEN_ABWEICHUNG von ihr abweicht – Feld für Feld, ohne die Kantentoleranz des
    Zuschnitts: Anderer Text an derselben Stelle (Titelfolie), ein Bild über dem Logo und Bildtext auf einem Band der Vorlage
    bleiben Wörter der Folie. Vereinheitlicht wird eine Stelle nur, wenn sie auf mindestens VORLAGE_STETIG der Folien, die dort
    passen, und auf mindestens drei gelesen wurde; seltene Lesungen (Ziffern aus einer Zierleiste) bleiben, wie sie sind, ebenso
    jede Stelle, an der eine Folie ein eigenes Wort hat.
    nimm(i, words, page) je Folie (Wörter mit x0, y0, x1, y1 in pt der ungedrehten Seite, page mit Drehung 0), am Ende
    woerter() -> {Folie: ihre Wörter}; stellen = Zahl der vereinheitlichten Stellen."""

    def __init__(self, schrift, genau=None):
        """genau(Wort) -> True, wenn seine Box den Zeichen folgt (Tesseract); die gemeinsame Box einer Stelle kommt aus diesen
        Lesungen, sofern es welche gibt. PaddleOCR schätzt Wortboxen aus der Zeile – an einem zweizeiligen Logo lagen sie 4–6 pt
        zu tief (GwpA-Folien), und als Mehrheit hätten sie die genaue Box von Tesseract verdrängt."""
        self.schrift = schrift
        self.genau = genau or (lambda w: True)
        self.vorl = schrift < RAHMEN_WEISS
        self.seiten = {}      # Folie -> (Wörter auf der Vorlagenschrift, übrige Wörter, Abweichung gepackt, Breite, Höhe)
        self.stellen = 0

    def _passt(self, box, anders, breite, hoehe):
        """Liegt box auf der Schrift der Vorlage, und sieht die Seite dort aus wie sie?"""
        h, b = self.schrift.shape
        x0, y0 = max(0, int(box[0] * b / breite)), max(0, int(box[1] * h / hoehe))
        x1 = min(b, max(x0 + 1, int(np.ceil(box[2] * b / breite))))
        y1 = min(h, max(y0 + 1, int(np.ceil(box[3] * h / hoehe))))
        if x1 <= x0 or y1 <= y0:
            return False
        return self.vorl[y0:y1, x0:x1].mean() >= VORLAGE_WORT and anders[y0:y1, x0:x1].mean() <= VORLAGE_ANDERS

    def nimm(self, i, words, page):
        """Merkt sich die Wörter der Folie i bis woerter(). -> False, wenn die Seite nicht verglichen werden kann (anderes Format
        als die Musterseiten, nicht darstellbar): Dann bleiben ihre Wörter, wie sie sind."""
        try:
            klein = graubild(page)
        except Exception:                              # noqa: BLE001
            return False
        if klein.shape != self.schrift.shape:
            return False
        anders = np.abs(klein.astype(np.int16) - self.schrift.astype(np.int16)) > RAHMEN_ABWEICHUNG
        breite, hoehe = page.rect.width, page.rect.height
        auf, rest = [], []
        for w in words:
            (auf if self._passt(_box(w), anders, breite, hoehe) else rest).append(w)
        self.seiten[i] = (auf, rest, np.packbits(anders), breite, hoehe)
        return True

    def woerter(self):
        """-> {Folie: (ihre übrigen Wörter, die Vorlagenschrift)} für alle gemerkten Folien – getrennt, damit die Textebene die
        Vorlagenschrift als eigenen Block schreibt: Sonst bildete sie mit einer Inhaltszeile gleicher Höhe eine Zeile, und deren Box
        rutschte auf die Grundlinie des Logos (ein Foliensatz: "Hersteller" 10 pt). Lesungen derselben Stelle findet der
        Vergleich der Boxen (Überlappung mindestens die Hälfte der größeren; größere Boxen zuerst). Was sich mit einem gesetzten
        Wort deckt (Bruchstücke wie "Tech", verstümmelte Lesungen), entfällt."""
        h, b = self.schrift.shape
        alle = sorted(((i, w) for i, (auf, *_) in self.seiten.items() for w in auf),
                      key=lambda p: (-_flaeche(_box(p[1])), p[1].y0, p[1].x0, p[0]))
        gruppen = []                                   # (Bezugsbox, [(Folie, Wort)])
        for i, w in alle:
            box = _box(w)
            g = next((g for g in gruppen if _schnitt(box, g[0]) >= 0.5 * max(_flaeche(box), _flaeche(g[0]))), None)
            if g is None:
                gruppen.append((box, [(i, w)]))
            else:
                g[1].append((i, w))
        stellen = []                                   # (mittlere Box, Vorbild, Folien mit Lesung, Folien, die dort passen)
        for _, glieder in gruppen:
            zahl = collections.Counter(w.text for _, w in glieder)
            text = min(zahl, key=lambda t: (-zahl[t], t))
            gleich = [(i, w) for i, w in glieder if w.text == text]
            gleich = [p for p in gleich if self.genau(p[1])] or gleich
            mitte = tuple(float(np.median([_box(w)[k] for _, w in gleich])) for k in range(4))
            vorbild = min(gleich, key=lambda p: (sum(abs(a - c) for a, c in zip(_box(p[1]), mitte)), p[0]))[1]
            stellen.append((mitte, vorbild, {i for i, _ in glieder}, set()))
        for i, (_, _, gepackt, breite, hoehe) in self.seiten.items():
            anders = np.unpackbits(gepackt, count=h * b).reshape(h, b).astype(bool)
            for mitte, _, _, passend in stellen:
                if self._passt(mitte, anders, breite, hoehe):
                    passend.add(i)
        einheitlich = [s for s in stellen if len(s[2]) >= max(3, VORLAGE_STETIG * len(s[2] | s[3]))]
        self.stellen = len(einheitlich)
        out = {}
        for i in sorted(self.seiten):
            auf, rest = self.seiten[i][:2]
            gesetzt = []
            for mitte, vorbild, gelesen, passend in einheitlich:
                if i not in gelesen and i not in passend:
                    continue
                if any(_schnitt(_box(r), mitte) >= 0.5 * min(_flaeche(_box(r)), _flaeche(mitte)) for r in rest):
                    continue                           # die Folie hat dort ein eigenes Wort
                w = copy.copy(vorbild)
                w.x0, w.y0, w.x1, w.y1 = mitte
                if hasattr(w, "order"):
                    w.order = None                     # Platz in der Lesereihenfolge nach dieser Folie (engine.reading_order)
                gesetzt.append(w)
            eigene = [w for w in auf if not any(_schnitt(_box(w), _box(g)) >= 0.5 * min(_flaeche(_box(w)), _flaeche(_box(g)))
                                                for g in gesetzt)]
            out[i] = rest, sorted(gesetzt + eigene, key=lambda w: (w.y0, w.x0))
        return out


def tinten_rahmen(rgb, px_per_pt, vorlage=None):
    """Zuschnitt des Seitenbilds für PaddleOCR: umschließendes Rechteck der Tinte, die nicht zur Folienvorlage gehört
    -> (x0, y0, x1, y1) in Pixeln, oder None (kaum Ersparnis oder keine eigene Tinte: dann die ganze Seite).
    70 % der Zeit von PaddleOCR gehen in die Texterkennung auf der ganzen Fläche, die Bilder nehmen auf Folien im
    Mittel nur ein Drittel davon ein. Der Vergleich läuft in RAHMEN_DPI: unempfindlich gegen Kantenglättung, und in der
    flächigen Verkleinerung geht dünne Schrift nicht unter; nur Haarlinien außerhalb der Bilder (Zierlinien der Fußzeile,
    die je Seite anders liegen) fallen weg und ziehen den Rahmen nicht über die ganze Seite."""
    grau = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    h, b = grau.shape
    if vorlage is None or abs(b * vorlage.shape[0] - h * vorlage.shape[1]) > 0.02 * h * vorlage.shape[1]:
        vorlage = np.full((round(h * RAHMEN_DPI / 72 / px_per_pt), round(b * RAHMEN_DPI / 72 / px_per_pt)), 255, np.uint8)
    klein = cv2.resize(grau, vorlage.shape[::-1], interpolation=cv2.INTER_AREA)
    kern = np.ones((3, 3), np.uint8)                   # Kanten der Vorlage dürfen ein Feld danebenliegen
    tinte = (klein < RAHMEN_WEISS) & ((klein.astype(np.int16) < cv2.erode(vorlage, kern).astype(np.int16) - RAHMEN_ABWEICHUNG)
                                      | (klein > cv2.dilate(vorlage, kern)))
    punkte = cv2.findNonZero(cv2.morphologyEx(tinte.astype(np.uint8), cv2.MORPH_OPEN, np.ones((2, 2), np.uint8)))
    if punkte is None:
        return None
    x, y, w, t = cv2.boundingRect(punkte)
    fx, fy, rand = b / klein.shape[1], h / klein.shape[0], RAHMEN_RAND * px_per_pt
    x0, y0 = max(0, int(x * fx - rand)), max(0, int(y * fy - rand))
    x1, y1 = min(b, int((x + w) * fx + rand) + 1), min(h, int((y + t) * fy + rand) + 1)
    return None if (x1 - x0) * (y1 - y0) >= RAHMEN_NUTZEN * h * b else (x0, y0, x1, y1)


def aus_zuschnitt(lesungen, rahmen, px_per_pt, rgb):
    """Lesungen aus dem Zuschnitt zurück auf die Seite (rahmen: Pixel in rgb, dem ganzen Seitenbild). Eigene Tinte liegt
    RAHMEN_RAND vom Rand des Zuschnitts entfernt und nie außerhalb. Reicht eine Zeile bis an den Rand und läuft dort
    draußen Tinte weiter, schneidet er die Vorlage an: Das Wort an diesem Ende hat PaddleOCR nur zum Teil gesehen
    ("er" aus "Rechner") und entfällt, bei Schnitt oben oder unten die ganze Zeile."""
    x0, y0, x1, y1 = rahmen
    band = int(RAHMEN_RAND * px_per_pt)
    ox, oy = x0 / px_per_pt, y0 / px_per_pt

    def tinte(bild):
        return bild.size and bild.min() < RAHMEN_WEISS
    zeilen = {}
    for p in lesungen:
        zeilen.setdefault(p.zeile, []).append(p)
    weg = set()
    for zeile, ws in zeilen.items():
        l, o, r, u = (v * px_per_pt for v in zeile)
        reihen = slice(y0 + max(0, int(o)), y0 + int(u) + 1)
        spalten = slice(x0 + max(0, int(l)), x0 + int(r) + 1)
        if (o < 2 and tinte(rgb[max(0, y0 - band):y0, spalten])) or (u > y1 - y0 - 2 and tinte(rgb[y1:y1 + band, spalten])):
            weg.update(id(w) for w in ws)
            continue
        if l < 2 and tinte(rgb[reihen, max(0, x0 - band):x0]):
            weg.add(id(min(ws, key=lambda w: w.rect.x0)))
        if r > x1 - x0 - 2 and tinte(rgb[reihen, x1:x1 + band]):
            weg.add(id(max(ws, key=lambda w: w.rect.x1)))
    out = [p for p in lesungen if id(p) not in weg]
    for p in out:
        p.rect += (ox, oy, ox, oy)
        p.zeile = (p.zeile[0] + ox, p.zeile[1] + oy, p.zeile[2] + ox, p.zeile[3] + oy)
    return out


def text_lage(words):
    """Lage des Texts nach der Lesung des Programms (Drehung gegen den Uhrzeigersinn, die das ungedrehte Seitenbild aufrecht
    stellt) oder None (zu wenig Text oder gemischt). Kopierer speichern Scans mit falschem /Rotate: In der Anzeige liegt der Text
    dann seitlich; die Erkennung merkt das und liest gedreht neu (engine._ocr_upright), PaddleOCR muss derselben Lage folgen."""
    je_lage = collections.Counter()
    for w in words:
        je_lage[w.rot % 360] += len(w.text)
    gesamt = sum(je_lage.values())
    if gesamt < LAGE_ZEICHEN:
        return None
    rot, n = je_lage.most_common(1)[0]
    return (-rot) % 360 if n >= LAGE_ANTEIL * gesamt else None


def lohnt(words, quer, dpi=None):
    """Lohnt PaddleOCR auf dieser Seite? words: Ergebnis des Programms (Wörter mit conf und support), dpi: Auflösung,
    in der die Seite gelesen wird (bei Scans die des Scans).
    Querformat (Folie): immer – dort liest PaddleOCR Bildtext deutlich besser. Hochformat (Dokument, Scan): nur,
    wenn das Programm unsicher ist (mindestens UNSURE_SHARE der Wörter mit Konfidenz unter 80 oder von nur einer
    Variante gelesen, oder gar nichts gelesen) – auf sauberen Text-Scans liest das Programm schon fast fehlerfrei
    (gemessen 99,7 % gegen 99,5 % mit PaddleOCR) und PaddleOCR kostete nur Zeit; auf Lehrbuch-
    seiten mit Tabellen und Formeln und auf schlechten Faxen dagegen hilft es (gemessen +15 bzw. +0,4 Punkte).
    Scans unter LOWRES_DPI immer: Hochskaliert liest das Programm dort sicher, aber falsch (100-dpi-Scan: "(§ Punkte)"
    statt "(8 Punkte)", "Auswerlemethoden", "Dr.-Ang")."""
    if quer or (dpi and dpi < LOWRES_DPI):
        return True
    ws = [w for w in words if any(c.isalnum() for c in w.text)]
    if not ws:
        return True
    return sum(w.conf < 80 or w.support == 1 for w in ws) >= UNSURE_SHARE * len(ws)


# --------------------------------------------------------------------------------------------
# PaddleOCR-Ergebnis -> Wörter
# --------------------------------------------------------------------------------------------

def canon(s):
    return unicodedata.normalize("NFKC", s).translate(_FIX).strip()


def _ohne_latex(token):
    """Das Erkennungsmodell schreibt Tief- und Hochgestelltes als LaTeX, oft nur halb: "P_{1}", "P_1", "Y{j", "G1}", "OF{3}",
    "10^-12". Gemeint ist dasselbe Zeichen auf der Zeile ("P1"); echte Mengenklammern ("{1,2}", "M={a}") bleiben."""
    t = _LATEX_TIEF.sub(lambda m: m[1] + m[2], _LATEX_AUF.sub("", token))
    return t.replace("}", "") if t.count("}") > t.count("{") else t


def _ohne_fremde_akzente(token):
    """Fremde Akzente, die das Erkennungsmodell auf deutsche Wörter setzt ("Schutż-", "Laşerscanner"), wenn das Wort sonst gültig ist."""
    if token.isascii():
        return token
    t = "".join(c if c.lower() in _GERMAN else unicodedata.normalize("NFD", c)[0] for c in token)
    return t if t != token and gueltig(t) == 1 and gueltig(token) < 1 else token


def _auf_zeile(c, viereck):
    """Zeichenbox (x0, y0, x1, y1) einer waagerechten, aber schrägen Zeile: oben und unten aus den Kanten des Zeilenvierecks an
    dieser Stelle. PaddleOCR gibt jedem Teilwort die Höhe der achsenparallelen Box der ganzen Zeile – auf schief fotografierten
    Seiten zwei, drei Zeilen hoch; das Wort lag dann in der Textebene am Zeilenanfang zu tief und am Ende zu hoch."""
    pts = sorted(viereck, key=lambda q: q[0])
    tl, bl = sorted(pts[:2], key=lambda q: q[1])
    tr, br = sorted(pts[2:], key=lambda q: q[1])

    def kante(a, b, x):
        return a[1] if b[0] == a[0] else a[1] + (x - a[0]) * (b[1] - a[1]) / (b[0] - a[0])
    oben = min(kante(tl, tr, c[0]), kante(tl, tr, c[2]))
    unten = max(kante(bl, br, c[0]), kante(bl, br, c[2]))
    if unten - oben < 0.25 * (c[3] - c[1]):            # Viereck passt nicht zur Box: lieber die Box
        return c
    return (c[0], max(c[1], oben), c[2], min(c[3], unten))


def paddle_woerter(lines, px_per_pt, verworfen=None):
    """Zeilen des Lesedienstes (Text, Wert, Zeilenbox, Teilwörter mit Box, Zeilenviereck; Pixel) -> Lesungen mit Box in pt.
    Die Teilwörter (z.B. "Variante", "1", ":" oder ") = ") enthalten teils Leerzeichen und decken sich nicht
    mit den Wörtern des Zeilentexts – zugeordnet wird deshalb zeichenweise: jedes Zeichen bekommt seinen Anteil
    an der Box seines Teilworts. Passen die Teilwörter nicht zum Text, wird die Zeilenbox gleichmäßig aufgeteilt.
    Bei senkrechten Zeilen liegen die Teilwörter untereinander: dort wird entlang der Höhe aufgeteilt.
    Wörter mit ostasiatischen Schriftzeichen fallen weg (Fehllesungen); dort gilt die Lesung des Programms.
    verworfen: Liste, an die solche Wörter mit ihrer Box (pt) angehängt werden (für Auswertungen)."""
    out = []
    for zeile in lines:
        text, score, lbox, parts = zeile[:4]
        viereck = zeile[4] if len(zeile) > 4 else None   # (ältere Zwischenspeicher haben es nicht)
        if score < MIN_SCORE:
            continue
        vertical = (lbox[3] - lbox[1]) > 1.5 * (lbox[2] - lbox[0]) and len(text.strip()) > 1
        a0, a1 = (1, 3) if vertical else (0, 2)          # Achse, entlang der aufgeteilt wird
        chars, flat = [], []                             # Box je Zeichen ohne Leerzeichen
        for w, b in parts:
            step = (b[a1] - b[a0]) / max(len(w), 1)
            for k, c in enumerate(w):
                if not c.isspace():
                    lo, hi = b[a0] + k * step, b[a0] + (k + 1) * step
                    chars.append((b[0], lo, b[2], hi) if vertical else (lo, b[1], hi, b[3]))
                    flat.append(c)
        if chars:                                        # sehr lange Zeilen: Teilwörter bis 13 % zu breit (Screenshots)
            lo, hi = min(c[a0] for c in chars), max(c[a1] for c in chars)
            if hi - lo > ZEILE_ZU_BREIT * (lbox[a1] - lbox[a0]):
                f = (lbox[a1] - lbox[a0]) / (hi - lo)
                chars = [tuple(lbox[a0] + (v - lo) * f if i % 2 == a0 % 2 else v for i, v in enumerate(c)) for c in chars]
        if "".join(flat) != "".join(text.split()):
            step = (lbox[a1] - lbox[a0]) / max(len(text), 1)
            chars = [((lbox[0], lbox[1] + k * step, lbox[2], lbox[1] + (k + 1) * step) if vertical else
                      (lbox[0] + k * step, lbox[1], lbox[0] + (k + 1) * step, lbox[3]))
                     for k, c in enumerate(text) if not c.isspace()]
        if viereck and len(viereck) == 4 and not vertical:
            chars = [_auf_zeile(c, viereck) for c in chars]
        line_rect = tuple(v / px_per_pt for v in lbox)
        pos = 0
        for token in text.split():
            cs = chars[pos:pos + len(token)]
            pos += len(token)
            if cs:
                box = (min(c[0] for c in cs), min(c[1] for c in cs), max(c[2] for c in cs), max(c[3] for c in cs))
                rect = pymupdf.Rect(*(v / px_per_pt for v in box))
                if _FREMDSCHRIFT.search(canon(token)):
                    if verworfen is not None:
                        verworfen.append((token, rect))
                    continue
                token = _ohne_fremde_akzente(_ohne_latex(token))
                if token:
                    out.append(Lesung(token, rect, "P", float(score), zeile=line_rect, rot=90 if vertical else 0))
    return out


# --------------------------------------------------------------------------------------------
# Abgleich
# --------------------------------------------------------------------------------------------

def gueltig(text):
    """Glaubwürdigkeit eines Worts: 1 = Wort aus dem Wörterbuch, Zahl (auch mit Einheit), Einheit,
    Formel- oder Paragraphenzeichen, 0.5 = kurzer Bezeichner oder Abkürzung (nicht prüfbar), 0 = sonst."""
    t = canon(text)
    if _MATH.match(t) or _AUFZAEHLUNG.match(t):
        return 1.0
    core = t.strip(PUNCT.replace("-", "")).rstrip("-")
    if not core:
        return 0.5
    if _NUMBER.match(core) or _POTENZ.match(core) or _UNIT_ONLY.match(core) or core in ("§", "§§") or lexicon.is_valid(core):
        return 1.0
    if _SHORT.match(core) or _ACRONYM.match(core):
        return 0.5
    return 0.0


def compact(texts):
    """Inhalt ohne Satzzeichen, Leerzeichen und Groß/Klein – das Minus vor einer Ziffer bleibt."""
    s = canon(" ".join(texts)).casefold()
    out = []
    for i, c in enumerate(s):
        if c.isspace() or (c in PUNCT and not (c == "-" and s[i + 1:i + 2].isdigit())):
            continue
        out.append(c)
    return "".join(out)


def _distance(a, b):
    """Editierabstand (Levenshtein)."""
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def _overlap(a, b):
    inter = a.rect & b.rect
    if inter.is_empty:
        return 0.0
    return inter.get_area() / max(min(a.rect.get_area(), b.rect.get_area()), 1e-6)


def _groups(words):
    """Zusammenhängende Gruppen sich überdeckender Wörter verschiedener Quelle (nach Höhe sortiert verglichen)."""
    parent = list(range(len(words)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    by_top = sorted(range(len(words)), key=lambda i: words[i].rect.y0)
    for n, i in enumerate(by_top):
        a = words[i]
        for j in by_top[n + 1:]:
            b = words[j]
            if b.rect.y0 >= a.rect.y1:
                break
            if a.quelle != b.quelle and _overlap(a, b) >= OVERLAP:
                parent[find(i)] = find(j)
    out = {}
    for i, w in enumerate(words):
        out.setdefault(find(i), []).append(w)
    return list(out.values())


def _apart(ws):
    """Stehen die Wörter (in Lesereihenfolge) wirklich getrennt – in verschiedenen Zeilen oder mit einem Abstand
    von mindestens 0,4 Zeilenhöhen? ("21" "6,43" mit 2 pt Abstand ist eine Zahl, "1" "2" "3" untereinander
    sind drei.)"""
    for a, b in zip(ws, ws[1:]):
        h = min(a.rect.height, b.rect.height)
        if min(a.rect.y1, b.rect.y1) - max(a.rect.y0, b.rect.y0) < 0.5 * h:
            continue
        if b.rect.x0 - a.rect.x1 < 0.4 * h:
            return False
    return True


def _luecke(p, t):
    """Gleicher Inhalt, das Programm zerlegt feiner: Stehen seine Teile wirklich getrennt (_apart; seine Wortboxen sind aus
    dem Bild gemessen, die von PaddleOCR nur anteilig aus Teilwörtern geschätzt), hat PaddleOCR Wörter über eine Lücke oder
    über Spalten hinweg zusammengeklebt ("Vorher/Nachher", "1990s-early-2000s", "Gesamt-wirtschaftlicher").
    Nur waagerechte Zeilen, und nicht, wenn dabei ein gültiges Wort in ungültige Stücke zerfiele ("Altersvertei" "lung")."""
    if any(w.rot for w in p) or not _apart(t):
        return False
    return not (all(gueltig(w.text) == 1 for w in p) and any(gueltig(w.text) == 0 for w in t))


def _dictionary(text):
    """Wort, das selbst im Wörterbuch steht (mindestens drei Buchstaben, keine Zusammensetzung)."""
    core = canon(text).strip(PUNCT)
    return len(core) >= 3 and core.replace("-", "").isalpha() and lexicon.in_dictionary(core)


_DIGIT_LOOKALIKE = str.maketrans("oOlI", "0011")
_GERMAN = set("äöüß")


def _subsequence(short, long):
    it = iter(long)
    return all(c in it for c in short)


def _strip_foreign_accents(s):
    """Akzente außer ä/ö/ü/ß entfernen ("ş" -> "s", "ļ" -> "l")."""
    return "".join(c if c in _GERMAN else unicodedata.normalize("NFKD", c)[0] for c in s)


def _paddle_misread(cp, ct):
    """Typische Lesefehler von PaddleOCR auf Scans – auch bei hoher Sicherheit: Buchstabe statt Ziffer in einer
    Zahl ("8o.97o,82"), ausgelassene Buchstaben ("Krnkenversicherung"), fremde Akzente ("Laşerscanner")."""
    if any(c.isdigit() for c in ct) and cp.translate(_DIGIT_LOOKALIKE) == ct:
        return True
    if len(cp) < len(ct) and _subsequence(cp, ct):
        return True
    return _strip_foreign_accents(cp) == ct


def _mean(ws):
    return sum(gueltig(w.text) for w in ws) / len(ws)


def _opening_quotes(ws):
    return sum(w.text.count("„") for w in ws)


def gueltige_zeichen(ws):
    """Menge gültigen Texts einer Lesung (Zeichen, nach Glaubwürdigkeit gewichtet)."""
    return sum(len(w.text) * gueltig(w.text) for w in ws)


def _split_glued(p, t, cp, ct):
    """PaddleOCR-Zahlenkette (ein Wort) gegen getrennt gelesene Zahlen des Programms: dessen Zerlegung übernehmen,
    der Rest der Kette (vorn/hinten) wird ein eigenes Wort mit dem passenden Teil der Box."""
    k = cp.find(ct)
    word = p[0]
    head, tail = cp[:k], cp[k + len(ct):]
    out = []
    r = word.rect
    if head:
        out.append(Lesung(head, pymupdf.Rect(r.x0, r.y0, max(r.x0 + 1, t[0].rect.x0 - 1), r.y1), "P", word.wert,
                          zeile=word.zeile, rot=word.rot, ersetzt=list(t)))
    out += t
    if tail:
        out.append(Lesung(tail, pymupdf.Rect(min(r.x1 - 1, t[-1].rect.x1 + 1), r.y0, r.x1, r.y1), "P", word.wert,
                          zeile=word.zeile, rot=word.rot, ersetzt=list(t)))
    return out


def entscheide(p, t):
    """Gruppe mit Lesungen beider Quellen -> (Wahl "P" | "T" | [Lesung, …], Grund)"""
    cp, ct = compact(w.text for w in p), compact(w.text for w in t)
    score, conf = min(w.wert for w in p), min(w.wert for w in t)
    vp, vt = _mean(p), _mean(t)
    if cp == ct:                                     # 1. gleicher Inhalt
        if len(p) == len(t):
            if conf >= MIN_CONF and _opening_quotes(t) > _opening_quotes(p):
                return "T", "gleich, Anführungszeichen"
            return ("T", "gleich, gültiger") if vt > vp and conf >= MIN_CONF else ("P", "gleich")
        fine, coarse = (t, p) if len(t) > len(p) else (p, t)
        if fine is p or conf >= MIN_CONF:
            if any(gueltig(w.text) == 0 for w in coarse) and all(gueltig(w.text) > 0 for w in fine):
                return ("T" if fine is t else "P"), "gleich, feiner"
            if all(_NUMBER.match(canon(w.text).strip(PUNCT)) for w in coarse + fine) and (fine is p or _apart(fine)):
                return ("T" if fine is t else "P"), "Zahlen getrennt"
            if fine is t and _luecke(p, t):
                return "T", "Lücke"
        return ("T" if coarse is t else "P"), "gleich, gröber"
    if ct and ct in cp:                              # 2. PaddleOCR enthält die Programm-Lesung
        k = cp.find(ct)
        rest = [r for r in (cp[:k], cp[k + len(ct):]) if r]
        if len(p) == 1 and conf >= MIN_CONF and not _POTENZ.match(canon(p[0].text).strip(PUNCT)) and (
                (_GLUED_NUMBERS.match(canon(p[0].text).strip(PUNCT))
                 and all(_NUMBER.match(canon(w.text).strip(PUNCT)) for w in t))
                or (rest and all(_NUMERIC.match(r) for r in rest) and _JUNCTION.search(p[0].text))):
            return _split_glued(p, t, cp, ct), "Zahl abgetrennt"
        if len(p) > len(t) or score >= CERTAIN_SCORE:
            return "P", "vollständiger"
        if len(p) == 1 and score >= UNSURE_SCORE and _BEZEICHNER.match(canon(p[0].text).strip(PUNCT)):
            return "P", "Bezeichner"
    if cp and cp in ct and conf >= SUPERSET_CONF and len(t) > len(p):
        return "T", "vollständiger"                  # 2. Programm enthält die PaddleOCR-Lesung
    if _distance(cp, ct) <= max(1, len(cp) // 3):    # 3. fast gleich
        if all(gueltig(w.text) == 1 for w in t) and any(gueltig(w.text) == 0 for w in p) and \
                _paddle_misread(cp, ct):
            return "T", "Lesefehler"
        dp, dt = all(_dictionary(w.text) for w in p), all(_dictionary(w.text) for w in t)
        if dt != dp:
            return ("T" if dt else "P"), "Wörterbuch"
        if score >= CERTAIN_SCORE:
            return "P", "Paddle sicher"
    if vt >= vp + MARGIN and conf >= SUPERSET_CONF and (len(ct) > KURZ or score < UNSURE_SCORE or not vp):  # 4.
        return "T", "gültiger"
    if vp >= vt + MARGIN:
        return "P", "gültiger"
    if score < UNSURE_SCORE and conf >= SURE_CONF:   # 5.
        return "T", "Paddle unsicher"
    return "P", "Vorrang"


def _glaubhaft(w):
    """Darf ein Programm-Wort auf einer Folie stehen bleiben, an dessen Stelle PaddleOCR nichts gelesen hat? Das sind fast immer
    Striche, Pfeile, Symbole und Schraffuren, die Tesseract für Zeichen hält (19 Folien, 882 Wörter: 8 richtige gegen 26
    falsche Wörter und 45 reine Satz- und Sonderzeichen). Längere Wörter bleiben, wenn sie gültig oder sicher gelesen sind,
    kurze nur, wenn sie sicher und von mehreren Varianten gelesen sind."""
    n = sum(c.isalnum() for c in w.text)
    if n >= 3:
        return w.wert >= SURE_CONF or gueltig(w.text) == 1
    return n > 0 and w.wert >= SURE_CONF and w.stuetze >= 3


def _geist(w, ws):
    """Programm-Wort, das nur ein Stück eines anderen an derselben Stelle ist ("on" in "[gon]", "p" in "Zielpkt"): Reste einer
    anderen Variante, die den Vergleich mit PaddleOCR nicht verfälschen dürfen ("vollständiger")."""
    c = compact([w.text])
    return any(v is not w and _overlap(w, v) >= 0.7 and len(c) < len(compact([v.text])) and c in compact([v.text]) for v in ws)


def _reading(ws):
    """Gruppe in Lesereihenfolge: senkrecht gestapelte Wörter (hohe, schmale Box) von oben nach unten."""
    tall = any(w.rect.height > 2 * w.rect.width for w in ws if w.quelle == "P")
    return sorted(ws, key=lambda w: (w.rect.y0, w.rect.x0) if tall else (w.rect.x0, w.rect.y0))


def abgleich(p_words, t_words, protokoll=None, gesehen=None):
    """PaddleOCR- und Programm-Lesungen -> gewählte Lesungen. Gewählte PaddleOCR-Lesungen tragen in .ersetzt die
    Programm-Lesungen ihrer Gruppe (für Leserichtung und Reihenfolge). protokoll: Liste, in die jede Gruppe mit
    verschiedenen Lesungen als (PaddleOCR-Texte, Programm-Texte, Wahl, Grund, PaddleOCR-Wert,
    Programm-Konfidenz, Programm-Stütze) eingetragen wird. gesehen: Rechteck (pt), das PaddleOCR auf einer Folie gelesen
    hat – darin zählt, dass es an einer Stelle nichts gefunden hat (_glaubhaft); None: Programm-Wörter bleiben alle."""
    out = []

    def geprueft(w):
        return gesehen is not None and p_words and gesehen.contains((w.rect.tl + w.rect.br) / 2)
    # ("34,973m = Bild" hieße sonst nicht mehr dasselbe wie "34,973mBild")
    t_words = [w for w in t_words if any(c.isalnum() for c in w.text) or w.wert >= SYMBOL_CONF or not geprueft(w)]
    for g in _groups(list(p_words) + list(t_words)):
        g = _reading(g)
        p = [w for w in g if w.quelle == "P"]
        t = [w for w in g if w.quelle == "T"]
        if p:
            t = [w for w in t if not _geist(w, t)]
        if not p or not t:
            out += p or [w for w in t if not geprueft(w) or _glaubhaft(w)]
            continue
        choice, why = entscheide(p, t)
        if protokoll is not None and compact(w.text for w in p) != compact(w.text for w in t):
            label = choice if isinstance(choice, str) else "P/T"
            protokoll.append(([w.text for w in p], [w.text for w in t], label, why, min(w.wert for w in p),
                              min(w.wert for w in t), min(w.stuetze for w in t)))
        if isinstance(choice, list):
            out += choice
        elif choice == "T":
            out += t
        else:
            for w in p:
                w.ersetzt = t
            out += p
    return out


# --------------------------------------------------------------------------------------------
# Formeln: PP-FormulaNet liest Formelbereiche als LaTeX; in die Textebene kommt lesbarer Text
# --------------------------------------------------------------------------------------------

FORMEL_MODELLE = ("PP-DocLayout_plus-L", "PP-FormulaNet_plus-L")   # wie in paddle_leser.py
FORMEL_TIMEOUT = 900      # s je Seite für die Formelerkennung (je Formel ~8 s auf einem Laptop ohne Grafikkarte)
FORMEL_RESERVE = 2.5 * 2 ** 30   # zusätzlicher Arbeitsspeicher des Lesedienstes mit geladenen Formelmodellen
HS_RESERVE = 2 * 2 ** 30         # Arbeitsspeicher, den HandschriftDienst zusätzlich frei vorfinden muss. Er belegt etwas mehr (GLM-OCR 2,0 bis 2,5 GB,
                                 # das Layoutmodell mit PaddlePaddle 0,7 GB), PaddleOCR dafür meist weniger als PADDLE_RESERVE

_HOCH = dict(zip("0123456789+-=()abcdefghijklmnoprstuvwxyz",
                 "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻ"))
_TIEF = dict(zip("0123456789+-=()aehijklmnoprstuvx", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ"))
_GRIECHISCH = dict(alpha="α", beta="β", gamma="γ", delta="δ", epsilon="ϵ", varepsilon="ε", zeta="ζ", eta="η", theta="θ",
                   vartheta="ϑ", iota="ι", kappa="κ", lambda_="λ", mu="μ", nu="ν", xi="ξ", pi="π", varpi="ϖ", rho="ρ",
                   varrho="ϱ", sigma="σ", varsigma="ς", tau="τ", upsilon="υ", phi="ϕ", varphi="φ", chi="χ", psi="ψ",
                   omega="ω", Gamma="Γ", Delta="Δ", Theta="Θ", Lambda="Λ", Xi="Ξ", Pi="Π", Sigma="Σ", Upsilon="Υ", Phi="Φ",
                   Psi="Ψ", Omega="Ω")
_GRIECHISCH["lambda"] = _GRIECHISCH.pop("lambda_")
_ZEICHEN = dict(cdot="·", times="×", div="÷", pm="±", mp="∓", ast="*", star="⋆", circ="∘", bullet="•", le="≤", leq="≤",
                leqslant="≤", ge="≥", geq="≥", geqslant="≥", ne="≠", neq="≠", approx="≈", equiv="≡", sim="∼", simeq="≃",
                cong="≅", propto="∝", ll="≪", gg="≫", infty="∞", to="→", rightarrow="→", longrightarrow="→", leftarrow="←",
                longleftarrow="←", leftrightarrow="↔", Rightarrow="⇒", Longrightarrow="⇒", implies="⇒", Leftarrow="⇐",
                Leftrightarrow="⇔", Longleftrightarrow="⇔", iff="⇔", mapsto="↦", uparrow="↑", downarrow="↓", in_="∈",
                notin="∉", ni="∋", subset="⊂", subseteq="⊆", supset="⊃", supseteq="⊇", cup="∪", cap="∩", setminus="∖",
                emptyset="∅", varnothing="∅", forall="∀", exists="∃", nexists="∄", neg="¬", lnot="¬", land="∧", wedge="∧",
                lor="∨", vee="∨", sum="∑", prod="∏", int="∫", iint="∬", oint="∮", partial="∂", nabla="∇", angle="∠",
                measuredangle="∡", perp="⊥", parallel="∥", mid="|", vert="|", lvert="|", rvert="|", Vert="‖", lVert="‖",
                rVert="‖", langle="⟨", rangle="⟩", lfloor="⌊", rfloor="⌋", lceil="⌈", rceil="⌉", ldots="…", cdots="⋯",
                dots="…", vdots="⋮", ddots="⋱", prime="′", degree="°", triangle="△", square="□", checkmark="✓", hbar="ℏ",
                ell="ℓ", Re="ℜ", Im="ℑ", aleph="ℵ", percent="%", therefore="∴", because="∵", cdotp="·",
                centerdot="·", textdegree="°", lbrace="{", rbrace="}", dagger="†")
_ZEICHEN["in"] = _ZEICHEN.pop("in_")
_FUNKTIONEN = {"sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh", "log", "ln",
               "lg", "exp", "lim", "max", "min", "sup", "inf", "det", "dim", "ker", "gcd", "deg", "arg", "Pr"}
_KLAMMERN = {"(": "(", ")": ")", "[": "[", "]": "]", "\\{": "{", "\\}": "}", "|": "|", ".": "", "\\|": "‖", "/": "/"}
_LEER = {"quad": " ", "qquad": " ", ",": " ", ";": " ", ":": " ", ">": " ", "!": "", " ": " ", "enspace": " ",
         "thinspace": " ", "medspace": " ", "thickspace": " ", "hfill": " ", "negthinspace": ""}   # "\," v.a. vor Einheiten
_UMHUELLT = {"textcircled", "boxed", "fbox", "cancel", "bcancel", "xcancel", "mathop", "mathbin", "mathrel", "mathord",
             "underbrace", "overbrace", "mbox", "hbox", "textsf", "texttt", "textup", "textnormal", "mathnormal", "emph"}
_OHNE = {"left", "right", "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr", "biggl", "biggr", "displaystyle",
         "textstyle", "scriptstyle", "limits", "nolimits", "middle", "nonumber", "notag", "hline", "cline", "phantom"}
_SCHRIFT = {"text", "textrm", "textit", "textbf", "mathrm", "mathit", "mathbf", "mathsf", "mathtt", "boldsymbol", "bm",
            "mathcal", "mathscr", "mathfrak", "rm", "bf", "it"}
_DOPPEL = dict(zip("RNZQCPE", "ℝℕℤℚℂℙ𝔼"))
_AKZENT = {"vec": "\u20d7", "overrightarrow": "\u20d7", "overleftarrow": "\u20d6", "hat": "\u0302", "widehat": "\u0302",
           "tilde": "\u0303", "widetilde": "\u0303", "dot": "\u0307", "ddot": "\u0308", "bar": "\u0304",
           "overline": "\u0305", "underline": "\u0332"}
_TOKEN = re.compile(r"\\[A-Za-z]+\*?|\\.|[{}^_&\[\]]|\s+|.", re.S)
_RELATION = "=<>≤≥≠≈≡∼→←↔⇒⇐⇔∈∉⊂⊆⊃⊇∝≃≅"
# Matrixeinträge bleiben ohne Lücken ("2·2+(-2)·3"): Die Zeichen, um die _abstaende Leerzeichen setzt, stehen dort bis
# danach als Platzhalter (Ebene 15, privat) – sonst trennt nur ein Leerzeichen wie zwischen den Einträgen
# ("2·2 + (-2) · 3 2·5 + (-2) · 1"; Stichprobe der Runde 2026-12-03h)
_SCHUTZ = {ord(c): 0xF0000 + ord(c) for c in _RELATION + "+-,;·×"}
_ENTSCHUTZ = {v: k for k, v in _SCHUTZ.items()}
_MATRIX_KLAMMER = {"pmatrix": "()", "bmatrix": "[]", "Bmatrix": "{}", "vmatrix": "||", "Vmatrix": "‖‖"}


class _Latex:
    """Kleiner LaTeX-Leser für die Ausgabe von PP-FormulaNet -> lesbarer Text (Zeilen)."""

    def __init__(self, latex):
        self.t = [t for t in _TOKEN.findall(latex)]
        self.i = 0

    def ende(self):
        return self.i >= len(self.t)

    def nimm(self):
        t = self.t[self.i]
        self.i += 1
        return t

    def leer_weg(self):
        while not self.ende() and self.t[self.i].isspace():
            self.i += 1

    def argument(self, roh=False):
        """Ein Argument: {Gruppe} oder ein einzelnes Zeichen/Kommando."""
        self.leer_weg()
        if self.ende():
            return ""
        if self.t[self.i] == "{":
            self.i += 1
            return self.folge("}", roh)
        t = self.nimm()
        return t if roh or not t.startswith("\\") else self.kommando(t)

    def optional(self):
        """[...] direkt nach einem Kommando (Wurzelexponent) oder None."""
        self.leer_weg()
        if not self.ende() and self.t[self.i] == "[":
            self.i += 1
            return self.folge("]")
        return None

    def folge(self, bis=None, roh=False):
        out = []
        while not self.ende():
            t = self.t[self.i]
            if t == bis:
                self.i += 1
                break
            if bis is None and t in ("}", "]"):          # überzählige Klammer: übergehen
                self.i += 1
                continue
            self.i += 1
            if t.isspace():
                if roh:
                    out.append(" ")
                continue
            if t == "{":
                out.append(self.folge("}", roh))
            elif t == "^":
                out.append(_hoch(self.argument()))
            elif t == "_":
                out.append(_tief(self.argument()))
            elif t == "&":
                out.append(" ")
            elif t == "\\\\":
                out.append("\n")
            elif t.startswith("\\"):
                out.append(self.kommando(t))
            elif t == "'":
                out.append("′")
            elif t == "~":                              # fester Zwischenraum
                out.append(" ")
            else:
                out.append(t)
        return "".join(out)

    def kommando(self, t):
        name = t[1:].rstrip("*")
        if name in _OHNE:
            if name in ("left", "right", "middle") or name.startswith(("big", "Big")):
                self.leer_weg()
                if not self.ende():
                    k = self.nimm()
                    return _KLAMMERN.get(k, _ZEICHEN.get(k[1:], k) if k.startswith("\\") else k)
            if name == "phantom":
                self.argument()
            return ""
        if name in ("frac", "dfrac", "tfrac", "cfrac"):
            return _bruch(self.argument(), self.argument())
        if name in ("binom", "dbinom", "tbinom"):
            return f"({self.argument()}; {self.argument()})"
        if name == "sqrt":
            n = self.optional()
            x = _klammer(self.argument())
            return ("∛" if n == "3" else "∜" if n == "4" else (_hoch(n) if n else "") + "√") + x
        if name in _SCHRIFT:
            return self.argument(roh=name.startswith("text"))
        if name == "operatorname":
            return self.argument(roh=True) + " "
        if name == "mathbb":
            x = self.argument()
            return "".join(_DOPPEL.get(c, c) for c in x)
        if name in _AKZENT:
            x = self.argument()
            if not x:
                return ""
            if name in ("overline", "underline") and len(x) > 1:
                return "".join(c + _AKZENT[name] for c in x)
            return unicodedata.normalize("NFC", x + _AKZENT[name])      # \ddot{u} -> ü
        if name == "begin":
            j = self.i - 2                              # das Zeichen vor begin (auch nach left)
            while j >= 0 and self.t[j].isspace():
                j -= 1
            eingefasst = j >= 0 and self.t[j] in ("(", "[", "|", "\\|", "\\lbrack")
            return self.umgebung(self.argument(roh=True), eingefasst)
        if name == "end":
            self.argument(roh=True)
            return ""
        if name in _GRIECHISCH:
            return _GRIECHISCH[name]
        if name in _ZEICHEN:
            return _ZEICHEN[name]
        if name in _FUNKTIONEN:
            return name + " "
        if name in _LEER or t in ("\\,", "\\;", "\\:", "\\>", "\\!", "\\ "):
            return _LEER.get(name, _LEER.get(t[1:], ""))
        if len(t) == 2 and not t[1].isalpha():            # \{ \} \% \$ \# \_ \&
            return t[1]
        if name.startswith("up") and name[2:] in _GRIECHISCH:       # \upmu (upgreek): aufrecht
            return _GRIECHISCH[name[2:]]
        if name in _UMHUELLT:
            x = self.argument(roh=name in ("mbox", "hbox"))
            return f" ({x}) " if name == "textcircled" else x
        if name in ("overset", "underset", "stackrel"):  # \overset{!}{=}: das Zeichen darunter
            self.argument()
            return self.argument()
        if name in ("hspace", "vspace", "color", "label", "tag"):
            self.argument(roh=True)
            return " " if name == "hspace" else ""
        if name == "textcolor":
            self.argument(roh=True)
            return self.argument()
        if name == "not":
            x = self.argument()
            return {"=": "≠", "∈": "∉", "⊂": "⊄", "≡": "≢", "<": "≮", ">": "≯"}.get(x, x)
        if name in ("xrightarrow", "xleftarrow"):
            self.optional()
            self.argument()
            return "→" if name == "xrightarrow" else "←"
        return ""                                       # unbekannt: der Name gehört nicht in den Text

    def umgebung(self, name, eingefasst=False):
        """\\begin{name} … \\end{name}: Matrizen als (a b; c d), mehrzeilige Formeln als eigene Zeilen. Matrix ist, was eigene
        Klammern hat (pmatrix …) oder in Klammern steht ("\\left(\\begin{array}{c}1\\\\2\\end{array}\\right)" -> "(1; 2)",
        vorher "((1; 2))"); array ohne Klammern sind Zeilen untereinander (PP-FormulaNet schreibt so mehrzeilige Rechnungen,
        vorher "(P(X ≤ 3) = …; = 0,65)")."""
        if name in ("array", "tabular"):
            self.argument(roh=True)                     # Spaltenangabe {cc}
        inhalt = []
        tiefe = 1
        while not self.ende():
            t = self.nimm()
            if t == "\\begin":
                tiefe += 1
            elif t == "\\end":
                tiefe -= 1
                if tiefe == 0:
                    self.argument(roh=True)
                    break
            inhalt.append(t)
        if name in _MATRIX_KLAMMER or name in ("matrix", "smallmatrix") or eingefasst and name != "cases":
            auf, zu = _MATRIX_KLAMMER.get(name, "  ")
            reihen, reihe, eintrag, tiefe = [], [], [], 0
            for t in inhalt + ["\\\\"]:                  # Zeilen an \\\\, Einträge an & (nicht in {…} oder inneren Umgebungen)
                if t in ("{", "\\begin"):
                    tiefe += 1
                elif t in ("}", "\\end"):
                    tiefe -= 1
                if tiefe == 0 and t in ("&", "\\\\"):
                    reihe.append(eintrag)
                    eintrag = []
                    if t == "\\\\":
                        reihen.append(reihe)
                        reihe = []
                    continue
                eintrag.append(t)
            out = []
            for reihe in reihen:
                texte = []
                for e in reihe:
                    innen = _Latex("")
                    innen.t = e
                    x = " ".join(innen.folge().split())
                    if x:
                        texte.append(x.translate(_SCHUTZ))
                if texte:
                    out.append(" ".join(texte))
            return auf.strip() + "; ".join(out) + zu.strip()
        innen = _Latex("")
        innen.t = inhalt
        zeilen = [z.strip() for z in innen.folge().split("\n")]
        zeilen = [" ".join(z.split()) for z in zeilen if z.strip()]
        if name == "cases":
            return "{ " + "; ".join(zeilen)
        return "\n".join(zeilen)


def _hoch(x):
    x = x.strip()
    if x.startswith("′"):                               # e^{\prime 2} = e′²
        rest = x.lstrip("′")
        return x[:len(x) - len(rest)] + _hoch(rest)
    if x in ("∘", "o", "°"):
        return "°"
    y = x.replace(" ", "")
    if y and all(c in _HOCH for c in y):
        return "".join(_HOCH[c] for c in y)
    return "^" + _klammer(x) if x else ""


def _tief(x):
    x = x.strip()
    y = x.replace(" ", "")
    if y and all(c in _TIEF for c in y):
        return "".join(_TIEF[c] for c in y)
    if y.isalnum():                                     # "Y_P1" statt "Y_(P1)"
        return "_" + y
    return "_" + _klammer(x) if x else ""


_ZUSATZ = "′°̀-ͯ⃐-⃿⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱᵃ-ᶻʰʲˡˢˣʸ₀-₎ₐ-ₜᵢ-ᵥ"
_GLIED = re.compile(rf"(?:\d+(?:[.,]\d+)?|[A-Za-zα-ωΑ-Ω∞]|[√∛∜]\d+)[{_ZUSATZ}]*")


def _wort(x):
    """Ein Wort aus Buchstaben ("Grün", "NIR"), ohne Hoch- und Tiefzeichen."""
    x = x.strip()
    return len(x) > 1 and all(unicodedata.category(c) in ("Lu", "Ll", "Lt", "Lo") for c in x)


def _klammer(x, wort=False):
    """x ohne Klammern, wenn es ein einzelnes Glied ist (Zahl, Buchstabe samt Hoch-/Tiefzeichen und Akzent, schon
    geklammert; mit wort auch ein Wort wie "Grün"), sonst geklammert: "√29", "(14x³y²)"."""
    x = x.strip()
    if not x:
        return x
    if _GLIED.fullmatch(x) or (wort and _wort(x)):
        return x
    if x[0] in "([{|" and _passend(x):
        return x
    return f"({x})"


def _passend(x):
    """Umschließt die erste Klammer den ganzen Ausdruck?"""
    paare = {"(": ")", "[": "]", "{": "}", "|": "|"}
    zu, tiefe = paare[x[0]], 0
    for k, c in enumerate(x):
        if c == x[0] and (x[0] != "|" or k == 0):
            tiefe += 1
        elif c == zu:
            tiefe -= 1
            if tiefe == 0:
                return k == len(x) - 1
    return False


def _bruch(a, b):
    """"n/2", "5/(-3)", aber "(370 + 370) / 2" und "Grün / Rot": Zähler und Nenner mit Rechnung oder als Wort bleiben
    eigene Wörter."""
    weit = any(_RECHNUNG.search(x) or _wort(x) for x in (a, b))
    a, b = _klammer(a, wort=True), _klammer(b, wort=True)
    return f"{a} / {b}" if weit else f"{a}/{b}"


_FUNKTION_LUECKE = re.compile(r"\b(" + "|".join(sorted(_FUNKTIONEN, key=len, reverse=True)) + r") (?=[_^⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺ⁿ₀-₉ₐ-ₜ])")


def _abstaende(z):
    """Leerzeichen um Vergleichszeichen und zwischen Summanden, nach Komma und Semikolon (nicht im Dezimalkomma), um
    Malpunkte an Klammern: "√(5² + 2²) = √29", "α = 6367000.0 m, β = …", "((Rot − Grün) > 0) · ((MIR − NIR) > 0)"."""
    z = _FUNKTION_LUECKE.sub(r"\1", z)                 # "log_y(x)", "cos⁻¹(…)" ohne Lücke
    out = []
    for k, c in enumerate(z):
        vor = "".join(out).rstrip()
        nach = z[k + 1:k + 2]
        if c in _RELATION:
            out.append(f" {c} ")
        elif c in "+-" and vor and (vor[-1].isalnum() or vor[-1] in ")]}|′°⃗" or "\u2070" <= vor[-1] <= "\u209f"
                                    or vor[-1] in "¹²³ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻ"):
            out.append(f" {c} ")
        elif c in ",;" and nach and not (vor[-1:].isdigit() and nach.isdigit()):
            out.append(c + " ")
        elif c in "·×" and vor and (vor[-1] in ")]}|" or nach in "([{|"):
            out.append(f" {c} ")
        else:
            out.append(c)
    return " ".join("".join(out).split())


# Aufgabenmarke am Anfang oder hinter einer Klammer: PP-FormulaNet schreibt sie ohne Lücke an die Formel ("d)√(7x + 11)",
# "(14x³y²)c)(x - y)", wo die Layout-Erkennung zwei Aufgaben als eine Formel nahm) – als eigenes Wort liegt sie auf der
# Marke der alten Lesung, die Formel daneben
_MARKE_IN_FORMEL = re.compile(r"(^|\))(\(?[a-h]\))(?=[(\w√∫|])")


def _marken_frei(z):
    return " ".join(_MARKE_IN_FORMEL.sub(lambda m: m.group(1) + " " + m.group(2) + " ", z).split())


# Zahlenbereich nach "∈": In Handschrift liest PP-FormulaNet das Doppelstrich-R oft als R ("a⃗, b⃗ ∈ Rⁿ")
_ZAHLENBEREICH = re.compile(r"([∈∉⊂⊆⊄]\s*)([NZQRC])(?![A-Za-z0-9_(\u2080-\u209c])")


def formel_text(latex):
    """LaTeX von PP-FormulaNet -> lesbare Zeilen, z.B. "\\sqrt{5^{2}+2^{2}}=\\sqrt{29}" -> ["√(5² + 2²) = √29"]."""
    try:
        roh = _Latex(latex).folge()
    except (IndexError, RecursionError, KeyError):
        return []
    return [z for z in (_ZAHLENBEREICH.sub(lambda m: m.group(1) + _DOPPEL[m.group(2)],
                                           _marken_frei(unicodedata.normalize("NFC", _abstaende(z).translate(_ENTSCHUTZ))))
                        for z in roh.split("\n")) if z]


def vl_tabelle(text):
    """Tabelle, wie die Handschriftmodelle sie schreiben (HTML, Markdown mit "|" oder einfach Zeile für Zeile) -> [Zeile, …], die Zellen hintereinander"""
    if "<t" in text:
        zeilen = [" ".join(re.findall(r"<t[dh][^>]*>(.*?)(?=</?t[dhr]|</table|$)", z, re.S)) for z in re.split(r"<tr[^>]*>", text)[1:]]
        text = "\n".join(html.unescape(re.sub(r"<[^>]+>", " ", z)).replace("\n", " ") for z in zeilen)
    zeilen = [z for z in text.splitlines() if not re.fullmatch(r"[\s|:\-–—=+]*", z)]
    return [w for z in zeilen if (w := " ".join(_ohne_latex(x) for zz in vl_zeilen(z.replace("|", "  ")) for x in zz.split()))]


def vl_zeilen(text):
    """Text eines Blocks von PaddleOCR-VL (Markdown; Formeln in LaTeX zwischen $ bzw. $$; Tabellen in HTML) -> Zeilen
    lesbaren Texts, Formeln wie bei PP-FormulaNet über formel_text."""
    t = re.sub(r"^\s*```\w*\n|\n```\s*$", "", text or "")   # Qwen: Codeblock um die Antwort, Formeln in \(…\) und \[…\]
    t = re.sub(r"\\\((.+?)\\\)", lambda m: f"${m.group(1)}$", t, flags=re.S)
    t = re.sub(r"\\\[(.+?)\\\]", lambda m: f"$${m.group(1)}$$", t, flags=re.S)
    t = re.sub(r"</t[dh]>", " ", t)
    t = re.sub(r"</tr>|<br\s*/?>", "\n", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"\$\$(.+?)\$\$", lambda m: "\n" + "\n".join(formel_text(m.group(1))) + "\n", t, flags=re.S)
    t = re.sub(r"\$(.+?)\$", lambda m: " " + " ".join(formel_text(m.group(1))) + " ", t, flags=re.S)
    t = re.sub(r"[$#*|`]", " ", t)                     # Markdown-Zeichen (Überschrift, Hervorhebung, Tabelle, Code)
    return [" ".join(z.split()) for z in t.split("\n") if z.split()]


_STRUKTUR = re.compile(r"\\(?:[dtc]?frac|sqrt|sum|prod|i*int|oint|lim|begin|[dt]?binom|vec|overrightarrow|overleftarrow|bar|"
                       r"overline|underline|hat|widehat|tilde|widetilde|dot|overset|underset|stackrel|over|choose)(?![A-Za-z])"
                       r"|[_^](?!\s*\{?\s*\\(?:circ|prime)\b)")


def formel_flach(latex):
    """Eine Formel ohne Aufbau in die Höhe – kein Bruch, keine Wurzel, Hoch-/Tiefstellung (außer Grad und Strich), Summe,
    Matrix, Akzent (Umlaute zählen nicht): So eine liest der Zeilenleser ebenso, meist mit den Ziffern sicherer."""
    return not _STRUKTUR.search(latex)


FORMEL_SICHER = 0.6       # unsicherer erkannte Bereiche nur, wenn darin gerechnet oder verglichen wird
_RECHNUNG = re.compile(r"(?:[^\W_]|[)\]}|′°⁰-⁹ⁿ₀-₉\u0300-\u036f\u20d0-\u20ff]) ?[=<>≤≥≠≈≡∼→⇒⇔∈+\-−·×÷/±] ?"
                       r"(?:[^\W_]|[(\[{|√∛∜∑∏∫-])")


def _rechnung(zeilen):
    """Ein Zeichen zwischen zwei Gliedern ("a = b", "x + 1", "n/2") – nicht nur ein Glied, eine Liste, ein Zeichen."""
    return any(_RECHNUNG.search(z) for z in zeilen)


def text_statt_formel(latex):
    """Hat die Layout-Erkennung Text für eine Formel gehalten? PP-FormulaNet liest ihn dann als einzelne Buchstaben
    ("D e f i n i t i o n", "W_{a}l_{v}s c l_{n}…")."""
    rest = re.sub(r"\\[A-Za-z]+", " ", latex)
    einzel = re.findall(r"(?<![A-Za-z])[A-Za-z](?![A-Za-z])", rest)
    woerter = re.findall(r"[A-Za-z]{2,}", rest)
    if re.search(r"(?:(?<![A-Za-z\\])[A-Za-z]\s+){4,}[A-Za-z](?![A-Za-z])", latex):
        return True
    ops = len(re.findall(r"[=<>+\-]|\\(?:frac|sqrt|cdot|times|leq|geq|neq|approx|sum|int|binom|begin)", latex))
    if len(einzel) >= 10 and ops <= 1 and not woerter:
        return True
    # tiefgestellte Buchstaben ohne jedes Vergleichszeichen ("W_{a}l_{v}s c l_{n} … p_{f a d}"): zerlegte Schrift
    relation = re.search(r"[=<>]|\\(?:leq?|geq?|neq?|approx|equiv|to|rightarrow|Rightarrow|Leftrightarrow|in)\b", latex)
    return not relation and len(re.findall(r"[A-Za-z]_\{?[a-z][a-z ]*\}?", latex)) >= 4


# PP-FormulaNet gerät manchmal in eine Schleife und wiederholt ein Stück bis zur Längengrenze ("{a⃗·a⃗ = |a⃗|² · … ·
# a⃗·a⃗·a⃗·a⃗·…" statt "a·a = |a|² …"; Vl_Teil3, Runde 2026-12-03h): Solche Lesungen entfallen.
_SCHLEIFE = re.compile(r"(.{2,20}?)\1{7,}", re.S)


def formel_schleife(latex):
    return bool(_SCHLEIFE.search("".join(latex.split())))


def formeln_auswaehlen(formeln):
    """Formelbereiche (LaTeX, Wert, Box) ohne Doppelungen: Ein Bereich, der andere enthält (eine Gruppe von Formeln),
    weicht den einzelnen; überdecken sich zwei weitgehend, bleibt der mit dem höheren Wert. Text, den die Erkennung für eine
    Formel hielt, entfällt, ebenso unsicher erkannte Bereiche ohne Rechnung (Tabellenzellen wie "x₅₃", Listen wie
    "Y_P1, X_P1": dort liest der Zeilenleser so gut, PP-FormulaNet rät)."""
    def enthaelt(a, b):
        mx, my = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        return a[0] <= mx <= a[2] and a[1] <= my <= a[3]
    gut = [f for f in formeln if f[0].strip() and not text_statt_formel(f[0]) and not formel_schleife(f[0])
           and (f[1] >= FORMEL_SICHER or _rechnung(formel_text(f[0])))]
    out = []
    for f in gut:
        innen = [g for g in gut if g is not f and enthaelt(f[2], g[2]) and
                 (g[2][2] - g[2][0]) * (g[2][3] - g[2][1]) < 0.8 * (f[2][2] - f[2][0]) * (f[2][3] - f[2][1])]
        if innen:
            continue
        gleich = [g for g in gut if g is not f and enthaelt(f[2], g[2]) and enthaelt(g[2], f[2])]
        if any(g[1] > f[1] or (g[1] == f[1] and gut.index(g) < gut.index(f)) for g in gleich):
            continue
        out.append(f)
    return out


# --------------------------------------------------------------------------------------------
# Lesedienst
# --------------------------------------------------------------------------------------------

def paddle_python():
    """python.exe einer Umgebung mit PaddleOCR, oder None."""
    env = os.environ.get("PDF_OCR_PADDLE")
    candidates = [Path(env)] if env else []
    candidates += [HERE / "paddle" / "Scripts" / "python.exe", HERE / "paddle" / "python.exe"]
    return next((c for c in candidates if c.is_file()), None)


def _leser_script():
    for c in (HERE / "paddle_leser.py", HERE / "quellcode" / "paddle_leser.py"):
        if c.is_file():
            return c
    return None


def vl_python():
    """python.exe einer Umgebung mit PaddleOCR-VL (PaddlePaddle für die Grafikkarte, paddleocr[doc-parser]), oder None."""
    env = os.environ.get("PDF_OCR_VL_PYTHON")
    candidates = [Path(env)] if env else []
    candidates += [HERE / "paddle_gpu" / "Scripts" / "python.exe", HERE / "paddle_gpu" / "python.exe"]
    return next((c for c in candidates if c.is_file()), None)


def _vl_script():
    for c in (HERE / "vl_leser.py", HERE / "quellcode" / "vl_leser.py"):
        if c.is_file():
            return c
    return None


def hs_ordner():
    """Ordner mit dem Handschrift-Modell für den Prozessor (hs_leser.py), oder None: "handschrift" neben dem Programm oder PDF_OCR_HS"""
    ordner = Path(os.environ.get("PDF_OCR_HS") or HERE / "handschrift")
    da = (ordner / "llama-server.exe").is_file() and (ordner / "layout").is_dir() and len(list(ordner.glob("*.gguf"))) >= 2
    return ordner if da and paddle_python() is not None and _hs_script() is not None else None


def _hs_script():
    return next((c for c in (HERE / "hs_leser.py", HERE / "quellcode" / "hs_leser.py") if c.is_file()), None)


def vl_verfuegbar():
    """Kann PaddleOCR-VL mitlesen (Umgebung und Lesedienst vorhanden)? Ob die Grafikkarte es trägt, zeigt erst der Start."""
    return vl_python() is not None and _vl_script() is not None


def _vl_modelle():
    """Ordner mit den Modellen von PaddleOCR-VL, oder None (dann der PaddleX-Speicher im Benutzerprofil): "modelle" in der
    Umgebung "paddle_gpu", aufgebaut wie der PaddleX-Speicher (official_models/<Modell>). So legt
    grafikkarte_einrichten.cmd sie an."""
    umgebung = _vl_umgebung()
    if umgebung is None:
        return None
    ordner = umgebung / "modelle"
    return ordner if (ordner / "official_models").is_dir() else None


def _vl_umgebung():
    """Ordner der Python-Umgebung von PaddleOCR-VL ("paddle_gpu"), oder None"""
    python = vl_python()
    if python is None:
        return None
    return python.parent.parent if python.parent.name.lower() == "scripts" else python.parent


def qwen():
    """(llama-server, Modell, Bildteil) von Qwen3.5-9B, das Handschrift an Stelle von PaddleOCR-VL liest (vl_leser.py --qwen), oder
    None: der Ordner "qwen" in der Umgebung "paddle_gpu" mit llama.cpp und den beiden GGUF-Dateien, sonst der Ordner aus der
    Umgebungsvariablen PDF_OCR_QWEN ("aus": PaddleOCR-VL liest)."""
    env = os.environ.get("PDF_OCR_QWEN")
    umgebung = _vl_umgebung()
    if env == "aus" or not (env or umgebung):
        return None
    ordner = Path(env) if env else umgebung / "qwen"
    server = ordner / "llama-server.exe"
    bildteil = next(iter(sorted(ordner.glob("mmproj*.gguf"))), None)
    modell = next((p for p in sorted(ordner.glob("*.gguf")) if p != bildteil), None)
    return (server, modell, bildteil) if server.is_file() and modell and bildteil else None


def paddle_vl_da():
    """Liegt das große Modell von PaddleOCR-VL auf der Festplatte? Wer Qwen einrichtet, braucht es nicht; ohne diese Prüfung lüde
    PaddleX es beim Ausweichen auf PaddleOCR-VL (1,8 GB) ungefragt aus dem Netz."""
    ordner = _vl_modelle() or Path.home() / ".paddlex"
    return any((ordner / "official_models").glob("PaddleOCR-VL-*"))


def nvidia_da():
    """Hat der Rechner eine NVIDIA-Grafikkarte mit Treiber, auf der Qwen Platz hat (9 GB)? Sonst bietet das Programm GLM-OCR an. Wie HatNvidia in installer.iss"""
    system = Path(os.environ.get("SystemRoot") or "C:/Windows") / "System32" / "nvidia-smi.exe"
    if not (system.is_file() or shutil.which("nvidia-smi")):
        return False
    speicher = _nvidia_speicher()
    return not speicher or max(speicher) >= 9 * 2 ** 30


def _nvidia_speicher():
    """Speicher der NVIDIA-Grafikkarten in Byte, aus der Registry: nvidia-smi zu fragen weckt auf Laptops erst die Karte und dauert"""
    out = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}") as karten:
            for i in range(winreg.QueryInfoKey(karten)[0]):
                try:
                    with winreg.OpenKey(karten, winreg.EnumKey(karten, i)) as k:
                        if winreg.QueryValueEx(k, "ProviderName")[0] == "NVIDIA":
                            out.append(int(winreg.QueryValueEx(k, "HardwareInformation.qwMemorySize")[0]))
                except (OSError, ValueError, TypeError):
                    pass
    except (OSError, ImportError):
        pass
    return out


def _modelle():
    """Ordner mit beigelegten PaddleOCR-Modellen, oder None: "modelle" neben dem python.exe der PaddleOCR-Umgebung,
    aufgebaut wie der PaddleX-Speicher im Benutzerprofil (official_models\\<Modell>). So legt build_portable.py sie bei."""
    python = paddle_python()
    ordner = python.parent / "modelle" if python else None
    return ordner if ordner is not None and (ordner / "official_models").is_dir() else None


def verfuegbar():
    """Kann der Folienmodus laufen? -> (True, "") oder (False, Grund)"""
    if paddle_python() is None:
        return False, T("PaddleOCR fehlt (Ordner „paddle“ neben dem Programm).")
    if _leser_script() is None:
        return False, T("Datei fehlt: {pfad}", pfad="paddle_leser.py")
    return True, ""


def formeln_verfuegbar():
    """Liegen die Formelmodelle bereit (beigelegt oder im PaddleX-Speicher des Rechners)?"""
    speicher = _modelle()
    if speicher is None:
        speicher = Path(os.environ.get("PADDLE_PDX_CACHE_HOME") or Path.home() / ".paddlex")
    return all((speicher / "official_models" / m).is_dir() for m in FORMEL_MODELLE)


def _paddle_threads(dienste=1):
    return max(2, (os.cpu_count() or 4) * 3 // 4 // dienste)


def _arbeitsspeicher(proc):
    """Arbeitsspeicher (Working Set), den ein laufender Prozess belegt, in Byte – 0, wenn er nicht läuft oder sich das
    nicht feststellen lässt (nicht Windows)."""
    if sys.platform != "win32" or proc is None or proc.poll() is not None:
        return 0
    return _working_set(proc.pid)


def _working_set(pid):
    import ctypes
    from ctypes import wintypes

    class Zaehler(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)    # eigene Instanz: ihre Signaturen gelten nur hier
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.K32GetProcessMemoryInfo.argtypes = (wintypes.HANDLE, ctypes.POINTER(Zaehler), wintypes.DWORD)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k32.OpenProcess(0x1000 | 0x0010, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ
    if not h:
        return 0
    try:
        z = Zaehler()
        z.cb = ctypes.sizeof(z)
        return z.WorkingSetSize if k32.K32GetProcessMemoryInfo(h, ctypes.byref(z), z.cb) else 0
    finally:
        k32.CloseHandle(h)


class PaddleDienst:
    """Ein PaddleOCR-Prozess. Anfragen laufen nacheinander (PaddleOCR nutzt selbst mehrere
    Kerne); eine Seite, die nicht rechtzeitig fertig wird oder den Dienst abstürzen lässt, wird ohne PaddleOCR
    übernommen, und der Dienst läuft danach ohne oneDNN. Nach MAX_FAILURES Fehlschlägen liest der Lauf ohne PaddleOCR
    weiter."""

    def __init__(self, log=print):
        self.log = log
        self.lock = threading.Lock()
        self.proc = None
        self.answers = None
        self.failures = 0
        self.tmp = Path(tempfile.mkdtemp(prefix="pdf-ocr-paddle-"))
        self.pages = 0
        self.vorgestartet = False
        self.threads = _paddle_threads()
        self.formel_aus = False                         # nach einem Fehler der Formelerkennung: nur noch Zeilen
        self.ort = "cpu"                                # wo der Dienst rechnet (für die Anzeige)
        self.grafik = None                              # Dienste auf der Grafikkarte: gemeinsame Sperre (Lesedienste)

    def vorstarten(self):
        """Den Lesedienst schon jetzt im Hintergrund starten (nur beim ersten Aufruf): Seine Modelle laden dann,
        während das Programm die erste Seite liest – sonst begänne der Start erst, wenn sie fertig ist."""
        if not self.vorgestartet:
            self.vorgestartet = True
            threading.Thread(target=self._vorstart, daemon=True).start()

    def _vorstart(self):
        with self.lock:
            if self.failures < MAX_FAILURES and self._bereit() and self.failures >= MAX_FAILURES:
                self._stop()                            # während des Starts beendet (close): nichts zurücklassen

    def _bereit(self):
        """Läuft der Dienst (sonst wird er jetzt gestartet)? Startet er nicht (fehlende Umgebung, Speichermangel,
        hängender Modellstart), gelingt es auf der nächsten Seite kaum besser – jeder Versuch kostete bis zu
        START_TIMEOUT –, und der Lauf geht ohne PaddleOCR weiter. Nur unter self.lock aufrufen."""
        if self.proc is not None and self.proc.poll() is None:
            return True
        try:
            self._start()
            return True
        except (OSError, RuntimeError, ValueError) as e:
            if self.failures < MAX_FAILURES:            # (sonst beendet von close/abbrechen: kein Fehler)
                self.log("  " + T("Hinweis: PaddleOCR startet nicht ({fehler}). Gelesen wird ohne PaddleOCR.", fehler=e) + "\n")
            self.failures = MAX_FAILURES
            self._stop()
            return False

    def _start(self):
        env = dict(os.environ, PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True")
        # Drei Viertel der logischen Kerne: Alle würden sich mit den Tesseract-Prozessen gegenseitig ausbremsen
        # (12 Folien, 8 Kerne/16 Threads: 6 Threads 95 s, 8: 89 s, 12: 85 s, 16: 98 s; das Ergebnis ist immer gleich)
        env.setdefault("OMP_NUM_THREADS", str(self.threads))
        # Wartende Threads schlafen, statt in einer Schleife auf den nächsten Rechenschritt zu warten. PaddleOCR rechnet mit zwei
        # OpenMP-Laufzeiten nebeneinander (oneDNN über vcomp140, MKL und Paddles eigene Kerne über libiomp5md); ohne diese
        # Angabe drehen die Threads der einen leer, während die andere rechnet, und besetzen die Kerne, die der zweite
        # Lesedienst und Tesseract gerade brauchen. Gemessen 2026-11-10 (76 Bilder, zwei Dienste mit je 6 Threads): Wanduhr
        # 298 -> 265 s, Rechenzeit 3876 -> 2049 s; neben acht rechnenden Prozessen (so liest Tesseract daneben) 10 Folien in
        # 28 statt 120 s. Die Lesungen sind in allen Fällen dieselben (Text, Boxen, Werte).
        env.setdefault("OMP_WAIT_POLICY", "PASSIVE")
        # Beigelegte Modelle (portable Fassung): PaddleX sucht seine Modelle dann dort statt in %USERPROFILE%\.paddlex und
        # lädt nichts aus dem Netz. Gilt auch gegen eine schon gesetzte Variable – zu dieser Umgebung gehören diese Modelle.
        modelle = _modelle()
        if modelle is not None:
            env["PADDLE_PDX_CACHE_HOME"] = str(modelle)
        # nach einem Fehlschlag sicherheitshalber ohne oneDNN (viel langsamer, aber ohne dessen Rechenkerne)
        extra = ["nativ"] if self.failures else []
        # -I schirmt den Dienst von der Python-Einrichtung des Rechners ab: keine PYTHON*-Variablen (ein fremdes PYTHONPATH
        # oder PYTHONHOME), keine Pakete aus dem Benutzerprofil (ein dort mit "pip install --user" installiertes torch lädt
        # modelscope sonst mit – ausprobiert: der Dienst startet dann nicht) und nicht der Ordner von paddle_leser.py im
        # Suchpfad. -X utf8: Ein- und Ausgabe in UTF-8.
        self.proc = subprocess.Popen([str(paddle_python()), "-I", "-X", "utf8", str(_leser_script()), *extra],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     env=env, creationflags=NO_WINDOW, text=True, encoding="utf-8")
        self.answers = queue.Queue()
        threading.Thread(target=self._read, args=(self.proc, self.answers), daemon=True).start()
        msg = self._answer(START_TIMEOUT)
        if not msg or not msg.get("bereit"):
            raise RuntimeError((msg or {}).get("fehler", T("keine Antwort")))

    @staticmethod
    def _read(proc, answers):
        for line in proc.stdout:
            answers.put(line)
        answers.put(None)                            # Prozess beendet

    def _answer(self, timeout):
        try:
            line = self.answers.get(timeout=timeout)
        except queue.Empty:
            return None
        return json.loads(line) if line else None

    def _stop(self):
        if self.proc is not None:
            try:
                self.proc.kill()
            except OSError:
                pass
            self.proc = None

    def lies(self, rgb, beginnt=None):
        """Seitenbild (RGB, PADDLE_DPI) -> Zeilen des Lesedienstes, oder None (PaddleOCR nicht verfügbar,
        Zeitüberschreitung, Fehler, Abbruch – die Seite wird dann ohne PaddleOCR übernommen).
        beginnt(): wird aufgerufen, sobald diese Seite an der Reihe ist (vorher liest PaddleOCR andere Seiten)."""
        return self._seite(rgb, beginnt, "bild", "zeilen")

    def zeilen_finden(self, rgb, beginnt=None):
        """Wie lies, aber nur der erste Schritt: die Vierecke der Zeilen (paddle_leser.py zeilen_finden) – gelesen werden
        sie auf der Grafikkarte (ZeilenDienstGPU.lies)."""
        return self._seite(rgb, beginnt, "zeilen_finden", "polys")

    def _seite(self, rgb, beginnt, anfrage, antwort):
        with self.lock:
            if self.failures >= MAX_FAILURES:
                return None
            if beginnt:
                beginnt()
            self.pages += 1
            path = self.tmp / f"seite{self.pages}.png"
            try:
                # kodieren und selbst schreiben: cv2.imwrite scheitert unter Windows still an Pfaden mit Umlauten
                # (Temp-Ordner unter einem Benutzernamen wie "Jürgen") – der Lesedienst liest die Datei ohnehin
                # über Python ein
                ok, png = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
                if not ok:
                    raise ValueError("Seitenbild ließ sich nicht als PNG kodieren")
                path.write_bytes(png.tobytes())
                del png
                if not self._bereit():
                    return None
                self.proc.stdin.write(json.dumps({anfrage: str(path)}) + "\n")
                self.proc.stdin.flush()
                msg = self._answer(PAGE_TIMEOUT)
                if msg is None:
                    raise RuntimeError(T("keine Antwort"))
                if "fehler" in msg:
                    raise RuntimeError(msg["fehler"])
                return msg[antwort]
            except (OSError, RuntimeError, ValueError, AttributeError, KeyError) as e:
                if self.failures >= MAX_FAILURES:       # Dienst wurde beendet (close)
                    return None
                self.failures += 1
                self._stop()
                self.log("  " + T("Hinweis: PaddleOCR ist gescheitert ({fehler}), alle weiteren Seiten werden ohne PaddleOCR gelesen." if self.failures >= MAX_FAILURES
                                  else "Hinweis: PaddleOCR ist gescheitert ({fehler}), eine Seite wird ohne PaddleOCR gelesen.", fehler=e) + "\n")
                return None
            finally:
                path.unlink(missing_ok=True)

    def formeln(self, rgb, beginnt=None):
        """Seitenbild (wie bei lies) -> Formelbereiche [(LaTeX, Wert, [x0, y0, x1, y1] in Pixeln), …], oder None (nicht
        verfügbar, Fehler, Zeitüberschreitung). Ein Fehler schaltet nur die Formelerkennung dieses Dienstes ab, nicht den
        Folienmodus; hängt der Dienst oder ist er abgestürzt, startet ihn die nächste Seite neu.
        beginnt(ort): sobald der Dienst diese Seite liest – ort "cpu" oder "gpu" (FormelDienstGPU)."""
        with self.lock:
            if self.failures >= MAX_FAILURES or self.formel_aus:
                return None
            self.pages += 1
            path = self.tmp / f"formel{self.pages}.png"
            try:
                ok, png = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
                if not ok:
                    raise ValueError("Seitenbild ließ sich nicht als PNG kodieren")
                path.write_bytes(png.tobytes())
                del png
                if not self._bereit():
                    return None
                with self.grafik or contextlib.nullcontext():     # (auf der Grafikkarte: einer nach dem anderen)
                    if beginnt:
                        beginnt(self.ort)
                    self.proc.stdin.write(json.dumps({"formeln": str(path)}) + "\n")
                    self.proc.stdin.flush()
                    msg = self._answer(FORMEL_TIMEOUT)
                if msg is None:
                    raise RuntimeError(T("keine Antwort"))
                if "fehler" in msg:
                    raise ValueError(msg["fehler"])
                return msg["formeln"]
            except (OSError, RuntimeError, ValueError, AttributeError) as e:
                if self.failures >= MAX_FAILURES:       # Dienst wurde beendet (close)
                    return None
                self.formel_aus = True
                if isinstance(e, RuntimeError) or self.proc is None or self.proc.poll() is not None:
                    self._stop()                        # hängt oder abgestürzt: die nächste Seite startet ihn neu
                self.log("  " + T("Hinweis: Die Formelerkennung auf der Grafikkarte ist gescheitert ({fehler}), jetzt liest der Prozessor die Formeln."
                                  if self.ort == "gpu" else "Hinweis: Die Formelerkennung ist gescheitert ({fehler}), weitere Seiten werden ohne sie "
                                  "gelesen.", fehler=e) + "\n")
                return None
            finally:
                path.unlink(missing_ok=True)

    def belegt(self):
        """Arbeitsspeicher, den der laufende Dienst belegt (Byte)."""
        return _arbeitsspeicher(self.proc)

    def abbrechen(self):
        """Sofort beenden (Abbruch durch den Benutzer): eine laufende Anfrage endet ohne Ergebnis, weitere
        werden nicht mehr gestellt."""
        self.failures = MAX_FAILURES
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def close(self):
        """Dienst beenden – ohne auf die Sperre zu warten: beim Abbrechen kann eine Seite gerade gelesen werden
        (deren Anfrage scheitert dann, und die Seite bleibt beim Ergebnis des Programms)."""
        self.failures = MAX_FAILURES                    # keine neuen Anfragen mehr
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.close()                      # Dienst endet nach der laufenden Anfrage selbst
                proc.wait(timeout=5)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                proc.kill()
        shutil.rmtree(self.tmp, ignore_errors=True)


class VLDienst(PaddleDienst):
    """Ein PaddleOCR-VL-Prozess auf der Grafikkarte (vl_leser.py). Eine Seite, die scheitert oder nicht rechtzeitig fertig
    wird, bleibt beim Ergebnis ohne VL; nach MAX_FAILURES Fehlschlägen liest der Lauf ohne VL weiter. Ist Qwen eingerichtet
    (qwen), liest es die Blöcke, die das Layoutmodell von PaddleOCR-VL findet; scheitert es, liest PaddleOCR-VL weiter."""

    ORT, FRIST = "gpu", VL_TIMEOUT

    def __init__(self, log=print):
        super().__init__(log)
        self.liest = "PaddleOCR-VL"                     # wer die Blöcke liest: "Qwen" oder "PaddleOCR-VL"
        self.ohne_qwen = False                          # Qwen ist in dieser Datei gescheitert
        self.server = None                              # Prozessnummer von llama-server (ein eigener Prozess des Dienstes)

    def belegt(self):
        """Arbeitsspeicher des Dienstes samt llama-server (Byte)"""
        dienst = _arbeitsspeicher(self.proc)
        return dienst + _working_set(self.server) if dienst and self.server else dienst
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="pdf-ocr-vl-"))

    def _bereit(self):
        if self.proc is not None and self.proc.poll() is None:
            return True
        try:
            self._start()
            return True
        except (OSError, RuntimeError, ValueError) as e:
            if self.liest == "Qwen" and self.failures < MAX_FAILURES:
                self.log("  " + T("Hinweis: Qwen startet nicht ({fehler}).", fehler=e) + "\n")
                self.ohne_qwen = True
                self._stop()
                return self._bereit()
            if self.failures < MAX_FAILURES:
                self.log("  " + T("Hinweis: Das Handschrift-Modell startet nicht ({fehler}). Handschrift liest das Programm ohne es.", fehler=e) + "\n")
            self.failures = MAX_FAILURES
            self._stop()
            return False

    def _aufruf(self):
        """(Befehl, Umgebung) des Dienstes"""
        env = dict(os.environ, PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True")
        modelle = _vl_modelle()
        if modelle is not None:                         # von grafikkarte_einrichten.cmd geladen
            env["PADDLE_PDX_CACHE_HOME"] = str(modelle)
        q = None if self.ohne_qwen else qwen()
        self.liest = "Qwen" if q else "PaddleOCR-VL"
        if self.ohne_qwen and not paddle_vl_da():
            raise RuntimeError(T("kein weiteres Modell eingerichtet"))
        return [str(vl_python()), "-I", "-X", "utf8", str(_vl_script()), *(["--qwen", *map(str, q)] if q else [])], env

    def _start(self):
        self.generation = getattr(self, "generation", 0) + 1   # gemerkte Layouts gelten nur im selben Prozess
        self.laedt = True                               # (eine Seite, die währenddessen kommt, meldet das: _anfrage)
        try:
            befehl, env = self._aufruf()
            self.proc = subprocess.Popen(befehl, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         env=env, creationflags=NO_WINDOW, text=True, encoding="utf-8")
            self.answers = queue.Queue()
            threading.Thread(target=self._read, args=(self.proc, self.answers), daemon=True).start()
            msg = self._answer(VL_START_TIMEOUT)
            if not msg or not msg.get("bereit"):
                raise RuntimeError((msg or {}).get("fehler", T("keine Antwort")))
            self.server = msg.get("server")
        finally:
            self.laedt = False

    def lies(self, rgb, beginnt=None, startet=None):
        """Seitenbild (RGB) -> Blöcke [[Art, [x0, y0, x1, y1], Text], …] in Pixeln, oder None (nicht verfügbar, Fehler,
        Zeitüberschreitung, Abbruch). startet(): der Dienst startet erst (lädt sein Modell); beginnt(): er liest jetzt
        diese Seite."""
        msg = self._anfrage("bild", rgb, beginnt, startet)
        return None if msg is None else msg["bloecke"]

    def layout(self, rgb, beginnt=None, startet=None):
        """Erster von zwei Schritten (das Programm braucht meist nur wenige Blöcke einer Seite, auf gedruckten Seiten oft
        keinen): nur das Layout -> (Nummer, [[Art, [x0, y0, x1, y1]], …]) oder None. Der Dienst merkt sich Bild und Layout,
        bis lesen(Nummer, …) kommt."""
        msg = self._anfrage("layout", rgb, beginnt, startet)
        return None if msg is None else ((self.generation, msg["id"]), msg["bloecke"])

    def lesen(self, nummer, boxen, beginnt=None, weiter=False, tabelle=False):
        """Zweiter Schritt: nur die Blöcke mit diesen Boxen (wie von layout) lesen -> [[Art, Box, Text], …] oder None.
        Auch ohne Boxen aufrufen – dann vergisst der Dienst die Seite nur. weiter: Er merkt sie sich noch, weitere Blöcke
        derselben Seite folgen. tabelle: Die Blöcke sind Tabellen. Ist der Prozess inzwischen neu gestartet (nach dem Fehler einer anderen Seite), kennt er das
        Layout nicht mehr: None, ohne als eigener Fehler zu zählen."""
        generation, nr = nummer
        nachricht = dict(lesen=nr, boxen=boxen, weiter=weiter, **({"tabelle": True} if tabelle else {}))
        return (self._anfrage("lesen", None, beginnt if boxen else None, None, nachricht, generation)
                or {}).get("bloecke")

    def _anfrage(self, art, rgb, beginnt, startet, nachricht=None, generation=None):
        """Eine Anfrage an den Dienst -> Antwort oder None (Fehler zählen wie bisher: nach MAX_FAILURES ohne VL weiter).
        art "bild"/"layout": das Seitenbild geht als PNG mit; "lesen": nachricht, nur an den Prozess der generation."""
        if startet and rgb is not None and getattr(self, "laedt", False):
            startet()                                   # der Vorstart (vorstarten) lädt das Modell noch: darauf wartet sie
        with self.lock:
            if self.failures >= MAX_FAILURES:
                return None
            if rgb is None and (generation != getattr(self, "generation", 0) or self.proc is None
                                or self.proc.poll() is not None):
                return None                             # neu gestartet oder beendet: das Layout ist nicht mehr da
            path = None
            try:
                if rgb is not None:
                    self.pages += 1
                    path = self.tmp / f"vl{self.pages}.png"
                    ok, png = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
                    if not ok:
                        raise ValueError("Seitenbild ließ sich nicht als PNG kodieren")
                    path.write_bytes(png.tobytes())
                    del png
                    nachricht = {art: str(path)}
                    if startet and (self.proc is None or self.proc.poll() is not None):
                        startet()
                    if not self._bereit():
                        return None
                with self.grafik or contextlib.nullcontext():
                    if beginnt:
                        beginnt()
                    self.proc.stdin.write(json.dumps(nachricht) + "\n")
                    self.proc.stdin.flush()
                    msg = self._answer(self.FRIST)
                if msg is None:
                    raise RuntimeError(T("keine Antwort"))
                if "fehler" in msg:
                    raise RuntimeError(msg["fehler"])
                return msg
            except (OSError, RuntimeError, ValueError, AttributeError) as e:
                if self.failures >= MAX_FAILURES:
                    return None
                self.failures += 1
                self._stop()
                self.log("  " + T("Hinweis: Das Handschrift-Modell ist gescheitert ({fehler}), alle weiteren Seiten werden ohne es gelesen."
                                  if self.failures >= MAX_FAILURES else
                                  "Hinweis: Das Handschrift-Modell ist gescheitert ({fehler}), eine Seite wird ohne es gelesen.", fehler=e) + "\n")
                self.ohne_qwen = True
                return None
            finally:
                if path is not None:
                    path.unlink(missing_ok=True)

    def formeln(self, rgb, beginnt=None):
        return None


class HandschriftDienst(VLDienst):
    """Handschrift ohne NVIDIA-Grafikkarte (hs_leser.py): GLM-OCR auf dem Prozessor oder seiner Grafikeinheit, in der Umgebung von PaddleOCR. Fragen und
    Antworten wie bei VLDienst."""
    ORT, FRIST = "cpu", 1800

    def __init__(self, log=print):
        super().__init__(log)
        self.liest = "GLM-OCR"

    def _aufruf(self):
        env = dict(os.environ, PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True", OMP_WAIT_POLICY="PASSIVE")
        return [str(paddle_python()), "-I", "-X", "utf8", str(_hs_script()), str(hs_ordner()), str(hs_faeden())], env

    def _bereit(self):
        return PaddleDienst._bereit(self)

    def _anfrage(self, *a, **k):
        msg = super()._anfrage(*a, **k)
        if msg and msg.get("ausgewichen"):
            self.log("  " + T("Hinweis: Die Grafikeinheit ist ausgefallen, Handschrift liest jetzt der Prozessor.") + "\n")
        return msg


def hs_geraet():
    """Worauf GLM-OCR rechnet (die Probe beim Einrichten hat es gewählt, hs_leser.py): "Vulkan0", … oder "" für den Prozessor"""
    try:
        return json.loads((hs_ordner() / "geraet.json").read_text(encoding="utf-8"))["geraet"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def hs_faeden():
    """So viele Threads rechnen Handschrift: wie bei PaddleOCR drei Viertel der logischen Kerne (8 Kerne, eine Heftseite: 6 Threads 12,6 s, 8: 12,2 s,
    16: 10,5 s; der gelesene Text ist immer gleich)"""
    return _paddle_threads()


class FormelDienstGPU(PaddleDienst):
    """Formelerkennung auf der Grafikkarte: paddle_leser.py "gpu" in der Umgebung von PaddleOCR-VL (paddle_gpu,
    PaddlePaddle für CUDA) mit denselben Formelmodellen wie der Prozessor (beigelegt in paddle\\modelle, sonst der
    PaddleX-Speicher). Ein eigener Prozess neben PaddleOCR und PaddleOCR-VL: Formeln warten so weder auf die Zeilen
    noch auf die Handschrift. Startet er nicht oder scheitert er, liest der Prozessor die Formeln (Lesedienste.formeln)."""
    MODUS, STARTET_NICHT = "gpu", "Hinweis: Die Formelerkennung startet auf der Grafikkarte nicht ({fehler}), der Prozessor liest die Formeln."

    def __init__(self, log=print):
        super().__init__(log)
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="pdf-ocr-formel-"))
        self.ort = "gpu"

    def _bereit(self):
        if self.proc is not None and self.proc.poll() is None:
            return True
        try:
            self._start()
            return True
        except (OSError, RuntimeError, ValueError) as e:
            if self.failures < MAX_FAILURES:
                self.log("  " + T(self.STARTET_NICHT, fehler=e) + "\n")
            self.failures = MAX_FAILURES
            self._stop()
            return False

    def _start(self):
        env = dict(os.environ, PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True")
        modelle = _modelle()                            # dieselben Modelldateien wie der Lesedienst auf dem Prozessor
        if modelle is not None:
            env["PADDLE_PDX_CACHE_HOME"] = str(modelle)
        self.proc = subprocess.Popen([str(vl_python()), "-I", "-X", "utf8", str(_leser_script()), self.MODUS],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     env=env, creationflags=NO_WINDOW, text=True, encoding="utf-8")
        self.answers = queue.Queue()
        threading.Thread(target=self._read, args=(self.proc, self.answers), daemon=True).start()
        msg = self._answer(START_TIMEOUT)
        if not msg or not msg.get("bereit"):
            raise RuntimeError((msg or {}).get("fehler", "startet nicht"))

    def lies(self, rgb, beginnt=None):
        return None


class ZeilenDienstGPU(FormelDienstGPU):
    """PaddleOCR auf der Grafikkarte, nur das Lesen der Zeilen: paddle_leser.py "gpu-zeilen" in der Umgebung paddle_gpu
    mit denselben Modellen wie der Prozessor, ohne TF32 gerechnet. Die Zeilen findet weiter der Dienst des Prozessors
    (PaddleDienst.zeilen_finden): Auf der Grafikkarte grenzte das Finden einzelne Zeilen um 1 px anders ab, und das
    änderte die Lesung an zwei Stellen zum Schlechteren (Runde 2026-12-16). Das Lesen ist der teure Teil; auf Scans war
    der Dienst des Prozessors die meiste Zeit der Engpass (71 % der Laufzeit belegt, die Seiten warteten auf ihn). Ein
    eigener Prozess: Formeln und PaddleOCR-VL rechnen weiter wie bisher (mit TF32). Startet er nicht oder scheitert er,
    liest der Prozessor die Seite ganz (Lesedienste.lies)."""
    MODUS, STARTET_NICHT = "gpu-zeilen", "Hinweis: PaddleOCR startet auf der Grafikkarte nicht ({fehler}), der Prozessor liest die Zeilen."

    def __init__(self, log=print):
        super().__init__(log)
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="pdf-ocr-zeilen-"))

    def lies(self, rgb, polys, beginnt=None):
        """Die Zeilen polys (Vierecke von PaddleDienst.zeilen_finden auf demselben Bild) lesen -> Zeilen wie
        PaddleDienst.lies; auf der Grafikkarte einer nach dem anderen (Sperre grafik), beginnt(), sobald sie diese Seite
        rechnet. Ein Fehler schaltet den Dienst ab (None – dann liest der Prozessor, auch alle weiteren Seiten)."""
        with self.lock:
            if self.failures >= MAX_FAILURES:
                return None
            self.pages += 1
            path = self.tmp / f"seite{self.pages}.png"
            try:
                ok, png = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
                if not ok:
                    raise ValueError("Seitenbild ließ sich nicht als PNG kodieren")
                path.write_bytes(png.tobytes())
                del png
                if not self._bereit():
                    return None
                with self.grafik or contextlib.nullcontext():
                    if beginnt:
                        beginnt()
                    self.proc.stdin.write(json.dumps({"bild": str(path), "polys": polys}) + "\n")
                    self.proc.stdin.flush()
                    msg = self._answer(PAGE_TIMEOUT)
                if msg is None:
                    raise RuntimeError(T("keine Antwort"))
                if "fehler" in msg:
                    raise RuntimeError(msg["fehler"])
                return msg["zeilen"]
            except (OSError, RuntimeError, ValueError, AttributeError) as e:
                if self.failures >= MAX_FAILURES:       # Dienst wurde beendet (close)
                    return None
                self.failures = MAX_FAILURES
                self._stop()
                self.log("  " + T("Hinweis: PaddleOCR ist auf der Grafikkarte gescheitert ({fehler}), jetzt liest der Prozessor die Zeilen.", fehler=e) + "\n")
                return None
            finally:
                path.unlink(missing_ok=True)


class Lesedienste:
    """Die Lesedienste eines Laufs: einer, auf langen Foliensätzen zwei nebeneinander, wenn Kerne und Arbeitsspeicher
    reichen (vorstarten). Zwei Prozesse mit je halb so vielen Threads lesen 16 Folien in 58 statt 76 s – PaddleOCR
    rechnet seine Seite nicht gleichmäßig über alle Kerne, und die Laufzeit langer Foliensätze hängt fast nur an ihm.
    Der zweite nimmt erst Seiten an, wenn er bereit ist, und scheitert er, liest der erste allein weiter. Bilder, die
    schon gelesen wurden (Wiederholungen einer Folie), werden nicht noch einmal gelesen. Über mehrere Dateien eines Laufs
    (engine.Lesesitzung) laufen die Dienste weiter, siehe neue_datei."""

    def __init__(self, log=print, frei_bytes=0):
        self.log = log
        self.zwei = self._reicht_fuer_zwei(frei_bytes)
        self._prozessordienste()
        self.lock = threading.Lock()
        self.gelesen = {}                            # Prüfsumme des Bilds -> Zeilen
        self.formeln_gelesen = {}                    # Prüfsumme des Bilds -> Formelbereiche
        self.mit_formeln = False                     # liest der erste Dienst auch Formeln (mehr Arbeitsspeicher)?
        self.mit_handschrift = False                 # ... und ein Modell auf dem Prozessor Handschrift (HandschriftDienst)?
        self.vl_dienst = None                        # PaddleOCR-VL auf der Grafikkarte (erst bei der ersten Anfrage)
        self.vl_gelesen = {}                         # Prüfsumme des Bilds -> Blöcke von PaddleOCR-VL
        self.formel_gpu = None                       # Formelerkennung auf der Grafikkarte (formeln_auf_gpu)
        self.zeilen_gpu = None                       # PaddleOCR (Zeilen) auf der Grafikkarte (zeilen_auf_gpu)
        self.grafik = threading.Lock() if GPU_NACHEINANDER else None   # (je nur einer rechnet)
        self.gestartet = self.beendet = False
        self.seiten = 0                              # Seiten mit Bildinhalt (setzt die Engine, sobald sie sie kennt)

    @staticmethod
    def _reicht_fuer_zwei(frei_bytes):
        return (os.cpu_count() or 4) >= ZWEI_AB_KERNEN and frei_bytes >= 2 * PADDLE_RESERVE + ZWEI_SPEICHER

    def _melde(self, msg):
        self.log(msg)                                # (die Dienste melden so in das Protokoll der laufenden Datei)

    def _prozessordienste(self):
        """Neuer erster Lesedienst auf dem Prozessor (ohne Prozess: er startet mit der ersten Anfrage)."""
        self.erster = PaddleDienst(self._melde)
        self.dienste = [self.erster]
        self.frei = queue.Queue()                    # Dienste, die gerade nichts lesen
        self.frei.put(self.erster)
        self.lebend = 1

    def neue_datei(self, log, frei_bytes=0):
        """Vor jeder weiteren Datei eines Laufs (engine.Lesesitzung): Die laufenden Dienste lesen mit ihren geladenen
        Modellen weiter. Sonst wie mit neuen Diensten je Datei: Ein Dienst, der in der vorigen Datei scheiterte oder
        danach anders weiterlief (ohne oneDNN, ohne Formeln), beginnt neu; gelesene Bilder gelten nur in ihrer Datei;
        ob ein zweiter Dienst lohnt, entscheidet jede Datei (frei_bytes: freier Arbeitsspeicher ohne die Dienste)."""
        alte = []
        with self.lock:
            self.log = log
            self.zwei = self._reicht_fuer_zwei(frei_bytes)
            self.gestartet = False
            self.seiten = 0
            self.gelesen.clear()
            self.formeln_gelesen.clear()
            self.vl_gelesen.clear()
            if any(d.failures or d.formel_aus for d in self.dienste):
                alte += self.dienste
                self._prozessordienste()
            if self.vl_dienst is not None and self.vl_dienst.failures:
                alte.append(self.vl_dienst)
                self.vl_dienst = None
            if self.formel_gpu is not None and (self.formel_gpu.failures or self.formel_gpu.formel_aus):
                alte.append(self.formel_gpu)
                self.formel_gpu = None
            if self.zeilen_gpu is not None and self.zeilen_gpu.failures:
                alte.append(self.zeilen_gpu)
                self.zeilen_gpu = None
        for d in alte:
            d.close()

    def speicher(self):
        """Arbeitsspeicher, den die Dienste höchstens belegen (Byte)."""
        return (2 if self.zwei else 1) * PADDLE_RESERVE + (FORMEL_RESERVE if self.mit_formeln else 0) + (HS_RESERVE if self.mit_handschrift else 0)

    def belegt(self):
        """Arbeitsspeicher, den die laufenden Dienste gerade belegen (Byte)."""
        return sum(d.belegt() for d in self._alle())

    def liest(self):
        """Kann noch ein Dienst lesen? (Nach zwei Fehlschlägen liest der Lauf ohne PaddleOCR weiter.)"""
        return any(d.failures < MAX_FAILURES for d in self.dienste)

    def vorstarten(self, seiten=0):
        """seiten: Zahl der Seiten, die PaddleOCR in dieser Datei voraussichtlich liest."""
        with self.lock:                              # (Seiten im Hochformat kommen über lies gleichzeitig hier an)
            if self.gestartet:
                return
            self.gestartet = True
            # (läuft der zweite schon seit einer früheren Datei des Laufs, liest er auch hier mit)
            zweiter = self.zwei and seiten >= ZWEI_AB_SEITEN and len(self.dienste) == 1
            if zweiter:
                self.erster.threads = _paddle_threads(2)
        if zweiter:
            threading.Thread(target=self._zweiter, daemon=True).start()
        self.erster.vorstarten()

    def _zweiter(self):
        with self.lock:
            if self.beendet:
                return
            d = PaddleDienst(lambda m: None)         # (scheitert er, geht es mit dem ersten weiter)
            d.threads = self.erster.threads
            self.dienste.append(d)
        with d.lock:
            ok = d.failures < MAX_FAILURES and d._bereit() and d.failures < MAX_FAILURES
        if ok:
            with self.lock:
                self.lebend += 1
            self.frei.put(d)
        else:
            d._stop()

    def lies(self, rgb, beginnt=None):
        """Wie PaddleDienst.lies, auf dem nächsten freien Dienst. Liest die Grafikkarte mit (zeilen_auf_gpu), findet der
        Dienst des Prozessors nur die Zeilen und ist dann frei für die nächste Seite, und die Grafikkarte liest sie;
        scheitert sie, liest der Prozessor die Seite ganz. beginnt(ort): sobald ein Dienst die Seite bearbeitet (ohne
        Angabe "cpu")."""
        self.vorstarten(self.seiten)                 # Hochformat: Erst hier steht fest, dass PaddleOCR gebraucht wird
        kennung = hashlib.blake2b(rgb.tobytes(), digest_size=16).digest(), rgb.shape
        gpu = self.zeilen_gpu
        if gpu is not None and gpu.failures < MAX_FAILURES:
            r = self._auf_dienst(kennung, beginnt, lambda d: d.zeilen_finden(rgb))
            if r is None:
                return None
            if r[0] == "gelesen":
                return r[1]
            zeilen = gpu.lies(rgb, r[1], beginnt=(lambda: beginnt("gpu")) if beginnt else None)
            if zeilen is not None:
                with self.lock:
                    self.gelesen[kennung] = zeilen
                return zeilen
        r = self._auf_dienst(kennung, beginnt, lambda d: d.lies(rgb), merken=True)
        return None if r is None else r[1]

    def _auf_dienst(self, kennung, beginnt, auftrag, merken=False):
        """auftrag(Dienst) auf dem nächsten freien Dienst des Prozessors; scheitert er, übernimmt der andere. -> ("gelesen",
        Zeilen), wenn das Bild schon gelesen wurde, ("neu", Ergebnis des Auftrags) oder None (PaddleOCR ausgefallen).
        merken: das Ergebnis sind die Zeilen des Bilds – gemerkt, bevor der Dienst frei wird."""
        d = self.frei.get()
        try:
            if beginnt:
                beginnt()
            with self.lock:
                if kennung in self.gelesen:
                    return "gelesen", self.gelesen[kennung]
            while True:
                r = auftrag(d)
                if r is not None:
                    if merken:
                        with self.lock:
                            self.gelesen[kennung] = r
                    return "neu", r
                with self.lock:
                    ende = d.failures < MAX_FAILURES or self.lebend == 1
                    if not ende:                     # dieser Dienst ist am Ende, der andere liest die Seite
                        self.lebend -= 1
                if ende:
                    return None
                d = self.frei.get()
        finally:
            self.frei.put(d)

    def formeln_auf_gpu(self):
        """Formeln ab jetzt auf der Grafikkarte lesen (FormelDienstGPU) – sein Start (Modelle laden) läuft gleich im
        Hintergrund an, während das Programm die ersten Seiten liest."""
        with self.lock:
            if self.formel_gpu is not None or self.beendet:
                return
            self.formel_gpu = d = FormelDienstGPU(self._melde)
            d.grafik = self.grafik
        threading.Thread(target=d._vorstart, daemon=True).start()

    def zeilen_auf_gpu(self):
        """Die Zeilen, die PaddleOCR auf dem Prozessor findet, ab jetzt auf der Grafikkarte lesen (ZeilenDienstGPU) – Start
        im Hintergrund, während das Programm die ersten Seiten liest."""
        with self.lock:
            if self.zeilen_gpu is not None or self.beendet:
                return
            self.zeilen_gpu = d = ZeilenDienstGPU(self._melde)
            d.grafik = self.grafik
        threading.Thread(target=d._vorstart, daemon=True).start()

    def formeln(self, rgb, beginnt=None):
        """Wie PaddleDienst.formeln: auf der Grafikkarte (formeln_auf_gpu), sonst – oder wenn sie scheitert – immer im
        ersten Dienst: Nur er lädt die Formelmodelle (je ~2 GB Arbeitsspeicher)."""
        kennung = hashlib.blake2b(rgb.tobytes(), digest_size=16).digest(), rgb.shape
        with self.lock:
            if kennung in self.formeln_gelesen:
                return self.formeln_gelesen[kennung]
            gpu = self.formel_gpu
        f = gpu.formeln(rgb, beginnt=beginnt) if gpu is not None else None
        if f is None:
            f = self.erster.formeln(rgb, beginnt=beginnt)
        if f is not None:
            with self.lock:
                self.formeln_gelesen[kennung] = f
        return f

    def vl(self, rgb, beginnt=None, startet=None):
        """Wie VLDienst.lies; der Dienst startet bei der ersten Anfrage (lädt sein Modell erst dann)."""
        kennung = hashlib.blake2b(rgb.tobytes(), digest_size=16).digest(), rgb.shape
        with self.lock:
            if kennung in self.vl_gelesen:
                return self.vl_gelesen[kennung]
        d = self._vl_dienst()
        b = d.lies(rgb, beginnt=beginnt, startet=startet) if d is not None else None
        if b is not None:
            with self.lock:
                self.vl_gelesen[kennung] = b
        return b

    def vl_layout(self, rgb, beginnt=None, startet=None):
        """Wie VLDienst.layout (erster Schritt); der Dienst startet bei der ersten Anfrage."""
        d = self._vl_dienst()
        return d.layout(rgb, beginnt=beginnt, startet=startet) if d is not None else None

    def vl_lesen(self, nummer, boxen, beginnt=None, weiter=False, tabelle=False):
        """Wie VLDienst.lesen (zweiter Schritt, beim selben Dienst)."""
        with self.lock:
            d = self.vl_dienst
        return d.lesen(nummer, boxen, beginnt=beginnt, weiter=weiter, tabelle=tabelle) if d is not None else None

    def vl_vorstarten(self):
        """PaddleOCR-VL schon jetzt im Hintergrund starten (lädt sein Modell), während das Programm die ersten Seiten
        liest – sonst begänne der Start erst auf der ersten Seite, die das Modell liest."""
        d = self._vl_dienst()
        if d is not None:
            d.vorstarten()

    def _vl_dienst(self):
        with self.lock:
            if self.beendet:
                return None
            if self.vl_dienst is None:
                self.vl_dienst = VLDienst(self._melde) if vl_verfuegbar() else HandschriftDienst(self._melde)
                self.vl_dienst.grafik = self.grafik if vl_verfuegbar() else None
            return self.vl_dienst

    def _alle(self):
        return list(self.dienste) + [d for d in (self.vl_dienst, self.formel_gpu, self.zeilen_gpu) if d is not None]

    def abbrechen(self):
        with self.lock:
            self.beendet = True
        for d in self._alle():
            d.abbrechen()

    def close(self):
        with self.lock:
            self.beendet = True
        # alle zugleich: Jeder Dienst endet nach seiner laufenden Anfrage selbst (bis zu 5 s, dann beendet)
        enden = [threading.Thread(target=d.close) for d in self._alle()]
        for t in enden:
            t.start()
        for t in enden:
            t.join()
