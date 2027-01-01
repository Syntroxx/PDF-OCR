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
- **Handschrift** auf jedem PC, auch in Tabellen (optional): das Bildmodell Qwen auf einer NVIDIA-Grafikkarte, sonst das kleinere
  GLM-OCR, für dieses Programm mit deutscher Handschrift nachtrainiert. Formeln liest GLM-OCR auf jedem PC am besten.
- **Alte deutsche Schrift** auf jedem PC (optional): Kurrent und Sütterlin in Briefen, Tagebüchern und Akten und auch einzelne Passagen auf gedruckten
  Seiten wie Urkunden, Formularen und Arbeitsblättern, gelesen vom Modell Kurrent Transcriber.
- **Schnell auf jeder Grafikeinheit:** PaddleOCR und die Modelle für Handschrift rechnen auf Grafikeinheiten von NVIDIA, AMD und Intel, sonst auf dem Prozessor.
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
| Handschrift, Deutsch: 77 Seiten verschiedener Personen aus einem offenen Datensatz, Qwen auf einer NVIDIA-Grafikkarte | 94 % |
| Dieselben Seiten, GLM-OCR ohne eine solche Karte | 87 % |
| Handschrift neben Druck, Deutsch und Englisch: 40 Seiten von 40 Personen aus der CVL-Datenbank, Qwen | 93 % |
| Dieselben Seiten, GLM-OCR | 86 % |
| Handschrift in Tabellen, Deutsch: 36 aus einem anderen offenen Datensatz zusammengesetzte Seiten, Qwen | 73 % |
| Dieselben Seiten, GLM-OCR (mit anderen Zeilen derselben Personen trainiert) | 71 % |
| Alte deutsche Schrift (Kurrent): 32 Seiten Zürcher Regierungsprotokolle, 1831 bis 1887, Kurrent Transcriber (unter anderem mit älteren Bänden dieser Reihe trainiert) | 96 % |
| Kurrent von fremden Händen: 40 Seiten, zusammengesetzt aus einzelnen Zeilen der Protokolle des Schweizer Bundesrats, 1848 bis 1903 | 89 % |
| Kurrent zwischen Druck: 36 Arbeitsblätter, zusammengesetzt aus Druck und Zeilen anderer Bände dieser Protokolle | 84 % |

Angaben für Genauigkeit „Maximal“.

Formeln zählen nach Zeichen: Von 489 Formeln auf 57 Seiten aus Büchern, Prüfungen, Aufsätzen und Folien sind mit GLM-OCR 93 % der Zeichen richtig, mit
dem Formelmodul (PP-FormulaNet) 92 %. Ohne einen einzigen Fehler liest GLM-OCR 48 % dieser Formeln, das Formelmodul 39 %.

## Ohne Fenster

```
PDF-OCR.exe --batch --genauigkeit=maximal --formeln ZIELORDNER datei1.pdf datei2.pdf
```

Alle Schalter stehen in der [Anleitung](docs/LIESMICH.txt).

## Selbst bauen

Unter Windows mit Python 3.12 (64 Bit):

1. `pip install --require-hashes -r build_requirements.txt`
2. [Tesseract 5.5.6](https://github.com/tesseract-ocr/tesseract/releases/tag/5.5.6) und
   [Inno Setup 7](https://jrsoftware.org/isinfo.php) installieren.
3. `python build_portable.py --download-parts` baut `PDF-OCR_portable.zip` und `PDF-OCR_Setup.exe` neben dem Projektordner.

Genauso baut [GitHub Actions](.github/workflows/build.yml) beide Dateien für jede neue Version. PaddleOCR und seine Modelle ändern sich
selten, deshalb nimmt der Bau sie aus einem früheren Release und prüft ihre Prüfsummen. Wer sie selbst zusammenstellen will, startet
`setup_paddle.cmd`, liest eine Datei mit Genauigkeit „Maximal“ (dabei lädt PaddleOCR seine Modelle) und baut ohne `--download-parts`.

Code und Kommentare sind auf Englisch. Die deutschen Texte der Oberfläche stehen in `texts_de.py`.

## Datenschutz

Die PDFs verlassen den Rechner nie. Online geht PDF-OCR nur, um ausgewählte Module zu laden und wenn man nach Updates sucht. Dann verbindet
es sich mit GitHub ([Datenschutz](https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement)) und für die Modelle und die Software,
die sie brauchen, mit Hugging Face ([Datenschutz](https://huggingface.co/privacy)) und PyPI ([Datenschutz](https://policies.python.org/pypi.org/Privacy-Notice/)),
für Handschrift auf einer NVIDIA-Grafikkarte außerdem mit paddlepaddle.org.cn. Die Nutzungsberichte, die ONNX Runtime von Microsoft unter Windows sonst schreibt, sind abgeschaltet.

## Lizenz

GNU AGPL-3.0, weil das Programm PyMuPDF verwendet. Die enthaltene Software steht in [LICENSES.txt](docs/LICENSES.txt).
