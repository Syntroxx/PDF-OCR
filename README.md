# PDF-OCR

Makes scanned PDFs searchable. The program puts an invisible text layer over each page, so you can search, select and copy
the text. The pages look the same as before.

[Deutsche Version](README.de.md)

![PDF-OCR main window](docs/screenshot_en.png)

- **Private:** everything runs on your computer. No account, no upload.
- **Two engines:** Tesseract reads every page. PaddleOCR also reads scans and images, and the program keeps the better reading
  word by word.
- **German and English**, detected page by page, and old prints in Fraktur type.
- **Easy to check:** the window shows every page with the recognized words and their text.
- **Formulas** become readable text such as `√(5² + 2²) = √29`.
- **Handwriting** on any PC, also in tables (optional): the Qwen vision model on an NVIDIA graphics card, otherwise the smaller
  GLM-OCR, trained further on German handwriting for this program. For formulas, GLM-OCR is the best reader on any PC.
- **Old German handwriting** on any PC (optional): Kurrent and Sütterlin in letters, diaries and files, and single passages on printed pages such as
  certificates, forms and work sheets, read by the Kurrent Transcriber model.
- **Fast on any graphics unit:** PaddleOCR and the models for handwriting calculate on graphics units by NVIDIA, AMD and Intel, otherwise on the processor.
- User interface in English and German.

## Install

Download **[PDF-OCR_Setup.exe](https://github.com/Syntroxx/PDF-OCR/releases/latest/download/PDF-OCR_Setup.exe)** and run it.
It needs no administrator rights, lets you choose the modules and updates an existing installation.
Later, the program can also install new versions itself when you check for them under Settings → Info.

If you prefer not to install anything, unpack
[PDF-OCR_portable.zip](https://github.com/Syntroxx/PDF-OCR/releases/latest/download/PDF-OCR_portable.zip) (1.3 GB) and start
`PDF-OCR.exe`.

You need Windows 10 or 11 (64-bit). The files are not signed, so Windows asks before the first start: choose *More info*, then
*Run anyway*.

## How accurate is it?

Measured on documents that were never used during development. A third of the printed pages were degraded to look like mediocre
scans. Every word counts, including numbers and formulas.

| Test material | Words read correctly |
|---|---|
| Printed, German: 80 pages from 53 documents | 97 % |
| Printed, English: 40 pages from 28 documents | 96 % |
| Handwriting, German: 77 pages by different people from an open data set, Qwen on an NVIDIA graphics card | 94 % |
| The same pages, GLM-OCR without such a card | 87 % |
| Handwriting next to print, German and English: 40 pages by 40 people from the CVL database, Qwen | 93 % |
| The same pages, GLM-OCR | 86 % |
| Handwriting in tables, German: 36 pages composed from another open data set, Qwen | 73 % |
| The same pages, GLM-OCR (trained on other lines by the same writers) | 71 % |
| Old German handwriting (Kurrent): 32 pages of Zurich government minutes, 1831 to 1887, Kurrent Transcriber (trained on older volumes of this series, among others) | 96 % |
| Kurrent by unfamiliar hands: 40 pages composed of single lines from the minutes of the Swiss Federal Council, 1848 to 1903 | 89 % |
| Kurrent between print: 36 work sheets composed of print and lines from other volumes of these minutes | 84 % |

Numbers for accuracy "Best".

Formulas are counted by character: of 489 formulas on 57 pages of books, exams, papers and slides, 93 % of the characters are right with GLM-OCR and
92 % with the formula module (PP-FormulaNet). GLM-OCR reads 48 % of these formulas without a single mistake, the formula module 39 %.

## Command line

```
PDF-OCR.exe --batch --accuracy=best --formulas OUTPUT_FOLDER file1.pdf file2.pdf
```

All options are listed in the [manual](docs/README.txt).

## Build it yourself

On Windows with Python 3.12 (64-bit):

1. `pip install --require-hashes -r build_requirements.txt`
2. Install [Tesseract 5.5.6](https://github.com/tesseract-ocr/tesseract/releases/tag/5.5.6) and
   [Inno Setup 7](https://jrsoftware.org/isinfo.php).
3. `python build_portable.py --download-parts` creates `PDF-OCR_portable.zip` and `PDF-OCR_Setup.exe` next to the project folder.

This is also how [GitHub Actions](.github/workflows/build.yml) builds both files for every new version. PaddleOCR and its models rarely
change, so the build takes them from an earlier release and verifies their checksums. To put them together yourself, run
`setup_paddle.cmd`, read one file with accuracy "Best" so that PaddleOCR downloads its models, and build without `--download-parts`.

Texts of the user interface are in English in the code; `texts_de.py` contains the German ones.

## Privacy

Your PDFs never leave your computer. PDF-OCR goes online only to download the modules you choose and when you check for updates. It then
contacts GitHub ([privacy statement](https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement)) and, for the models and the
software they need, Hugging Face ([privacy policy](https://huggingface.co/privacy)) and PyPI ([privacy notice](https://policies.python.org/pypi.org/Privacy-Notice/)),
for handwriting on an NVIDIA graphics card also paddlepaddle.org.cn. The usage reports that ONNX Runtime by Microsoft otherwise writes on Windows are turned off.

## License

GNU AGPL-3.0, because the program uses PyMuPDF. The included software is listed in [LICENSES.txt](docs/LICENSES.txt).
