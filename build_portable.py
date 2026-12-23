"""Baut die portable Version: einen Ordner mit PDF-OCR.exe und allem Nötigen, gepackt als ZIP.

Aufruf:  python build_portable.py [--ohne-paddle] [--nur-pruefwerkzeuge] [ZIP-Ziel]
Voraussetzungen auf dem Bau-Rechner: Python mit pyinstaller, pymupdf, opencv-python-headless, numpy,
pikepdf und eine Tesseract-Installation (C:\\Program Files\\Tesseract-OCR).
Auf dem Zielrechner wird nichts installiert.

PaddleOCR (Folienmodus) liegt der ZIP fertig bei, als eigener Ordner "paddle" neben der .exe – nicht in der .exe: ein
Python zum Mitnehmen mit den Paketen der Umgebung "paddle" des Bau-Rechners (eingerichtet mit paddle_einrichten.cmd),
den Erkennungsmodellen aus dessen PaddleX-Speicher (%USERPROFILE%\\.paddlex, dort nach dem ersten Lauf im Folienmodus)
und der Visual-C++-Laufzeit. Auf dem Zielrechner ist dann nichts einzurichten und nichts aus dem Netz zu laden; der Bau
probiert das mit dem beigelegten Python aus (leeres Benutzerprofil, kein Suchpfad, kein Netz) und bricht sonst ab.
--ohne-paddle baut die kleine ZIP wie früher: ohne PaddleOCR, mit paddle_einrichten.cmd zum Nachrüsten.
Qwen und PaddlePaddle für die Grafikkarte (Schalter "Handschrift mit Grafikkarte") liegen nie bei – mit 10 GB wäre die ZIP
zu groß –, sondern der Schalter lädt sie auf dem Zielrechner (teile.py, grafikkarte_versionen.txt).

Für PDF-OCR_einrichten.cmd entsteht dasselbe Programm noch einmal in Teilen (teile_packen): PDF-OCR_programm.zip (alles außer dem
Ordner "paddle"), PDF-OCR_teil_folien.zip und PDF-OCR_teil_formeln.zip. Alle vier ZIPs und PDF-OCR_einrichten.cmd gehören zum
Release auf GitHub. teile.json nennt Adresse und Prüfsumme der beiden Teile; ein Teil, der sich seit einem früheren Release nicht
geändert hat, behält dessen Adresse und muss nicht noch einmal hochgeladen werden.
--nur-pruefwerkzeuge packt nur die Prüfwerkzeuge neu (PDF-OCR_test.zip neben dem ZIP-Ziel), ohne das Programm zu bauen.
Die fertige ZIP prüft test\\zip_pruefung.py (entpacken, lesen wie auf einem fremden Rechner, Wort für Wort vergleichen).
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import pefile

HERE = Path(__file__).resolve().parent
TESS_DIR = Path(r"C:\Program Files\Tesseract-OCR")
FRAKTUR_MODELLE = ("frak2021", "german_print", "deu_latf")   # wie engine.FRAKTUR_MODELLE (ohne engine zu laden)
VERSION = re.search(r'^__version__ = "(\d+\.\d+\.\d+)"', (HERE / "pdf_ocr.py").read_text(encoding="utf-8"),
                    re.M)[1]                                  # wie pdf_ocr.__version__ (ohne es zu laden)
NAME = "PDF-OCR"
SOURCES = ["pdf_ocr.py", "engine.py", "folienmodus.py", "paddle_leser.py", "vl_leser.py", "teile.py", "lexicon.py",
           "macui.py", "windrop.py", "build_portable.py"]
RELEASES = "https://github.com/Syntroxx/PDF-OCR/releases/download/"
FORMEL_MODELLE = ("PP-FormulaNet_plus-L", "PP-DocLayout_plus-L")            # wie folienmodus.FORMEL_MODELLE
EINRICHTUNG = ("paddle_einrichten.cmd", "paddle_versionen.txt")
GRAFIKKARTE = ("grafikkarte_einrichten.cmd", "grafikkarte_versionen.txt", "PDF-OCR_einrichten.cmd")   # immer im Programmordner
VL_MODELLE = ("PaddleOCR-VL-1.8", "PP-DocLayoutV4")    # Modelle von PaddleOCR-VL: nicht in die ZIP (siehe oben)
PADDLE_ENV = HERE / "paddle"                                  # PaddleOCR-Umgebung des Bau-Rechners (venv)
# Teile der Python-Installation, die der Lesedienst nicht braucht: Pakete der Installation (die Umgebung hat eigene),
# Selbsttests, IDLE, Tcl/Tk, der pip-Vorrat
STDLIB_OHNE = {"site-packages", "test", "idlelib", "tkinter", "turtledemo", "ensurepip"}
DLLS_OHNE = ("_test", "_ctypes_test", "_tkinter", "tcl8", "tk8", "xxlimited")
LAUFZEIT = re.compile(r"(vcruntime|msvcp|msvcr|vcomp|concrt|vccorlib)\d+\w*\.dll$")      # Visual-C++-Laufzeit

README = """PDF-OCR – Texterkennung für PDF-Dateien (portable Version)
============================================================
Version @VERSION@

Starten
  Doppelklick auf PDF-OCR.exe. Es muss nichts installiert werden – der Ordner kann
  auf einem USB-Stick liegen oder auf einen anderen Windows-Rechner kopiert werden.
  Wichtig: Den ganzen Ordner zusammen lassen (die .exe braucht die Unterordner).

Teile dazuladen
  Drei Teile lassen sich einzeln laden: Folienmodus (@FOLIEN_LADEN@), Formeln (@FORMELN_LADEN@) und Handschrift mit
  Grafikkarte (rund 10 GB). In der portablen ZIP liegen die ersten beiden schon bei. Gewöhnliche PDFs und Scans liest
  das Programm auch ohne sie. Fehlt ein Teil, steht das in den Einstellungen unter seinem Schalter: Einschalten lädt
  ihn, Ausschalten bricht ab.
  Ein unterbrochener Download geht beim nächsten Einschalten weiter. Bis dahin liegt er in den Ordnern "laden" und
  "paddle_gpu.neu"; wer ihn nicht mehr will, löscht sie.
  Klein anfangen: PDF-OCR_einrichten.cmd (von github.com/Syntroxx/PDF-OCR/releases/latest) lädt nur das Grundprogramm
  (rund 120 MB), legt Verknüpfungen im Startmenü und auf dem Desktop an und öffnet das Fenster "Was soll dazugeladen
  werden?" mit einem Haken für jeden Teil.
  Aktualisieren: PDF-OCR_einrichten.cmd im Programmordner starten. Es lädt das Grundprogramm neu; Einstellungen,
  eigene Wörter und geladene Teile bleiben.
  Entfernen: den Programmordner löschen und die Verknüpfungen, falls das Skript welche angelegt hat.
  Ohne Fenster: PDF-OCR.exe --laden folien formeln (oder vl für die Handschrift mit Grafikkarte)

