# PDF-OCR

> **English:** PDF-OCR is a portable Windows program that makes scanned PDFs searchable by laying an invisible
> text layer over the pages. It is tuned for German documents (Tesseract with German dictionaries, Fraktur) and
> also reads lecture slides, handwriting and formulas with PaddleOCR (optionally Qwen3.5-9B on an NVIDIA GPU for
> handwriting; the GPU then also reads the formulas much faster). It runs offline without installation; the
> user interface and the manual are in German. Download the ZIP from
> [Releases](https://github.com/Syntroxx/PDF-OCR/releases/latest), unpack it and start `PDF-OCR.exe`.
> License: GNU AGPL-3.0.

Portables Windows-Programm, das gescannte PDFs durchsuchbar macht: Es legt eine unsichtbare Textebene über die
Seiten, so dass sich der Text suchen, markieren und kopieren lässt. Das Aussehen der Seiten bleibt unverändert.

- **Texterkennung** mit Tesseract 5 (Deutsch, mit Wortlisten und Fachwörterbuch) und eigener Nachlese
  unsicherer Wörter.
- **Folienmodus:** Bildtext auf Vorlesungsfolien (Diagramme, Tabellen, Screenshots) und Handschrift liest
  zusätzlich PaddleOCR; beide Lesungen werden Wort für Wort abgeglichen.
- **Formeln** (im Folienmodus): Formeln, auch handgeschriebene, kommen als lesbarer Text in die Textebene,
  z. B. `√(5² + 2²) = √29` statt zerlegter Zeichen (PP-DocLayout und PP-FormulaNet).
- **Handschrift mit Grafikkarte** (optional, im Folienmodus): Auf einer NVIDIA-Grafikkarte schreibt zusätzlich
  Qwen3.5-9B (in llama.cpp, auf dem eigenen Rechner) Hefte und Mitschriften ab; sein Text ersetzt Blöcke, in denen das
  Programm Unsinn liest. Unabhängig gemessen an 24 Seiten fremder Handschrift: 87 statt 64 % der Wörter richtig, dabei
  weniger als halb so viele falsche. Gedruckte Seiten bleiben unverändert beim Programm. Die Formeln liest dann ebenfalls die
  Grafikkarte, mit denselben Modellen viel schneller, und die Zeilen, die PaddleOCR auf dem Prozessor findet.
  `grafikkarte_einrichten.cmd` richtet es ein (gut 12 GB aus dem Internet, möglichst 12 GB Grafikspeicher).
- **Fraktur:** Alte Drucke in gebrochener Schrift erkennt das Programm selbst und liest sie mit einem eigenen Modell.
- Keine Installation, kein Internet: läuft auch vom USB-Stick (die Grafikkarten-Erweiterung wird eingerichtet).

## Herunterladen und benutzen

Die fertige ZIP (Windows 10/11, 64 Bit) liegt unter **Releases**; die Versionsnummer (z. B. 1.0.0) steht
auch in der Titelleiste und in der Anleitung. Entpacken, `PDF-OCR.exe` starten und PDFs ins
Fenster ziehen. Die ausführliche Anleitung steht in [LIESMICH.txt](LIESMICH.txt).

## Selbst bauen

Voraussetzungen auf dem Bau-Rechner (Windows):

- Python 3.12 (64 Bit) mit `pyinstaller`, `pymupdf`, `opencv-python-headless`, `numpy`, `pikepdf`, `pefile`
- Tesseract 5 in `C:\Program Files\Tesseract-OCR` (Windows-Build der UB Mannheim)
- für den Folienmodus die PaddleOCR-Umgebung im Ordner `paddle`: `paddle_einrichten.cmd` richtet sie mit den
  Paketversionen aus `paddle_versionen.txt` ein; die Modelle lädt PaddleOCR beim ersten Lauf im Folienmodus nach
  `%USERPROFILE%\.paddlex`

Dann baut

    python build_portable.py

die ZIP `PDF-OCR_portable.zip` neben dem Programmordner (`--ohne-paddle`: kleine Fassung ohne PaddleOCR). Die
Umgebung für „Handschrift mit Grafikkarte“ (`paddle_gpu`) kommt nicht in die ZIP; dort liegt
`grafikkarte_einrichten.cmd`, das sie auf dem Zielrechner mit den Paketversionen aus `grafikkarte_versionen.txt`
einrichtet.

## Lizenz

GNU AGPL-3.0 (siehe [LICENSE](LICENSE)), weil das Programm PyMuPDF (AGPL-3.0) verwendet. Die mitgelieferten Teile
und ihre Lizenzen stehen in [LIESMICH.txt](LIESMICH.txt) unter „Enthaltene Software und Lizenzen“. Das
Fraktur-Modell `frak2021` von Stefan Weil (Universitätsbibliothek Mannheim) steht unter CC0 1.0
([Zenodo, DOI 10.5281/zenodo.10125246](https://doi.org/10.5281/zenodo.10125246)).
