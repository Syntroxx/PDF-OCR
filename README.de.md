# PDF-OCR

Macht gescannte PDFs durchsuchbar. Das Programm legt eine unsichtbare Textebene über jede Seite, sodass sich der Text suchen,
markieren und kopieren lässt. Die Seiten sehen aus wie vorher.

[English version](README.md)

![Hauptfenster von PDF-OCR](docs/screenshot_de.png)

- **Privat:** Alles läuft auf dem eigenen Rechner. Kein Konto, kein Hochladen.
- **Zwei Texterkennungen:** Tesseract liest jede Seite. PaddleOCR liest Scans und Bilder zusätzlich, und das Programm behält Wort
  für Wort die bessere Lesung.
- **Deutsch und Englisch**, je Seite selbst erkannt, dazu alte Drucke in Fraktur.
- **Leicht zu prüfen:** Das Fenster zeigt jede Seite mit den erkannten Wörtern und ihrem Text.
- **Formeln** werden lesbarer Text wie `√(5² + 2²) = √29`.
- **Handschrift** auf jedem PC (optional): das Bildmodell Qwen auf einer NVIDIA-Grafikkarte, sonst das kleinere GLM-OCR.
- Oberfläche auf Deutsch und Englisch.

## Installieren

**[PDF-OCR_Setup.exe](https://github.com/Syntroxx/PDF-OCR/releases/latest/download/PDF-OCR_Setup.exe)** herunterladen und
starten. Der Installer braucht keine Administratorrechte, lässt die Module wählen und aktualisiert eine vorhandene Installation.
Neue Versionen installiert das Programm später auch selbst, wenn man unter Einstellungen → Info danach sucht.

Wer nichts installieren will, entpackt
[PDF-OCR_portable.zip](https://github.com/Syntroxx/PDF-OCR/releases/latest/download/PDF-OCR_portable.zip) (1,3 GB) und startet
`PDF-OCR.exe`.

Nötig ist Windows 10 oder 11 (64 Bit). Die Dateien sind nicht signiert, deshalb fragt Windows vor dem ersten Start nach:
*Weitere Informationen*, dann *Trotzdem ausführen*.

## Wie genau ist es?

Gemessen an Dokumenten, die nie zur Entwicklung dienten. Ein Drittel der gedruckten Seiten wurde so verschlechtert, dass es wie
mittelmäßige Scans aussieht. Jedes Wort zählt, auch Zahlen und Formeln.

| Prüfmaterial | Richtig gelesene Wörter |
|---|---|
| Gedruckt, Deutsch: 80 Seiten aus 53 Dokumenten | 97 % |
| Gedruckt, Englisch: 40 Seiten aus 28 Dokumenten | 96 % |
| Handschrift, Deutsch: 48 Seiten aus einem offenen Datensatz, Qwen auf einer NVIDIA-Grafikkarte | 92 % |
| Dieselben Seiten, GLM-OCR ohne eine solche Karte | 82 % |

Angaben für Genauigkeit „Maximal“.

## Ohne Fenster

```
PDF-OCR.exe --batch --genauigkeit=maximal --formeln ZIELORDNER datei1.pdf datei2.pdf
```

Alle Schalter stehen in der [Anleitung](docs/LIESMICH.txt).

## Selbst bauen

Unter Windows mit Python 3.12 (64 Bit):

1. `pip install pyinstaller pymupdf opencv-python-headless numpy pikepdf pefile pillow`
2. Tesseract 5 ([Fassung der UB Mannheim](https://github.com/UB-Mannheim/tesseract/wiki)) und
   [Inno Setup 7](https://jrsoftware.org/isinfo.php) installieren.
3. `paddle_einrichten.cmd` starten, es richtet PaddleOCR im Ordner `paddle` ein. Dann eine Datei mit Genauigkeit „Maximal“ lesen,
   dabei lädt PaddleOCR seine Modelle.
4. `python build_portable.py` baut `PDF-OCR_portable.zip` und `PDF-OCR_Setup.exe` neben dem Projektordner.

## Lizenz

GNU AGPL-3.0, weil das Programm PyMuPDF verwendet. Die enthaltene Software steht in [LICENSES.txt](docs/LICENSES.txt).