Benutzung
  1. PDF-Dateien oder ganze Ordner ins Fenster ziehen
     (oder "Hinzufügen" -> Dateien/Ordner, Strg+O, oder Dateien auf PDF-OCR.exe ziehen).
     Frühere Ergebnisse (Name endet auf "_OCR") und Dateien, die schon in der Liste stehen, überspringt das
     Programm; unten in der Liste erscheint dann "Trotzdem hinzufügen".
  2. "Erkennen" – der Kreis vor jeder Datei füllt sich mit ihrem Fortschritt (auch innerhalb einer Seite:
     Hauptlesung, Nachlese, im Folienmodus Formeln, Handschrift und PaddleOCR; Warten auf diese zählt nicht mit).
     Unter "Details anzeigen" steht links, was jede Seite gerade tut (wartende Seiten grau, darüber "Grafikkarte
     liest", solange die Grafikkarte rechnet), rechts das Protokoll mit einer Zeile je fertiger Seite.
     Jede fertige Datei wird sofort neben dem Original gespeichert, als "Name_OCR.pdf" (abschaltbar). Eine
     vorhandene Datei wird dabei nie überschrieben – dann heißt das Ergebnis "Name_OCR (2).pdf".
     Am Ende fasst eine Meldung unten in der Liste den Lauf zusammen, mit "Kontrollansicht" und "Ordner öffnen"
     (bei Fehlern bleibt sie stehen, bis man sie schließt); die Statuszeile behält die Zusammenfassung.
  3. Über der Liste: "Öffnen" (oder Doppelklick) zeigt das Ergebnis der gewählten Datei, "Kontrollansicht"
     (Strg+K) ihre Seiten mit umrandeten erkannten Wörtern und dem erkannten Text daneben: Was umrandet ist,
     findet die Suche. Dort blättern "‹ Zurück" und "Weiter ›" (oder die Pfeiltasten), oben rechts wählt man
     "Seiten mit Text" oder "Alle Seiten", und "Kopieren" nimmt den ganzen erkannten Text der Seite.
     "Entfernen" (Entf) und "Alle entfernen" nehmen Dateien nur aus der Liste.
     (Rechtsklick außerdem: Ergebnis oder Original im Explorer zeigen, Exportieren)
     Zu lange Namen und Meldungen kürzt die Liste mit "…"; ruht die Maus darauf, steht der ganze Text daneben.
  4. "Exportieren" (Strg+E) speichert zusätzlich an einem anderen Ort (markierte Dateien oder alle fertigen)
  Das Original bleibt unverändert. Das Ergebnis enthält eine unsichtbare Textebene:
  Text lässt sich suchen, markieren und kopieren. Was auf fast jeder Folie eines Foliensatzes gleich als Bild
  steht, etwa ein Logo, wird auf allen Folien einheitlich gelesen (dieselbe Lesung an derselben Stelle).

Einstellungen (rechts im Fenster, in drei Gruppen; werden in "einstellungen.json" neben der .exe gespeichert;
das "ⓘ" neben jeder Einstellung erklärt sie, das Zahnrad oben rechts blendet die Einstellungen aus und ein)
  Erkennung
  - Genauigkeit "Maximal" (empfohlen) oder "Schnell": etwa 2-3x schneller, für saubere digitale
    PDFs fast genauso gut, bei schlechten Scans deutlich schwächer
  - Folienmodus (@FOLIEN_KURZ@, siehe unten)
  - Formeln erkennen (im Folienmodus, anfangs eingeschaltet, siehe "Formeln")
  - Handschrift mit Grafikkarte (im Folienmodus, muss erst geladen werden, siehe "Handschrift mit der Grafikkarte")
  - Frakturschrift: Auto (empfohlen), Immer oder Aus (siehe "Alte Drucke in Fraktur")
  - Seiten geradestellen: schief oder quer liegende Seiten vor dem Lesen gerade stellen
  Speichern
  - Neben dem Original speichern (anfangs eingeschaltet)
  - Namenszusatz (Standard "_OCR")
  - Ordner nach Export öffnen
  Darstellung
  - Design: Auto (wie in Windows eingestellt), Hell oder Dunkel

Eigene Wörter
  Fachbegriffe, Namen oder Abkürzungen, die die Erkennung nicht kennt, können in
  wordlists\\eigene_woerter.txt eingetragen werden (ein Wort je Zeile). Sie gelten dann als gültige
  Wörter: Unsicher gelesene ähnliche Wörter werden zu ihnen korrigiert. Ein Fachwörterbuch für
  Fernerkundung, Geoinformatik und Bildverarbeitung ist bereits enthalten (wordlists\\fachwoerter.txt).

Folienmodus (optional, PaddleOCR)
  Für Vorlesungsfolien: Bildtext (Diagrammbeschriftungen, Tabellen und Zahlen als Bild, Screenshots)
  liest zusätzlich die Texterkennung PaddleOCR, und beide Ergebnisse werden Wort für Wort abgeglichen.
  Gemessen an drei weiteren Vorlesungen (zwei Foliensätze, ein Lehrbuchscan): rund 96 % statt 80 % der
  Wörter im Bildtext richtig (Tabellen auf Folien 80 % -> 100 %, Diagramme 71 % -> 91 %, Tabellen im
  Lehrbuchscan 50 % -> 88 %); auf sauberen Text-Scans ändert sich praktisch nichts (99,1 % -> 99,2 %).
  Unabhängig geprüft an einer vierten, vorher unberührten Vorlesung: Bildtext in moderner Schrift 89 % ->
  99 % (Tabellen 82 % -> 100 %, Diagramme 93 % -> 98 %). Zuletzt an zwei zurückgehaltenen Dateien (Foliensatz und
  Buchscan, 853 Wörter, Regeln dort nicht entwickelt): 63,7 % ohne, 83,1 % mit PaddleOCR. Fraktur liest der Folienmodus wie die normale
  Erkennung (siehe "Alte Drucke in Fraktur"); PaddleOCR liest dort nicht mit, es kennt diese Schrift nicht.
  Folien (Querformat) mit eigenen Bildern liest PaddleOCR immer; Seiten im Hochformat nur, wenn die normale
  Erkennung dort unsicher ist (z.B. Lehrbuchseiten mit Tabellen, schlechte Faxe) – saubere Text-Scans liest sie
  schon fast fehlerfrei. Reine Textfolien, deren einziges Bild das Logo der Folienvorlage ist, liest PaddleOCR
  nicht (dort gibt es keinen Bildtext), und von den übrigen Folien nur den Ausschnitt mit eigenem Inhalt, ohne
  die Folienvorlage. Das Protokoll nennt am Ende jeder Datei die Rechenzeit nach Stufen. Der Folienmodus ist
  langsamer (je Seite mit Bildtext etwa 2-5 Sekunden, dicht bedruckte Scans bis etwa 30 Sekunden) und braucht etwa
  4-5 GB freien Arbeitsspeicher zusätzlich (gemessen: 3,8 GB für eine Folie oder A4-Seite in 200 dpi; Großformate
  liest er kleiner). Ab 6 Seiten mit Bildern laufen zwei PaddleOCR-Prozesse nebeneinander,
  wenn mindestens 8 logische Kerne und 12,5 GB freier Arbeitsspeicher da sind. Ist zu wenig frei,
  startet PaddleOCR gar nicht und das Protokoll sagt es; ist es knapp, erscheint ein Hinweis, und Seiten, für die
  der Speicher nicht reicht, werden ohne PaddleOCR gelesen. Startet PaddleOCR nicht, geht der Lauf ohne weiter.
  Bei mehreren Dateien startet PaddleOCR einmal und liest alle (gelesen wird wie Datei für Datei).
  "Abbrechen" beendet auch PaddleOCR sofort.
@FOLIEN_EINRICHTUNG@

Formeln (im Folienmodus)
  Für Hefte, Mitschriften und Folien mit Mathematik: Das Programm sucht Formeln auf der Seite und liest sie mit
  eigenen Modellen (PP-DocLayout_plus-L findet sie, PP-FormulaNet_plus-L liest sie, auch handgeschrieben). In die
  Textebene kommen sie als lesbarer Text statt zerlegter Zeichen, etwa "√(5² + 2²) = √29", "x ∈ ℝ" oder "(1; 1; 0)"
  für einen Vektor, und zwar auf den Zeichen der Formel, so dass Suchen und Markieren passen. Unabhängig geprüft an
  vier vorher unberührten Schulheften (16 Seiten voller Handschrift, Regeln dort nicht entwickelt): von 40 zufällig
  gezogenen geänderten Stellen 31 besser, 2 schlechter, 7 unklar oder gemischt; an zurückgehaltenen Vorlesungsfolien
  gleich viele richtige Wörter und kein zusätzlicher Unsinn. Bekannte Schwächen: Linien von Karopapier hält das
  Modell manchmal für einen Bruchstrich, einzelne handgeschriebene Zeichen verwechselt es (9/3, s/5, g/0).
  Formeln kosten Zeit, etwa 8 Sekunden je Formel: Heftseiten voller Rechnungen dauern bis etwa 100 Sekunden
  (gemessen: 16 Heftseiten 27 statt knapp 4 Minuten), Vorlesungsfolien etwa ein Viertel länger. Wer keine Formeln
  braucht oder es eilig hat, schaltet "Formeln erkennen" in den Einstellungen aus. Ohne Fenster liest das Programm
  Formeln nur mit --folien --formeln.
  Mit eingerichteter und eingeschalteter Grafikkarte (siehe "Handschrift mit der Grafikkarte") liest sie auch die
  Formeln – mit denselben Modellen, in einem eigenen Prozess neben PaddleOCR: gemessen 118 Seiten mit Formeln in 21
  statt 47 Minuten, 117 davon Wort für Wort gleich (auf einer kippte ein Formelbereich genau an der Mindestsicherheit,
  weil die Grafikkarte minimal anders rechnet). Startet sie nicht oder scheitert sie, liest der Prozessor die Formeln.

Handschrift mit der Grafikkarte (optional, Qwen)
  Für Hefte und Mitschriften, auch digitale Notizen mit heller Schrift auf dunklem Grund: Seiten mit eigenem Bildinhalt
  (Scans, Fotos, Bilder auf Folien) teilt das Modell PP-DocLayoutV4 auf einer NVIDIA-Grafikkarte in Blöcke, und das
  Modell Qwen3.5-9B (auf 4 Bit verkleinert, ausgeführt von llama.cpp) schreibt Blöcke ab, in denen die Lesung des
  Programms Unsinn enthält. Alles rechnet auf diesem Rechner, nichts geht ins Internet.
  Ein Textblock des Modells ersetzt die Wörter des Programms, wenn er deutlich weniger Unsinn enthält und die
  gültigen Wörter behält. Kommt das auf einer Seite vor, enthält sie Handschrift: Dann ersetzt das Modell dort auch
  die übrigen Textblöcke, solange sie nicht mehr Unsinn enthalten, und die Formeln. Gedruckte Seiten bleiben beim
  Programm, ebenso Tabellen, Bilder, Diagramme und Antworten, in denen sich das Modell wiederholt.
  Unabhängig gemessen an 24 Seiten fremder Handschrift (offener Datensatz mit Mitschriften aus Schule und Studium, nie
  zur Entwicklung benutzt), Vergleich mit Version 1.1.4: 1497 statt 1097 von 1717 Wörtern richtig (87 statt 64 %),
  dabei 234 statt 630 falsche; 18 Seiten besser, 6 gleich, keine schlechter. Gegenprobe an 40 gedruckten Seiten aus 25
  fremden Dokumenten: 39 Wort für Wort gleich, eine besser. An den eigenen Testseiten 362 statt 289 von 406
  handgeschriebenen Wörtern richtig; Tabellen, Diagramme und Bildschirmfotos unverändert.
  Bekannt: Das Modell schreibt manchmal das richtige Wort, wo im Heft ein falsch geschriebenes steht, und
  tiefgestellte Zeichen mit Unterstrich (v_0). Handschrift in Tabellen liest weiter das Programm allein. Enthält
  dessen Lesung einer Seite kaum erkennbaren Unsinn, bleibt es dabei, auch wenn das Modell einzelne Wörter besser läse.
  Zeit: Das Modell ist nach etwa 10 Sekunden bereit (das frühere PaddleOCR-VL brauchte eine Minute); es startet gleich
  am Anfang des Laufs und bleibt für alle Dateien geladen. Seiten mit Handschrift brauchen im Mittel etwa 22 Sekunden,
  Seiten voller Formeln etwa eine Minute (gemessen mit einer RTX 4060 Ti); gedruckte Seiten kosten kaum mehr als mit
  Version 1.1.4. Es liest einen Block nach dem anderen: Vier zugleich gingen schneller, dann schwankte das Ergebnis aber
  von Lauf zu Lauf. Passt das Modell nicht ganz in den freien Grafikspeicher, rechnet ein Teil auf dem Prozessor: mit
  7,5 GB frei gleich schnell, mit 4,6 GB halb so schnell.
  Die Formeln liest dann ebenfalls die Grafikkarte, viel schneller als der Prozessor (siehe "Formeln"), und zwar
  abwechselnd mit der Handschrift: Gleichzeitig bremsten sich beide stark aus. Auch die Zeilen von PaddleOCR liest
  dann die Grafikkarte: Gefunden werden sie weiter auf dem Prozessor, gelesen – der teure Teil – auf der
  Grafikkarte, ohne TF32 gerechnet und damit Wort für Wort wie auf dem Prozessor (je Scan-Seite 2,7 s finden und
  1,2 s lesen statt 13,4 s).
  Scheitert Qwen an einer Seite oder startet es nicht, liest das ältere Modell PaddleOCR-VL weiter, falls es von einer
  Einrichtung vor Version 1.2.0 noch da ist, sonst das Programm ohne beide; das Protokoll nennt den Grund.
  Einrichten: den Schalter "Handschrift mit Grafikkarte" in den Einstellungen einschalten (Internetverbindung nötig);
  darunter steht, wie weit es ist. Das Programm legt den Ordner "paddle_gpu" neben sich an und lädt PaddlePaddle für
  CUDA 12.6 mit den Bibliotheken von NVIDIA und PaddleOCR (2,3 GB, genau die getesteten Versionen aus
  grafikkarte_versionen.txt; PaddlePaddle vom Paketserver von PaddlePaddle, alles andere von pypi.org), das Modell
  PP-DocLayoutV4 (0,1 GB) sowie Qwen und llama.cpp (7,7 GB von huggingface.co und github.com, jede Datei mit
  Prüfsumme) und liest zum Schluss eine Probe.
  Voraussetzungen: eine NVIDIA-Grafikkarte mit aktuellem Treiber und möglichst 12 GB Speicher (Qwen und die
  Seitenaufteilung brauchen knapp 9 GB; Spiele vorher schließen) und während des Einrichtens etwa 16 GB freier Platz
  auf der Festplatte (danach belegt es 13 GB). Ein installiertes Python braucht es seit Version 1.3.0 nicht mehr.
  Ohne Programmfenster richtet grafikkarte_einrichten.cmd dasselbe ein; gelesen wird ohne Fenster mit --folien --vl.
  Schon vor Version 1.2.0 eingerichtet? grafikkarte_einrichten.cmd starten: Es lädt nur Qwen nach. Bis dahin liest
  PaddleOCR-VL wie bisher.
  Entfernen: Ordner "paddle_gpu" löschen.

Alte Drucke in Fraktur
  Seiten in Frakturschrift (gebrochene Schrift, etwa Drucke des 18./19. Jahrhunderts) erkennt das Programm
  selbst und liest sie mit einem eigenen Fraktur-Modell; heutige Schreibweise der Zeichen (ſ -> s, aͤ -> ä),
  damit die Suche sie findet. Auch Bilder, die sonst schlecht lesbar sind, versucht "Auto" mit diesem Modell; die
  bessere Lesung gilt. Gemessen an Fraktur-Folien einer Vorlesung (Buchscans von 1754, in die Folien
  eingefügt, teils nur 70-180 dpi): 54 % -> 75 % der Wörter richtig, an der Entwicklungsfolie 49 % -> 93 %.
  Je besser der Scan aufgelöst ist, desto besser. Das Protokoll vermerkt solche Seiten mit "Fraktur".
  Manche gebrochene Schriften (etwa in Urkunden der 1930er-Jahre) erkennt die Automatik nicht. Dafür gibt es
  die Einstellung "Immer": Jede Seite wird zusätzlich mit dem Fraktur-Modell gelesen, die bessere Lesung gilt
  (etwas langsamer). "Aus" schaltet das Fraktur-Modell ab.
  Außerdem liest das Programm Bilder, die in eine Folie verzerrt (gestreckt oder gestaucht) eingefügt wurden,
  zusätzlich entzerrt und behält die bessere Lesung ("Bild entzerrt" im Protokoll).

Voraussetzungen
  Windows 10 oder 11, 64 Bit. Etwa 1-5 Sekunden pro Seite (je nach Rechner und Vorlage;
  schlechte Scans brauchen länger als Folien mit wenig Bildtext).

Hinweise
  - Beim ersten Start kann Windows SmartScreen warnen ("Unbekannter Herausgeber"),
    weil das Programm nicht signiert ist: "Weitere Informationen" -> "Trotzdem ausführen".
  - Vom USB-Stick startet das Programm etwas langsamer als von der Festplatte.
@HINWEIS_ORDNER@  - Ohne Fenster (z.B. für Skripte):
      PDF-OCR.exe --batch [--schnell] [--folien] [--formeln] [--vl] [--fraktur=auto|immer|aus] ZIELORDNER datei1.pdf …
    Ergebnisse und ein Protokoll landen im Zielordner. Gleich benannte Dateien aus verschiedenen Ordnern
    heißen dort "Name_OCR.pdf", "Name_OCR (2).pdf" usw. (ebenso beim Exportieren im Fenster).

Enthaltene Software und Lizenzen
  - Tesseract OCR 5 (Apache-2.0), Windows-Build der UB Mannheim, mit Leptonica und
    weiteren Bibliotheken (siehe tesseract\\LICENSE, tesseract\\AUTHORS)
  - Tesseract-Sprachmodelle tessdata_best "deu" und "osd" (Apache-2.0); "deu_int" ist dasselbe
    Modell mit ganzzahligen Gewichten (für den Schnell-Modus)
  - Fraktur-Modell "frak2021" der Universitätsbibliothek Mannheim (Stefan Weil), tessdata\\frak2021.traineddata
    (frak2021-0.905 aus tessdata_best), CC0 1.0: https://doi.org/10.5281/zenodo.10125246
  - Wortlisten aus den Tesseract-Sprachmodellen (Apache-2.0); Fachwörterbuch selbst zusammengestellt
  - Python (PSF-Lizenz), PyMuPDF (GNU AGPL-3.0), OpenCV (Apache-2.0), NumPy (BSD), Pillow (MIT-CMU),
    pikepdf/qpdf (MPL-2.0 / Apache-2.0), Tcl/Tk (BSD-artig)
@FOLIEN_LIZENZ@
  - Optional, nicht enthalten: PaddlePaddle für CUDA, PaddleOCR, PaddleX, das Modell PP-DocLayoutV4 und Qwen3.5-9B
    (Apache-2.0; als GGUF von Unsloth), llama.cpp (MIT) mit den CUDA-Bibliotheken von NVIDIA (NVIDIA-Lizenz), geladen
    beim Einschalten von "Handschrift mit Grafikkarte"
  - Liste der Stammzertifikate von Mozilla aus dem Paket certifi (MPL-2.0), _internal\\cacert.pem
  Der Quellcode dieses Programms liegt im Ordner "quellcode". Wegen PyMuPDF (AGPL) gilt:
  Wer das Programm weitergibt, muss den Quellcode mitgeben – er ist hier enthalten.
"""

# Die Abschnitte des LIESMICH, die davon abhängen, ob PaddleOCR beiliegt (Platzhalter @…@ oben)
OHNE_PADDLE = {
    "@FOLIEN_KURZ@": "nur nach Einrichtung",
    "@FOLIEN_EINRICHTUNG@": """\
  PaddleOCR ist nicht enthalten (gut 900 MB). Einrichten: paddle_einrichten.cmd starten (Internetverbindung nötig).
  Die Einrichtung gilt nur für diesen Rechner, deshalb den Programmordner vorher auf die Festplatte kopieren (vom
  USB-Stick dauern Einrichtung und Start viel länger). Python 3.12 (64 Bit) wird gebraucht: Fehlt es, bietet das
  Skript an, es mit winget zu installieren; von Hand geht
  https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe (neuere 3.12-Versionen gibt es auf python.org
  nicht mehr als Windows-Installer). Das Skript prüft die Python-Version, installiert genau die getesteten
  Paketversionen aus paddle_versionen.txt, setzt eine abgebrochene Installation beim nächsten Start fort und
  probiert am Ende aus, ob PaddleOCR startet (wenn nicht, fehlt meist die Visual-C++-Laufzeit von Microsoft; die
  Meldung nennt den Link). Danach erscheint in den Einstellungen der Schalter "Folienmodus"; er ist
  dann eingeschaltet. Ohne Fenster: --folien (siehe unten).
  Entfernen: Ordner "paddle" und %USERPROFILE%\\.paddlex löschen.""",
    "@HINWEIS_ORDNER@": "",
    "@FOLIEN_LIZENZ@":
        "  - Optional, nicht enthalten: PaddleOCR und PaddlePaddle (Apache-2.0), von paddle_einrichten.cmd geladen",
}
MIT_PADDLE = {
    "@FOLIEN_KURZ@": "in der portablen ZIP dabei, anfangs eingeschaltet",
    "@FOLIEN_EINRICHTUNG@": """\
  In der portablen ZIP liegt PaddleOCR bei: Der Ordner "paddle" (@PADDLE_GB@ GB) enthält ein eigenes Python @PYTHON@ mit
  PaddleOCR @PADDLEOCR@ und PaddlePaddle @PADDLEPADDLE@, die Erkennungsmodelle und die nötige Visual-C++-Laufzeit.
  Es muss nichts eingerichtet oder installiert werden, und beim Lesen lädt der Folienmodus nichts aus dem Internet. Er ist von
  Anfang an eingeschaltet (Schalter "Folienmodus" in den Einstellungen): ausschalten, wenn es schneller
  gehen soll oder der Arbeitsspeicher knapp ist. Ohne Fenster liest das Programm nur mit --folien so (siehe unten).
  Der Ordner "paddle" gehört nicht zur .exe. Wer den Folienmodus nie braucht, kann den Ordner löschen – das Programm
  liest dann ohne PaddleOCR, und der Schalter lädt ihn bei Bedarf wieder. Außerhalb des Programmordners
  legt PaddleOCR nur den leeren Ordner %USERPROFILE%\\.cache\\paddle an.""",
    "@HINWEIS_ORDNER@": """\
  - Der Ordner enthält wegen des Folienmodus rund @DATEIEN@ Dateien (@ORDNER_GB@ GB): Entpacken und Kopieren dauern
    ein paar Minuten. Die Pfade darin sind bis zu @PFAD@ Zeichen lang, und Windows erlaubt meist nur 260 – den Ordner
    deshalb nicht zu tief verschachtelt ablegen (gut: C:\\PDF-OCR oder direkt im Benutzerordner).
""",
    "@FOLIEN_LIZENZ@": """\
  - Im Ordner "paddle" (für den Folienmodus, nicht Teil der .exe): Python @PYTHON@ (PSF-Lizenz, paddle\\LICENSE.txt);
    PaddlePaddle, PaddleOCR und PaddleX (Apache-2.0) mit den Modellen @MODELLE@
    (Apache-2.0, siehe paddle\\modelle\\official_models) und ihren Abhängigkeiten, u.a. NumPy, OpenCV, pandas, Pillow,
    Shapely sowie Intel MKL, oneDNN und OpenMP im PaddlePaddle-Paket – die Lizenztexte stehen je Paket in
    paddle\\Lib\\site-packages\\<Paket>-<Version>.dist-info; Laufzeitbibliotheken von Microsoft Visual C++:
    @LAUFZEIT@.
    Die Umgebung wurde mit quellcode\\paddle_einrichten.cmd aus den Paketversionen in quellcode\\paddle_versionen.txt
    eingerichtet.""",
}


def strip_debug_sections(path):
    """Entfernt eingebettete DWARF-Debug-Abschnitte (MinGW-Builds) wie "strip --strip-debug".
    Diese Abschnitte stehen am Dateiende, sind als verwerfbar markiert und werden nie benutzt.
    Gibt die eingesparten Bytes zurück (0, wenn nichts sicher entfernt werden kann)."""
    pe = pefile.PE(str(path), fast_load=True)
    secs = pe.sections
    debug = [i for i, s in enumerate(secs)
             if s.Name.startswith(b"/") and s.Characteristics & 0x02000000]   # IMAGE_SCN_MEM_DISCARDABLE
    if not debug or debug != list(range(debug[0], len(secs))):
        return 0                                   # nur, wenn alle Debug-Abschnitte am Ende liegen
    keep = secs[:debug[0]]
    cut = min(s.PointerToRawData for s in secs[debug[0]:] if s.PointerToRawData)
    if any(s.PointerToRawData + s.SizeOfRawData > cut for s in keep):
        return 0
    align = pe.OPTIONAL_HEADER.SectionAlignment
    last = keep[-1]
    size_of_image = -(-(last.VirtualAddress + max(last.Misc_VirtualSize, last.SizeOfRawData)) // align) * align
    data = bytearray(pe.__data__[:cut])
    old = len(pe.__data__)
    pe.close()
    # Header anpassen: Abschnittsanzahl, Symboltabelle, Bildgröße; entfernte Abschnittsköpfe nullen
    e_lfanew = int.from_bytes(data[0x3C:0x40], "little")
    fh = e_lfanew + 4
    data[fh + 2:fh + 4] = len(keep).to_bytes(2, "little")             # NumberOfSections
    data[fh + 8:fh + 16] = bytes(8)                                    # PointerToSymbolTable, NumberOfSymbols
    opt = fh + 20
    data[opt + 56:opt + 60] = size_of_image.to_bytes(4, "little")       # SizeOfImage
    data[opt + 64:opt + 68] = bytes(4)                                 # CheckSum (für DLLs ohne Bedeutung)
    size_opt = int.from_bytes(data[fh + 16:fh + 18], "little")
    sec_table = opt + size_opt
    for i in range(len(keep), len(secs)):
        data[sec_table + 40 * i:sec_table + 40 * (i + 1)] = bytes(40)
    Path(path).write_bytes(data)
    return old - len(data)


def tesseract_output(tess_dir, image):
    env = dict(os.environ, TESSDATA_PREFIX=str(HERE / "tessdata"), OMP_THREAD_LIMIT="1",
               PATH=str(tess_dir) + os.pathsep + os.environ.get("SystemRoot", r"C:\Windows") + r"\System32")
    return subprocess.run([str(tess_dir / "tesseract.exe"), str(image), "stdout", "-l", "deu", "hocr"],
                          capture_output=True, env=env, cwd=str(tess_dir)).stdout


def importe(datei):
    """Namen (klein geschrieben) der DLLs, die ein Programm oder eine DLL lädt, auch verzögert."""
    pe = pefile.PE(str(datei), fast_load=True)
    pe.parse_data_directories(directories=[
        pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"],
        pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT"]])
    namen = {entry.dll.decode().lower() for attr in ("DIRECTORY_ENTRY_IMPORT", "DIRECTORY_ENTRY_DELAY_IMPORT")
             for entry in getattr(pe, attr, [])}
    pe.close()
    return namen


def dll_closure(exe):
    """Alle DLLs aus dem Tesseract-Ordner, die tesseract.exe (indirekt) lädt."""
    local = {f.name.lower(): f for f in TESS_DIR.glob("*.dll")}
    need, todo = set(), [exe]
    while todo:
        for n in importe(todo.pop()):
            if n in local and n not in need:
                need.add(n)
                todo.append(local[n])
    return sorted(local[n] for n in need)


def laufzeit_dlls(ordner):
    """Die Visual-C++-Laufzeit, die Programme unter ordner laden und die dort fehlt (msvcp140.dll, vcomp140.dll …):
    auf dem Bau-Rechner findet Windows sie in System32, auf einem frischen Rechner fehlt sie dort.
    -> (Dateien aus System32 zum Beilegen, Namen sonstiger DLLs, die weder beiliegen noch in System32 stehen)"""
    sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    todo = [p for p in ordner.rglob("*") if p.suffix.lower() in (".pyd", ".dll", ".exe") and p.is_file()]
    da = {p.name.lower() for p in todo}
    holen, fehlt = {}, set()
    while todo:
        try:
            namen = importe(todo.pop())
        except pefile.PEFormatError:                   # heißt nur so, ist kein Programm
            continue
        for n in namen - da - set(holen):
            if n.startswith(("api-ms-", "ext-ms-")):   # Namen für Windows-Funktionen, keine Dateien
                continue
            if not (sys32 / n).is_file():
                fehlt.add(n)
            elif LAUFZEIT.match(n):
                holen[n] = sys32 / n
                todo.append(sys32 / n)
    return [holen[n] for n in sorted(holen)], sorted(fehlt)


# Übersetzt die Module, die der Lesedienst geladen hat, neu – so, dass Python sie ohne Blick auf die Quelldatei nimmt
# ("unchecked hash"): Die üblichen Fassungen gelten nur zur Änderungszeit ihrer Quelle, und die übersteht eine ZIP-Datei
# nicht genau (2-Sekunden-Raster, Zeitzone); Python übersetzte dann beim ersten Start alles noch einmal. Als Dateiname
# steht in den Modulen der Pfad ab dem Ordner "paddle" (nichts vom Bau-Rechner); beim Laden setzt Python den echten ein.
PYC_FEST = """
import pathlib, py_compile, sys
wurzel, n = pathlib.Path(sys.argv[1]), 0
for pyc in sorted(wurzel.rglob("__pycache__/*.pyc")):
    quelle = pyc.parent.parent / (pyc.name.split(".")[0] + ".py")
    if quelle.is_file():
        py_compile.compile(str(quelle), cfile=str(pyc), dfile=quelle.relative_to(wurzel).as_posix(), doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
        n += 1
    else:
        pyc.unlink()
print(n)
"""


def formelprobe(pfad):
    """Probebild für die Formelerkennung: ein Bruch mit Bruchstrich, wie ihn die Layout-Erkennung als Formel findet."""
    import pymupdf
    doc = pymupdf.open()
    p = doc.new_page(width=300, height=110)
    p.insert_text((10, 20), "Für alle x gilt:", fontsize=12, fontname="tiro")
    p.insert_text((95, 66), "y =", fontsize=16, fontname="tiro")
    p.insert_text((128, 52), "x² + 1", fontsize=16, fontname="tiro")
    p.draw_line((124, 60), (182, 60), width=0.9)
    p.insert_text((128, 80), "2x - 3", fontsize=16, fontname="tiro")
    p.get_pixmap(dpi=300).save(str(pfad))


def leserprobe(python, leser, bild, formelbild, tmp):
    """Startet den Lesedienst des Folienmodus mit dem beigelegten Python so wie das Programm (folienmodus.PaddleDienst)
    und lässt ihn eine Textzeile (bild) und eine Formel (formelbild) lesen – abgeschirmt vom Bau-Rechner: leeres
    Benutzerprofil, im Suchpfad nur Windows, kein Netz (Proxy ins Leere). Was dem Ordner fehlt, fällt so hier auf und
    nicht erst auf dem Zielrechner. Die Formel gehört dazu, weil die Formelerkennung manche Module (ftfy, wcwidth,
    Codepages) erst beim Lesen der ersten Formel lädt: Nur was die Probe lädt, übersetzt PYC_FEST fest.
    -> (gelesener Text, gelesene Formeln, Sekunden); bricht den Bau ab, wenn der Dienst nicht startet, keine Zeile oder
    keine Formel liest."""
    tmp.mkdir(parents=True, exist_ok=True)
    windows = os.environ.get("SystemRoot", r"C:\Windows")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith((
        "PYTHON", "PADDLE", "PDF_OCR", "HF_", "HUGGINGFACE", "MODELSCOPE", "CONDA", "VIRTUAL_ENV", "OMP_", "KMP_", "MKL_",
        "HOME", "NO_PROXY"))}
    env.update({"PATH": windows + r"\System32;" + windows, "TEMP": str(tmp), "TMP": str(tmp), "USERPROFILE": str(tmp),
                "APPDATA": str(tmp), "LOCALAPPDATA": str(tmp), "HTTP_PROXY": "http://127.0.0.1:9",
                "HTTPS_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9",
                # wie folienmodus.PaddleDienst._start
                "PADDLE_PDX_CACHE_HOME": str(python.parent / "modelle"), "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK": "True",
                "OMP_WAIT_POLICY": "PASSIVE"})
    start = time.perf_counter()
    try:
        anfragen = "".join(json.dumps(a) + "\n" for a in ({"bild": str(bild)}, {"formeln": str(formelbild)}))
        lauf = subprocess.run([str(python), "-I", "-X", "utf8", str(leser)], input=anfragen,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
                              cwd=str(tmp), timeout=900)
        antworten = [json.loads(z) for z in lauf.stdout.splitlines() if z.strip()]
        meldungen = lauf.stderr
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        antworten, meldungen = [], str(e)
    vollstaendig = len(antworten) == 3 and antworten[0].get("bereit")
    zeilen = antworten[1].get("zeilen") if vollstaendig else None
    formeln = antworten[2].get("formeln") if vollstaendig else None
    if not zeilen or not formeln:
        sys.exit("Der beigelegte Lesedienst (PaddleOCR) startet nicht oder liest Zeile oder Formel nicht:\n"
                 + "\n".join(str(a) for a in antworten) + "\n" + meldungen[-3000:])
    return " ".join(z[0] for z in zeilen), " ".join(f[0] for f in formeln), time.perf_counter() - start


def paddle_beilegen(app, work, bild):
    """Legt PaddleOCR als Ordner "paddle" in den Programmordner app – fertig zum Benutzen, ohne Einrichtung:
      python.exe, DLLs, Lib   die Python-Installation, aus der die Umgebung des Bau-Rechners erzeugt wurde (pyvenv.cfg),
                              ohne STDLIB_OHNE; findet ihre Bibliothek neben sich und läuft deshalb von jedem Ort
      python3xx._pth          macht dieses Python unabhängig vom Rechner: keine Umgebungsvariablen (PYTHONPATH,
                              PYTHONHOME), keine Registry, keine Pakete aus dem Benutzerprofil
      Lib\\site-packages       die Pakete der Umgebung (paddlepaddle, paddleocr und alles, wovon sie abhängen)
      modelle                 der PaddleX-Speicher mit den Erkennungsmodellen (folienmodus zeigt PaddleX dorthin)
      msvcp140.dll …          Visual-C++-Laufzeit neben python.exe, wo Windows sie vor System32 findet
    bild: Probebild für den Lesedienst. -> Angaben fürs LIESMICH"""
    cfg = dict((k.strip(), v.strip()) for k, v in (z.split("=", 1) for z in
               (PADDLE_ENV / "pyvenv.cfg").read_text(encoding="utf-8").splitlines() if "=" in z))
    basis, ziel = Path(cfg["home"]), app / "paddle"
    pakete = PADDLE_ENV / "Lib" / "site-packages"
    kern = [p for p in basis.glob("python3*.dll") if p.stem != "python3"]
    if not (basis / "python.exe").is_file() or len(kern) != 1 or not pakete.is_dir():
        sys.exit(f"PaddleOCR-Umgebung unvollständig: {PADDLE_ENV} (Python dazu: {basis})")
    speicher = Path(os.environ.get("PADDLE_PDX_CACHE_HOME") or Path.home() / ".paddlex") / "official_models"
    modelle = sorted(p for p in speicher.iterdir()
                     if p.is_dir() and p.name not in VL_MODELLE) if speicher.is_dir() else []
    if not modelle:
        sys.exit(f"Keine PaddleOCR-Modelle in {speicher} – einmal eine Datei im Folienmodus lesen, dann stehen sie dort.")

    print("PaddleOCR beilegen: Python", cfg.get("version", "?"), "aus", basis)
    ziel.mkdir()
    for f in [basis / "python.exe", basis / "python3.dll", basis / "LICENSE.txt", *kern, *basis.glob("vcruntime140*.dll")]:
        shutil.copy2(f, ziel)
    shutil.copytree(basis / "DLLs", ziel / "DLLs",
                    ignore=lambda _, namen: [n for n in namen if n.lower().startswith(DLLS_OHNE) or n.endswith(".ico")])
    shutil.copytree(basis / "Lib", ziel / "Lib", ignore=lambda ordner, namen: [
        n for n in namen if n == "__pycache__" or (Path(ordner) == basis / "Lib" and n in STDLIB_OHNE)])
    shutil.copytree(pakete, ziel / "Lib" / "site-packages", ignore=shutil.ignore_patterns("__pycache__"))
    (ziel / f"{kern[0].stem}._pth").write_text("DLLs\nLib\nLib\\site-packages\nimport site\n", encoding="ascii")
    for m in modelle:                                  # ohne die Download-Vermerke von huggingface_hub
        shutil.copytree(m, ziel / "modelle" / "official_models" / m.name,
                        ignore=shutil.ignore_patterns(".cache", ".gitattributes"))
    # PaddleX legt diesen Ordner beim Start an (und beim ersten Probelauf unten "func_ret" und "locks"); liegen sie schon
    # da, muss der Folienmodus im Programmordner nichts mehr anlegen (zip_pruefung.py: Ordner nach Läufen unverändert)
    (ziel / "modelle" / "temp").mkdir()
    laufzeit, fremd = laufzeit_dlls(ziel)
    for dll in laufzeit:
        shutil.copy2(dll, ziel)
    print("  Laufzeit beigelegt:", ", ".join(d.name for d in laufzeit) or "keine")
    if fremd:
        print("  Hinweis: weder beigelegt noch in System32:", ", ".join(fremd))

    python, leser, formelbild = ziel / "python.exe", app / "quellcode" / "paddle_leser.py", work / "formelprobe.png"
    formelprobe(formelbild)
    # erster Start: Python übersetzt die Module
    text, formel, dauer = leserprobe(python, leser, bild, formelbild, work / "probe1")
    fest = subprocess.run([str(python), "-B", "-c", PYC_FEST, str(ziel)], check=True, capture_output=True, text=True)
    vorher = {p for p in ziel.rglob("*")}
    text2, formel2, dauer2 = leserprobe(python, leser, bild, formelbild, work / "probe2")  # wie auf dem Zielrechner
    neu = sorted(str(p.relative_to(ziel)) for p in set(ziel.rglob("*")) - vorher)
    if text2 != text or formel2 != formel or neu:
        sys.exit(f"Der beigelegte Lesedienst läuft nicht stabil: {text!r} / {text2!r}, Formel {formel!r} / {formel2!r}; "
                 f"neue Dateien: {neu[:10]}")
    print(f"  Lesedienst gelesen: {text!r}, Formel {formel!r}  (Start und Lesung {dauer:.0f} s, mit "
          f"{fest.stdout.strip()} übersetzten Modulen {dauer2:.0f} s)")

    def version(paket):
        return next((d.name[len(paket) + 1:-len(".dist-info")]
                     for d in (ziel / "Lib" / "site-packages").glob(f"{paket}-*.dist-info")), "?")
    return {"@PYTHON@": cfg.get("version", "3"), "@PADDLEOCR@": version("paddleocr"),
            "@PADDLEPADDLE@": version("paddlepaddle"), "@MODELLE@": ", ".join(m.name for m in modelle),
            "@LAUFZEIT@": ", ".join(d.name for d in [*laufzeit, *sorted(ziel.glob("vcruntime140*.dll"))]),
            "@PADDLE_GB@": f"{sum(p.stat().st_size for p in ziel.rglob('*') if p.is_file()) / 2**30:.1f}".replace(".", ",")}


def feste_zip(ziel, app, pfade, wurzel=""):
    """ZIP mit fester Zeit und Reihenfolge: gleicher Inhalt ergibt Byte für Byte dieselbe Datei, also dieselbe Prüfsumme"""
    with zipfile.ZipFile(ziel, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(pfade, key=lambda p: p.relative_to(app).as_posix()):
            i = zipfile.ZipInfo(wurzel + p.relative_to(app).as_posix() + ("/" if p.is_dir() else ""), (2026, 1, 1, 0, 0, 0))
            i.compress_type, i.external_attr = zipfile.ZIP_DEFLATED, 0x10 if p.is_dir() else 0x20
            if p.is_dir():
                z.writestr(i, b"")
            else:
                with open(p, "rb") as quelle, z.open(i, "w") as f:
                    shutil.copyfileobj(quelle, f, 1 << 20)


def inhalt(ordner):
    """Alle Dateien und leeren Ordner darin"""
    return [p for p in ordner.rglob("*") if p.is_file() or not any(p.iterdir())]


def teile_packen(app, zip_target):
    """Folienmodus und Formeln einzeln, für teile.py: je eine ZIP neben zip_target und teile.json mit Adresse und Prüfsumme (im
    Programmordner app und, für den nächsten Bau, hier). -> Größen fürs LIESMICH"""
    modelle = app / "paddle" / "modelle" / "official_models"
    formeln = [p for p in inhalt(app / "paddle") if p.relative_to(app / "paddle").parts[:2] == ("modelle", "official_models")
               and p.relative_to(modelle).parts[0] in FORMEL_MODELLE]
    folien = sorted(set(inhalt(app / "paddle")) - set(formeln))
    bekannt = json.loads((HERE / "teile.json").read_text(encoding="utf-8")) if (HERE / "teile.json").is_file() else {}
    neu = {}
    for name, pfade in (("folien", folien), ("formeln", formeln)):
        ziel = zip_target.with_name(f"{NAME}_teil_{name}.zip")
        feste_zip(ziel, app, pfade)
        with open(ziel, "rb") as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        alt = bekannt.get(name, {})
        gleich = alt.get("sha256") == sha
        neu[name] = {"url": alt["url"] if gleich else f"{RELEASES}v{VERSION}/{ziel.name}", "groesse": ziel.stat().st_size, "sha256": sha,
                     "platz": sum(p.stat().st_size for p in pfade if p.is_file())}
        print(f"Teil {name}: {ziel.stat().st_size / 1e6:.0f} MB, {len(pfade)} Einträge, "
              + ("unverändert, Adresse bleibt " if gleich else "neu, zum Release hochladen: ") + neu[name]["url"])
    (HERE / "teile.json").write_text(json.dumps(neu, indent=1) + "\n", encoding="utf-8", newline="\n")
    shutil.copy2(HERE / "teile.json", app)

    def gross(name):
        b = neu[name]["groesse"]
        return f"{b / 1e6:.0f} MB" if b < 0.9995e9 else f"{b / 1e9:.1f} GB".replace(".", ",")
    return {"@FOLIEN_LADEN@": gross("folien"), "@FORMELN_LADEN@": gross("formeln")}


def main():
    schalter = [a for a in sys.argv[1:] if a.startswith("--")]
    ziele = [a for a in sys.argv[1:] if not a.startswith("--")]
    if set(schalter) - {"--ohne-paddle", "--nur-pruefwerkzeuge"} or len(ziele) > 1:
        sys.exit(__doc__)
    ohne_paddle = "--ohne-paddle" in schalter
    zip_target = Path(ziele[0]) if ziele else HERE.parent / (
        f"{NAME}_portable_ohne_PaddleOCR.zip" if ohne_paddle else f"{NAME}_portable.zip")
    if "--nur-pruefwerkzeuge" in schalter:
        return pruefwerkzeuge_packen(zip_target)
    if not ohne_paddle and not (PADDLE_ENV / "pyvenv.cfg").is_file():
        sys.exit(f"Die PaddleOCR-Umgebung {PADDLE_ENV} fehlt (paddle_einrichten.cmd richtet sie ein).\n"
                 "Ohne PaddleOCR bauen: python build_portable.py --ohne-paddle")
    work = Path(tempfile.mkdtemp(prefix="pdf-ocr-build-"))
    print("Baue in", work)
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
                    "--name", NAME, "--icon", str(HERE / "pdf-ocr.ico"),
                    "--distpath", str(work / "dist"), "--workpath", str(work / "build"),
                    "--specpath", str(work), "--exclude-module", "ocrmypdf",
                    "--exclude-module", "matplotlib", "--exclude-module", "IPython",
                    str(HERE / "pdf_ocr.py")], check=True)
    app = work / "dist" / NAME
    # Stammzertifikate für teile.py (ein frisches Windows hat noch nicht alle)
    zertifikate = PADDLE_ENV / "Lib" / "site-packages" / "certifi" / "cacert.pem"
    if zertifikate.is_file():
        shutil.copy2(zertifikate, app / "_internal")

    # Tesseract (nur das Programm und die benötigten DLLs)
    tdir = app / "tesseract"
    tdir.mkdir()
    shutil.copy2(TESS_DIR / "tesseract.exe", tdir)
    for dll in dll_closure(TESS_DIR / "tesseract.exe"):
        shutil.copy2(dll, tdir)
    # Debug-Abschnitte entfernen und prüfen, dass Tesseract danach exakt gleich erkennt
    probe = work / "probe.png"
    import pymupdf
    page = pymupdf.open()
    p = page.new_page(width=300, height=80)
    p.insert_text((10, 45), "Prüfung: Größe 12,50 € – Straße", fontsize=16)
    p.get_pixmap(dpi=300).save(str(probe))
    before = tesseract_output(tdir, probe)
    backup = work / "tess_backup"
    shutil.copytree(tdir, backup)
    saved = sum(strip_debug_sections(f) for f in sorted(tdir.glob("*.dll")) + [tdir / "tesseract.exe"])
    if saved and tesseract_output(tdir, probe) == before and before:
        print(f"Debug-Abschnitte entfernt: {saved / 2**20:.0f} MB gespart, Erkennung unverändert")
    else:
        print("Debug-Abschnitte NICHT entfernt (Ergebnis wich ab) – Originaldateien bleiben")
        shutil.rmtree(tdir)
        shutil.copytree(backup, tdir)
    for doc in ("LICENSE", "AUTHORS", "README.md"):
        if (TESS_DIR / "doc" / doc).exists():
            shutil.copy2(TESS_DIR / "doc" / doc, tdir)

    # OpenCV-Videomodul wird nicht gebraucht
    for f in (app / "_internal" / "cv2").glob("opencv_videoio_ffmpeg*.dll"):
        f.unlink()

    # Sprachdaten, Konfiguration, Wortlisten, Schrift, Symbol
    td = app / "tessdata"
    td.mkdir()
    for f in ("deu.traineddata", "osd.traineddata"):
        shutil.copy2(HERE / "tessdata" / f, td)
    # Fraktur: genau das Modell, das die Erkennung nehmen würde (erstes vorhandene aus FRAKTUR_MODELLE)
    fraktur = next((m for m in FRAKTUR_MODELLE if (HERE / "tessdata" / f"{m}.traineddata").exists()), None)
    if fraktur:
        shutil.copy2(HERE / "tessdata" / f"{fraktur}.traineddata", td)
    print("Fraktur-Modell:", fraktur or "keines")
    # Schnell-Modus: ganzzahlige Fassung desselben Modells (combine_tessdata -c macht daraus int8-Gewichte)
    shutil.copy2(HERE / "tessdata" / "deu.traineddata", td / "deu_int.traineddata")
    subprocess.run([str(TESS_DIR / "combine_tessdata.exe"), "-c", str(td / "deu_int.traineddata")],
                   check=True, capture_output=True)
    for sub in ("configs", "tessconfigs"):
        shutil.copytree(HERE / "tessdata" / sub, td / sub)
    shutil.copytree(HERE / "wordlists", app / "wordlists")
    for f in ("glyphless.ttf", "pdf-ocr.ico"):
        shutil.copy2(HERE / f, app)
    (app / "quellcode").mkdir()
    for f in SOURCES:
        shutil.copy2(HERE / f, app / "quellcode")

    # PaddleOCR: fertig beigelegt – oder (--ohne-paddle) nur das Skript, das es auf dem Zielrechner einrichtet
    for f in EINRICHTUNG:
        shutil.copy2(HERE / f, app if ohne_paddle else app / "quellcode")
    for f in GRAFIKKARTE:
        shutil.copy2(HERE / f, app)
    teile, werte = (OHNE_PADDLE, {}) if ohne_paddle else (MIT_PADDLE, paddle_beilegen(app, work, probe))
    werte.update({"@FOLIEN_LADEN@": "0,4 GB", "@FORMELN_LADEN@": "0,8 GB"} if ohne_paddle else teile_packen(app, zip_target))
    liesmich = README
    for platzhalter, text in teile.items():
        liesmich = liesmich.replace(platzhalter, text)
    dateien = [p for p in app.rglob("*") if p.is_file()]
    size = sum(p.stat().st_size for p in dateien)
    laengster = max(len(str(p.relative_to(app))) for p in dateien)
    werte.update({"@VERSION@": VERSION, "@DATEIEN@": f"{round(len(dateien) + 1, -3):,}".replace(",", " "),
                  "@ORDNER_GB@": f"{size / 2**30:.1f}".replace(".", ","), "@PFAD@": str(laengster)})
    for platzhalter, text in werte.items():
        liesmich = liesmich.replace(platzhalter, text)
    if re.search(r"@[A-Z_]+@", liesmich):
        sys.exit("LIESMICH: Platzhalter nicht ersetzt: " + ", ".join(sorted(set(re.findall(r"@[A-Z_]+@", liesmich)))))
    (app / "LIESMICH.txt").write_text(liesmich, encoding="utf-8-sig")

    # ZIP (auch leere Ordner: paddle\modelle\temp)
    if zip_target.exists():
        zip_target.unlink()
    with zipfile.ZipFile(zip_target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(app.rglob("*")):
            if p.is_file() or not any(p.iterdir()):
                z.write(p, Path(NAME) / p.relative_to(app))
    print(f"Fertig: {zip_target}  ({zip_target.stat().st_size / 2**20:.0f} MB gepackt, "
          f"{size / 2**20:.0f} MB entpackt, {len(dateien) + 1} Dateien, längster Pfad im Ordner {laengster} Zeichen; "
          f"PaddleOCR {'nicht beigelegt' if ohne_paddle else 'beigelegt'})")
    if not ohne_paddle:                                 # für PDF-OCR_einrichten.cmd: alles außer dem Ordner "paddle"
        programm = zip_target.with_name(f"{NAME}_programm.zip")
        feste_zip(programm, app, [p for p in inhalt(app) if p.relative_to(app).parts[0] != "paddle"], f"{NAME}/")
        shutil.copy2(HERE / "PDF-OCR_einrichten.cmd", zip_target.parent)
        print(f"Grundprogramm: {programm}  ({programm.stat().st_size / 1e6:.0f} MB)")
    pruefwerkzeuge_packen(zip_target)
    print("Ordner:", app)


def pruefwerkzeuge_packen(zip_target):
    """Die Prüfwerkzeuge als eigene ZIP neben zip_target (nicht Teil des Programms): entpackt als Ordner "test" neben
    PDF-OCR.exe."""
    test_zip = zip_target.with_name(zip_target.stem.split("_portable")[0] + "_test.zip")
    tests = sorted(f for f in (HERE / "test").iterdir()
                   if f.suffix in (".py", ".json") or f.name in ("LIESMICH.txt", "messungen.jsonl", "wahrheit_regeln.txt"))
    with zipfile.ZipFile(test_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in tests:
            z.write(f, Path("test") / f.name)
    print(f"Prüfwerkzeuge: {test_zip}  ({len(tests)} Dateien)")


if __name__ == "__main__":
    main()
