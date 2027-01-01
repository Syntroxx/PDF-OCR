"""Reader services for accuracy "Best" (optional): slides (landscape pages) and document pages that were read with little confidence (worthwhile)
are also read by PaddleOCR, which is clearly better at diagram labels, images of tables and numbers, and both readings are merged word
by word. PaddleOCR runs in a Python environment of its own (a good 900 MB, not part of the program): it is looked for in the folder
"paddle" next to the program (paddle\\Scripts\\python.exe or paddle\\python.exe) or via the environment variable PDF_OCR_PADDLE (path to
its python.exe). If there is a folder "modelle" next to that python.exe (portable version: build_portable.py bundles environment and models),
PaddleOCR takes the models from there instead of the user profile (_models). In that environment the program starts the reader service
paddle_reader.py once per run, two of them for long documents (Readers). It does not read the whole page but the part with ink that does not
belong to the slide template (ink_frame). On landscape pages the program itself then only needs the shortened reading (engine.run_stage1);
if PaddleOCR fails, it reads such pages in full again.

Merging (merge_readings): a Reading is text, box in pt, source "P" (PaddleOCR) or "T" (the program's Tesseract result), score (PaddleOCR: score
of the line 0..1, program: confidence 0..100) and support (number of the program's variants with this reading). Overlapping words form groups
(connected across both sources). Groups from only one source are taken over; on slides, this is true for words of the program only if they are
credible by themselves (_credible): where PaddleOCR found nothing, Tesseract mostly reads strokes, arrows and hatching. If both have read
something, the comparison of the content decides (without punctuation and spaces, decide):
1. same content, split differently -> the finer split if the coarser one contains an invalid word ("Koordinaten:0.9628" ->
"Koordinaten:" "0.9628", "50my" -> "50" "m" "y"); numbers if PaddleOCR itself reads a space (date "2. 1. 1756": printed as wide as a word
space, but the boxes estimated from parts of words show the gap sometimes above and sometimes below every threshold) or if the program's
parts really are apart ("216,43" stays against "21" "6,43"); the program's split also for words if its parts are that far apart (PaddleOCR
glues words together across gaps and columns: "Vorher/Nachher", "Gesamt-wirtschaftlicher") and no valid word breaks into invalid pieces
(_gap); same split -> the reading with an opening quotation mark (PaddleOCR often leaves out "„"). Remains of another variant of the program
inside the same word ("on" in "[gon]") do not count here (_ghost).
2. one reading contains the other -> the more complete one if it has additional words ("= 4,24" instead of "4,24") or comes from a very
confident PaddleOCR ("AttributeTable" instead of "Attribute"); one more character in the same word is not enough ("Im]" against "[m]"). If
PaddleOCR glues numbers together ("0-1-2-1", "1)(3.23b)") that the program reads separately, the program's split is taken and the rest
added as a number of its own; identifiers with an index ("X1" against "X,", "YN1," against "Y") and exponents ("10-4") stay whole.
3. both readings almost the same -> the program's valid reading if PaddleOCR's invalid one shows a typical reading error (letter instead of
digit "8o.97o,82", missing letters "Krnkenversicherung", "Pficht", foreign accents "Laşerscanner": even a very confident PaddleOCR reads
like this on scans); then a word that is in the dictionary itself against a mere compound; otherwise a very confident PaddleOCR (the
dictionary alone is no good judge: it does not know "Quadranten" but accepts "Quadronten" as a compound).
4. otherwise the reading with clearly more valid words (dictionary, number, number with unit, formula characters); with at most three
characters the dictionary says nothing ("OF", "Or") and only counts against an unsure PaddleOCR.
5. otherwise PaddleOCR, unless PaddleOCR is unsure and the program is sure.
This way a wrong reading of one engine does not block the right one of the other."""
import collections
import contextlib
import copy
import difflib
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
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
import pymupdf

import lexicon
from language import T, decimal

HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
PADDLE_DPI = 200          # resolution of the page image for PaddleOCR (as measured in the experiment)
PADDLE_MPIXELS = 4.5      # upper limit of the page image for PaddleOCR: a 16:9 slide and A4 in 200 dpi (4.0 and
                          # 3.9 MP) stay as they are, large formats (A3 7.8 MP, A0 62 MP) are read smaller
# Peak memory of the reader service, measured with a Windows job object (2026-10-27): start of the models 0.87 GB,
# slide 4.0 MP 3.78 GB, A4 text 3.9 MP 3.78 GB, 10.9 MP 8.86 GB, so about 0.9 GB + 0.73 GB per megapixel of the
# largest image; the peak stays in use as long as the service runs (with oneDNN, 2026-10-30, over 15 pages of
# different formats: 3.68 GB). With a reserve:
PADDLE_RESERVE = (0.9 + 0.75 * PADDLE_MPIXELS) * 2 ** 30
PLENTY = 12 * 2 ** 30       # free main memory from which on all models fit in at once on a graphics unit that has no memory of its own …
SEARCH_AREA = 2 ** 21       # … below that PaddleOCR looks for the lines in images with at most this many pixels there: 2.4 instead of 3.7 GB (DirectML
                            # takes its memory in steps). It looks at upright pages in two parts if there is an empty row between them, otherwise in a smaller
                            # image; what is in the lines is read from the full image as always. 57 of 60 pages of handwriting read the same this way, 6
                            # words out of 5400 fewer (20 fewer if all of them are searched in a smaller image); print stays the same
TWO_FROM_PAGES = 6        # a second reader service from this many pages with images on (dense scans take over 20 s per page)
TWO_FROM_CORES = 8        # ... and this many logical cores
TWO_MEMORY = 4 * 2 ** 30   # ... and if this much memory stays free besides both services
START_TIMEOUT = 300       # s until the reader service is ready (loading the models; longer the first time)
PAGE_TIMEOUT = 300        # s per page; after that the service is ended and the page is taken over without PaddleOCR
VL_START_TIMEOUT = 600    # s until Qwen (~10 s) or PaddleOCR-VL is ready (load a model of 1.8 GB, compile it the first time: ~70 s)
VL_TIMEOUT = 600          # s per page for Qwen or PaddleOCR-VL (measured 2-45 s on an RTX 4060 Ti; if the model does not
                          # fit onto the graphics card completely, llama.cpp calculates a part on the processor: with 4.6 GB free half as fast)
GPU_TAKE_TURNS = True   # PaddleOCR-VL and the formulas take turns on the graphics card instead of calculating at the same time
MAX_FAILURES = 2          # after that the run continues without PaddleOCR
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PUNCT = ".,;:!?()[]{}\"'„“”‚‘’«»-–—|/\\*·"
_FIX = str.maketrans({"­": "-", "ꞏ": "·", "‐": "-", "‑": "-", "−": "-", "﴾": "(", "﴿": ")"})
UNIT = r"(m|mm|cm|dm|km|m²|m³|cm²|cm³|dm²|dm³|km²|ha|gon|mgon|cgon|grad|°|%|s|h)"
_NUMBER = re.compile(rf"^[+\-~±]?\d+([.,]\d+)*{UNIT}?$")
_UNIT_ONLY = re.compile(rf"^{UNIT}$")
_GLUED_NUMBERS = re.compile(r"^[+-]?\d[\d.,]*([+-]\d[\d.,]*)+$")   # "0-1-2-1": numbers without a space
_NUMERIC = re.compile(r"^[+-]?\d[\d.,]*$")
_GREEK = "αβγδεζηθλμξπσφψΓΔΘΛΞΠΣΦΨΩ"          # without those that look like Latin letters (ν, ο, ρ, χ, Α, Β …):
_POWER = re.compile(r"^10-\d{1,2}$")               # exponent on the line: "10-4" for 10⁻⁴
# P1, YN1, F3, λ2: the program reads index digits as "," or ";"
_IDENTIFIER = re.compile(rf"^[A-Za-z{_GREEK}]{{1,3}}\d{{1,2}}$")
_JUNCTION = re.compile(r"[()\[\]+\-/]")           # joint between a glued number and the rest: "1)(3.23b)"
_MATH = re.compile(r"^[=+\-<>≤≥~±·×/]{1,2}$")
_SHORT = re.compile(rf"^[A-Za-zÄÖÜäöü{_GREEK}0-9]{{1,2}}[)']?$")     # identifiers: a, b), P, x', S2, λM
_ACRONYM = re.compile(r"^[A-ZÄÖÜ]{2,6}$")                  # MS, DDR, ASMW
_ENUMERATION = re.compile(r"^\(?(?:[a-zA-Z]|[ivx]{2,4})\)[.:,]?$")   # a) d) (c) iii): printed like this, not a reading error
# East Asian characters (after NFKC; "㎡" becomes "m2"): PaddleOCR's model knows them and reads lines, corners and
# symbols on German slides as such ("厂", "一", "二", "网"); Tesseract cannot produce them
_EAST_ASIAN = re.compile("[⺀-鿿가-힯豈-﫿︰-﹏･-ﾟ\U00020000-\U0003ffff]")
# LaTeX remains of the recognition model, see _without_latex
_LATEX_OPEN = re.compile(r"(?<=\w)[_^]?\{|(?<=\w)\^(?=[-+\d])")
_LATEX_SUB = re.compile(r"^(\W*[^\W_]{1,2})_([^\W_]{1,3}\W*)$")
# Version of the merging rules (decide, validity, worthwhile, paddle_words and their thresholds). It is recorded with every measurement: after
# changing a rule, change this too, because a document already measured with the old rules is then no longer independent evidence.
MERGING_VERSION = "2026-11-23"
OVERLAP = 0.3          # share of the smaller box from which on two words overlap
SURE_CONF = 90         # program sure
UNSURE_SCORE = 0.85    # PaddleOCR unsure
CERTAIN_SCORE = 0.97   # PaddleOCR very sure
MIN_SCORE = 0.7        # lines of PaddleOCR below this are dropped (19 slides: below 0.5, 0 correct against 5 wrong words; since the
                       # detection threshold of 0.5 in paddle_reader, mainly boxes across several curved lines are in between)
LINE_TOO_WIDE = 1.02  # parts of words that are wider than the line by this factor are pulled back onto it
ORIENTATION_SHARE = 0.7      # this much of the text read has to have one orientation for PaddleOCR to follow it
ORIENTATION_CHARS = 40      # ... and at least this many characters
MIN_CONF = 60          # below this the program does not replace a reading of PaddleOCR (same content)
SYMBOL_CONF = 90       # slides: words of the program made of symbols only (=, +, |) count nothing below this
SHORT_LENGTH = 3               # up to this many characters the dictionary says nothing ("OF", "Or" against "F3")
SUPERSET_CONF = 70     # a reading of the program that contains more or is more valid than PaddleOCR's only counts from here on
MARGIN = 0.25          # a reading must have this much more valid words to beat the other one
UNSURE_SHARE = 0.05    # portrait: PaddleOCR only if this many words of the program are unsure
LOWRES_DPI = 150       # ... or if the page is a scan with a lower resolution
TEMPLATE_SHARE = 0.3  # an image on this many pages (at least 3) belongs to the slide template (logo, background)
IMAGE_MIN = 0.002      # smaller images (share of the page area) are decoration: bullets, symbols
TEMPLATE_MAX = 0.5     # images from this share of the page on never belong to the template (scans)
FRAME_DPI = 36       # resolution in which the slide template and the ink of the page are compared
FRAME_PAGES = 15    # this many pages define the template, evenly distributed
FRAME_TOLERANCE = 8 # grey values: equal spots may differ from each other by this much
FRAME_WHITE = 250    # a field of this resolution counts as empty if it is lighter
FRAME_MARGIN = 4.0     # pt distance around the ink when cropping
FRAME_BENEFIT = 0.85  # from this share of the page on, cropping is not worthwhile
TEMPLATE_MAJORITY = 0.75  # text of the template: fields that look the same on this many of the sample pages (slide_templates)
TEMPLATE_WORD = 0.3    # a word of a slide is on the text of the template if this much of its rectangle is ink of it …
TEMPLATE_DIFFERS = 0.2  # … and the page looks different there on at most this much of it (TemplateText)
TEMPLATE_STEADY = 0.5  # a spot is unified if it was read on this many of the matching slides


@dataclass
class Reading:
    text: str
    rect: pymupdf.Rect
    source: str               # "P" = PaddleOCR, "T" = program (Tesseract)
    score: float
    support: int = 1
    word: object = None       # program: the word of the engine (stays unchanged if it is chosen)
    line: tuple = None       # PaddleOCR: box of the whole line (pt) -> common baseline in the text layer
    rot: int = 0              # PaddleOCR: reading direction (vertical lines 90)
    replaced: list = field(default_factory=list)   # PaddleOCR: readings of the program that it replaces


# --------------------------------------------------------------------------------------------
# Page image and memory
# --------------------------------------------------------------------------------------------

def paddle_dpi(width, height):
    """Resolution of the page image for PaddleOCR (page size in pt): PADDLE_DPI, for large formats as much
    less as needed for the image to have at most PADDLE_MPIXELS (memory and time of the reader service grow with it)."""
    area = width * height / 72 ** 2                    # square inches
    return min(PADDLE_DPI, (PADDLE_MPIXELS * 1e6 / max(area, 1e-6)) ** 0.5)


def image_memory(width, height):
    """Additional memory of a page in the program itself (bytes): the page image for PaddleOCR (RGB),
    its rotated version, greyscale for the ink check and the PNG for the reader service."""
    px = width * height / 72 ** 2 * paddle_dpi(width, height) ** 2
    return 12 * px


# --------------------------------------------------------------------------------------------
# Kind of page
# --------------------------------------------------------------------------------------------

def good_pages(doc):
    """(number, page) of every page that can be loaded: a damaged entry in the page tree must not cost the other pages"""
    for i in range(len(doc)):
        try:
            page = doc[i]
        except Exception:                                # noqa: BLE001 – MuPDF raises errors of its own
            continue
        yield i, page


class ImageInventory:
    """The images of a document, recorded once: which belong to the slide template (logo, decoration), and which
    page has images of its own in which PaddleOCR can find something.
    An image of the template is recognized by its content (checksum of the stored image data and size in pixels), not by its
    object number, because merged PDFs and extracts store the logo anew on every page, and not by size and position
    alone: differently labelled diagrams in the same placeholder are content. An image belongs to the template if it
    returns on at least TEMPLATE_SHARE of the pages (and at least 3); large images (from TEMPLATE_MAX of the page on)
    never count."""

    def __init__(self, doc):
        self._content = {}                            # xref -> checksum of the image data
        self.pages = [[] for _ in range(len(doc))]  # for each page [(identity, share of the page area)]
        for i, page in good_pages(doc):
            area = page.rect.get_area()
            self.pages[i] = [(self._identity_of(doc, page, b), (pymupdf.Rect(b["bbox"]) & page.rect).get_area() / area)
                             for b in page.get_image_info(xrefs=True)]
        count = collections.Counter(k for images in self.pages for k in {k for k, f in images if f < TEMPLATE_MAX})
        self.template = {k for k, n in count.items() if n >= max(3, TEMPLATE_SHARE * len(doc))}

    def _identity_of(self, doc, page, b):
        x = b.get("xref") or 0
        if not x:                                    # embedded image without an object: never template
            return ("inline", page.number, tuple(b["bbox"]))
        if x not in self._content:
            try:
                self._content[x] = hashlib.md5(doc.xref_stream_raw(x) or b"").hexdigest()
            except Exception:                        # noqa: BLE001 – unreadable: treat it as an image of its own
                self._content[x] = f"xref{x}"
        return self._content[x], b["width"], b["height"]

    def own_image_content(self, page):
        """Can PaddleOCR find text in images on this page? Only with an image of its own (not from the template, not
        tiny) or without any real text (scan, drawing). On slides with just text, the logo of the template is the only
        image, and PaddleOCR would find nothing there (two sets of slides: 29 of 56 and 46 of 60)."""
        if any(k not in self.template and f >= IMAGE_MIN for k, f in self.pages[page.number]):
            return True
        return not page.get_text("words")


DRAWING_MIN = 40        # paths: handwriting as a vector drawing (note apps) has far more strokes on a page


def much_drawing(page):
    """Many drawn paths (handwriting from a note app, formulas as a drawing)?"""
    try:
        return len(page.get_drawings()) >= DRAWING_MIN
    except Exception:                                   # noqa: BLE001  (faulty drawing commands: then not)
        return False


