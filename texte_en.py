"""Englische Texte zu den deutschen im Programm (siehe sprache.py). In geschweiften Klammern stehen Werte; ihre Namen müssen gleich bleiben."""

EN = {
    # ---- Fenster
    "Macht PDFs durchsuchbar und kopierbar. Das Original bleibt unverändert.":
        "Makes PDFs searchable and copyable. The original stays unchanged.",
    "PDF-Dateien hierher ziehen": "Drop PDF files here",
    "Noch keine PDF-Dateien": "No PDF files yet",
    "Installation unvollständig": "Installation incomplete",
    "Einstellungen ausblenden": "Hide settings",
    "Einstellungen anzeigen": "Show settings",
    "Hinzufügen": "Add",
    "PDF-Dateien (Strg+O) oder einen ganzen Ordner (Strg+Umschalt+O) hinzufügen": "Add PDF files (Ctrl+O) or a whole folder (Ctrl+Shift+O)",
    "Exportieren": "Export",
    "Ergebnisse an einem frei wählbaren Ort speichern (Strg+E)": "Save the results wherever you like (Ctrl+E)",
    "Erkennen": "Recognize",
    "Abbrechen": "Cancel",
    "Erkennung abbrechen": "Stop recognition",
    "Texterkennung starten (Strg+Eingabe)": "Start text recognition (Ctrl+Enter)",
    "Dateien …": "Files …",
    "Ordner …": "Folder …",
    "Strg+O": "Ctrl+O",
    "Strg+Umschalt+O": "Ctrl+Shift+O",
    "Strg+K": "Ctrl+K",
    "Strg+E": "Ctrl+E",
    "Entf": "Del",
    "Gerade in Arbeit": "In progress",
    "Grafikkarte liest": "Graphics card is reading",
    "Protokoll": "Log",
    "Details anzeigen": "Show details",
    "Details ausblenden": "Hide details",
    "Hier steht während der Erkennung, was jede Seite gerade tut.": "While files are being read, this shows what each page is doing.",
    "Seite {seite}": "Page {seite}",
    "… und {n} weitere Seite": "… and {n} more page",
    "… und {n} weitere Seiten": "… and {n} more pages",
    "Bereit": "Ready",
    # ---- Dateiliste
    "Dateien": "Files",
    "Name": "Name",
    "Seiten": "Pages",
    "Status": "Status",
    "{n} Datei": "{n} file",
    "{n} Dateien": "{n} files",
    "{n} Seite": "{n} page",
    "{n} Seiten": "{n} pages",
    "{n} Wort": "{n} word",
    "{n} Wörter": "{n} words",
    "keine Wörter": "no words",
    "Einzelne Dateien oder ganze Ordner, auch mehrere auf einmal": "Single files or whole folders, several at once if you like",
    "oder Dateien auswählen …": "or choose files …",
    "Alle entfernen": "Remove all",
    "Liste leeren. Die Dateien selbst bleiben, wo sie sind.": "Clear the list. The files themselves stay where they are.",
    "Entfernen": "Remove",
    "Gewählte Dateien aus der Liste nehmen (Entf). Die Dateien selbst bleiben, wo sie sind.":
        "Take the selected files off the list (Del). The files themselves stay where they are.",
    "Kontrollansicht": "Review",
    "Erkannte Wörter auf den Seiten des Ergebnisses zeigen (Strg+K)": "Show the recognized words on the pages of the result (Ctrl+K)",
    "Öffnen": "Open",
    "Ergebnis im PDF-Programm öffnen (Doppelklick)": "Open the result in your PDF viewer (double-click)",
    "Wartet": "Waiting",
    "Wird erkannt": "Reading",
    "Fertig": "Done",
    "Fehler": "Error",
    "Abgebrochen": "Canceled",
    "Wird erkannt · {prozent}": "Reading · {prozent}",
    "gespeichert": "saved",
    "gespeichert als {name}": "saved as {name}",
    "exportiert": "exported",
    "nicht gespeichert, bitte exportieren": "not saved, please export",
    "War schon durchsuchbar": "Already searchable",
    "Kein Text gefunden": "No text found",
    "{woerter}, Achtung: siehe Details": "{woerter}, please see details",
    "Keine PDF-Dateien gefunden": "No PDF files found",
    "Keine PDF-Dateien in „{name}“": "No PDF files in “{name}”",
    "PDF-Dateien hinzufügen": "Add PDF files",
    "Ordner mit PDF-Dateien hinzufügen": "Add a folder of PDF files",
    "„{name}“ übersprungen: endet auf „{zusatz}“ wie ein Ergebnis": "Skipped “{name}”: ends in “{zusatz}” like a result",
    "„{name}“ steht schon in der Liste": "“{name}” is already in the list",
    "{n} Dateien übersprungen: enden auf „{zusatz}“ wie Ergebnisse": "Skipped {n} files: they end in “{zusatz}” like results",
    "{n} Dateien stehen schon in der Liste": "{n} files are already in the list",
    "{n} Dateien übersprungen: frühere Ergebnisse oder schon in der Liste": "Skipped {n} files: earlier results or already in the list",
    "Trotzdem hinzufügen": "Add anyway",
    "Alle entfernen?": "Remove all?",
    "Ein Ergebnis wurde noch nicht exportiert und geht verloren.": "One result has not been exported yet and will be lost.",
    "{n} Ergebnisse wurden noch nicht exportiert und gehen verloren.": "{n} results have not been exported yet and will be lost.",
    "Trotzdem entfernen?": "Remove anyway?",
    "Vorschau": "Preview",
    "Die Datei konnte nicht geöffnet werden:": "The file could not be opened:",
    "Ergebnis öffnen": "Open result",
    "Original im Explorer zeigen": "Show original in Explorer",
    "Gespeichertes Ergebnis im Explorer zeigen": "Show saved result in Explorer",
    "Exportieren …": "Export …",
    # ---- Einstellungen
    "Erkennung": "Recognition",
    "Genauigkeit": "Accuracy",
    "Schnell": "Fast",
    "Normal": "Normal",
    "Maximal": "Best",
    "Schnell: für saubere, digital erzeugte PDFs, zwei- bis dreimal so schnell.": "Fast: for clean, digitally created PDFs, two to three times as fast.",
    "Normal: gründliche Texterkennung mit Tesseract, auch für Scans und Tabellen.": "Normal: thorough recognition with Tesseract, also for scans and tables.",
    "Maximal: liest Scans und Bilder zusätzlich mit PaddleOCR. Deutlich genauer bei Tabellen, Diagrammen und schwierigen Vorlagen, etwa "
    "doppelt so langsam.":
        "Best: also reads scans and images with PaddleOCR. Much more accurate on tables, charts and difficult originals, about half the speed.",
    "Maximal ist nicht eingerichtet: {grund}": "Best is not set up: {grund}",
    "Formeln erkennen": "Recognize formulas",
    "Schreibt Formeln, auch handgeschriebene, als lesbaren Text, z. B. √(5² + 2²) = √29. Nur bei Genauigkeit „Maximal“; etwa 8 Sekunden je "
    "Formel, mit Grafikkarte viel schneller.":
        "Writes formulas, including handwritten ones, as readable text, e.g. √(5² + 2²) = √29. Only with accuracy “Best”; about 8 seconds per "
        "formula, much faster on a graphics card.",
    "Handschrift mit Grafikkarte": "Handwriting (graphics card)",
    "Liest Handschrift mit dem Modell Qwen auf der NVIDIA-Grafikkarte, alles auf diesem Rechner. Formeln und PaddleOCR laufen dann ebenfalls "
    "dort und viel schneller. Nur bei Genauigkeit „Maximal“; Seiten mit Handschrift dauern etwa 20 bis 40 Sekunden.":
        "Reads handwriting with the Qwen model on the NVIDIA graphics card, entirely on this computer. Formulas and PaddleOCR then run there "
        "too, much faster. Only with accuracy “Best”; pages with handwriting take about 20 to 40 seconds.",
    "Braucht eine NVIDIA-Grafikkarte mit möglichst 12 GB Speicher und 16 GB freien Platz auf der Festplatte.":
        "Needs an NVIDIA graphics card, ideally with 12 GB of memory, and 16 GB of free disk space.",
    "Frakturschrift": "Blackletter (Fraktur)",
    "Auto": "Auto",
    "Immer": "Always",
    "Aus": "Off",
    "Auto: erkennt Fraktur selbst und liest sie mit einem eigenen Modell.": "Auto: detects blackletter type and reads it with a dedicated model.",
    "Immer: liest jede Seite zusätzlich mit dem Fraktur-Modell, für alte Schriften, die das Programm nicht selbst erkennt. Etwas langsamer.":
        "Always: also reads every page with the blackletter model, for old typefaces that are not detected. Slightly slower.",
    "Aus: ohne Fraktur-Modell.": "Off: without the blackletter model.",
    "Kein Fraktur-Modell in tessdata.": "No blackletter model in tessdata.",
    "nicht verfügbar": "not available",
    "Seiten geradestellen": "Straighten pages",
    "Richtet schiefe, quer liegende und kopfstehende Seiten vor dem Lesen gerade, das verbessert die Erkennung deutlich. Das Aussehen der PDF "
    "ändert sich nicht.":
        "Straightens skewed, sideways and upside-down pages before reading, which improves recognition a lot. The PDF looks the same as before.",
    "Speichern": "Saving",
    "Neben dem Original speichern": "Save next to the original",
    "Speichert jedes Ergebnis sofort neben dem Original, mit dem Namenszusatz. Vorhandene Dateien werden nie überschrieben; dann heißt das "
    "Ergebnis z. B. „Vertrag_OCR (2).pdf“.":
        "Saves every result right next to the original, with the name suffix. Existing files are never overwritten; the result is then called "
        "e.g. “Contract_OCR (2).pdf”.",
    "Namenszusatz": "Name suffix",
    "Wird an den Namen des Originals angehängt. PDFs, deren Name schon so endet, gelten als frühere Ergebnisse und werden beim Hinzufügen "
    "übersprungen; „Trotzdem hinzufügen“ nimmt sie doch auf.":
        "Appended to the name of the original. PDFs whose name already ends this way count as earlier results and are skipped when adding; "
        "“Add anyway” includes them.",
    "z. B. Vertrag{zusatz}.pdf": "e.g. Contract{zusatz}.pdf",
    "Ordner nach Export öffnen": "Open folder after export",
    "Öffnet nach dem Exportieren den Zielordner.": "Opens the target folder after exporting.",
    "Darstellung": "Appearance",
    "Design": "Theme",
    "Auto folgt der Einstellung von Windows.": "Auto follows the Windows setting.",
    "Hell": "Light",
    "Dunkel": "Dark",
    "Sprache": "Language",
    "Auto folgt der Einstellung von Windows. Gemeint ist die Sprache des Programms; die der Dokumente erkennt es selbst.":
        "Auto follows the Windows setting. This is the language of the program; the language of your documents is detected automatically.",
    # ---- Teile laden (Oberfläche)
    "wartet …": "waiting …",
    "„Maximal“ lädt zuerst PaddleOCR ({menge})": "“Best” first downloads PaddleOCR ({menge})",
    "„Maximal“ lädt PaddleOCR weiter (noch {menge})": "“Best” resumes the PaddleOCR download ({menge} left)",
    "fehlt noch, Einschalten lädt {menge}": "not installed, switching on downloads {menge}",
    "fehlt noch, Einschalten lädt weiter (noch {menge})": "not installed, switching on resumes the download ({menge} left)",
    "PaddleOCR {stand}": "PaddleOCR {stand}",
    "Unerwarteter Fehler: {fehler}": "Unexpected error: {fehler}",
    # ---- Lauf
    "Tesseract nicht gefunden: {pfad}": "Tesseract not found: {pfad}",
    "Sprachdatei fehlt: {pfad}": "Language file missing: {pfad}",
    "Datei fehlt: {pfad}": "File missing: {pfad}",
    "Wortliste fehlt: {pfad}": "Word list missing: {pfad}",
    "Keine Dateien": "No files",
    "Bitte zuerst PDF-Dateien hinzufügen.": "Please add PDF files first.",
    "Erneut erkennen?": "Read again?",
    "Alle Dateien sind bereits fertig. Noch einmal erkennen?": "All files are already done. Read them again?",
    "Wird abgebrochen …": "Stopping …",
    "{prozent} von {n} Seite": "{prozent} of {n} page",
    "{prozent} von {n} Seiten": "{prozent} of {n} pages",
    "noch etwa {zeit}": "about {zeit} left",
    "Seite {seite}: {tut}": "Page {seite}: {tut}",
    "(+{n} weitere)": "(+{n} more)",
    "✔ {woerter} erkannt ({zeit})": "✔ {woerter} recognized ({zeit})",
    "✔ {text} ({zeit})": "✔ {text} ({zeit})",
    "Gespeichert neben dem Original: {pfad}": "Saved next to the original: {pfad}",
    "! Konnte nicht neben dem Original gespeichert werden ({grund}). Mit „Exportieren“ an einem anderen Ort speichern.":
        "! Could not be saved next to the original ({grund}). Use “Export” to save it elsewhere.",
    "✘ Fehler: {fehler}": "✘ Error: {fehler}",
    "{n} neben dem Original gespeichert": "{n} saved next to the original",
    "{n} nicht neben dem Original gespeichert, „Exportieren“ ist möglich": "{n} not saved next to the original, “Export” is available",
    "Abgebrochen · {ok} fertig": "Canceled · {ok} done",
    "Fertig · {ok} von {n} erkannt in {zeit}": "Done · {ok} of {n} read in {zeit}",
    "{ok} von {n} erkannt": "{ok} of {n} read",
    "{ok} von {n} erkannt in {zeit}": "{ok} of {n} read in {zeit}",
    "{dateien} mit Fehler": "{dateien} with errors",
    "{dateien} nicht neben dem Original gespeichert, bitte exportieren": "{dateien} not saved next to the original, please export",
    "neben dem Original gespeichert": "saved next to the original",
    "neben den Originalen gespeichert": "saved next to the originals",
    "Details": "Details",
    "Ordner öffnen": "Open folder",
    # ---- Export, Beenden
    "OCR-PDF speichern unter": "Save OCR PDF as",
    "Zielordner für {n} OCR-PDFs wählen": "Choose a folder for {n} OCR PDFs",
    "Dateien überschreiben?": "Overwrite files?",
    "{dateien} gibt es dort schon, z. B.\n{pfad}\n\nÜberschreiben?": "{dateien} already exist there, e.g.\n{pfad}\n\nOverwrite?",
    "Exportiert: {pfad}": "Exported: {pfad}",
    "Export fehlgeschlagen": "Export failed",
    "{dateien} gespeichert in „{ordner}“": "{dateien} saved in “{ordner}”",
    "Kein freier Dateiname für {name}": "No free file name for {name}",
    "Beenden?": "Quit?",
    "Die Texterkennung läuft noch. Trotzdem beenden?": "Text recognition is still running. Quit anyway?",
    "Trotzdem beenden?": "Quit anyway?",
    "„{name}“ wird noch geladen. Trotzdem beenden?\n\nBeim nächsten Mal geht es dort weiter, wo es aufgehört hat.":
        "“{name}” is still downloading. Quit anyway?\n\nNext time it continues where it stopped.",
    # ---- Kontrollansicht
    "Kontrollansicht: {name}": "Review: {name}",
    "Maus über ein umrandetes Wort zeigt seinen Text, die Pfeiltasten blättern.": "Point at an outlined word to see its text, use the arrow keys to turn pages.",
    "Diese Datei enthält keinen erkannten Text. Ihr Text stammt aus dem PDF selbst.": "This file has no recognized text. Its text comes from the PDF itself.",
    "Seiten mit Text": "Pages with text",
    "Alle Seiten": "All pages",
    "„Seiten mit Text“ überspringt beim Blättern die Seiten ohne erkannten Text": "“Pages with text” skips pages without recognized text",
    "Weiter ›": "Next ›",
    "‹ Zurück": "‹ Back",
    "Nächste Seite (→ oder Bild↓; Ende: letzte)": "Next page (→ or Page Down; End: last)",
    "Vorige Seite (← oder Bild↑; Pos1: erste)": "Previous page (← or Page Up; Home: first)",
    "Kopieren": "Copy",
    "Den ganzen erkannten Text dieser Seite kopieren. Einzelne Stellen markieren und mit Strg+C kopieren.":
        "Copy all recognized text of this page. Select parts of it and press Ctrl+C to copy only those.",
    "Erkannter Text": "Recognized text",
    "Erkannter Text von Seite {seite} kopiert.": "Recognized text of page {seite} copied.",
    "Seite {seite} von {n}": "Page {seite} of {n}",
    "Auf dieser Seite gibt es keinen erkannten Text.": "There is no recognized text on this page.",
    "Wort {i} von {n}: „{wort}“": "Word {i} of {n}: “{wort}”",
    # ---- Ohne Fenster
    "Hinweis: {name} gibt es in diesem Lauf schon, Ergebnis: {neu}": "Note: {name} already exists in this run, result: {neu}",
    "✔ {seiten}, {woerter}": "✔ {seiten}, {woerter}",
    "pdf-ocr-protokoll.txt": "pdf-ocr-log.txt",
    # ---- Was eine Seite gerade tut, Protokoll (engine.py)
    "Hauptlesung": "First pass",
    "Nachlese": "Second pass",
    "Formeln": "Formulas",
    "Handschrift": "Handwriting",
    "Rendern": "Rendering",
    "Ausrichtung/Schrift": "Orientation",
    "Nachbearbeitung": "Cleanup",
    "Fraktur/Entzerren": "Blackletter/rectifying",
    "Warten auf PaddleOCR": "Waiting for PaddleOCR",
    "Abgleich": "Comparing",
    "Wiederkehrendes": "Recurring elements",
    "Textebene": "Text layer",
    "wartet auf PaddleOCR": "waiting for PaddleOCR",
    "wartet auf die Formelerkennung": "waiting for formula recognition",
    "wartet auf die Grafikkarte": "waiting for the graphics card",
    "Hauptlesung: {k} von {n} Lesarten fertig": "First pass: {k} of {n} readings done",
    "zusätzliche Lesart": "additional reading",
    "Nachlese vorbereiten": "preparing the second pass",
    "Nachlese: {k} von {n} Aufträgen fertig": "Second pass: {k} of {n} jobs done",
    "Zahlen und Wortabstände prüfen": "checking numbers and word spacing",
    "Ausrichtung prüfen": "checking the orientation",
    "Seite um {grad}° gedreht neu lesen": "reading the page again, rotated by {grad}°",
    "PaddleOCR liest": "PaddleOCR is reading",
    "Lesungen abgleichen": "comparing the readings",
    "Formeln lesen": "reading formulas",
    "Handschrift suchen": "looking for handwriting",
    "Handschrift-Modell startet": "starting the handwriting model",
    "Handschrift lesen": "reading handwriting",
    "Fraktur lesen": "reading blackletter",
    "verzerrtes Bild entzerrt lesen": "reading a distorted image rectified",
    "mit PaddleOCR": "with PaddleOCR",
    "Bild entzerrt": "image rectified",
    "Seite {seite}: {n} Wort ({wie})": "Page {seite}: {n} word ({wie})",
    "Seite {seite}: {n} Wörter ({wie})": "Page {seite}: {n} words ({wie})",
    "Rechenzeit nach Stufen (parallele Seiten addiert): {zeiten}": "Computing time by stage (parallel pages added up): {zeiten}",
    "PaddleOCR nicht nötig auf {k} von {n} Seiten (kein Bild mit eigenem Inhalt)": "PaddleOCR not needed on {k} of {n} pages (no image with content of its own)",
    "{k} von {n} Seiten haben dieselben Bilder wie eine frühere und wurden nicht noch einmal gelesen":
        "{k} of {n} pages have the same images as an earlier one and were not read again",
    "Wiederkehrende Schrift (Logo o. Ä.): {n} Stellen auf allen Seiten einheitlich gelesen":
        "Recurring text (logos etc.): {n} places read the same way on all pages",
    "Die vorhandene OCR-Textebene wird ersetzt.": "The existing OCR text layer is replaced.",
    "Fraktur: Jede Seite wird zusätzlich mit dem Fraktur-Modell gelesen.": "Blackletter: every page is also read with the blackletter model.",
    "Hinweis: Kein Fraktur-Modell in tessdata, Fraktur wird nur normal gelesen.": "Note: No blackletter model in tessdata, blackletter is only read normally.",
    "Hinweis: Die PDF ist digital signiert. Die Signatur gilt nur für das Original, nicht für die Kopie.":
        "Note: The PDF is digitally signed. The signature is valid for the original only, not for the copy.",
    "Hinweis: Die Drehangabe der Scan-Seiten passt nicht zum Text, gelesen wird um {grad}° gedreht.":
        "Note: The rotation stored for the scanned pages does not match the text, reading them rotated by {grad}°.",
    "Hinweis: Seite {seite} braucht etwa {gb} GB Arbeitsspeicher (frei: {frei} GB) und wird allein bearbeitet.":
        "Note: Page {seite} needs about {gb} GB of memory (free: {frei} GB) and is processed on its own.",
    "Hinweis: Zu wenig freier Arbeitsspeicher für PaddleOCR (frei: {frei} GB, nötig etwa {gb} GB). Gelesen wird ohne PaddleOCR; andere "
    "Programme zu schließen hilft.":
        "Note: Not enough free memory for PaddleOCR (free: {frei} GB, needed: about {gb} GB). Reading without PaddleOCR; closing other programs helps.",
    "Hinweis: PaddleOCR braucht bis zu {gb} GB Arbeitsspeicher (frei: {frei} GB). Reicht er nicht, werden Seiten ohne PaddleOCR gelesen; "
    "andere Programme zu schließen hilft.":
        "Note: PaddleOCR needs up to {gb} GB of memory (free: {frei} GB). If that is not enough, pages are read without PaddleOCR; closing other "
        "programs helps.",
    "Hinweis: {grund} Gelesen wird ohne PaddleOCR.": "Note: {grund} Reading without PaddleOCR.",
    "ACHTUNG: Sichtbarer und unsichtbarer Text sind an {n} Stellen vermischt. Dort bleibt der alte unsichtbare Text, er kann doppelt vorkommen.":
        "WARNING: Visible and invisible text are mixed in {n} places. The old invisible text stays there and may appear twice.",
    "ACHTUNG: Die alte Textebene ließ sich nicht entfernen ({fehler}). Text kann doppelt vorkommen.":
        "WARNING: The old text layer could not be removed ({fehler}). Text may appear twice.",
    "ACHTUNG: Zu wenig Arbeitsspeicher für Seite {seite}, sie wird mit halber Auflösung gelesen.":
        "WARNING: Not enough memory for page {seite}, it is read at half resolution.",
    "ACHTUNG: Seite {seite} konnte nicht gelesen werden ({fehler}) und bleibt ohne Text.":
        "WARNING: Page {seite} could not be read ({fehler}) and has no text layer.",
    "Zu wenig Arbeitsspeicher für Seite {seite}. Bitte andere Programme schließen und erneut versuchen.":
        "Not enough memory for page {seite}. Please close other programs and try again.",
    "Die PDF ist passwortgeschützt.": "The PDF is password-protected.",
    "Tesseract ist gescheitert: {fehler}": "Tesseract failed: {fehler}",
    "Tesseract: zu wenig Arbeitsspeicher ({fehler})": "Tesseract: not enough memory ({fehler})",
    "Das Seitenbild konnte nicht kodiert werden.": "The page image could not be encoded.",
    "Zeitlimit von {n} s überschritten": "time limit of {n} s exceeded",
    "Frist abgelaufen": "time limit exceeded",
    # ---- Lesedienste (folienmodus.py)
    "PaddleOCR fehlt (Ordner „paddle“ neben dem Programm).": "PaddleOCR is missing (folder “paddle” next to the program).",
    "keine Antwort": "no answer",
    "kein weiteres Modell eingerichtet": "no other model installed",
    "Hinweis: PaddleOCR startet nicht ({fehler}). Gelesen wird ohne PaddleOCR.": "Note: PaddleOCR does not start ({fehler}). Reading without PaddleOCR.",
    "Hinweis: PaddleOCR ist gescheitert ({fehler}), eine Seite wird ohne PaddleOCR gelesen.":
        "Note: PaddleOCR failed ({fehler}), one page is read without PaddleOCR.",
    "Hinweis: PaddleOCR ist gescheitert ({fehler}), alle weiteren Seiten werden ohne PaddleOCR gelesen.":
        "Note: PaddleOCR failed ({fehler}), all further pages are read without PaddleOCR.",
    "Hinweis: PaddleOCR startet auf der Grafikkarte nicht ({fehler}), der Prozessor liest die Zeilen.":
        "Note: PaddleOCR does not start on the graphics card ({fehler}), the processor reads the lines.",
    "Hinweis: PaddleOCR ist auf der Grafikkarte gescheitert ({fehler}), jetzt liest der Prozessor die Zeilen.":
        "Note: PaddleOCR failed on the graphics card ({fehler}), the processor now reads the lines.",
    "Hinweis: Die Formelerkennung ist gescheitert ({fehler}), weitere Seiten werden ohne sie gelesen.":
        "Note: Formula recognition failed ({fehler}), further pages are read without it.",
    "Hinweis: Die Formelerkennung startet auf der Grafikkarte nicht ({fehler}), der Prozessor liest die Formeln.":
        "Note: Formula recognition does not start on the graphics card ({fehler}), the processor reads the formulas.",
    "Hinweis: Die Formelerkennung auf der Grafikkarte ist gescheitert ({fehler}), jetzt liest der Prozessor die Formeln.":
        "Note: Formula recognition failed on the graphics card ({fehler}), the processor now reads the formulas.",
    "Hinweis: Qwen startet nicht ({fehler}).": "Note: Qwen does not start ({fehler}).",
    "Hinweis: Das Handschrift-Modell startet nicht ({fehler}). Handschrift liest das Programm ohne es.":
        "Note: The handwriting model does not start ({fehler}). Handwriting is read without it.",
    "Hinweis: Das Handschrift-Modell ist gescheitert ({fehler}), alle weiteren Seiten werden ohne es gelesen.":
        "Note: The handwriting model failed ({fehler}), all further pages are read without it.",
    "Hinweis: Das Handschrift-Modell ist gescheitert ({fehler}), eine Seite wird ohne es gelesen.":
        "Note: The handwriting model failed ({fehler}), one page is read without it.",
    # ---- Teile laden (teile.py)
    "{da} von {alles} {einheit}": "{da} of {alles} {einheit}",
    "wird geladen: {stand}": "downloading: {stand}",
    "wird entpackt: {prozent}": "unpacking: {prozent}",
    "wird vorbereitet …": "preparing …",
    "Pakete werden eingerichtet (einige Minuten) …": "installing packages (a few minutes) …",
    "Probe auf der Grafikkarte …": "testing on the graphics card …",
    "Die Internetverbindung ist unterbrochen.": "The internet connection was interrupted.",
    "Der Server antwortet mit Fehler {code}.": "The server returned error {code}.",
    "Die Festplatte ist voll.": "The disk is full.",
    "Der Programmordner ist schreibgeschützt.": "The program folder is write-protected.",
    "Dieses Laufwerk (FAT32) kann keine Dateien über 4 GB speichern: bitte den Programmordner auf ein anderes legen.":
        "This drive (FAT32) cannot store files larger than 4 GB: please move the program folder to another one.",
    "Zu wenig Platz auf der Festplatte: {noetig} nötig, {frei} frei.": "Not enough disk space: {noetig} needed, {frei} free.",
    "Der Pfad des Programmordners ist zu lang (Windows erlaubt 259 Zeichen, nötig wären {n}): bitte einen kürzeren wählen.":
        "The path of the program folder is too long (Windows allows 259 characters, {n} would be needed): please choose a shorter one.",
    "{name} gibt es auf dem Server nicht mehr (Fehler {code}).": "{name} is no longer on the server (error {code}).",
    "{name} kommt beschädigt an (falsche Prüfsumme).": "{name} arrives damaged (wrong checksum).",
    "Zuerst wird PaddleOCR gebraucht (Genauigkeit „Maximal“).": "PaddleOCR is needed first (accuracy “Best”).",
    "Keine NVIDIA-Grafikkarte gefunden. Ist eine eingebaut, fehlt ihr Treiber (nvidia.com).":
        "No NVIDIA graphics card found. If there is one, its driver is missing (nvidia.com).",
    "Die Pakete für die Grafikkarte ließen sich nicht laden: {grund}": "The packages for the graphics card could not be downloaded: {grund}",
    "Die Grafikkarte lässt sich nicht nutzen. Meist ist ihr Treiber zu alt: den aktuellen von nvidia.com installieren.":
        "The graphics card cannot be used. Usually its driver is too old: install the current one from nvidia.com.",
    "Die Probe auf der Grafikkarte ist gescheitert. Belegt ein anderes Programm ihren Speicher, bitte schließen und noch einmal versuchen "
    "(nötig sind 9 GB, die {karte} hat {gb}).":
        "The test on the graphics card failed. If another program is using its memory, please close it and try again (9 GB are needed, the {karte} "
        "has {gb}).",
    "Der Ordner „{name}“ gehört zu einem anderen Rechner oder ist beschädigt: bitte löschen und noch einmal versuchen.":
        "The folder “{name}” belongs to another computer or is damaged: please delete it and try again.",
    "Noch einmal starten setzt fort, wo es aufgehört hat.": "Start again to continue where it stopped.",
}
