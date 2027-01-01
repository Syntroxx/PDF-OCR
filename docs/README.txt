PDF-OCR @VERSION@
=============

Makes scanned PDFs searchable: the program puts an invisible text layer over the pages so that you can search, select and
copy the text. The pages look the same as before and the original file is not changed. Everything runs on this computer;
the program only goes online to download modules and when you check for updates.


How to use it

  1. Drop PDF files or folders into the window.
  2. Press "Recognize".
  3. The result is saved as "Name_OCR.pdf" next to the original.

  Your files are on the left, the selected document on the right. After recognition, "Words" outlines every recognized word; point
  at one to see what was read. "Text" shows the recognized text of the page so you can select and copy it. Double-click a file to open
  the result in your PDF viewer. "Export" also saves the results somewhere else.

  Keys: Ctrl+O files, Ctrl+Shift+O folder, Ctrl+Enter recognize, Ctrl+E export, Del remove from the list, Ctrl+K words, Ctrl+T text,
  Ctrl+plus/minus or Ctrl+mouse wheel zoom, Ctrl+0 fit to width, left/right arrow previous/next page, Ctrl+comma settings.
  On a touchpad, pinch to zoom.


Settings

  Accuracy      Fast: for clean, digitally created PDFs.
                Normal: reads thoroughly with Tesseract.
                Best: also reads scans and images with PaddleOCR and picks the better reading for every word. Much more
                accurate on tables, charts and difficult originals, but slower. PaddleOCR calculates on the graphics unit if
                there is one that can do it (NVIDIA, AMD, Intel), otherwise on the processor.
  Formulas      writes formulas as readable text, e.g. √(5² + 2²) = √29. About 8 seconds per formula; with GLM-OCR (see Modules)
                a few seconds.
  Handwriting   with "Best", pages that look like handwriting are also read by a model of their own: Qwen on an NVIDIA graphics card
                with 10 GB or more, otherwise GLM-OCR on the built-in graphics unit or the processor (not quite as accurate),
                also in tables.
                The log under "Details" says which pages.
  Old German    reads Kurrent and Sütterlin with a model of its own, Kurrent Transcriber, on any computer. The program notices such pages by itself, and
  handwriting   passages of three lines or more between print (forms, work sheets); the log names them. It also makes mistakes: check important passages.
  Blackletter   reads old prints in Fraktur type. The program detects them by itself.


Modules

  Choose PaddleOCR (@PADDLEOCR_MB@), formulas (@FORMULAS_MB@), handwriting (Qwen 10 GB or GLM-OCR 1.6 GB) and old German handwriting (1.1 GB)
  during setup, or download them later in the settings under "Modules". That page also shows how much space they use and lets you
  remove them again. An interrupted download continues the next time you start the program. The portable ZIP already contains
  PaddleOCR and formulas. GLM-OCR also reads formulas, faster and more accurately, even next to Qwen; with it, you do not need the module
  for them. If a new version of PDF-OCR brings something better for a module, "Update now" downloads just that; the old one works until then.


Updates

  Settings, "Info", "Check for updates". If there is a new version, the program downloads and installs it at the press of a button and
  opens again afterwards; your settings and modules stay. With the portable ZIP, the button leads to the project page.


Your own words

  Add names and technical terms to wordlists\own_words.txt, one word per line. The program then no longer takes them for
  misreadings and corrects similar readings to them.


Languages

  The program reads German and English documents and detects the language of each page by itself. Other languages in Latin
  script work, but without dictionary support.


Without a window

  PDF-OCR.exe --batch --accuracy=best --formulas OUTPUT_FOLDER file1.pdf file2.pdf

  --accuracy=fast|normal|best   --formulas   --handwriting   --old-script   --fraktur=auto|always|off   --language=de|en
  PDF-OCR.exe --download paddleocr formulas hw  downloads modules (PaddleOCR, formulas, handwriting; vl instead of hw with an NVIDIA card;
  kurrent for old German handwriting).


Requirements

  Windows 10 or 11, 64-bit. 8 GB of memory for "Best". For handwriting either an
  NVIDIA graphics card, ideally with 12 GB of memory, a current driver and 16 GB of free disk space, or, without such a card, 16 GB
  of memory.


If something goes wrong

  - Windows warns about an unknown publisher because the program is not signed: "More info", then "Run anyway".
  - The log under "Details" lists every page that could not be read, or only in part, and says why.
  - Portable ZIP: its paths are up to @PATH@ characters long and Windows usually allows only 260. Do not put the folder too deep.
  - Report a problem: https://github.com/Syntroxx/PDF-OCR/issues


License

  GNU AGPL-3.0. The source code is in the folder "source"; the included software and its licenses are listed in LICENSES.txt.