def grey_image(page):
    """Page as a grey image in FRAME_DPI, averaged down like the page image (rendered at twice the resolution)."""
    pix = page.get_pixmap(dpi=2 * FRAME_DPI, colorspace=pymupdf.csGRAY, alpha=False)
    return cv2.resize(np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width),
                      (pix.width // 2, pix.height // 2), interpolation=cv2.INTER_AREA)


Templates = collections.namedtuple("Templates", "frame text")
NO_TEMPLATE = Templates(None, None)


def slide_templates(doc):
    """What looks the same on the sample pages (up to FRAME_PAGES, evenly distributed): logo, footer, ornamental lines, as grey
    images in FRAME_DPI, white elsewhere -> Templates(frame, text); NO_TEMPLATE with too few pages, rotated pages or different
    formats in the sample. The grey value is compared, not just "there is ink": text in images on a coloured band of the
    template stays content.
    frame (cropping for PaddleOCR, ink_frame): the same on almost all sample pages (10th to 90th percentile).
    text (TemplateText): the same on TEMPLATE_MAJORITY of the sample pages. Title and section slides often show the logo
    differently; with "almost all", 108 of 340 words of a logo were left over (a set of 62 slides)."""
    n = len(doc)
    if n < 5:
        return NO_TEMPLATE
    samples = {k * n // min(n, FRAME_PAGES) for k in range(min(n, FRAME_PAGES))}
    pages = [p for i, p in good_pages(doc) if i in samples]
    if len(pages) < len(samples) or any(p.rotation for p in pages) or len({(round(p.rect.width), round(p.rect.height)) for p in pages}) > 1:
        return NO_TEMPLATE
    images = [grey_image(p) for p in pages]
    if len({b.shape for b in images}) > 1:             # formats the same when rounded, but not in the raster (719.6 and 720.4 pt, for example)
        return NO_TEMPLATE
    stack = np.stack(images)
    bottom, middle, top = np.percentile(stack, [10, 50, 90], axis=0)
    same = (np.abs(stack - middle) <= FRAME_TOLERANCE).mean(axis=0)
    return Templates(np.where(top - bottom <= FRAME_TOLERANCE, middle, 255).astype(np.uint8),
                    np.where(same >= TEMPLATE_MAJORITY, middle, 255).astype(np.uint8))


def slide_template(doc):
    """Only the template for cropping (slide_templates(doc).frame) or None."""
    return slide_templates(doc).frame


def _area_of(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _intersection(a, b):
    return _area_of((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))


def _box(w):
    return (w.x0, w.y0, w.x1, w.y1)


class TemplateText:
    """Text of the slide template (logo, footer as an image), the same on all slides. The recognition reads it anew on every slide,
    mostly correctly, sometimes garbled or not at all (a set of 62 slides: 340 words in the logo; one short word read
    on only 51 slides). It stays in the text layer, because everything visible should be copyable, but with the same reading for each
    spot: the most frequent one, in the middle box of these readings (preferably of the exact ones, exact), on every slide that
    looks like the template there, even where the recognition read nothing on that slide.
    A word is on the text of the template if at least TEMPLATE_WORD of its rectangle is ink of it and the page differs from it there by
    more than FRAME_TOLERANCE on at most TEMPLATE_DIFFERS of it, field by field, without the edge tolerance of the cropping:
    different text at the same spot (title slide), an image over the logo and text in images on a band of the template stay
    words of the slide. A spot is only unified if it was read on at least TEMPLATE_STEADY of the slides that match there, and on at
    least three; rare readings (digits from an ornamental border) stay as they are, and so does every spot where a slide
    has a word of its own.
    take(i, words, page) for each slide (words with x0, y0, x1, y1 in pt of the unrotated page, page with rotation 0), at the end
    words() -> {slide: its words}; spots = number of unified spots."""

    def __init__(self, text, exact=None):
        """exact(word) -> True if its box follows the characters (Tesseract); the common box of a spot comes from these readings
        if there are any. PaddleOCR estimates word boxes from the line: at a logo with two lines they were 4–6 pt too low,
        and as the majority they would have displaced the exact box of Tesseract."""
        self.text = text
        self.exact = exact or (lambda w: True)
        self.template_there = text < FRAME_WHITE
        self.pages = {}      # slide -> (words on the text of the template, other words, deviation packed, width, height)
        self.spots = 0

    def _fits(self, box, different, width, height):
        """Is box on the text of the template, and does the page look like it there?"""
        h, b = self.text.shape
        x0, y0 = max(0, int(box[0] * b / width)), max(0, int(box[1] * h / height))
        x1 = min(b, max(x0 + 1, int(np.ceil(box[2] * b / width))))
        y1 = min(h, max(y0 + 1, int(np.ceil(box[3] * h / height))))
        if x1 <= x0 or y1 <= y0:
            return False
        return self.template_there[y0:y1, x0:x1].mean() >= TEMPLATE_WORD and different[y0:y1, x0:x1].mean() <= TEMPLATE_DIFFERS

    def take(self, i, words, page):
        """Remembers the words of slide i until words(). -> False if the page cannot be compared (another format than the
        sample pages, cannot be rendered): then its words stay as they are."""
        try:
            small = grey_image(page)
        except Exception:                              # noqa: BLE001
            return False
        if small.shape != self.text.shape:
            return False
        different = np.abs(small.astype(np.int16) - self.text.astype(np.int16)) > FRAME_TOLERANCE
        width, height = page.rect.width, page.rect.height
        opening, rest = [], []
        for w in words:
            (opening if self._fits(_box(w), different, width, height) else rest).append(w)
        self.pages[i] = (opening, rest, np.packbits(different), width, height)
        return True

    def words(self):
        """-> {slide: (its other words, the text of the template)} for all remembered slides; separately, so that the text layer writes the
        text of the template as a block of its own: otherwise it would form a line with a line of content at the same height, whose box
        would slip onto the baseline of the logo (one set of slides: a word 10 pt off). Readings of the same spot are found by comparing
        the boxes (overlap at least half of the larger one; larger boxes first). Whatever coincides with a placed word
        (fragments such as "Tech", garbled readings) is dropped."""
        h, b = self.text.shape
        all_services = sorted(((i, w) for i, (opening, *_) in self.pages.items() for w in opening),
                      key=lambda p: (-_area_of(_box(p[1])), p[1].y0, p[1].x0, p[0]))
        groups = []                                   # (reference box, [(slide, word)])
        for i, w in all_services:
            box = _box(w)
            g = next((g for g in groups if _intersection(box, g[0]) >= 0.5 * max(_area_of(box), _area_of(g[0]))), None)
            if g is None:
                groups.append((box, [(i, w)]))
            else:
                g[1].append((i, w))
        spots = []                                   # (middle box, model, slides with a reading, slides that match there)
        for _, terms in groups:
            number = collections.Counter(w.text for _, w in terms)
            text = min(number, key=lambda t: (-number[t], t))
            same = [(i, w) for i, w in terms if w.text == text]
            same = [p for p in same if self.exact(p[1])] or same
            middle = tuple(float(np.median([_box(w)[k] for _, w in same])) for k in range(4))
            model = min(same, key=lambda p: (sum(abs(a - c) for a, c in zip(_box(p[1]), middle)), p[0]))[1]
            spots.append((middle, model, {i for i, _ in terms}, set()))
        for i, (_, _, packed, width, height) in self.pages.items():
            different = np.unpackbits(packed, count=h * b).reshape(h, b).astype(bool)
            for middle, _, _, matching in spots:
                if self._fits(middle, different, width, height):
                    matching.add(i)
        uniform = [s for s in spots if len(s[2]) >= max(3, TEMPLATE_STEADY * len(s[2] | s[3]))]
        self.spots = len(uniform)
        out = {}
        for i in sorted(self.pages):
            opening, rest = self.pages[i][:2]
            placed = []
            for middle, model, read_already, matching in uniform:
                if i not in read_already and i not in matching:
                    continue
                if any(_intersection(_box(r), middle) >= 0.5 * min(_area_of(_box(r)), _area_of(middle)) for r in rest):
                    continue                           # the slide has a word of its own there
                w = copy.copy(model)
                w.x0, w.y0, w.x1, w.y1 = middle
                if hasattr(w, "order"):
                    w.order = None                     # place in the reading order according to this slide (engine.reading_order)
                placed.append(w)
            own = [w for w in opening if not any(_intersection(_box(w), _box(g)) >= 0.5 * min(_area_of(_box(w)), _area_of(_box(g)))
                                                for g in placed)]
            out[i] = rest, sorted(placed + own, key=lambda w: (w.y0, w.x0))
        return out


def ink_frame(rgb, px_per_pt, template=None):
    """Crop of the page image for PaddleOCR: bounding rectangle of the ink that does not belong to the slide template
    -> (x0, y0, x1, y1) in pixels, or None (hardly any saving or no ink of its own: then the whole page).
    70 % of PaddleOCR's time goes into detecting text on the whole area, and on slides the images take up only a third
    of it on average. The comparison runs in FRAME_DPI: insensitive to antialiasing, and averaging down does not lose
    thin type; only hairlines outside the images (ornamental lines of the footer that are placed differently on every page)
    disappear and do not pull the frame across the whole page."""
    grey = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    h, b = grey.shape
    if template is None or abs(b * template.shape[0] - h * template.shape[1]) > 0.02 * h * template.shape[1]:
        template = np.full((round(h * FRAME_DPI / 72 / px_per_pt), round(b * FRAME_DPI / 72 / px_per_pt)), 255, np.uint8)
    small = cv2.resize(grey, template.shape[::-1], interpolation=cv2.INTER_AREA)
    kernel = np.ones((3, 3), np.uint8)                   # edges of the template may be off by one field
    ink = (small < FRAME_WHITE) & ((small.astype(np.int16) < cv2.erode(template, kernel).astype(np.int16) - FRAME_TOLERANCE)
                                      | (small > cv2.dilate(template, kernel)))
    points = cv2.findNonZero(cv2.morphologyEx(ink.astype(np.uint8), cv2.MORPH_OPEN, np.ones((2, 2), np.uint8)))
    if points is None:
        return None
    x, y, w, t = cv2.boundingRect(points)
    fx, fy, margin = b / small.shape[1], h / small.shape[0], FRAME_MARGIN * px_per_pt
    x0, y0 = max(0, int(x * fx - margin)), max(0, int(y * fy - margin))
    x1, y1 = min(b, int((x + w) * fx + margin) + 1), min(h, int((y + t) * fy + margin) + 1)
    return None if (x1 - x0) * (y1 - y0) >= FRAME_BENEFIT * h * b else (x0, y0, x1, y1)


def from_crop(readings, frame, px_per_pt, rgb):
    """Readings from the crop back onto the page (frame: pixels in rgb, the whole page image). Ink of the page itself is
    FRAME_MARGIN away from the edge of the crop and never outside. If a line reaches the edge and ink continues
    outside there, the crop cuts the template: PaddleOCR has only seen a part of the word at this end
    ("er" from "Rechner"), so it is dropped, and with a cut at the top or bottom the whole line."""
    x0, y0, x1, y1 = frame
    band = int(FRAME_MARGIN * px_per_pt)
    ox, oy = x0 / px_per_pt, y0 / px_per_pt

    def ink(image):
        return image.size and image.min() < FRAME_WHITE
    lines = {}
    for p in readings:
        lines.setdefault(p.line, []).append(p)
    removed = set()
    for line, ws in lines.items():
        l, o, r, u = (v * px_per_pt for v in line)
        rows = slice(y0 + max(0, int(o)), y0 + int(u) + 1)
        columns = slice(x0 + max(0, int(l)), x0 + int(r) + 1)
        if (o < 2 and ink(rgb[max(0, y0 - band):y0, columns])) or (u > y1 - y0 - 2 and ink(rgb[y1:y1 + band, columns])):
            removed.update(id(w) for w in ws)
            continue
        if l < 2 and ink(rgb[rows, max(0, x0 - band):x0]):
            removed.add(id(min(ws, key=lambda w: w.rect.x0)))
        if r > x1 - x0 - 2 and ink(rgb[rows, x1:x1 + band]):
            removed.add(id(max(ws, key=lambda w: w.rect.x1)))
    out = [p for p in readings if id(p) not in removed]
    for p in out:
        p.rect += (ox, oy, ox, oy)
        p.line = (p.line[0] + ox, p.line[1] + oy, p.line[2] + ox, p.line[3] + oy)
    return out


def text_orientation(words):
    """Orientation of the text according to the reading of the program (counterclockwise rotation that puts the unrotated page image
    upright) or None (too little text or mixed). Copiers save scans with a wrong /Rotate: the text then lies sideways in the
    display; the recognition notices this and reads again rotated (engine._ocr_upright), and PaddleOCR has to follow the same orientation."""
    per_position = collections.Counter()
    for w in words:
        per_position[w.rot % 360] += len(w.text)
    total = sum(per_position.values())
    if total < ORIENTATION_CHARS:
        return None
    rot, n = per_position.most_common(1)[0]
    return (-rot) % 360 if n >= ORIENTATION_SHARE * total else None


def worthwhile(words, landscape, dpi=None):
    """Is PaddleOCR worthwhile on this page? words: result of the program (words with conf and support), dpi: resolution
    in which the page is read (for scans, that of the scan).
    Landscape (slide): always, because PaddleOCR reads text in images much better there. Portrait (document, scan): only
    if the program is unsure (at least UNSURE_SHARE of the words with a confidence below 80 or read by only one
    variant, or nothing read at all). On clean text scans the program already reads almost without errors
    (measured 99.7 % against 99.5 % with PaddleOCR) and PaddleOCR would only cost time; on textbook
    pages with tables and formulas and on bad faxes, however, it helps (measured +15 and +0.4 points).
    Scans below LOWRES_DPI always: enlarged, the program reads them confidently but wrongly (100 dpi scan: "(§ Punkte)"
    instead of "(8 Punkte)", "Auswerlemethoden", "Dr.-Ang")."""
    if landscape or (dpi and dpi < LOWRES_DPI):
        return True
    ws = [w for w in words if any(c.isalnum() for c in w.text)]
    if not ws:
        return True
    return sum(w.conf < 80 or w.support == 1 for w in ws) >= UNSURE_SHARE * len(ws)


# --------------------------------------------------------------------------------------------
# PaddleOCR result -> words
# --------------------------------------------------------------------------------------------

def canon(s):
    return unicodedata.normalize("NFKC", s).translate(_FIX).strip()


def _without_latex(token):
    """The recognition model writes subscripts and superscripts as LaTeX, often only half of it: "P_{1}", "P_1", "Y{j", "G1}", "OF{3}",
    "10^-12". What is meant is the same character on the line ("P1"); real set braces ("{1,2}", "M={a}") stay."""
    t = _LATEX_SUB.sub(lambda m: m[1] + m[2], _LATEX_OPEN.sub("", token))
    return t.replace("}", "") if t.count("}") > t.count("{") else t


def _without_foreign_accents(token):
    """Foreign accents that the recognition model puts on German words ("Schutż-", "Laşerscanner") if the word is valid otherwise."""
    if token.isascii():
        return token
    t = "".join(c if c.lower() in _GERMAN else unicodedata.normalize("NFD", c)[0] for c in token)
    return t if t != token and validity(t) == 1 and validity(token) < 1 else token


def _onto_line(c, quad):
    """Character box (x0, y0, x1, y1) of a horizontal but slanted line: top and bottom from the edges of the line's quadrilateral at
    this point. PaddleOCR gives every part of a word the height of the axis-parallel box of the whole line, which on pages photographed
    at an angle is two or three lines high; the word was then too low at the start of the line and too high at its end."""
    pts = sorted(quad, key=lambda q: q[0])
    tl, bl = sorted(pts[:2], key=lambda q: q[1])
    tr, br = sorted(pts[2:], key=lambda q: q[1])

    def border(a, b, x):
        return a[1] if b[0] == a[0] else a[1] + (x - a[0]) * (b[1] - a[1]) / (b[0] - a[0])
    top = min(border(tl, tr, c[0]), border(tl, tr, c[2]))
    bottom = max(border(bl, br, c[0]), border(bl, br, c[2]))
    if bottom - top < 0.25 * (c[3] - c[1]):            # quadrilateral does not match the box: rather the box
        return c
    return (c[0], max(c[1], top), c[2], min(c[3], bottom))


def paddle_words(lines, px_per_pt, rejected=None):
    """Lines of the reader service (text, score, line box, parts with boxes, quadrilateral of the line; pixels) -> readings with boxes in pt.
    The parts ("Variante", "1", ":" or ") = ", for example) sometimes contain spaces and do not coincide with the words of the
    line text; they are therefore assigned character by character: every character gets its share of the box of its
    part. If the parts do not match the text, the line box is divided evenly.
    In vertical lines the parts are below each other: there it is divided along the height.
    Words with East Asian characters are dropped (misreadings); there the reading of the program counts.
    rejected: list to which such words are appended with their box (pt) (for evaluations)."""
    out = []
    for line in lines:
        text, score, lbox, parts = line[:4]
        quad = line[4] if len(line) > 4 else None   # (older caches do not have it)
        if score < MIN_SCORE:
            continue
        vertical = (lbox[3] - lbox[1]) > 1.5 * (lbox[2] - lbox[0]) and len(text.strip()) > 1
        a0, a1 = (1, 3) if vertical else (0, 2)          # axis along which it is divided
        chars, flat = [], []                             # box for each character without spaces
        for w, b in parts:
            step = (b[a1] - b[a0]) / max(len(w), 1)
            for k, c in enumerate(w):
                if not c.isspace():
                    lo, hi = b[a0] + k * step, b[a0] + (k + 1) * step
                    chars.append((b[0], lo, b[2], hi) if vertical else (lo, b[1], hi, b[3]))
                    flat.append(c)
        if chars:                                        # very long lines: parts up to 13 % too wide (screenshots)
            lo, hi = min(c[a0] for c in chars), max(c[a1] for c in chars)
            if hi - lo > LINE_TOO_WIDE * (lbox[a1] - lbox[a0]):
                f = (lbox[a1] - lbox[a0]) / (hi - lo)
                chars = [tuple(lbox[a0] + (v - lo) * f if i % 2 == a0 % 2 else v for i, v in enumerate(c)) for c in chars]
        if "".join(flat) != "".join(text.split()):
            step = (lbox[a1] - lbox[a0]) / max(len(text), 1)
            chars = [((lbox[0], lbox[1] + k * step, lbox[2], lbox[1] + (k + 1) * step) if vertical else
                      (lbox[0] + k * step, lbox[1], lbox[0] + (k + 1) * step, lbox[3]))
                     for k, c in enumerate(text) if not c.isspace()]
        if chars and not vertical and max(c[3] - c[1] for c in chars) < 0.25 * (lbox[3] - lbox[1]):
            # The parts reach from the upper left to the lower right corner of the line. If it rises by its own height, nothing is left
            # between the two: such words had no height, were not written, and in a formula the page lost its modules
            chars = [(c[0], lbox[1], c[2], lbox[3]) for c in chars]
        if quad and len(quad) == 4 and not vertical:
            chars = [_onto_line(c, quad) for c in chars]
        line_rect = tuple(v / px_per_pt for v in lbox)
        pos = 0
        for token in text.split():
            cs = chars[pos:pos + len(token)]
            pos += len(token)
            if cs:
                box = (min(c[0] for c in cs), min(c[1] for c in cs), max(c[2] for c in cs), max(c[3] for c in cs))
                rect = pymupdf.Rect(*(v / px_per_pt for v in box))
                if _EAST_ASIAN.search(canon(token)):
                    if rejected is not None:
                        rejected.append((token, rect))
                    continue
                token = _without_foreign_accents(_without_latex(token))
                if token:
                    out.append(Reading(token, rect, "P", float(score), line=line_rect, rot=90 if vertical else 0))
    return out


# --------------------------------------------------------------------------------------------
# Merging
# --------------------------------------------------------------------------------------------

def validity(text):
    """Credibility of a word: 1 = word from the dictionary, number (also with unit), unit, formula or
    paragraph sign, 0.5 = short identifier or abbreviation (cannot be checked), 0 = otherwise."""
    t = canon(text)
    if _MATH.match(t) or _ENUMERATION.match(t):
        return 1.0
    core = t.strip(PUNCT.replace("-", "")).rstrip("-")
    if not core:
        return 0.5
    if _NUMBER.match(core) or _POWER.match(core) or _UNIT_ONLY.match(core) or core in ("§", "§§") or lexicon.is_valid(core):
        return 1.0
    if _SHORT.match(core) or _ACRONYM.match(core):
        return 0.5
    return 0.0


def compact(texts):
    """Content without punctuation, spaces and case; the minus before a digit stays."""
    s = canon(" ".join(texts)).casefold()
    out = []
    for i, c in enumerate(s):
        if c.isspace() or (c in PUNCT and not (c == "-" and s[i + 1:i + 2].isdigit())):
            continue
        out.append(c)
    return "".join(out)


def _distance(a, b):
    """Edit distance (Levenshtein)."""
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
    """Connected groups of overlapping words from different sources (compared sorted by height)."""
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
            if a.source != b.source and _overlap(a, b) >= OVERLAP:
                parent[find(i)] = find(j)
    out = {}
    for i, w in enumerate(words):
        out.setdefault(find(i), []).append(w)
    return list(out.values())


def _apart(ws):
    """Are the words (in reading order) really apart, in different lines or with a distance of at least 0.4 line
    heights? ("21" "6,43" with 2 pt between them is one number, "1" "2" "3" below each other
    are three.)"""
    for a, b in zip(ws, ws[1:]):
        h = min(a.rect.height, b.rect.height)
        if min(a.rect.y1, b.rect.y1) - max(a.rect.y0, b.rect.y0) < 0.5 * h:
            continue
        if b.rect.x0 - a.rect.x1 < 0.4 * h:
            return False
    return True


def _gap(p, t):
    """Same content, the program splits more finely: if its parts really are apart (_apart; its word boxes are measured from the
    image, those of PaddleOCR only estimated from parts of words), PaddleOCR has glued words together across a gap or
    across columns ("Vorher/Nachher", "1990s-early-2000s", "Gesamt-wirtschaftlicher").
    Only horizontal lines, and not if a valid word would break into invalid pieces ("Altersvertei" "lung")."""
    if any(w.rot for w in p) or not _apart(t):
        return False
    return not (all(validity(w.text) == 1 for w in p) and any(validity(w.text) == 0 for w in t))


def _dictionary(text):
    """Word that is in the dictionary itself (at least three letters, not a compound)."""
    core = canon(text).strip(PUNCT)
    return len(core) >= 3 and core.replace("-", "").isalpha() and lexicon.in_dictionary(core)


_DIGIT_LOOKALIKE = str.maketrans("oOlI", "0011")
_GERMAN = set("äöüß")


def _subsequence(short, long):
    it = iter(long)
    return all(c in it for c in short)


def _strip_foreign_accents(s):
    """Remove accents other than ä/ö/ü/ß ("ş" -> "s", "ļ" -> "l")."""
    return "".join(c if c in _GERMAN else unicodedata.normalize("NFKD", c)[0] for c in s)


def _paddle_misread(cp, ct):
    """Typical reading errors of PaddleOCR on scans, even with high confidence: letter instead of a digit in a
    number ("8o.97o,82"), missing letters ("Krnkenversicherung"), foreign accents ("Laşerscanner")."""
    if any(c.isdigit() for c in ct) and cp.translate(_DIGIT_LOOKALIKE) == ct:
        return True
    if len(cp) < len(ct) and _subsequence(cp, ct):
        return True
    return _strip_foreign_accents(cp) == ct


def _mean(ws):
    return sum(validity(w.text) for w in ws) / len(ws)


def _opening_quotes(ws):
    return sum(w.text.count("„") for w in ws)


def valid_chars(ws):
    """Amount of valid text in a reading (characters, weighted by credibility)."""
    return sum(len(w.text) * validity(w.text) for w in ws)


def _split_glued(p, t, cp, ct):
    """A chain of numbers from PaddleOCR (one word) against numbers the program read separately: take the program's split,
    the rest of the chain (front/back) becomes a word of its own with the matching part of the box."""
    k = cp.find(ct)
    word = p[0]
    head, tail = cp[:k], cp[k + len(ct):]
    out = []
    r = word.rect
    if head:
        out.append(Reading(head, pymupdf.Rect(r.x0, r.y0, max(r.x0 + 1, t[0].rect.x0 - 1), r.y1), "P", word.score,
                          line=word.line, rot=word.rot, replaced=list(t)))
    out += t
    if tail:
        out.append(Reading(tail, pymupdf.Rect(min(r.x1 - 1, t[-1].rect.x1 + 1), r.y0, r.x1, r.y1), "P", word.score,
                          line=word.line, rot=word.rot, replaced=list(t)))
    return out


def decide(p, t):
    """Group with readings from both sources -> (choice "P" | "T" | [Reading, …], reason)"""
    cp, ct = compact(w.text for w in p), compact(w.text for w in t)
    score, conf = min(w.score for w in p), min(w.score for w in t)
    vp, vt = _mean(p), _mean(t)
    if cp == ct:                                     # 1. same content
        if len(p) == len(t):
            if conf >= MIN_CONF and _opening_quotes(t) > _opening_quotes(p):
                return "T", "same, quotation marks"
            return ("T", "same, more valid") if vt > vp and conf >= MIN_CONF else ("P", "same")
        fine, coarse = (t, p) if len(t) > len(p) else (p, t)
        if fine is p or conf >= MIN_CONF:
            if any(validity(w.text) == 0 for w in coarse) and all(validity(w.text) > 0 for w in fine):
                return ("T" if fine is t else "P"), "same, finer"
            if all(_NUMBER.match(canon(w.text).strip(PUNCT)) for w in coarse + fine) and (fine is p or _apart(fine)):
                return ("T" if fine is t else "P"), "numbers split"
            if fine is t and _gap(p, t):
                return "T", "gap"
        return ("T" if coarse is t else "P"), "same, coarser"
    if ct and ct in cp:                              # 2. PaddleOCR contains the reading of the program
        k = cp.find(ct)
        rest = [r for r in (cp[:k], cp[k + len(ct):]) if r]
        if len(p) == 1 and conf >= MIN_CONF and not _POWER.match(canon(p[0].text).strip(PUNCT)) and (
                (_GLUED_NUMBERS.match(canon(p[0].text).strip(PUNCT))
                 and all(_NUMBER.match(canon(w.text).strip(PUNCT)) for w in t))
                or (rest and all(_NUMERIC.match(r) for r in rest) and _JUNCTION.search(p[0].text))):
            return _split_glued(p, t, cp, ct), "number split off"
        if len(p) > len(t) or score >= CERTAIN_SCORE:
            return "P", "more complete"
        if len(p) == 1 and score >= UNSURE_SCORE and _IDENTIFIER.match(canon(p[0].text).strip(PUNCT)):
            return "P", "identifier"
    if cp and cp in ct and conf >= SUPERSET_CONF and len(t) > len(p):
        return "T", "more complete"                  # 2. the program contains the reading of PaddleOCR
    if _distance(cp, ct) <= max(1, len(cp) // 3):    # 3. almost the same
        if all(validity(w.text) == 1 for w in t) and any(validity(w.text) == 0 for w in p) and \
                _paddle_misread(cp, ct):
            return "T", "misread"
        dp, dt = all(_dictionary(w.text) for w in p), all(_dictionary(w.text) for w in t)
        if dt != dp:
            return ("T" if dt else "P"), "dictionary"
        if score >= CERTAIN_SCORE:
            return "P", "Paddle certain"
    if vt >= vp + MARGIN and conf >= SUPERSET_CONF and (len(ct) > SHORT_LENGTH or score < UNSURE_SCORE or not vp):  # 4.
        return "T", "more valid"
    if vp >= vt + MARGIN:
        return "P", "more valid"
    if score < UNSURE_SCORE and conf >= SURE_CONF:   # 5.
        return "T", "Paddle uncertain"
    return "P", "priority"


def _credible(w):
    """May a word of the program stay on a slide where PaddleOCR has read nothing? These are almost always strokes, arrows,
    symbols and hatching that Tesseract takes for characters (19 slides, 882 words: 8 correct against 26 wrong words
    and 45 mere punctuation marks and symbols). Longer words stay if they are valid or read with confidence,
    short ones only if they are read with confidence and by several variants."""
    n = sum(c.isalnum() for c in w.text)
    if n >= 3:
        return w.score >= SURE_CONF or validity(w.text) == 1
    return n > 0 and w.score >= SURE_CONF and w.support >= 3


def _ghost(w, ws):
    """Word of the program that is only a piece of another one at the same spot ("on" in "[gon]", "p" in "Zielpkt"): remains of
    another variant, which must not distort the comparison with PaddleOCR ("more complete")."""
    c = compact([w.text])
    return any(v is not w and _overlap(w, v) >= 0.7 and len(c) < len(compact([v.text])) and c in compact([v.text]) for v in ws)


def _reading(ws):
    """Group in reading order: vertically stacked words (tall, narrow box) from top to bottom."""
    tall = any(w.rect.height > 2 * w.rect.width for w in ws if w.source == "P")
    return sorted(ws, key=lambda w: (w.rect.y0, w.rect.x0) if tall else (w.rect.x0, w.rect.y0))


def merge_readings(p_words, t_words, record=None, seen=None):
    """Readings of PaddleOCR and of the program -> chosen readings. Chosen readings of PaddleOCR carry the program's readings of their
    group in .replaced (for reading direction and order). record: list to which every group with different readings is added as
    (PaddleOCR texts, program texts, choice, reason, PaddleOCR score, program confidence, program support).
    seen: rectangle (pt) that PaddleOCR has read on a slide; inside it, it counts that nothing was found at a
    spot (_credible); None: all words of the program stay."""
    out = []

    def checked(w):
        return seen is not None and p_words and seen.contains((w.rect.tl + w.rect.br) / 2)
    # (otherwise "34,973m = Bild" would no longer be the same as "34,973mBild")
    t_words = [w for w in t_words if any(c.isalnum() for c in w.text) or w.score >= SYMBOL_CONF or not checked(w)]
    for g in _groups(list(p_words) + list(t_words)):
        g = _reading(g)
        p = [w for w in g if w.source == "P"]
        t = [w for w in g if w.source == "T"]
        if p:
            t = [w for w in t if not _ghost(w, t)]
        if not p or not t:
            out += p or [w for w in t if not checked(w) or _credible(w)]
            continue
        choice, why = decide(p, t)
        if record is not None and compact(w.text for w in p) != compact(w.text for w in t):
            label = choice if isinstance(choice, str) else "P/T"
            record.append(([w.text for w in p], [w.text for w in t], label, why, min(w.score for w in p),
                              min(w.score for w in t), min(w.support for w in t)))
        if isinstance(choice, list):
            out += choice
        elif choice == "T":
            out += t
        else:
            for w in p:
                w.replaced = t
            out += p
    return out


# --------------------------------------------------------------------------------------------
# Formulas: PP-FormulaNet reads formula regions as LaTeX; readable text goes into the text layer
# --------------------------------------------------------------------------------------------

FORMULA_MODELS = ("PP-DocLayout_plus-L", "PP-FormulaNet_plus-L")   # as in paddle_reader.py
FORMULA_TIMEOUT = 900      # s per page for the formula recognition (~8 s per formula on a laptop without a graphics card)
FORMULA_RESERVE = 2.5 * 2 ** 30   # additional memory of the reader service with the formula models loaded
SCRIPT_RESERVE = 3 * 2 ** 30   # memory that OldScriptService has to find free (measured: at most 2.7 GB on the processor)
HW_RESERVE = 2 * 2 ** 30         # memory that HandwritingService has to find free in addition. It takes a little more (GLM-OCR 2.0 to 2.5 GB,
                                 # the layout model with PaddlePaddle 0.7 GB), PaddleOCR usually less than PADDLE_RESERVE in return

_SUPERSCRIPT = dict(zip("0123456789+-=()abcdefghijklmnoprstuvwxyz",
                 "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻ"))
_SUBSCRIPT = dict(zip("0123456789+-=()aehijklmnoprstuvx", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ"))
_GREEK = dict(alpha="α", beta="β", gamma="γ", delta="δ", epsilon="ϵ", varepsilon="ε", zeta="ζ", eta="η", theta="θ",
                   vartheta="ϑ", iota="ι", kappa="κ", lambda_="λ", mu="μ", nu="ν", xi="ξ", pi="π", varpi="ϖ", rho="ρ",
                   varrho="ϱ", sigma="σ", varsigma="ς", tau="τ", upsilon="υ", phi="ϕ", varphi="φ", chi="χ", psi="ψ",
                   omega="ω", Gamma="Γ", Delta="Δ", Theta="Θ", Lambda="Λ", Xi="Ξ", Pi="Π", Sigma="Σ", Upsilon="Υ", Phi="Φ",
                   Psi="Ψ", Omega="Ω")
_GREEK["lambda"] = _GREEK.pop("lambda_")
_CHARS = dict(cdot="·", times="×", div="÷", pm="±", mp="∓", ast="*", star="⋆", circ="∘", bullet="•", le="≤", leq="≤",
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
                centerdot="·", textdegree="°", lbrace="{", rbrace="}", dagger="†",
                # less common ones (2026-12-25: 331 of 1538 formulas from open data sets contain one of them or an equation number)
                lt="<", gt=">", colon=":", backslash="\\", lbrack="[", rbrack="]", llbracket="⟦", rrbracket="⟧", top="⊤", bot="⊥", lesssim="≲", gtrsim="≳",
                lessapprox="⪅", gtrapprox="⪆", nleq="≰", ngeq="≱", nless="≮", ngtr="≯", prec="≺", succ="≻", preceq="⪯", succeq="⪰", lessdot="⋖",
                gtrdot="⋗", lll="⋘", ggg="⋙", asymp="≍", doteq="≐", triangleq="≜", coloneqq="≔", thicksim="∼", approxeq="≊", varpropto="∝", models="⊨",
                vdash="⊢", dashv="⊣", oplus="⊕", ominus="⊖", otimes="⊗", oslash="⊘", odot="⊙", boxplus="⊞", boxminus="⊟", boxtimes="⊠", boxdot="⊡",
                uplus="⊎", sqcup="⊔", sqcap="⊓", bigcup="⋃", bigcap="⋂", bigsqcup="⊔", bigoplus="⊕", bigotimes="⊗", bigodot="⊙", biguplus="⊎",
                bigwedge="⋀", bigvee="⋁", coprod="∐", amalg="∐", iiint="∭", oiint="∯", subsetneq="⊊", supsetneq="⊋", nsubseteq="⊈", nsupseteq="⊉",
                sqsubset="⊏", sqsupset="⊐", sqsubseteq="⊑", sqsupseteq="⊒", nmid="∤", nparallel="∦", complement="∁", longleftrightarrow="↔",
                Longleftarrow="⇐", longmapsto="↦", hookrightarrow="↪", hookleftarrow="↩", twoheadrightarrow="↠", twoheadleftarrow="↞",
                rightharpoonup="⇀", leftharpoonup="↼", rightleftharpoons="⇌", rightleftarrows="⇄", leftrightarrows="⇆", rightsquigarrow="⇝",
                leadsto="⇝", updownarrow="↕", Uparrow="⇑", Downarrow="⇓", nearrow="↗", searrow="↘", swarrow="↙", nwarrow="↖",
                upharpoonright="↾", dotsc="…", dotso="…", hdots="…", dotsb="⋯", dotsm="⋯", dotsi="⋯", ddagger="‡", sharp="♯", flat="♭", natural="♮",
                sphericalangle="∢", bigcirc="○", Box="□", blacksquare="■", diamond="⋄", Diamond="◇", bigstar="★", triangledown="▽", bigtriangleup="△",
                bigtriangledown="▽", triangleleft="◁", triangleright="▷", wp="℘", imath="i", jmath="j", surd="√", S="§", pounds="£")
_CHARS["in"] = _CHARS.pop("in_")
FUNCTIONS = {"sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh", "coth", "log", "ln",
               "lg", "exp", "lim", "max", "min", "sup", "inf", "det", "dim", "ker", "gcd", "deg", "arg", "Pr"}
_BRACKETS = {"(": "(", ")": ")", "[": "[", "]": "]", "\\{": "{", "\\}": "}", "|": "|", ".": "", "\\|": "‖", "/": "/"}
_EMPTY = {"quad": " ", "qquad": " ", ",": " ", ";": " ", ":": " ", ">": " ", "!": "", " ": " ", "enspace": " ",
         "thinspace": " ", "medspace": " ", "thickspace": " ", "hfill": " ", "negthinspace": ""}   # "\," mainly before units
_WRAPPED = {"textcircled", "boxed", "fbox", "cancel", "bcancel", "xcancel", "mathop", "mathbin", "mathrel", "mathord",
             "underbrace", "overbrace", "mbox", "hbox", "textsf", "texttt", "textup", "textnormal", "mathnormal", "emph", "ensuremath", "smash"}
_WITHOUT = {"left", "right", "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr", "biggl", "biggr", "Biggl", "Biggr",
         "bigm", "Bigm", "biggm", "Biggm", "displaystyle", "textstyle", "scriptstyle", "limits", "nolimits", "middle", "nonumber", "notag", "hline",
         "cline", "phantom", "hphantom", "vphantom"}
_STYLE = {"text", "textrm", "textit", "textbf", "mathrm", "mathit", "mathbf", "mathsf", "mathtt", "boldsymbol", "bm",
            "mathcal", "mathscr", "mathfrak", "rm", "bf", "it"}
_DOUBLE = dict(zip("RNZQCPE", "ℝℕℤℚℂℙ𝔼"))
_ACCENT = {"vec": "\u20d7", "overrightarrow": "\u20d7", "overleftarrow": "\u20d6", "hat": "\u0302", "widehat": "\u0302",
           "tilde": "\u0303", "widetilde": "\u0303", "dot": "\u0307", "ddot": "\u0308", "dddot": "\u20db", "bar": "\u0304", "mathring": "\u030a",
           "check": "\u030c", "widecheck": "\u030c", "breve": "\u0306", "acute": "\u0301", "grave": "\u0300",
           "overline": "\u0305", "underline": "\u0332"}
_TOKEN = re.compile(r"\\[A-Za-z]+\*?|\\.|[{}^_&\[\]]|\s+|.", re.S)
_RELATION = "=<>≤≥≠≈≡∼→←↔⇒⇐⇔∈∉⊂⊆⊃⊇∝≃≅≲≳⪅⪆≺≻⪯⪰≍≐≜≔⊊⊋"
# Entries of a matrix stay without gaps ("2·2+(-2)·3"): the characters that _spacing puts spaces around are placeholders there (private
# plane 15) until afterwards; otherwise only a space like the one between the entries would separate them
# ("2·2 + (-2) · 3 2·5 + (-2) · 1")
_GUARD = {ord(c): 0xF0000 + ord(c) for c in _RELATION + "+-,;·×"}
_UNGUARD = {v: k for k, v in _GUARD.items()}
_MATRIX_BRACKET = {"pmatrix": "()", "bmatrix": "[]", "Bmatrix": "{}", "vmatrix": "||", "Vmatrix": "‖‖"}


class _Latex:
    """Small LaTeX reader for the output of PP-FormulaNet and GLM-OCR -> readable text (lines)."""

    def __init__(self, latex):
        self.t = [t for t in _TOKEN.findall(latex)]
        self.i = 0

    def end(self):
        return self.i >= len(self.t)

    def take(self):
        t = self.t[self.i]
        self.i += 1
        return t

    def squeeze(self):
        while not self.end() and self.t[self.i].isspace():
            self.i += 1

    def argument(self, raw=False):
        """An argument: {group} or a single character/command."""
        self.squeeze()
        if self.end():
            return ""
        if self.t[self.i] == "{":
            self.i += 1
            return self.sequence("}", raw)
        t = self.take()
        return t if raw or not t.startswith("\\") else self.command(t)

    def optional(self):
        """[...] right after a command (index of a root) or None."""
        self.squeeze()
        if not self.end() and self.t[self.i] == "[":
            self.i += 1
            return self.sequence("]")
        return None

    def sequence(self, until=None, raw=False):
        out, word, bare = [], False, False          # word: the last thing was a word (\\mathrm{Meter}, \\sin); bare: a superscript or subscript
                                                         # without anything before it ("⁴₂He")

        def add(x, is_word=False):
            """Words do not stick to what is next to them ("5823900 Meter", "2 sin x")"""
            nonlocal word, bare
            if x and not raw and not bare and (is_word and out and out[-1][-1:].isalnum() or word and x[0].isalnum()):
                out.append(" ")
            if x:
                out.append(x)
                word, bare = is_word, False
        while not self.end():
            t = self.t[self.i]
            if t == until:
                self.i += 1
                break
            if until is None and t in ("}", "]"):          # surplus bracket: skip it
                self.i += 1
                continue
            self.i += 1
            if t.isspace():
                if raw:
                    out.append(" ")
                continue
            if t == "{":
                add(self.sequence("}", raw))
            elif t in "^_":
                bare = bare or not "".join(out[-1:]).strip()
                out.append((_superscript if t == "^" else _subscript)(self.argument()))
                word = len(out[-1]) > 4 and out[-1][0] == "_" and _word(out[-1][1:])        # "sin²φ", but "x_reell λ"
            elif t == "&":
                out.append(" ")
            elif t == "\\\\":
                out.append("\n")
            elif t.startswith("\\"):
                x = self.command(t)
                add(x, t[1:].rstrip("*") in _STYLE | FUNCTIONS and _word(x))
            elif t == "'":
                out.append("'" if raw else "′")
            elif t == "~":                              # fixed space
                out.append(" ")
            else:
                add(t)
        return "".join(out)

    def command(self, t):
        name = t[1:].rstrip("*")
        if name in _WITHOUT:
            if name in ("left", "right", "middle") or name.startswith(("big", "Big")):
                self.squeeze()
                if not self.end():
                    k = self.take()
                    return _BRACKETS.get(k, _CHARS.get(k[1:], k) if k.startswith("\\") else k)
            if name.endswith("phantom"):
                self.argument()
            return ""
        if name in ("frac", "dfrac", "tfrac", "cfrac"):
            return _fraction(self.argument(), self.argument())
        if name in ("binom", "dbinom", "tbinom"):
            return f"({self.argument()}; {self.argument()})"
        if name == "sqrt":
            n = self.optional()
            x = _bracket(self.argument())
            return ("∛" if n == "3" else "∜" if n == "4" else (_superscript(n) if n else "") + "√") + x
        if name in _STYLE:
            return self.argument(raw=name.startswith("text"))
        if name == "operatorname":
            return self.argument(raw=True) + " "
        if name == "mathbb":
            x = self.argument()
            return "".join(_DOUBLE.get(c, c) for c in x)
        if name in _ACCENT:
            x = self.argument()
            if not x:
                return ""
            if name in ("overline", "underline") and len(x) > 1:
                return "".join(c + _ACCENT[name] for c in x)
            return unicodedata.normalize("NFC", x + _ACCENT[name])      # \ddot{u} -> ü
        if name == "begin":
            j = self.i - 2                              # the character before begin (also after left)
            while j >= 0 and self.t[j].isspace():
                j -= 1
            enclosed = j >= 0 and self.t[j] in ("(", "[", "|", "\\|", "\\lbrack")
            return self.environment(self.argument(raw=True), enclosed)
        if name == "end":
            self.argument(raw=True)
            return ""
        if name in _GREEK:
            return _GREEK[name]
        if name in _CHARS:
            return _CHARS[name]
        if name in FUNCTIONS:
            return name + " "
        if name in _EMPTY or t in ("\\,", "\\;", "\\:", "\\>", "\\!", "\\ "):
            return _EMPTY.get(name, _EMPTY.get(t[1:], ""))
        if t in ('\\"', "\\'", "\\`"):                    # \"u, \"{u}: ü
            return unicodedata.normalize("NFC", self.argument() + {'"': "\u0308", "'": "\u0301", "`": "\u0300"}[t[1]])
        if name == "ss":
            return "ß"
        if len(t) == 2 and not t[1].isalpha():            # \{ \} \% \$ \# \_ \&
            return "‖" if t == "\\|" else t[1]
        if name.startswith("up") and name[2:] in _GREEK:       # \upmu (upgreek): upright
            return _GREEK[name[2:]]
        if name in _WRAPPED:
            x = self.argument(raw=name in ("mbox", "hbox"))
            return f" ({x}) " if name == "textcircled" else x
        if name in ("overset", "underset", "stackrel"):  # \overset{!}{=}: the character below
            self.argument()
            return self.argument()
        if name == "tag":                                # number of the equation: it is printed next to it
            x = self.argument(raw=True).strip()
            return f"  {x if x.startswith('(') else f'({x})'}" if x else ""
        if name in ("hspace", "vspace", "color", "label"):
            self.argument(raw=True)
            return " " if name == "hspace" else ""
        if name in ("mod", "bmod", "pmod"):
            return f" (mod {self.argument().strip()})" if name == "pmod" else " mod "
        if name in ("limsup", "liminf"):
            return f"lim {name[3:]} "
        if name == "substack":
            return _one_line(self.argument())
        if name == "textcolor":
            self.argument(raw=True)
            return self.argument()
        if name == "not":
            x = self.argument()
            return {"=": "≠", "∈": "∉", "⊂": "⊄", "≡": "≢", "<": "≮", ">": "≯"}.get(x, x)
        if name in ("xrightarrow", "xleftarrow"):
            self.optional()
            self.argument()
            return "→" if name == "xrightarrow" else "←"
        return ""                                       # unknown: the name does not belong in the text

    def environment(self, name, enclosed=False):
        """\\begin{name} … \\end{name}: matrices as (a b; c d), formulas with several lines as lines of their own. A matrix is what has brackets of
        its own (pmatrix …) or stands in brackets ("\\left(\\begin{array}{c}1\\\\2\\end{array}\\right)" -> "(1; 2)", before that
        "((1; 2))"); an array without brackets means lines below each other (this is how PP-FormulaNet writes calculations with several lines,
        before that "(P(X ≤ 3) = …; = 0,65)")."""
        if name in ("array", "tabular"):
            self.argument(raw=True)                     # column specification {cc}
        content = []
        depth = 1
        while not self.end():
            t = self.take()
            if t == "\\begin":
                depth += 1
            elif t == "\\end":
                depth -= 1
                if depth == 0:
                    self.argument(raw=True)
                    break
            content.append(t)
        if name in _MATRIX_BRACKET or name in ("matrix", "smallmatrix") or enclosed and name != "cases":
            opening, closing = _MATRIX_BRACKET.get(name, "  ")
            rows, row, entry, depth = [], [], [], 0
            for t in content + ["\\\\"]:                  # lines at \\\\, entries at & (not in {…} or inner environments)
                if t in ("{", "\\begin"):
                    depth += 1
                elif t in ("}", "\\end"):
                    depth -= 1
                if depth == 0 and t in ("&", "\\\\"):
                    row.append(entry)
                    entry = []
                    if t == "\\\\":
                        rows.append(row)
                        row = []
                    continue
                entry.append(t)
            out = []
            for row in rows:
                texts = []
                for e in row:
                    inside = _Latex("")
                    inside.t = e
                    x = " ".join(inside.sequence().split())
                    if x:
                        texts.append(x.translate(_GUARD))
                if texts:
                    out.append(" ".join(texts))
            return opening.strip() + "; ".join(out) + closing.strip()
        inside = _Latex("")
        inside.t = content
        lines = [z.strip() for z in inside.sequence().split("\n")]
        lines = [" ".join(z.split()) for z in lines if z.strip()]
        if name == "cases":
            return "{ " + "; ".join(lines)
        return "\n".join(lines)


def _one_line(x):
    """Conditions below each other under a sum sign (\\substack, array) would tear the formula apart"""
    return ", ".join(z.strip() for z in x.split("\n") if z.strip())


def _superscript(x):
    x = _one_line(x)
    if x.startswith("′"):                               # e^{\prime 2} = e′²
        rest = x.lstrip("′")
        return x[:len(x) - len(rest)] + _superscript(rest)
    if x in ("∘", "o", "°"):
        return "°"
    y = x.replace(" ", "")
    if y and all(c in _SUPERSCRIPT for c in y):
        return "".join(_SUPERSCRIPT[c] for c in y)
    return "^" + _bracket(x) if x else ""


def _subscript(x):
    x = _one_line(x)
    y = x.replace(" ", "")
    if y and all(c in _SUBSCRIPT for c in y) and not (len(y) > 3 and _word(y)):        # (nobody finds "ᵣₑₑₗₗ" when searching for "reell")
        return "".join(_SUBSCRIPT[c] for c in y)
    if y.isalnum():                                     # "Y_P1" instead of "Y_(P1)"
        return "_" + y
    return "_" + _bracket(x) if x else ""


_EXTRA = "′°̀-ͯ⃐-⃿⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱᵃ-ᶻʰʲˡˢˣʸ₀-₎ₐ-ₜᵢ-ᵥ"
_TERM = re.compile(rf"(?:\d+(?:[.,]\d+)?|[A-Za-zα-ωΑ-Ω∞]|[√∛∜]\d+)[{_EXTRA}]*")


def _word(x):
    """A word made of letters ("Grün", "NIR"), without superscripts and subscripts."""
    x = x.strip()
    return len(x) > 1 and all(unicodedata.category(c) in ("Lu", "Ll", "Lt", "Lo") for c in x)


def _bracket(x, word=False):
    """x without brackets if it is a single term (number, letter with superscript/subscript and accent, already in
    brackets; with word also a word such as "Grün"), otherwise in brackets: "√29", "(14x³y²)"."""
    x = x.strip()
    if len(x) < 2 or _TERM.fullmatch(x) or (word and _word(x)):
        return x
    if x[0] in "([{|" and _encloses(x):
        return x
    return f"({x})"


def _encloses(x):
    """Does the first bracket enclose the whole expression?"""
    pairs = {"(": ")", "[": "]", "{": "}", "|": "|"}
    closing, depth = pairs[x[0]], 0
    for k, c in enumerate(x):
        if c == x[0] and (x[0] != "|" or k == 0):
            depth += 1
        elif c == closing:
            depth -= 1
            if depth == 0:
                return k == len(x) - 1
    return False


def _fraction(a, b):
    """"n/2", "5/(-3)", but "(370 + 370) / 2" and "Grün / Rot": numerator and denominator with a calculation or as a word stay
    words of their own."""
    wide = any(_CALCULATION.search(x) or _word(x) for x in (a, b))
    a, b = _bracket(a, word=True), _bracket(b, word=True)
    return f"{a} / {b}" if wide else f"{a}/{b}"


_FUNCTION_GAP = re.compile(r"\b(" + "|".join(sorted(FUNCTIONS, key=len, reverse=True)) + r") (?=[_^⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺ⁿ₀-₉ₐ-ₜ])")


def _spacing(z):
    """Spaces around comparison signs and between summands, after comma and semicolon (not in a decimal comma), around
    multiplication dots next to brackets: "√(5² + 2²) = √29", "α = 6367000.0 m, β = …", "((Rot − Grün) > 0) · ((MIR − NIR) > 0)"."""
    z = _FUNCTION_GAP.sub(r"\1", z)                 # "log_y(x)", "cos⁻¹(…)" without a gap
    out = []
    for k, c in enumerate(z):
        before = "".join(out).rstrip()
        after = z[k + 1:k + 2]
        if c in _RELATION:
            out.append(f" {c} ")
        elif c in "+-" and before and (before[-1].isalnum() or before[-1] in ")]}|′°⃗" or "\u2070" <= before[-1] <= "\u209f"
                                    or before[-1] in "¹²³ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻ*⊤♯†" or unicodedata.combining(before[-1])):
            out.append(f" {c} ")
        elif c in ",;" and after and not (before[-1:].isdigit() and after.isdigit()):
            out.append(c + " ")
        elif c in "·×" and before and (before[-1] in ")]}|" or after in "([{|"):
            out.append(f" {c} ")
        else:
            out.append(c)
    return " ".join("".join(out).split())


# Label of an exercise at the start or after a bracket: PP-FormulaNet writes it onto the formula without a gap ("d)√(7x + 11)",
# "(14x³y²)c)(x - y)" where the layout detection took two exercises for one formula). As a word of its own it lies on the
# label of the old reading, with the formula next to it
_LABEL_IN_FORMULA = re.compile(r"(^|\))(\(?[a-h]\))(?=[(\w√∫|])")


def _free_labels(z):
    return " ".join(_LABEL_IN_FORMULA.sub(lambda m: m.group(1) + " " + m.group(2) + " ", z).split())


# Number set after "∈": in handwriting PP-FormulaNet often reads the double-struck R as R ("a⃗, b⃗ ∈ Rⁿ")
_NUMBER_SET = re.compile(r"([∈∉⊂⊆⊄]\s*)([NZQRC])(?![A-Za-z0-9_(\u2080-\u209c])")


def formula_text(latex):
    """LaTeX from PP-FormulaNet or GLM-OCR -> readable lines, e.g. "\\sqrt{5^{2}+2^{2}}=\\sqrt{29}" -> ["√(5² + 2²) = √29"]."""
    try:
        raw = _Latex(latex).sequence()
    except (IndexError, RecursionError, KeyError):
        return []
    return [z for z in (_NUMBER_SET.sub(lambda m: m.group(1) + _DOUBLE[m.group(2)],
                                           _free_labels(unicodedata.normalize("NFC", _spacing(z).translate(_UNGUARD))))
                        for z in raw.split("\n")) if z]


def vl_table(text):
    """Table as the handwriting models write it (HTML, Markdown with "|" or simply line by line) -> [line, …], the cells one after the other"""
    if "<t" in text:
        lines = [" ".join(re.findall(r"<t[dh][^>]*>(.*?)(?=</?t[dhr]|</table|$)", z, re.S)) for z in re.split(r"<tr[^>]*>", text)[1:]]
        text = "\n".join(html.unescape(re.sub(r"<[^>]+>", " ", z)).replace("\n", " ") for z in lines)
    lines = [z for z in text.splitlines() if not re.fullmatch(r"[\s|:\-–—=+]*", z)]
    return [w for z in lines if (w := " ".join(_without_latex(x) for zz in vl_lines(z.replace("|", "  ")) for x in zz.split()))]


def vl_lines(text):
    """Text of a block from PaddleOCR-VL (Markdown; formulas in LaTeX between $ or $$; tables in HTML) -> lines of
    readable text, formulas via formula_text as with PP-FormulaNet."""
    t = re.sub(r"^\s*```\w*\n|\n```\s*$", "", text or "")   # Qwen: code block around the answer, formulas in \(…\) and \[…\]
    t = re.sub(r"\\\((.+?)\\\)", lambda m: f"${m.group(1)}$", t, flags=re.S)
    t = re.sub(r"\\\[(.+?)\\\]", lambda m: f"$${m.group(1)}$$", t, flags=re.S)
    t = re.sub(r"</t[dh]>", " ", t)
    t = re.sub(r"</tr>|<br\s*/?>", "\n", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"\$\$(.+?)\$\$", lambda m: "\n" + "\n".join(formula_text(m.group(1))) + "\n", t, flags=re.S)
    t = re.sub(r"\$(.+?)\$", lambda m: " " + " ".join(formula_text(m.group(1))) + " ", t, flags=re.S)
    t = re.sub(r"[$#*|`]", " ", t)                     # Markdown characters (heading, emphasis, table, code)
    return [" ".join(z.split()) for z in t.split("\n") if z.split()]


_STRUCTURE = re.compile(r"\\(?:[dtc]?frac|sqrt|sum|prod|i*int|oint|lim|begin|[dt]?binom|vec|overrightarrow|overleftarrow|bar|"
                       r"overline|underline|hat|widehat|tilde|widetilde|dot|overset|underset|stackrel|over|choose)(?![A-Za-z])"
                       r"|[_^](?!\s*\{?\s*\\(?:circ|prime)\b)")


def formula_flat(latex):
    """A formula that does not build up in height: no fraction, root, superscript/subscript (except degree and prime), sum,
    matrix or accent (umlauts do not count). The line reader reads such a one just as well, mostly with more reliable digits."""
    return not _STRUCTURE.search(latex)


FORMULA_SURE = 0.6       # regions detected with less confidence only if something is calculated or compared in them
_CALCULATION = re.compile(r"(?:[^\W_]|[)\]}|′°⁰-⁹ⁿ₀-₉\u0300-\u036f\u20d0-\u20ff]) ?[=<>≤≥≠≈≡∼→⇒⇔∈+\-−·×÷/±] ?"
                       r"(?:[^\W_]|[(\[{|√∛∜∑∏∫-])")


_GOES_ON = re.compile(r"[=≤≥≈≡⇒⇔] ?[\w(\[{|√∛∜∑∏∫−-]")


def _calculation(lines):
    """A character between two terms ("a = b", "x + 1", "n/2"), not just one term, a list or a character; or a calculation that goes on ("= α(β³)")."""
    return any(_CALCULATION.search(z) or _GOES_ON.match(z) for z in lines)


_SPELLED = re.compile(r"(\\(?:text\w*|mathrm|mbox|operatorname\*?))\s?\{([^{}\\]*)\}")


def whole_words(latex):
    """PP-FormulaNet and GLM-OCR write words in a formula letter by letter ("\\text{f a l l s}", "\\mathrm{i f~}"; "~" is a gap between words): put them together"""
    def joined(x):
        parts = x.split()
        spelled = len(parts) > 1 and sum(len(p) == 1 for p in parts) >= 0.6 * len(parts) and not re.search("[=<>+]", x)
        return "".join(parts) if spelled else x
    return _SPELLED.sub(lambda m: m.group(1) + "{" + "~".join(joined(x) for x in m.group(2).split("~")) + "}", latex)


_NOT_CALCULATING = _STYLE | _WRAPPED | _WITHOUT | set(_ACCENT) | set(_EMPTY) | {"operatorname", "mathbb", "ldots", "dots", "cdots", "prime", "circ", "tag"}


def text_not_formula(latex):
    """Did the layout detection take text for a formula? PP-FormulaNet then reads it as single letters
    ("D e f i n i t i o n", "W_{a}l_{v}s c l_{n}…")."""
    latex = re.sub(r"\\begin\s*\{array\}\s*\{[^{}]*\}", " ", latex)        # columns: "{c c c c c}"
    rest = re.sub(r"\\[A-Za-z]+", " ", latex)
    single = re.findall(r"(?<![A-Za-z])[A-Za-z](?![A-Za-z])", rest)
    words = re.findall(r"[A-Za-z]{2,}", rest)
    if re.search(r"(?:(?<![A-Za-z\\])[A-Za-z]\s+){4,}[A-Za-z](?![A-Za-z])", latex):
        return True
    # signs that calculate: also all commands except those for the typeface, accents, brackets and gaps
    signs = len(re.findall(r"[=<>+\-|]", latex)) + sum(c not in _NOT_CALCULATING for c in re.findall(r"\\([A-Za-z]+)", latex))
    if len(single) >= 10 and signs <= 1 and not words and not re.search(r"[(_^]", latex):
        return True
    # letters as subscripts without such a sign ("W_{a}l_{v}s c l_{n} … p_{f a d}"): text taken apart
    return not signs and len(re.findall(r"[A-Za-z]_\{?[a-z][a-z ]*\}?", latex)) >= 4


# PP-FormulaNet sometimes gets into a loop and repeats a piece up to the length limit ("{a⃗·a⃗ = |a⃗|² · … ·
# a⃗·a⃗·a⃗·a⃗·…" instead of "a·a = |a|² …"): such readings are dropped.
_LOOP = re.compile(r"(.{2,20}?)\1{7,}", re.S)


def formula_loop(latex):
    return bool(_LOOP.search("".join(latex.split())))


def choose_formulas(formulas):
    """Formula regions (LaTeX, score, box) without duplicates: a region that contains others (a group of formulas)
    gives way to the single ones; if two largely overlap, the one with the higher score stays. Text that the detection took for a
    formula is dropped, and so are regions detected with little confidence without a calculation (table cells such as "x₅₃", lists such as
    "Y_P1, X_P1": the line reader reads those just as well, PP-FormulaNet guesses)."""
    def contains(a, b):
        mx, my = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        return a[0] <= mx <= a[2] and a[1] <= my <= a[3]
    formulas = [(whole_words(f[0]), *f[1:]) for f in formulas]
    good = [f for f in formulas if f[0].strip() and not text_not_formula(f[0]) and not formula_loop(f[0])
           and (f[1] >= FORMULA_SURE or _calculation(formula_text(f[0])))]
    out = []
    for f in good:
        inside = [g for g in good if g is not f and contains(f[2], g[2]) and
                 (g[2][2] - g[2][0]) * (g[2][3] - g[2][1]) < 0.8 * (f[2][2] - f[2][0]) * (f[2][3] - f[2][1])]
        if inside:
            continue
        same = [g for g in good if g is not f and contains(f[2], g[2]) and contains(g[2], f[2])]
        if any(g[1] > f[1] or (g[1] == f[1] and good.index(g) < good.index(f)) for g in same):
            continue
        out.append(f)
    return out


# --------------------------------------------------------------------------------------------
# Reader services
# --------------------------------------------------------------------------------------------

def paddle_python():
    """python.exe of an environment with PaddleOCR, or None."""
    env = os.environ.get("PDF_OCR_PADDLE")
    candidates = [Path(env)] if env else []
    candidates += [HERE / "paddle" / "Scripts" / "python.exe", HERE / "paddle" / "python.exe"]
    return next((c for c in candidates if c.is_file()), None)


ONNX_PARTS = ("onnxruntime", "PP-OCRv6_medium_det", "PP-OCRv6_medium_rec", "PP-DocLayout_plus-L")


def onnx():
    """[folder, device] if the models of PaddleOCR are there for ONNX Runtime ("onnx" in the folder "paddle", modules.py) and the trial during setup has
    chosen what they calculate on (geraet.json: "dml", the graphics unit through DirectML, or "cpu"), otherwise []"""
    folder = Path(os.environ.get("PDF_OCR_ONNX") or HERE / "paddle" / "onnx")
    try:
        device = json.loads((folder / "geraet.json").read_text(encoding="utf-8"))["geraet"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [str(folder), device] if device in ("dml", "cpu") and all((folder / p).is_dir() for p in ONNX_PARTS) else []


def _reader_script():
    for c in (HERE / "paddle_reader.py", HERE / "source" / "paddle_reader.py"):
        if c.is_file():
            return c
    return None


def vl_python():
    """python.exe of an environment with PaddleOCR-VL (PaddlePaddle for the graphics card, paddleocr[doc-parser]), or None."""
    env = os.environ.get("PDF_OCR_VL_PYTHON")
    candidates = [Path(env)] if env else []
    candidates += [HERE / "paddle_gpu" / "Scripts" / "python.exe", HERE / "paddle_gpu" / "python.exe"]
    return next((c for c in candidates if c.is_file()), None)


def _vl_script():
    for c in (HERE / "vl_reader.py", HERE / "source" / "vl_reader.py"):
        if c.is_file():
            return c
    return None


def hw_folder():
    """Folder with the handwriting model for the processor (hw_reader.py), or None: "handschrift" next to the program or PDF_OCR_HW"""
    folder = Path(os.environ.get("PDF_OCR_HW") or HERE / "handschrift")
    there = (folder / "llama-server.exe").is_file() and (folder / "layout").is_dir() and len(list(folder.glob("*.gguf"))) >= 2
    return folder if there and paddle_python() is not None and _hw_script() is not None else None


def _hw_script():
    return next((c for c in (HERE / "hw_reader.py", HERE / "source" / "hw_reader.py") if c.is_file()), None)


def old_script_folder():
    """Folder with the model for old German handwriting (Kurrent, Sütterlin; OldScriptService), or None: "kurrent" next to the program or PDF_OCR_KURRENT"""
    folder = Path(os.environ.get("PDF_OCR_KURRENT") or HERE / "kurrent")
    return folder if (folder / "llama-server.exe").is_file() and len(list(folder.glob("*.gguf"))) >= 2 and available() else None


def vl_available():
    """Can PaddleOCR-VL read along (environment and reader service there)? Whether the graphics card can carry it only shows at the start."""
    return vl_python() is not None and _vl_script() is not None


def _vl_models():
    """Folder with the models of PaddleOCR-VL, or None (then the PaddleX cache in the user profile): "modelle" in the environment
    "paddle_gpu", laid out like the PaddleX cache (official_models/<model>)."""
    environment = _vl_environment()
    if environment is None:
        return None
    folder = environment / "modelle"
    return folder if (folder / "official_models").is_dir() else None


def _vl_environment():
    """Folder of the Python environment of PaddleOCR-VL ("paddle_gpu"), or None"""
    python = vl_python()
    if python is None:
        return None
    return python.parent.parent if python.parent.name.lower() == "scripts" else python.parent


def qwen():
    """(llama-server, model, vision part) of Qwen3.5-9B, which reads handwriting instead of PaddleOCR-VL (vl_reader.py --qwen), or
    None: the folder "qwen" in the environment "paddle_gpu" with llama.cpp and the two GGUF files, otherwise the folder from the
    environment variable PDF_OCR_QWEN ("off": PaddleOCR-VL reads)."""
    env = os.environ.get("PDF_OCR_QWEN")
    environment = _vl_environment()
    if env == "off" or not (env or environment):
        return None
    folder = Path(env) if env else environment / "qwen"
    server = folder / "llama-server.exe"
    vision_part = next(iter(sorted(folder.glob("mmproj*.gguf"))), None)
    model = next((p for p in sorted(folder.glob("*.gguf")) if p != vision_part), None)
    return (server, model, vision_part) if server.is_file() and model and vision_part else None


def has_paddle_vl():
    """Is the large model of PaddleOCR-VL on the disk? Whoever sets up Qwen does not need it; without this check PaddleX would
    download it (1.8 GB) without asking when falling back to PaddleOCR-VL."""
    folder = _vl_models() or Path.home() / ".paddlex"
    return any((folder / "official_models").glob("PaddleOCR-VL-*"))


def has_nvidia():
    """Does the computer have an NVIDIA graphics card with a driver on which Qwen fits (9 GB)? Otherwise the program offers GLM-OCR. Like HatNvidia in installer.iss"""
    system = Path(os.environ.get("SystemRoot") or "C:/Windows") / "System32" / "nvidia-smi.exe"
    if not (system.is_file() or shutil.which("nvidia-smi")):
        return False
    memory = _nvidia_memory()
    return not memory or max(memory) >= 9 * 2 ** 30


def _nvidia_memory():
    """Memory of the NVIDIA graphics cards in bytes, from the registry: on laptops, asking nvidia-smi first wakes up the card and takes time"""
    out = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}") as maps:
            for i in range(winreg.QueryInfoKey(maps)[0]):
                try:
                    with winreg.OpenKey(maps, winreg.EnumKey(maps, i)) as k:
                        if winreg.QueryValueEx(k, "ProviderName")[0] == "NVIDIA":
                            out.append(int(winreg.QueryValueEx(k, "HardwareInformation.qwMemorySize")[0]))
                except (OSError, ValueError, TypeError):
                    pass
    except (OSError, ImportError):
        pass
    return out


QWEN_MEMORY = 8 * 2 ** 30        # graphics memory of Qwen with four blocks at the same time


def graphics_free():
    """Free memory of the NVIDIA graphics card in bytes (of the one with the most), or None"""
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW)
        return max(int(z) for z in r.stdout.split()) * 2 ** 20
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _models():
    """Folder with bundled PaddleOCR models, or None: "modelle" next to the python.exe of the PaddleOCR environment, laid out
    like the PaddleX cache in the user profile (official_models\\<model>). This is how build_portable.py bundles them."""
    python = paddle_python()
    folder = python.parent / "modelle" if python else None
    return folder if folder is not None and (folder / "official_models").is_dir() else None


def available():
    """Can PaddleOCR run? -> (True, "") or (False, reason)"""
    if paddle_python() is None:
        return False, T("PaddleOCR is missing (folder “paddle” next to the program).")
    if _reader_script() is None:
        return False, T("File missing: {path}", path="paddle_reader.py")
    return True, ""


def glm_available():
    """Does GLM-OCR read the handwriting, and the formulas along with it (HandwritingService)? With PaddlePaddle for the graphics card, Qwen reads the
    handwriting and GLM-OCR only the formulas (FormulaServiceGLM)."""
    return hw_folder() is not None and not vl_available()


def formulas_available():
    """Can formulas be read, by GLM-OCR or by PP-FormulaNet?"""
    return hw_folder() is not None or formula_models()


def formula_models():
    """Are the models of PP-FormulaNet there (bundled or in the PaddleX cache of the computer)?"""
    memory = _models()
    if memory is None:
        memory = Path(os.environ.get("PADDLE_PDX_CACHE_HOME") or Path.home() / ".paddlex")
    return all((memory / "official_models" / m).is_dir() for m in FORMULA_MODELS)


def _paddle_threads(services=1):
    return max(2, (os.cpu_count() or 4) * 3 // 4 // services)


def _process_memory(proc):
    """Memory (working set) that a running process uses, in bytes; 0 if it is not running or this cannot be
    determined (not Windows)."""
    if sys.platform != "win32" or proc is None or proc.poll() is not None:
        return 0
    return _working_set(proc.pid)


def _working_set(pid):
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)    # own instance: its signatures only apply here
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.K32GetProcessMemoryInfo.argtypes = (wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k32.OpenProcess(0x1000 | 0x0010, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ
    if not h:
        return 0
    try:
        z = Counters()
        z.cb = ctypes.sizeof(z)
        return z.WorkingSetSize if k32.K32GetProcessMemoryInfo(h, ctypes.byref(z), z.cb) else 0
    finally:
        k32.CloseHandle(h)


def search_parts(rgb):
    """The two parts of an upright page image, each with at most SEARCH_AREA pixels, in which PaddleOCR looks for the lines: [[top, bottom, from, to], …] in rows, the
    lines between from and to count; None if there is no row without ink where they meet. Both have the same size, because DirectML prepares its steps for every
    size anew; for the same reason not for slides, which are seldom empty in the middle and lose nothing in a smaller image."""
    height, width = rgb.shape[:2]
    most = SEARCH_AREA // (max(1, round(width / 32)) * 32) // 32 * 32 + 15          # (PaddleOCR rounds both sides to multiples of 32)
    if width > height or not most < height <= 2 * most - 24:
        return None
    rows = rgb[height - most + 4:most - 4].min(axis=2).astype(np.int16)             # where the parts overlap
    empty = (np.abs(rows - np.median(rows, axis=1, keepdims=True)) > 50).mean(axis=1) <= 0.002
    runs = np.flatnonzero(np.convolve(empty, np.ones(3), "valid") == 3)            # (three empty rows, one below the other)
    if not len(runs):
        return None
    cut = height - most + 5 + int(runs[np.abs(runs - len(rows) / 2).argmin()])
    return [[0, most, 0, cut], [height - most, height, cut, height]]


class PaddleService:
    """A PaddleOCR process. Requests run one after the other (PaddleOCR uses several cores by itself); a page that is not
    finished in time or crashes the service is taken over without PaddleOCR, and the service then continues without
    oneDNN. After MAX_FAILURES failures the run continues without PaddleOCR."""
    DOES_NOT_START = "Note: PaddleOCR does not start ({error}). Reading without PaddleOCR."

    def __init__(self, log=print):
        self.log = log
        self.lock = threading.Lock()
        self.proc = None
        self.answers = None
        self.failures = 0
        self.tmp = Path(tempfile.mkdtemp(prefix="pdf-ocr-paddle-"))
        self.pages = 0
        self.started_ahead = False
        self.threads = _paddle_threads()
        self.onnx, self.without_onnx, self.tried = [], False, None         # reads with ONNX Runtime ([folder, device], see onnx); that has failed; see trial
        self.formulas_off = False                         # after an error of the formula recognition: only lines from then on
        self.where = "cpu"                                # where the service calculates (for the display)
        self.graphics = None                              # services on the graphics card: shared lock (Readers)
        self.small = False                                # graphics unit, little memory: looks for the lines in smaller images (SEARCH_AREA)

    @classmethod
    def trial(cls, folder, cancelled=lambda: False):
        """During setup: read a sample page with ONNX Runtime on the processor and on the graphics unit (DirectML). If the graphics unit reads the same and is
        clearly faster, it reads from now on. geraet.json: "dml", "cpu", or "" if neither works here; then PaddlePaddle goes on reading"""
        page = np.full((2339, 1654, 3), 255, np.uint8)
        for n in range(40):
            cv2.putText(page, f"Zeile {n + 1}: Der Mieter zahlt {100 + 7 * n},50 Euro im Voraus.", (120, 140 + 52 * n), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (20, 20, 20), 2, cv2.LINE_AA)

        def sample(device):
            """-> (text of the page, seconds); the text is empty if it does not work"""
            d = cls(lambda m: None)
            d.tried = [str(folder), device]
            try:
                d.read(page)                                # (the first page takes longer: DirectML compiles its calculation steps)
                began = time.perf_counter()
                lines = d.read(page)
                return "" if d.without_onnx or not lines else "".join(c for z in lines for c in z[0].lower() if c.isalnum()), time.perf_counter() - began
            finally:
                d.close()
        text, seconds = sample("cpu")
        there, seconds_there = ("", 0.0) if cancelled() else sample("dml")
        good = [device for device, t in (("dml", there), ("cpu", text)) if "mieterzahlt" in t]
        if good[:2] == ["dml", "cpu"] and (difflib.SequenceMatcher(None, there, text, False).ratio() < 0.98 or seconds_there > 0.7 * seconds):
            good = ["cpu"]
        (Path(folder) / "geraet.json").write_text(json.dumps({"geraet": good[0] if good else ""}), encoding="utf-8")
        return good[0] if good else ""

    def start_ahead(self):
        """Start the reader service in the background right now (only at the first call): its models then load while the
        program reads the first page; otherwise the start would only begin when that is finished."""
        if not self.started_ahead:
            self.started_ahead = True
            threading.Thread(target=self._start_ahead, daemon=True).start()

    def _start_ahead(self):
        with self.lock:
            if self.failures < MAX_FAILURES and self._ready() and self.failures >= MAX_FAILURES:
                self._stop()                            # ended during the start (close): leave nothing behind

    def _ready(self):
        """Is the service running (otherwise it is started now)? If it does not start (missing environment, lack of memory,
        start of the models hangs), it will hardly succeed on the next page, every attempt would cost up to
        START_TIMEOUT, and the run continues without PaddleOCR. Only call it under self.lock."""
        if self.proc is not None and self.proc.poll() is None:
            return True
        try:
            self._start()
            return True
        except (OSError, RuntimeError, ValueError) as e:
            if self.onnx and self.failures < MAX_FAILURES:
                self.without_onnx = True                 # then with PaddlePaddle
                self._stop()
                return self._ready()
            if self.failures < MAX_FAILURES:            # (otherwise ended by close/cancel: not an error)
                self.log("  " + T(self.DOES_NOT_START, error=e) + "\n")
            self.failures = MAX_FAILURES
            self._stop()
            return False

    def _start(self):
        env = dict(os.environ, PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True")
        # Three quarters of the logical cores: all of them would slow each other down together with the Tesseract processes
        # (12 slides, 8 cores/16 threads: 6 threads 95 s, 8: 89 s, 12: 85 s, 16: 98 s; the result is always the same)
        env.setdefault("OMP_NUM_THREADS", str(self.threads))
        # Waiting threads sleep instead of looping until the next calculation step. PaddleOCR calculates with two OpenMP runtimes side by
        # side (oneDNN via vcomp140, MKL and Paddle's own kernels via libiomp5md); without this setting, the threads of one spin idly while
        # the other calculates, and occupy the cores that the second reader service and Tesseract need right then. Measured
        # 2026-11-10 (76 images, two services with 6 threads each): wall clock 298 -> 265 s, processor time 3876 -> 2049 s;
        # next to eight calculating processes (as when Tesseract reads alongside) 10 slides in 28 instead of 120 s.
        # The readings are the same in all cases (text, boxes, scores).
        env.setdefault("OMP_WAIT_POLICY", "PASSIVE")
        # Bundled models (portable version): PaddleX then looks for its models there instead of in %USERPROFILE%\.paddlex and
        # downloads nothing. This also overrides a variable that is already set, because these models belong to this environment.
        models = _models()
        if models is not None:
            env["PADDLE_PDX_CACHE_HOME"] = str(models)
        # after a failure without oneDNN to be on the safe side (much slower, but without its calculation kernels), or without ONNX Runtime
        self.onnx = [] if self.failures or self.without_onnx else self.tried or onnx()
        extra = ["--onnx", *self.onnx] if self.onnx else ["native"] if self.failures and not self.without_onnx else []
        # -I shields the service from the computer's own Python setup: no PYTHON* variables (a foreign PYTHONPATH or
        # PYTHONHOME), no packages from the user profile (otherwise modelscope also loads a torch installed there with
        # "pip install --user"; tried out: the service then does not start) and not the folder of paddle_reader.py on the
        # search path. -X utf8: input and output in UTF-8.
        self.proc = subprocess.Popen([str(paddle_python()), "-I", "-X", "utf8", str(_reader_script()), *extra],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     env=env, creationflags=NO_WINDOW, text=True, encoding="utf-8")
        self.answers = queue.Queue()
        threading.Thread(target=self._read, args=(self.proc, self.answers), daemon=True).start()
        msg = self._answer(START_TIMEOUT)
        if not msg or not msg.get("ready"):
            raise RuntimeError((msg or {}).get("error", T("no answer")))

    @staticmethod
    def _read(proc, answers):
        for line in proc.stdout:
            answers.put(line)
        answers.put(None)                            # process has ended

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

    def read(self, rgb, on_begin=None):
        """Page image (RGB, PADDLE_DPI) -> lines of the reader service, or None (PaddleOCR not available, timeout, error,
        cancelled; the page is then taken over without PaddleOCR).
        on_begin(where): is called as soon as it is this page's turn (before that PaddleOCR reads other pages)."""
        lines = self._page(rgb, on_begin)
        return self._page(rgb, on_begin) if lines == "again" else lines

    def _page(self, rgb, on_begin):
        """read; "again": ONNX Runtime has failed, from now on PaddlePaddle reads"""
        with self.lock:
            if self.failures >= MAX_FAILURES:
                return None
            if on_begin:
                on_begin("gpu" if not self.without_onnx and onnx()[1:] == ["dml"] else "cpu")
            self.pages += 1
            path = self.tmp / f"page{self.pages}.png"
            try:
                # encode it and write it ourselves: on Windows, cv2.imwrite silently fails with paths that contain umlauts
                # (temp folder below a user name such as "Jürgen"); the reader service loads the file via Python
                # anyway
                ok, png = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
                if not ok:
                    raise ValueError(T("the page image could not be encoded as PNG"))
                path.write_bytes(png.tobytes())
                del png
                if not self._ready():
                    return None
                how = {}
                if self.small and self.onnx[1:] == ["dml"] and rgb.shape[0] * rgb.shape[1] > SEARCH_AREA:
                    parts = search_parts(rgb)
                    how = {"parts": parts} if parts else {"longest": int((0.95 * SEARCH_AREA / (rgb.shape[0] * rgb.shape[1])) ** 0.5 * max(rgb.shape[:2]))}
                self.proc.stdin.write(json.dumps({"image": str(path), **how}) + "\n")
                self.proc.stdin.flush()
                msg = self._answer(PAGE_TIMEOUT)
                if msg is None:
                    raise RuntimeError(T("no answer"))
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg["lines"]
            except (OSError, RuntimeError, ValueError, AttributeError, KeyError) as e:
                if self.failures >= MAX_FAILURES:       # service has been ended (close)
                    return None
                if self.onnx:
                    self.without_onnx = True
                    self._stop()
                    self.log("  " + T("Note: PaddleOCR failed on the graphics card ({error}), the processor now reads the lines.", error=e) + "\n")
                    return "again"
                self.failures += 1
                self._stop()
                self.log("  " + T("Note: PaddleOCR failed ({error}), all further pages are read without PaddleOCR." if self.failures >= MAX_FAILURES
                                  else "Note: PaddleOCR failed ({error}), one page is read without PaddleOCR.", error=e) + "\n")
                return None
            finally:
                path.unlink(missing_ok=True)

    def formulas(self, rgb, on_begin=None):
        """Page image (as for read) -> formula regions [(LaTeX, score, [x0, y0, x1, y1] in pixels), …], or None (not available,
        error, timeout). An error only turns off the formula recognition of this service, not PaddleOCR; if the service hangs
        or has crashed, the next page restarts it.
        on_begin(where): as soon as the service reads this page, where "cpu" or "gpu" (FormulaServiceGPU)."""
        with self.lock:
            if self.failures >= MAX_FAILURES or self.formulas_off:
                return None
            self.pages += 1
            path = self.tmp / f"formula{self.pages}.png"
            try:
                ok, png = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
                if not ok:
                    raise ValueError(T("the page image could not be encoded as PNG"))
                path.write_bytes(png.tobytes())
                del png
                if not self._ready():
                    return None
                with self.graphics or contextlib.nullcontext():     # (on the graphics card: one after the other)
                    if on_begin:
                        on_begin(self.where)
                    self.proc.stdin.write(json.dumps({"formulas": str(path)}) + "\n")
                    self.proc.stdin.flush()
                    msg = self._answer(FORMULA_TIMEOUT)
                if msg is None:
                    raise RuntimeError(T("no answer"))
                if "error" in msg:
                    raise ValueError(msg["error"])
                return msg["formulas"]
            except (OSError, RuntimeError, ValueError, AttributeError) as e:
                if self.failures >= MAX_FAILURES:       # service has been ended (close)
                    return None
                self.formulas_off = True
                if isinstance(e, RuntimeError) or self.proc is None or self.proc.poll() is not None:
                    self._stop()                        # hangs or has crashed: the next page restarts it
                self.log("  " + T("Note: Formula recognition failed on the graphics card ({error}), the processor now reads the formulas."
                                  if self.where == "gpu" else "Note: Formula recognition failed ({error}), further pages are read without it.", error=e) + "\n")
                return None
            finally:
                path.unlink(missing_ok=True)

    def used_memory(self):
        """Memory used by the running service (bytes)."""
        return _process_memory(self.proc)

    def cancel(self):
        """End immediately (cancelled by the user): a running request ends without a result, and no further ones
        are made."""
        self.failures = MAX_FAILURES
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def close(self):
        """End the service without waiting for the lock: when cancelling, a page may just be being read
        (its request then fails, and the page keeps the result of the program)."""
        self.failures = MAX_FAILURES                    # no new requests any more
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.close()                      # the service ends by itself after the current request
                proc.wait(timeout=5)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                proc.kill()
        shutil.rmtree(self.tmp, ignore_errors=True)


class _Answers:
    """Brings the answers of a reader process to the requests that wait for them, by their number ("to"); answers without a number go to the oldest request,
    and before the first request to starting (the process is ready, or could not start). None: the process has ended"""

    def __init__(self, proc):
        self.proc, self.lock, self.waiting, self.starting, self.ended = proc, threading.Lock(), collections.OrderedDict(), queue.SimpleQueue(), False
        threading.Thread(target=self._read, daemon=True).start()

    def expect(self, number):
        """-> where the answer to this request will arrive"""
        place = queue.SimpleQueue()
        with self.lock:
            if self.ended:
                place.put(None)
            else:
                self.waiting[number] = place
        return place

    def _read(self):
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                msg = {"error": line.strip()[:200]}
            number = msg.pop("to", None)
            with self.lock:
                place = self.waiting.pop(number, None) if number is not None else self.waiting.popitem(last=False)[1] if self.waiting else self.starting
            if place is not None:                      # (nobody waits any more after a timeout)
                place.put(msg)
        with self.lock:
            self.ended, left = True, list(self.waiting.values())
            self.waiting.clear()
        for place in (self.starting, *left):
            place.put(None)


MODEL = "read", "certain", "formulas"         # requests to VLService that the model answers, not only the layout model


class VLService(PaddleService):
    """A PaddleOCR-VL process on the graphics card (vl_reader.py). A page that fails or is not finished in time keeps the
    result without VL; after MAX_FAILURES failures the run continues without VL. If Qwen is set up (qwen), it reads the
    blocks found by the layout model of PaddleOCR-VL; if it fails, PaddleOCR-VL continues.
    Several pages can ask at the same time: Qwen and GLM-OCR read several blocks at once (transcriber.SLOTS), next to PaddleOCR on the graphics card."""

    turns, model_used = None, float("-inf")              # takes turns with Kurrent Transcriber (Turns); when its model has read something
    REFUSED, RECOVERED = 3, 20                           # so many pages in a row that it cannot read count as a failure; after so many answers an earlier one is forgotten
    WHERE, TIME_LIMIT = "gpu", VL_TIMEOUT
    ONE_PAGE_LOST = "Note: The handwriting model failed ({error}), one page is read without it."
    ALL_PAGES_LOST = "Note: The handwriting model failed ({error}), all further pages are read without it."

    def __init__(self, log=print):
        super().__init__(log)
        self.reader = "PaddleOCR-VL"                     # who reads the blocks: "Qwen" or "PaddleOCR-VL"
        self.without_qwen = False                          # Qwen has failed in this file
        self.refused = self.answered = 0                   # pages in a row that the service could not read; answers since the last failure
        self.replies, self.asked = None, 0                 # answers of the process; number of the last request
        self.server = None                              # process number of llama-server (a process of its own of the service)

    def used_memory(self):
        """Memory of the service including llama-server (bytes)"""
        service = _process_memory(self.proc)
        return service + _working_set(self.server) if service and self.server else service

    def _ready(self):
        if self.proc is not None and self.proc.poll() is None:
            return True
        try:
            self._start()
            return True
        except (OSError, RuntimeError, ValueError) as e:
            if self.reader == "Qwen" and self.failures < MAX_FAILURES:
                self.log("  " + T("Note: Qwen does not start ({error}).", error=e) + "\n")
                self.without_qwen = True
                self._stop()
                return self._ready()
            if self.failures < MAX_FAILURES:
                self.log("  " + T("Note: The handwriting model does not start ({error}). Handwriting is read without it.", error=e) + "\n")
            self.failures = MAX_FAILURES
            self._stop()
            return False

    def _command(self):
        """(command, environment) of the service"""
        env = dict(os.environ, PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True")
        models = _vl_models()
        if models is not None:                         # downloaded with the environment
            env["PADDLE_PDX_CACHE_HOME"] = str(models)
        q = None if self.without_qwen else qwen()
        self.reader = "Qwen" if q else "PaddleOCR-VL"
        if self.without_qwen and not has_paddle_vl():
            raise RuntimeError(T("no other model installed"))
        return [str(vl_python()), "-I", "-X", "utf8", str(_vl_script()), *(["--qwen", *map(str, q)] if q else [])], env

    def _start(self):
        self.generation = getattr(self, "generation", 0) + 1   # remembered layouts are only valid in the same process
        self.loading = True                               # (a page that comes in the meantime reports this: _request)
        try:
            command, env = self._command()
            if "--qwen" in command and (free := graphics_free()) and free < QWEN_MEMORY:
                self.log("  " + T("Note: Only {free} GB of the graphics card's memory are free, the handwriting model needs about {gb} GB. It is much slower this way; "
                                  "closing games, browsers and other programs helps.", free=decimal(free / 2 ** 30), gb=decimal(QWEN_MEMORY / 2 ** 30)) + "\n")
            self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         env=env, creationflags=NO_WINDOW, text=True, encoding="utf-8")
            self.replies = _Answers(self.proc)
            try:
                msg = self.replies.starting.get(timeout=VL_START_TIMEOUT)
            except queue.Empty:
                msg = None
            if not msg or not msg.get("ready"):
                raise RuntimeError((msg or {}).get("error", T("no answer")))
            self.server = msg.get("server")
        finally:
            self.loading = False

    def read(self, rgb, on_begin=None, on_launch=None):
        """Page image (RGB) -> blocks [[kind, [x0, y0, x1, y1], text], …] in pixels, or None (not available, error,
        timeout, cancelled). on_launch(): the service is only just starting (loading its model); on_begin(): it now reads
        this page."""
        msg = self._request("image", rgb, on_begin, on_launch)
        return None if msg is None else msg["blocks"]

    def layout(self, rgb, on_begin=None, on_launch=None):
        """First of two steps (the program mostly needs only a few blocks of a page, on printed pages often
        none): just the layout -> (number, [[kind, [x0, y0, x1, y1]], …]) or None. The service remembers image and layout
        until read_blocks(number, …) comes."""
        msg = self._request("layout", rgb, on_begin, on_launch)
        return None if msg is None else ((self.generation, msg["id"]), msg["blocks"])

    def read_blocks(self, number, boxes, on_begin=None, more=False, table=False, sure=False, english=False):
        """Second step: read only the blocks with these boxes (as returned by layout) -> [[kind, box, text], …] or None.
        Also call it without boxes; the service then just forgets the page. more: it keeps the page, further blocks of it
        will follow. table: the blocks are tables. sure: a fourth value says how sure the model is of the text, 0 to 1 (not with PaddleOCR-VL).
        english: the page is in English (Qwen gets its instructions in the language of the page).
        If the process has been restarted in the meantime (after an error on another page), it
        does not know the layout any more: None, without counting as an error of its own."""
        generation, nr = number
        message = dict(read=nr, boxes=boxes, more=more, **({"table": True} if table else {}), **({"sure": True} if sure else {}), **({"english": True} if english else {}))
        return (self._request("read", None, on_begin if boxes else None, None, message, generation)
                or {}).get("blocks")

    def knows(self, number):
        """Does the service still remember this page (number from layout)? Not after a restart"""
        return number[0] == getattr(self, "generation", 0) and self.proc is not None and self.proc.poll() is None

    def certain(self, number, box):
        """How sure is the model of the first words of this block (after layout, which stays remembered)? -> (0 to 1, number of tokens, the words) or None"""
        generation, nr = number
        msg = self._request("certain", None, None, None, dict(certain=nr, box=box), generation)
        return None if msg is None else (msg["certain"], msg["tokens"], msg["text"])

    def _request(self, kind, rgb, on_begin, on_launch, message=None, generation=None):
        """A request to the service -> answer or None (errors count as before: after MAX_FAILURES continue without VL).
        kind "image"/"layout": the page image goes along as a PNG; "read": message, only to the process of the generation."""
        if on_launch and rgb is not None and getattr(self, "loading", False):
            on_launch()                                   # the advance start (start_ahead) is still loading the model: it waits for that
        path = proc = None
        try:
            if rgb is not None:
                ok, png = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
                if not ok:
                    raise ValueError(T("the page image could not be encoded as PNG"))
            with self.lock:
                if self.failures >= MAX_FAILURES:
                    return None
                if rgb is None and (generation != getattr(self, "generation", 0) or self.proc is None or self.proc.poll() is not None):
                    return None                         # restarted or ended: the layout is no longer there
                if rgb is not None:
                    self.pages += 1
                    path = self.tmp / f"vl{self.pages}.png"
                    path.write_bytes(png.tobytes())
                    del png
                    message = {kind: str(path)}
                    if on_launch and (self.proc is None or self.proc.poll() is not None):
                        on_launch()
                    if not self._ready():
                        return None
                proc = self.proc
            # PaddlePaddle takes turns with the other services on the graphics card, llama-server reads next to them
            alone = kind not in ("read", "certain") or self.reader == "PaddleOCR-VL"
            turn = self.turns.turn("GLM-OCR") if self.turns and kind in MODEL else contextlib.nullcontext()
            with (self.graphics if alone else None) or contextlib.nullcontext(), turn:
                if on_begin:
                    on_begin()
                with self.lock:
                    if self.proc is not proc:             # ended because of another page
                        raise RuntimeError(T("no answer"))
                    self.asked += 1
                    place = self.replies.expect(self.asked)
                    proc.stdin.write(json.dumps({**message, "to": self.asked}) + "\n")
                    proc.stdin.flush()
                try:
                    msg = place.get(timeout=self.TIME_LIMIT)
                except queue.Empty:
                    msg = None
            if msg is None:
                raise RuntimeError(T("no answer"))
            with self.lock:
                if kind in MODEL:
                    self.model_used = time.monotonic()
                if "error" not in msg:
                    self.refused, self.answered = 0, self.answered + 1
                    if self.answered >= self.RECOVERED and self.failures < MAX_FAILURES:
                        self.failures = 0
                    return msg
                self.refused += 1
                if self.refused >= self.REFUSED:
                    raise RuntimeError(msg["error"])
                if self.failures < MAX_FAILURES:        # the service is alive: only this page is lost, not the others that are waiting for it
                    self.log("  " + T(self.ONE_PAGE_LOST, error=msg["error"]) + "\n")
                return None
        except (OSError, RuntimeError, ValueError, AttributeError) as e:
            self._failed(e, proc)
            return None
        finally:
            if path is not None:
                path.unlink(missing_ok=True)

    def _failed(self, error, proc):
        """A page has got no answer from this process. If several were waiting for it, all of them are lost, but it only counts as one failure"""
        with self.lock:
            if self.failures >= MAX_FAILURES:
                return
            if proc is None or self.proc is proc:
                self.failures += 1
                self.refused = self.answered = 0
                self._stop()
                self.without_qwen = has_paddle_vl()     # (without PaddleOCR-VL, Qwen starts once more)
            self.log("  " + T(self.ALL_PAGES_LOST if self.failures >= MAX_FAILURES else self.ONE_PAGE_LOST, error=error) + "\n")

    def formulas(self, rgb, on_begin=None):
        return None


class HandwritingService(VLService):
    """Handwriting without an NVIDIA graphics card (hw_reader.py): GLM-OCR on the processor or its graphics unit, in the environment of PaddleOCR.
    Questions and answers as with VLService."""
    WHERE, TIME_LIMIT = "cpu", 1800
    DOES_NOT_START = "Note: The handwriting model does not start ({error}). Handwriting is read without it."

    def __init__(self, log=print, small=False):
        super().__init__(log)
        self.reader = "GLM-OCR"
        self.small = small                                # little memory: GLM-OCR takes less and is only there while it is needed

    def _command(self):
        env = dict(os.environ, PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True", OMP_WAIT_POLICY="PASSIVE")
        return [str(paddle_python()), "-I", "-X", "utf8", str(_hw_script()), str(hw_folder()), str(hw_threads()), *(["--onnx", *onnx()] if onnx() else []),
                *(["--small"] if self.small else [])], env

    def _ready(self):
        return PaddleService._ready(self)

    def loaded(self):
        """Is GLM-OCR probably loaded? With little memory it ends after 20 s without work (hw_reader.py)"""
        return not self.small or time.monotonic() - self.model_used < 20

    def rest(self):
        """GLM-OCR makes room for another model if it is not reading anything (it starts again when it is needed)"""
        if not getattr(self, "loading", False) and self.proc is not None:
            self._request("rest", None, None, None, {"rest": True}, self.generation)
            self.model_used = float("-inf")

    def formulas(self, rgb, on_begin=None):
        """Like PaddleService.formulas, read by GLM-OCR"""
        msg = self._request("formulas", rgb, (lambda: on_begin(self.WHERE)) if on_begin else None, None)
        return None if msg is None else [(latex, score, box) for latex, score, box in msg["formulas"]]

    def _request(self, *a, **k):
        msg = super()._request(*a, **k)
        if msg and msg.get("fell_back"):
            self.log("  " + T("Note: The graphics unit failed; the processor now reads the handwriting.") + "\n")
        return msg


class FormulaServiceGLM(HandwritingService):
    """GLM-OCR only for formulas, next to Qwen on an NVIDIA graphics card. Compared with PP-FormulaNet there: four times as fast, and more formulas of
    real pages without a mistake (236 instead of 193 of 489)."""
    DOES_NOT_START = "Note: GLM-OCR does not start ({error}), the formulas are read without it."
    ONE_PAGE_LOST = "Note: GLM-OCR failed ({error}), the formulas of one page are read without it."
    ALL_PAGES_LOST = "Note: GLM-OCR failed ({error}), all further formulas are read without it."

    def __init__(self, log=print):
        super().__init__(log)
        self.WHERE = "gpu" if hw_device() else "cpu"

    def _command(self):
        """The layout model finds the formulas on the graphics card, in the environment of Qwen"""
        command, env = super()._command()
        return ([str(vl_python()), *command[1:], "--layout-gpu"] if vl_available() else command), env


class Turns:
    """Two models on a computer whose memory may not be enough for both. If there is room for the second one, they read side by side, otherwise one after the other:
    requests to the other model wait until the running ones are done. Nobody waits forever: as soon as the other model is waiting, no new ones begin, and whoever is
    waiting when the turn changes is served together.
    room(who): is this model loaded, or is there enough memory to load it? make_room(who): the other model gives its memory back"""

    def __init__(self, room, make_room):
        self.gate, self.room, self.make_room = threading.Condition(), room, make_room
        self.who, self.allowed = None, 0                            # who began last; so many more of them may begin although the other model is waiting
        self.running, self.waiting = collections.Counter(), collections.Counter()

    def _others(self, counter, who):
        return any(n for k, n in counter.items() if k != who)

    def _may_begin(self, who):
        if who == self.who and not self.allowed and self._others(self.waiting, who):
            return False
        return bool(self.running[who]) or not self._others(self.running, who) or self.room(who)

    @contextlib.contextmanager
    def turn(self, who):
        with self.gate:
            self.waiting[who] += 1
            self.gate.wait_for(lambda: self._may_begin(who))
            if who != self.who:
                self.who, self.allowed = who, self.waiting[who]
            self.waiting[who] -= 1
            self.allowed = max(0, self.allowed - 1)
            if not self.running[who] and not self._others(self.running, who) and not self.room(who):
                self.make_room(who)
            self.running[who] += 1
        try:
            yield
        finally:
            with self.gate:
                self.running[who] -= 1
                self.gate.notify_all()


class OldScriptService:
    """Kurrent Transcriber (1 billion parameters, in llama.cpp) reads whole pages in Kurrent, Sütterlin and other old German hands, on the graphics unit
    if the trial during setup has worked there (geraet.json), otherwise on the processor. It starts with the first page that needs it."""
    PIXELS = 1540                                       # longest side of the image, as in its training
    ANSWER = dict(repeat_penalty=1.1, repeat_last_n=20)      # as its makers use it with llama.cpp
    LONGEST, SAMPLE = 4096, 64                          # tokens of a whole page (the user's guide of the model) and of a sample
    IMAGE = 3072                                        # tokens of the largest image (1540 x 1540 pixels: 3025); room for more costs memory
    ERRORS = OSError, RuntimeError, ValueError, StopIteration, AttributeError, TypeError
    loading = False

    def __init__(self, log=print):
        self.log, self.lock, self.failures, self.transcriber, self.graphics = log, threading.Lock(), 0, None, None
        self.small, self.turns = False, None                  # little memory: it takes turns with GLM-OCR (Turns)
        self.where = "gpu" if self.device() else "cpu"

    @staticmethod
    def device():
        try:
            return json.loads((old_script_folder() / "geraet.json").read_text(encoding="utf-8"))["geraet"]
        except (OSError, ValueError, KeyError, TypeError):
            return ""

    @classmethod
    def start(cls, folder, device, fallback=True, small=False):
        """llama-server with the model from folder on this device ("" for the processor); small: little memory"""
        from transcriber import VULKAN, Transcriber
        processor = dict(options=["-t", str(_paddle_threads()), "-fa", "on", "-ngl", "0", "--device", "none", "--no-mmproj-offload"], environment={}, time_limit=1800)
        # next to Qwen graphics memory is scarce, on small computers all of it: with a smaller memory for its context (q8_0) it takes 2.5 instead of 2.9 GB and
        # reads the same, and after a while without a page it makes room (it is back in 3 s)
        saving = small or vl_available()
        graphics = dict(options=["-t", "2", "-fa", "on", "-ngl", "99", "--device", device, *(["-ctk", "q8_0", "-ctv", "q8_0"] if saving else [])],
                        environment=VULKAN, time_limit=300, fallback=processor if fallback else None)
        vision_part = next(folder.glob("mmproj*.gguf"))
        model = next(p for p in sorted(folder.glob("*.gguf")) if p != vision_part)
        return Transcriber(str(folder / "llama-server.exe"), str(model), str(vision_part), task=None, context=8192, image_max=cls.IMAGE, tile=784,
                           idle=20 if small or device and vl_available() else None, **(graphics if device else processor))

    @classmethod
    def trial(cls, folder, cancelled=lambda: False):
        """During setup: read a sample on the processor and on every graphics unit. The first one that reads the same and is clearly faster reads from now on
        (geraet.json). Raises RuntimeError if not even the processor can do it."""
        from transcriber import vulkan_devices
        image = np.full((420, 1100, 3), 255, np.uint8)
        for n, z in enumerate(("Probe 123", "Der Mieter zahlt die Miete", "im Voraus.")):
            cv2.putText(image, z, (30, 100 + 130 * n), cv2.FONT_HERSHEY_SCRIPT_COMPLEX, 2.6, (90, 20, 20), 4, cv2.LINE_AA)

        def letters(text):
            return [c for c in text.lower() if c.isalnum()]

        def sample(device):
            t = cls.start(folder, device, fallback=False)
            try:
                t.wait_ready()
                if device:
                    t.certain(image[:160], **cls.ANSWER)              # warm up (Vulkan first compiles its calculation steps)
                began = time.perf_counter()
                text = t.certain(image, 200, **cls.ANSWER)[0]
                return text, time.perf_counter() - began
            finally:
                t.close()
        text, seconds = sample("")
        if "123" not in text:
            raise RuntimeError(f"unexpected text: {text[:80]!r}")
        device = ""
        for d in vulkan_devices(folder):
            if cancelled():
                break
            try:
                there, seconds_there = sample(d)
            except (OSError, RuntimeError):                     # this graphics unit cannot do it
                continue
            if letters(there) == letters(text) and seconds_there < 0.7 * seconds:
                device = d
                break
        (folder / "geraet.json").write_text(json.dumps({"geraet": device}), encoding="utf-8")
        return device

    def read(self, rgb, most=None, on_begin=None, on_launch=None, lacking=None):
        """Page image (RGB) -> (text, how sure the model is, 0 to 1, finished?) or None (not available, error). most: tokens at most; without it only a sample
        of the first words. If the same image is read right after its sample, the model does not have to look at it again. lacking(): None, or (free, needed)
        in bytes if the memory is not enough to start the model"""
        if on_launch and self.loading:
            on_launch()                                   # (it is still loading in the background: _launch)
        with self.turns.turn("Kurrent Transcriber") if self.turns else contextlib.nullcontext(), self.lock:
            if not self._launch(on_launch, lacking):
                return None
            try:
                f = self.PIXELS / max(rgb.shape[:2])
                image = cv2.cvtColor(cv2.resize(rgb, None, fx=f, fy=f, interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_CUBIC), cv2.COLOR_RGB2BGR)
                with self.graphics or contextlib.nullcontext():
                    if on_begin:
                        on_begin()
                    text, sure, _, finished = self.transcriber.certain(image, min(most or self.SAMPLE, self.LONGEST), cache_prompt=True, **self.ANSWER)
                return text, sure, finished
            except self.ERRORS as e:
                self._failed(e)
                return None

    def _launch(self, on_launch=None, lacking=None):
        """Load the model if it is not there yet (with self.lock) -> can it read?"""
        if self.failures >= MAX_FAILURES:
            return False
        if self.transcriber is not None:
            return True
        short = lacking() if lacking else None
        if short:
            self.failures = MAX_FAILURES
            self.log("  " + T("Note: Not enough free memory for old German handwriting (free: {free} GB, needed: about {gb} GB). Reading without it; "
                              "closing other programs helps.", free=decimal(short[0] / 2 ** 30), gb=decimal(short[1] / 2 ** 30)) + "\n")
            return False
        if on_launch:
            on_launch()
        self.loading = True
        try:
            self.transcriber = transcriber = self.start(old_script_folder(), self.device(), small=self.small)
            transcriber.wait_ready()
            if self.failures >= MAX_FAILURES:           # closed or cancelled in the meantime: do not leave its process behind
                self._stop()
                return False
            return True
        except self.ERRORS as e:
            self._failed(e)
            return False
        finally:
            self.loading = False

    def _failed(self, error):
        if self.failures < MAX_FAILURES:                # (otherwise ended by close/cancel)
            self.failures = MAX_FAILURES
            self.log("  " + T("Note: The model for old German handwriting failed ({error}), it is read without it.", error=error) + "\n")
        self._stop()

    def loaded(self):
        t = self.transcriber
        return t is not None and not t.sleeping

    def rest(self):
        """Make room for another model; it is loaded again with the next page"""
        t = self.transcriber
        if t is not None:
            t.rest()

    def _stop(self):
        transcriber, self.transcriber = self.transcriber, None
        if transcriber is not None:
            transcriber.close()

    def used_memory(self):
        t = self.transcriber
        return _working_set(t.proc.pid) if t is not None and t.proc is not None else 0

    def start_ahead(self, lacking=None):
        """Load the model in the background: a page is going to need it in a moment"""
        def launch():
            with self.lock:
                self._launch(lacking=lacking)
        if not self.turns and self.transcriber is None and not self.loading and self.failures < MAX_FAILURES:
            threading.Thread(target=launch, daemon=True).start()

    def cancel(self):
        self.failures = MAX_FAILURES
        self._stop()

    def close(self):
        self.cancel()


def hw_device():
    """What GLM-OCR calculates on (chosen by the trial during setup, hw_reader.py): "Vulkan0", … or "" for the processor"""
    try:
        return json.loads((hw_folder() / "geraet.json").read_text(encoding="utf-8"))["geraet"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def hw_threads():
    """So many threads calculate handwriting: as with PaddleOCR, three quarters of the logical cores (8 cores, one notebook page: 6 threads 12.6 s, 8: 12.2 s,
    16: 10.5 s; the text read is always the same)"""
    return _paddle_threads()


class FormulaServiceGPU(PaddleService):
    """Formula recognition on the graphics card: paddle_reader.py "gpu" in the environment of PaddleOCR-VL (paddle_gpu, PaddlePaddle for
    CUDA) with the same formula models as the processor (bundled in paddle\\modelle, otherwise the PaddleX cache). A process of
    its own next to PaddleOCR and PaddleOCR-VL: formulas then wait neither for the lines nor for the handwriting. If it does not
    start or fails, the processor reads the formulas (Readers.formulas)."""
    MODE, DOES_NOT_START = "gpu", "Note: Formula recognition does not start on the graphics card ({error}), the processor reads the formulas."

    def __init__(self, log=print):
        super().__init__(log)
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="pdf-ocr-formula-"))
        self.where = "gpu"

    def _start(self):
        env = dict(os.environ, PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True")
        models = _models()                            # the same model files as the reader service on the processor
        if models is not None:
            env["PADDLE_PDX_CACHE_HOME"] = str(models)
        self.proc = subprocess.Popen([str(vl_python()), "-I", "-X", "utf8", str(_reader_script()), self.MODE],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     env=env, creationflags=NO_WINDOW, text=True, encoding="utf-8")
        self.answers = queue.Queue()
        threading.Thread(target=self._read, args=(self.proc, self.answers), daemon=True).start()
        msg = self._answer(START_TIMEOUT)
        if not msg or not msg.get("ready"):
            raise RuntimeError((msg or {}).get("error", T("does not start")))

    def read(self, rgb, on_begin=None):
        return None


class LineServiceGPU(FormulaServiceGPU):
    """PaddleOCR on the graphics card: paddle_reader.py "gpu-lines" in the environment paddle_gpu with the same models as the processor, calculated without
    TF32. A page takes 0.8 instead of 3 to 15 s, and the processor is free for Tesseract. (Until 2.11 the processor still found the lines, because on the
    graphics card the edge of single ones is 1 px off.) A process of its own: formulas and PaddleOCR-VL calculate as before (with TF32). If it does not
    start or fails, the processor reads the page (Readers.read)."""
    MODE, DOES_NOT_START = "gpu-lines", "Note: PaddleOCR does not start on the graphics card ({error}), the processor reads the lines."

    def __init__(self, log=print):
        super().__init__(log)
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="pdf-ocr-lines-"))

    def read(self, rgb, on_begin=None):
        """Lines as in PaddleService.read; one page after the other on the graphics card (lock graphics), on_begin() as soon as it calculates
        this page. An error turns the service off (None; then the processor reads, also all further pages)."""
        with self.lock:
            if self.failures >= MAX_FAILURES:
                return None
            self.pages += 1
            path = self.tmp / f"page{self.pages}.png"
            try:
                ok, png = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
                if not ok:
                    raise ValueError(T("the page image could not be encoded as PNG"))
                path.write_bytes(png.tobytes())
                del png
                if not self._ready():
                    return None
                with self.graphics or contextlib.nullcontext():
                    if on_begin:
                        on_begin()
                    self.proc.stdin.write(json.dumps({"image": str(path)}) + "\n")
                    self.proc.stdin.flush()
                    msg = self._answer(PAGE_TIMEOUT)
                if msg is None:
                    raise RuntimeError(T("no answer"))
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg["lines"]
            except (OSError, RuntimeError, ValueError, AttributeError) as e:
                if self.failures >= MAX_FAILURES:       # service has been ended (close)
                    return None
                self.failures = MAX_FAILURES
                self._stop()
                self.log("  " + T("Note: PaddleOCR failed on the graphics card ({error}), the processor now reads the lines.", error=e) + "\n")
                return None
            finally:
                path.unlink(missing_ok=True)


class Readers:
    """The reader services of a run: one, for long documents two side by side if cores and memory are sufficient
    (start_ahead). Two processes with half as many threads each read 16 slides in 58 instead of 76 s: PaddleOCR
    does not spread its page evenly over all cores, and the time for long sets of slides depends almost only on it.
    The second one only takes pages when it is ready, and if it fails, the first one continues alone. Images that
    have already been read (repetitions of a slide) are not read again. The services keep running across several files of a run
    (engine.ReadingSession), see new_file."""

    def __init__(self, log=print, free_bytes=0):
        self.log = log
        self.two = self._enough_for_two(free_bytes)
        self.small = free_bytes < PLENTY                 # (once for all files: what is free later no longer counts the graphics memory of the running services)
        self.turns = Turns(self._room, self._make_room) if self.small and not vl_available() else None
        self.lacking = None                              # None or (free, needed) in bytes if the memory is not enough for another model (engine._script_memory)
        self._processor_services()
        self.lock = threading.Lock()
        self.read_images = {}                            # checksum of the image -> lines
        self.read_formulas = {}                    # checksum of the image -> formula regions
        self.with_formulas = False                     # does the first service also read formulas (more memory)?
        self.with_handwriting = False                 # ... or does GLM-OCR read them, and handwriting (HandwritingService)?
        self.glm_formulas = False                     # ... or only them, next to Qwen (FormulaServiceGLM)?
        self.vl_service = None                        # PaddleOCR-VL on the graphics card (only from the first request on)
        self.read_vl = {}                         # checksum of the image -> blocks of PaddleOCR-VL
        self.formula_gpu = None                       # formula recognition on the graphics card (formulas_on_gpu)
        self.line_gpu = None                       # PaddleOCR (lines) on the graphics card (lines_on_gpu)
        self.script_service = None                    # Kurrent and Sütterlin (only from the first page on that needs it)
        self.graphics = threading.Lock() if GPU_TAKE_TURNS else None   # (only one of them calculates at a time)
        self.started = self.ended = False
        self.pages = 0                              # pages with images on (set by the engine as soon as it knows them)

    @staticmethod
    def _enough_for_two(free_bytes):
        return (os.cpu_count() or 4) >= TWO_FROM_CORES and free_bytes >= 2 * PADDLE_RESERVE + TWO_MEMORY and onnx()[1:] != ["dml"]       # (one graphics unit)

    def _report(self, msg):
        self.log(msg)                                # (this way the services report to the log of the current file)

    def _processor_services(self):
        """New first reader service on the processor (without a process: it starts with the first request)."""
        self.first = PaddleService(self._report)
        self.first.small = self.small
        self.services = [self.first]
        self.free = queue.Queue()                    # services that are not reading anything right now
        self.free.put(self.first)
        self.alive = 1

    def new_file(self, log, free_bytes=0):
        """Before every further file of a run (engine.ReadingSession): the running services continue with their loaded models.
        Apart from that as with new services for each file: a service that failed in the previous file or then continued
        differently (without oneDNN, without formulas) starts anew; images that have been read only count in their file;
        every file decides whether a second service is worthwhile (free_bytes: free memory without the services)."""
        alte = []
        with self.lock:
            self.log = log
            self.two = self._enough_for_two(free_bytes)
            self.started = False
            self.pages = 0
            self.read_images.clear()
            self.read_formulas.clear()
            self.read_vl.clear()
            if any(d.failures or d.formulas_off for d in self.services):
                alte += self.services
                self._processor_services()
            if self.vl_service is not None and self.vl_service.failures:
                alte.append(self.vl_service)
                self.vl_service = None
            if self.formula_gpu is not None and (self.formula_gpu.failures or self.formula_gpu.formulas_off):
                alte.append(self.formula_gpu)
                self.formula_gpu = None
            if self.line_gpu is not None and self.line_gpu.failures:
                alte.append(self.line_gpu)
                self.line_gpu = None
            if self.script_service is not None and self.script_service.failures:
                alte.append(self.script_service)
                self.script_service = None
        for d in alte:
            d.close()

    def max_memory(self):
        """Memory the services use at most (bytes)."""
        return (2 if self.two else 1) * PADDLE_RESERVE + (FORMULA_RESERVE if self.with_formulas and not self.with_handwriting else 0) + (HW_RESERVE if self.with_handwriting else 0)

    def used_memory(self):
        """Memory the running services use right now (bytes)."""
        return sum(d.used_memory() for d in self._all())

    def can_read(self):
        """Can any service still read? (After two failures the run continues without PaddleOCR.)"""
        return any(d.failures < MAX_FAILURES for d in self.services)

    def start_ahead(self, pages=0):
        """pages: number of pages that PaddleOCR is expected to read in this file."""
        if self._lines_there():
            return                                    # (the services on the processor are only needed if the graphics card fails: read)
        with self.lock:                              # (portrait pages arrive here at the same time via read)
            if self.started:
                return
            self.started = True
            # (if the second one has been running since an earlier file of the run, it reads along here too)
            second = self.two and pages >= TWO_FROM_PAGES and len(self.services) == 1
            if second:
                self.first.threads = _paddle_threads(2)
        if second:
            threading.Thread(target=self._second, daemon=True).start()
        self.first.start_ahead()

    def _second(self):
        with self.lock:
            if self.ended:
                return
            d = PaddleService(lambda m: None)         # (if it fails, the first one continues)
            d.threads = self.first.threads
            self.services.append(d)
        with d.lock:
            ok = d.failures < MAX_FAILURES and d._ready() and d.failures < MAX_FAILURES
        if ok:
            with self.lock:
                self.alive += 1
            self.free.put(d)
        else:
            d._stop()

    def read(self, rgb, on_begin=None):
        """Like PaddleService.read: on the graphics card (lines_on_gpu), otherwise, or if that fails, on the next free service on the processor.
        on_begin(where): as soon as a service works on the page (without an argument "cpu")."""
        identity = hashlib.blake2b(rgb.tobytes(), digest_size=16).digest(), rgb.shape
        if self._lines_there():
            with self.lock:
                if identity in self.read_images:
                    return self.read_images[identity]
            lines = self.line_gpu.read(rgb, on_begin=(lambda: on_begin("gpu")) if on_begin else None)
            if lines is not None:
                with self.lock:
                    self.read_images[identity] = lines
                return lines
        self.start_ahead(self.pages)                 # portrait: only here it is certain that PaddleOCR is needed on the processor
        r = self._on_service(identity, None, lambda d: d.read(rgb, on_begin), remember=True)
        return None if r is None else r[1]

    def _lines_there(self):
        """Does the graphics card read the lines?"""
        return self.line_gpu is not None and self.line_gpu.failures < MAX_FAILURES

    def _on_service(self, identity, on_begin, task, remember=False):
        """task(service) on the next free service of the processor; if it fails, the other one takes over. -> ("read", lines) if the
        image has already been read, ("new", result of the task) or None (PaddleOCR has failed).
        remember: the result is the lines of the image, remembered before the service becomes free."""
        d = self.free.get()
        try:
            if on_begin:
                on_begin()
            with self.lock:
                if identity in self.read_images:
                    return "read", self.read_images[identity]
            while True:
                r = task(d)
                if r is not None:
                    if remember:
                        with self.lock:
                            self.read_images[identity] = r
                    return "new", r
                with self.lock:
                    end = d.failures < MAX_FAILURES or self.alive == 1
                    if not end:                     # this service is finished, the other one reads the page
                        self.alive -= 1
                if end:
                    return None
                d = self.free.get()
        finally:
            self.free.put(d)

    def formulas_on_gpu(self):
        """Read formulas with a service of their own from now on: GLM-OCR if it is there (FormulaServiceGLM), otherwise PP-FormulaNet on the graphics card
        (FormulaServiceGPU). Its start (loading the models) begins in the background right away while the program reads the first pages."""
        with self.lock:
            if self.formula_gpu is not None or self.ended:
                return
            self.formula_gpu = d = (FormulaServiceGLM if self.glm_formulas else FormulaServiceGPU)(self._report)
            d.graphics = self.graphics
        threading.Thread(target=d._start_ahead, daemon=True).start()

    def lines_on_gpu(self):
        """Read the lines that PaddleOCR finds on the processor on the graphics card from now on (LineServiceGPU); it starts in the
        background while the program reads the first pages."""
        with self.lock:
            if self.line_gpu is not None or self.ended:
                return
            self.line_gpu = d = LineServiceGPU(self._report)
            d.graphics = self.graphics
        threading.Thread(target=d._start_ahead, daemon=True).start()

    def formulas(self, rgb, on_begin=None):
        """Like PaddleService.formulas: on the graphics card (formulas_on_gpu) or by GLM-OCR (with_handwriting), otherwise, or if that fails, always
        in the first service: only that one loads the formula models (~2 GB of memory each)."""
        identity = hashlib.blake2b(rgb.tobytes(), digest_size=16).digest(), rgb.shape
        with self.lock:
            if identity in self.read_formulas:
                return self.read_formulas[identity]
            gpu = self.formula_gpu
        if gpu is None and self.with_handwriting:
            gpu = self._vl_service()
        f = gpu.formulas(rgb, on_begin=on_begin) if gpu is not None else None
        if f is None and formula_models():
            f = self.first.formulas(rgb, on_begin=on_begin)
        if f is not None:
            with self.lock:
                self.read_formulas[identity] = f
        return f

    def vl(self, rgb, on_begin=None, on_launch=None):
        """Like VLService.read; the service starts with the first request (and only then loads its model)."""
        identity = hashlib.blake2b(rgb.tobytes(), digest_size=16).digest(), rgb.shape
        with self.lock:
            if identity in self.read_vl:
                return self.read_vl[identity]
        d = self._vl_service()
        b = d.read(rgb, on_begin=on_begin, on_launch=on_launch) if d is not None else None
        if b is not None:
            with self.lock:
                self.read_vl[identity] = b
        return b

    def vl_layout(self, rgb, on_begin=None, on_launch=None):
        """Like VLService.layout (first step); the service starts with the first request."""
        d = self._vl_service()
        return d.layout(rgb, on_begin=on_begin, on_launch=on_launch) if d is not None else None

    def vl_read(self, number, boxes, on_begin=None, more=False, table=False, sure=False, english=False):
        """Like VLService.read_blocks (second step, with the same service)."""
        with self.lock:
            d = self.vl_service
        return d.read_blocks(number, boxes, on_begin=on_begin, more=more, table=table, sure=sure, english=english) if d is not None else None

    def vl_knows(self, number):
        """Like VLService.knows."""
        with self.lock:
            d = self.vl_service
        return d is not None and d.knows(number)

    def vl_certain(self, number, box):
        """Like VLService.certain (with the same service as the layout)."""
        with self.lock:
            d = self.vl_service
        return d.certain(number, box) if d is not None else None

    def old_script(self, rgb, most=None, on_begin=None, on_launch=None, lacking=None):
        """Like OldScriptService.read; the service starts with the first request."""
        d = self._script_service()
        return d.read(rgb, most, on_begin=on_begin and (lambda: on_begin(d.where)), on_launch=on_launch, lacking=lacking) if d is not None else None

    def old_script_ahead(self, lacking=None):
        """Like OldScriptService.start_ahead."""
        d = self._script_service()
        if d is not None:
            d.start_ahead(lacking)

    def _script_service(self):
        with self.lock:
            if self.ended:
                return None
            if self.script_service is None:
                self.script_service = OldScriptService(self._report)
                self.script_service.graphics = self.graphics
                self.script_service.small, self.script_service.turns = self.small, self.turns
            return self.script_service

    def _room(self, who):
        """Is this model loaded, or is there enough memory to load it? (Turns)"""
        d = self.vl_service if who == "GLM-OCR" else self.script_service
        return d is not None and d.loaded() or not (self.lacking and self.lacking())

    def _make_room(self, who):
        """The other model gives its memory back; Windows needs a moment for that"""
        d = self.script_service if who == "GLM-OCR" else self.vl_service
        if d is not None and d.loaded():
            d.rest()
            until = time.monotonic() + 3
            while time.monotonic() < until and not self._room(who):
                time.sleep(0.1)

    def vl_start_ahead(self):
        """Start PaddleOCR-VL in the background right now (loads its model) while the program reads the first pages;
        otherwise the start would only begin on the first page that the model reads."""
        d = self._vl_service()
        if d is not None:
            d.start_ahead()

    def _vl_service(self):
        with self.lock:
            if self.ended:
                return None
            if self.vl_service is None:
                self.vl_service = VLService(self._report) if vl_available() else HandwritingService(self._report, self.small)
                self.vl_service.graphics = self.graphics if vl_available() else None
                self.vl_service.turns = self.turns
            return self.vl_service

    def _all(self):
        return list(self.services) + [d for d in (self.vl_service, self.formula_gpu, self.line_gpu, self.script_service) if d is not None]

    def cancel(self):
        with self.lock:
            self.ended = True
        for d in self._all():
            d.cancel()

    def close(self):
        with self.lock:
            self.ended = True
        # all at once: every service ends by itself after its current request (up to 5 s, then it is killed)
        endings = [threading.Thread(target=d.close) for d in self._all()]
        for t in endings:
            t.start()
        for t in endings:
            t.join()
